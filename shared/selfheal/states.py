"""Engineer 错误自愈状态处理器（统一状态机 handler）。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from .constants import (
    ERROR_CAPABILITY,
    ERROR_CODE,
    ERROR_CONFIG,
    ERROR_TRANSIENT,
    ERROR_USAGE,
    ERROR_UNKNOWN,
    MAX_ATTEMPTS,
    STATE_FOR_ERROR,
)
from . import classifier, recovery, store
from .verify import config_gate, schema_gate, tool_gate
from .verify import code_gate
from . import transport as transport_mod


def _ctx(task) -> Dict[str, Any]:
    ctx = getattr(task, "heal_context", None)
    if ctx is None:
        ctx = {}
        task.heal_context = ctx
    ctx.setdefault("error_history", [])
    ctx.setdefault("attempt_no", int(getattr(task, "attempt_no", 1) or 1))
    ctx.setdefault("error_type", ERROR_UNKNOWN)
    return ctx


def _state_path(task) -> List[str]:
    return list(getattr(task, "state_path", None) or [])


async def _heal_llm_json(agent, system_prompt: str, user_prompt: str) -> Optional[Dict[str, Any]]:
    method = getattr(agent, "_heal_llm_json", None)
    if not callable(method):
        return None
    try:
        return await method(system_prompt, user_prompt)
    except Exception:
        return None


def _final_result_success(agent, task, retry_result: Dict[str, Any], action_type: str) -> Dict[str, Any]:
    ctx = _ctx(task)
    task_id = str(ctx.get("task_id") or getattr(task, "task_id", ""))
    source = ctx.get("source_agent", "")
    attempt_no = int(ctx.get("attempt_no", getattr(task, "attempt_no", 1)) or 1)
    task.final_result = str(retry_result.get("message") or retry_result.get("final_result") or "任务已修复完成")
    task.error = None
    task.completed_at = datetime.now()
    try:
        from engineer.models import TaskStatus as EngTaskStatus
        agent._update_task_status(task.task_id, EngTaskStatus.COMPLETED)
    except Exception:
        pass
    try:
        store.update_case(
            ctx.get("repair_id", ""),
            error_type=ctx.get("error_type") or ERROR_UNKNOWN,
            status="success",
            attempt_count=attempt_no,
            final_error="",
            error_chain=list(ctx.get("error_history") or []),
        )
    except Exception:
        pass
    try:
        store.record_heal_experience(
            task_id=task_id,
            repair_id=ctx.get("repair_id", ""),
            source_agent=source,
            error_type=ctx.get("error_type") or ERROR_UNKNOWN,
            attempt_no=attempt_no,
            state_path=_state_path(task),
            outcome="success",
            context={
                "action_type": action_type,
                "classification": ctx.get("classification"),
                "error_history": ctx.get("error_history", []),
                "last_result": retry_result,
            },
        )
    except Exception:
        pass
    try:
        recovery.finish_task_checkpoint("engineer", task, "completed")
    except Exception:
        pass
    out = {
        "status": "success",
        "message": task.final_result,
        "task_id": task_id,
        "repaired": True,
        "attempts_used": attempt_no,
        "error_type": ctx.get("error_type") or "",
        "used_categories": retry_result.get("used_categories") or [],
    }
    if retry_result.get("output_files") is not None:
        out["output_files"] = retry_result.get("output_files")
    return out


def _final_result_failed(agent, task, reason: str, error_type: Optional[str] = None) -> Dict[str, Any]:
    ctx = _ctx(task)
    task_id = str(ctx.get("task_id") or getattr(task, "task_id", ""))
    source = ctx.get("source_agent", "")
    etype = error_type or ctx.get("error_type") or ERROR_UNKNOWN
    ctx["error_type"] = etype
    attempt_no = int(ctx.get("attempt_no", getattr(task, "attempt_no", 1)) or 1)
    chain = list(ctx.get("error_history") or [])
    lines = [f"任务 {task_id} 彻底失败：{reason}"]
    for item in chain:
        lines.append(
            f"  第{item.get('attempt_no')}次 [{item.get('error_type', ERROR_UNKNOWN)}] "
            f"动作={item.get('action_type', '')} 错误={str(item.get('error', ''))[:600]}"
        )
    error_text = "\n".join(lines)
    task.error = error_text
    task.completed_at = datetime.now()
    try:
        from engineer.models import TaskStatus as EngTaskStatus
        agent._update_task_status(task.task_id, EngTaskStatus.FAILED)
    except Exception:
        pass
    try:
        store.update_case(
            ctx.get("repair_id", ""),
            error_type=etype,
            status="terminal_failed",
            attempt_count=attempt_no,
            final_error=error_text[:4000],
            error_chain=chain,
        )
    except Exception:
        pass
    try:
        store.record_heal_experience(
            task_id=task_id,
            repair_id=ctx.get("repair_id", ""),
            source_agent=source,
            error_type=etype,
            attempt_no=attempt_no,
            state_path=_state_path(task),
            outcome="terminal_failed",
            context={
                "reason": reason,
                "classification": ctx.get("classification"),
                "error_history": chain,
                "state_path": _state_path(task),
            },
        )
    except Exception:
        pass
    try:
        recovery.finish_task_checkpoint("engineer", task, "failed")
    except Exception:
        pass
    return {
        "status": "failed",
        "error": error_text,
        "task_id": task_id,
        "terminal_failed": True,
        "error_type": etype,
        "error_chain": chain,
        "attempts_used": attempt_no,
    }


async def _retry_and_handle(
    agent,
    task,
    instruction: str,
    *,
    action_type: str,
    action_detail: Optional[Dict[str, Any]] = None,
    verification: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """同一 task_id 重试目标子 Agent；最多 MAX_ATTEMPTS 次，最后一次失败直接彻底失败（不再回 LLM）。"""
    ctx = _ctx(task)
    source = ctx.get("source_agent", "")
    task_id = str(ctx.get("task_id") or getattr(task, "task_id", ""))
    repair_id = ctx.get("repair_id", "")
    old_attempt = int(ctx.get("attempt_no", 1) or 1)
    new_attempt = old_attempt + 1
    ctx["attempt_no"] = new_attempt
    task.attempt_no = new_attempt
    if new_attempt > MAX_ATTEMPTS:
        return _final_result_failed(agent, task, "已达到最多 3 次执行机会", ctx.get("error_type"))

    ctx["instruction_used"] = instruction
    action = dict(action_detail or {})
    action["instruction"] = instruction
    attempt_id = None
    try:
        attempt_id = store.add_attempt(
            repair_id, task_id, source, new_attempt,
            error_type=ctx.get("error_type") or ERROR_UNKNOWN,
            state_from=_state_path(task)[-1] if _state_path(task) else "",
            state_to="retry_target_subagent",
            action_type=action_type,
            action=action,
            verification=verification or {},
            result_status="running",
        )
    except Exception:
        pass

    payload = {
        "instruction": instruction,
        "task_id": task_id,
        "user_id": ctx.get("context", {}).get("user_id") or "default",
        "skip_heal": True,
        "attempt_no": new_attempt,
        "repair_id": repair_id,
    }
    if isinstance(ctx.get("rag_replan"), dict) and ctx["rag_replan"].get("text"):
        payload["rag_replan"] = ctx["rag_replan"]
    # 保留输入文件信息（如果原始上下文有）
    if ctx.get("input_files"):
        payload["input_files"] = ctx["input_files"]
    result = await transport_mod.get_transport().retry_subagent(source, payload)
    if not isinstance(result, dict):
        result = {"status": "failed", "error": str(result)}
    success = str(result.get("status")) == "success"
    error_text = "" if success else str(result.get("error") or result.get("message") or "重试失败")
    ctx["last_result"] = result
    if success:
        try:
            from shared.evolution import state_stats
            state_stats.record_engineer_repair_mode(action_type, True)
        except Exception:
            pass
        try:
            if attempt_id:
                store.finish_attempt(
                    repair_id, new_attempt, error_type=ctx.get("error_type"),
                    result_status="success", verification=verification or {},
                )
            else:
                store.add_attempt(
                    repair_id, task_id, source, new_attempt,
                    error_type=ctx.get("error_type") or ERROR_UNKNOWN,
                    state_from=_state_path(task)[-1] if _state_path(task) else "",
                    state_to="retry_target_subagent",
                    action_type=action_type, action=action,
                    verification=verification or {}, result_status="success", finished=True,
                )
        except Exception:
            pass
        return _final_result_success(agent, task, result, action_type)

    # 重试失败：记录并更新错误链
    try:
        from shared.evolution import state_stats
        state_stats.record_engineer_repair_mode(action_type, False)
    except Exception:
        pass
    try:
        if attempt_id:
            store.finish_attempt(
                repair_id, new_attempt, error_type=ctx.get("error_type"),
                result_status="failed", error_message=error_text, verification=verification or {},
            )
        else:
            store.add_attempt(
                repair_id, task_id, source, new_attempt,
                error_type=ctx.get("error_type") or ERROR_UNKNOWN,
                state_from=_state_path(task)[-1] if _state_path(task) else "",
                state_to="retry_target_subagent",
                action_type=action_type, action=action,
                verification=verification or {}, result_status="failed",
                error_message=error_text, finished=True,
            )
    except Exception:
        pass
    chain_entry = {
        "attempt_no": new_attempt,
        "error_type": ctx.get("error_type") or ERROR_UNKNOWN,
        "action_type": action_type,
        "error": error_text[:2000],
        "at": datetime.now().isoformat(),
    }
    ctx.setdefault("error_history", []).append(chain_entry)
    ctx["current_error"] = error_text
    try:
        store.append_error_chain(repair_id, chain_entry)
        store.update_case(
            repair_id, attempt_count=new_attempt,
            error_type=ctx.get("error_type") or ERROR_UNKNOWN,
        )
    except Exception:
        pass

    # 第 3 次仍失败：直接彻底失败，不再回 Engineer 判断（节省 LLM 调用）
    if new_attempt >= MAX_ATTEMPTS:
        return _final_result_failed(agent, task, "第 3 次执行仍失败，达到上限", ctx.get("error_type"))

    # 未达上限：更新上下文，严格确定性预匹配新的错误；命中则直接强制下一状态（不调 LLM）
    ctx["result"] = result
    cls = classifier.classify_error(error_text, ctx.get("context"))
    ctx["classification"] = cls
    if cls.get("matched"):
        etype = cls["error_type"]
        ctx["error_type"] = etype
        task._forced_state = STATE_FOR_ERROR.get(etype)
        task._forced_data = {"classification": cls}
    else:
        ctx["error_type"] = ERROR_UNKNOWN
        task._forced_state = None
        task._forced_data = {}
    return None


async def handle_heal_transient(agent, task, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    ctx = _ctx(task)
    ctx["error_type"] = ERROR_TRANSIENT
    wait = data.get("wait_seconds")
    if wait is None:
        env_wait = os.getenv("SOLAR_HEAL_TRANSIENT_WAIT")
        if env_wait is not None:
            wait = float(env_wait)
        else:
            attempt = int(ctx.get("attempt_no", 1) or 1)
            wait = min(2.0 ** max(0, attempt - 1), 10.0)
    try:
        wait = max(0.0, float(wait))
    except Exception:
        wait = 0.0
    if wait > 0:
        await asyncio.sleep(wait)
    return await _retry_and_handle(
        agent, task, ctx.get("instruction", getattr(task, "instruction", "")),
        action_type="transient_wait_retry",
        action_detail={"wait_seconds": wait},
    )


async def handle_heal_config(agent, task, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    ctx = _ctx(task)
    ctx["error_type"] = ERROR_CONFIG
    gate = config_gate.locate_and_verify(
        str(ctx.get("current_error") or ctx.get("error") or ""),
        str(ctx.get("instruction") or ""),
        workspace=str(os.getenv("SOLAR_TOOL_WORKSPACE", "")),
    )
    ctx["verification"] = gate
    if not gate.get("ok"):
        # 找不到配置：直接彻底失败，不再内部消化
        return _final_result_failed(agent, task, gate.get("message") or "配置/环境问题无法解决", ERROR_CONFIG)
    return await _retry_and_handle(
        agent, task, ctx.get("instruction", getattr(task, "instruction", "")),
        action_type="config_located",
        action_detail={"gate": gate},
        verification=gate,
    )


async def handle_heal_capability(agent, task, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    ctx = _ctx(task)
    ctx["error_type"] = ERROR_CAPABILITY
    source = ctx.get("source_agent", "")
    error_text = str(ctx.get("current_error") or ctx.get("error") or "")
    missing = classifier.extract_missing_tool(error_text) or data.get("tool_name") or data.get("missing_tool")
    plan = None

    if not missing:
        # LLM 决策可能已在 data 中带了工具计划
        if isinstance(data.get("tool_plan"), dict):
            plan = data["tool_plan"]
        elif isinstance(ctx.get("tool_plan"), dict):
            plan = ctx["tool_plan"]
        elif data.get("code") and data.get("name"):
            plan = data
        missing = str((plan or {}).get("name") or "")

    # 先尝试复用已有内置/MCP 工具（不自动安装新 MCP）
    if missing:
        reuse = tool_gate.reuse_existing_tool(str(missing), source)
        if reuse.get("ok"):
            return await _retry_and_handle(
                agent, task, ctx.get("instruction", getattr(task, "instruction", "")),
                action_type="reuse_existing_tool",
                action_detail={"tool_name": missing, "reuse": reuse},
                verification=reuse,
            )

    original_args = {}
    try:
        for ev in reversed(ctx.get("context", {}).get("tool_events") or []):
            if isinstance(ev, dict) and ev.get("success") is False:
                args = ev.get("args")
                if isinstance(args, dict):
                    original_args = args
                if not missing:
                    missing = str(ev.get("tool") or "")
                break
    except Exception:
        pass

    # 外部 MCP 能力获取：通过 MCP Broker 从百炼/腾讯云按需获取并注册只读 MCP
    try:
        from shared.agent_catalog import functional_agent_names
        _functional_sources = set(functional_agent_names())
    except Exception:
        _functional_sources = {"creator", "scavenger", "analyst"}
    if plan is None and source in _functional_sources:
        try:
            from shared.tools.mcp.broker import broker_disabled, get_broker
            if not broker_disabled():
                query = " ".join(str(x) for x in (
                    ctx.get("instruction") or getattr(task, "instruction", ""),
                    missing or "",
                    error_text[:200],
                ) if x)[:400]
                broker_res = await asyncio.to_thread(
                    get_broker().auto_acquire, query,
                    missing_tool=str(missing or ""), target_agent=source, max_try=3,
                )
                reg = (broker_res or {}).get("registration") or {}
                if broker_res.get("ok") and reg.get("ok") and reg.get("reloaded"):
                    ctx["mcp_acquisition"] = {
                        "provider": broker_res.get("provider"),
                        "server_ref": broker_res.get("server_ref"),
                        "server_name": broker_res.get("server_name"),
                        "tools": broker_res.get("tools") or [],
                        "registration": reg,
                    }
                    verification = {
                        "ok": True,
                        "source": "mcp_broker",
                        "provider": broker_res.get("provider"),
                        "server_ref": broker_res.get("server_ref"),
                        "server_name": broker_res.get("server_name"),
                        "tools": broker_res.get("tools") or [],
                        "registration": reg,
                    }
                    ctx["verification"] = verification
                    return await _retry_and_handle(
                        agent, task, ctx.get("instruction", getattr(task, "instruction", "")),
                        action_type="external_mcp_acquire",
                        action_detail={
                            "provider": broker_res.get("provider"),
                            "server_ref": broker_res.get("server_ref"),
                            "server_name": broker_res.get("server_name"),
                            "target_agent": source,
                            "tools": broker_res.get("tools") or [],
                        },
                        verification=verification,
                    )
        except Exception:
            pass

    # 简单读写文件等确定型能力缺口：先走确定性兜底，避免每次等待 LLM 生成导致超时
    if plan is None:
        fast_plan = _fallback_capability_plan(ctx, missing, original_args)
        if isinstance(fast_plan, dict) and fast_plan.get("code"):
            fast_plan = dict(fast_plan)
            if missing and re.match(r"^[A-Za-z_][A-Za-z0-9_]{0,59}$", str(missing)):
                fast_plan["name"] = str(missing)
            fast_verify = tool_gate.verify_and_register_local_tool(
                fast_plan, target_agent=source, original_args=original_args or None,
            )
            if fast_verify.get("ok"):
                ctx["verification"] = fast_verify
                return await _retry_and_handle(
                    agent, task, ctx.get("instruction", getattr(task, "instruction", "")),
                    action_type="generate_local_tool_fastpath",
                    action_detail={"tool_name": fast_plan.get("name"),
                                   "plan": {k: v for k, v in fast_plan.items() if k != "code"}},
                    verification=fast_verify,
                )

    if plan is None:
        if isinstance(data.get("tool_plan"), dict):
            plan = data["tool_plan"]
        elif isinstance(ctx.get("tool_plan"), dict):
            plan = ctx["tool_plan"]
        elif data.get("code") and data.get("name"):
            plan = data
        else:
            plan = await _propose_capability_plan(agent, ctx, missing, original_args)
    if plan is None:
        return _final_result_failed(
            agent, task,
            f"能力缺口无法本地补齐（未找到可复用工具，且无法生成/验证本地工具: {missing or '未知工具'}）",
            ERROR_CAPABILITY,
        )
    plan = dict(plan)
    if missing and re.match(r"^[A-Za-z_][A-Za-z0-9_]{0,59}$", str(missing)):
        plan["name"] = plan.get("name") or missing
        # 错误里明确缺失的工具名优先
        plan["name"] = str(missing)

    verification = tool_gate.verify_and_register_local_tool(
        plan, target_agent=source, original_args=original_args or None,
    )
    ctx["verification"] = verification
    if not verification.get("ok"):
        # LLM 生成的代码可能语法错误/忽略工作区约束；失败时用确定性兜底计划再验证一次
        fb_plan = _fallback_capability_plan(ctx, missing, original_args)
        if isinstance(fb_plan, dict) and fb_plan.get("code") and fb_plan.get("code") != plan.get("code"):
            fb_plan = dict(fb_plan)
            if missing and re.match(r"^[A-Za-z_][A-Za-z0-9_]{0,59}$", str(missing)):
                fb_plan["name"] = str(missing)
            fb_verification = tool_gate.verify_and_register_local_tool(
                fb_plan, target_agent=source, original_args=original_args or None,
            )
            if fb_verification.get("ok"):
                ctx["verification"] = fb_verification
                return await _retry_and_handle(
                    agent, task, ctx.get("instruction", getattr(task, "instruction", "")),
                    action_type="generate_local_tool_fallback",
                    action_detail={"tool_name": fb_plan.get("name"),
                                   "plan": {k: v for k, v in fb_plan.items() if k != "code"}},
                    verification=fb_verification,
                )
        return _final_result_failed(
            agent, task,
            f"本地工具生成/验证闸门未通过: {verification.get('error', 'unknown')}",
            ERROR_CAPABILITY,
        )
    return await _retry_and_handle(
        agent, task, ctx.get("instruction", getattr(task, "instruction", "")),
        action_type="generate_local_tool",
        action_detail={"tool_name": plan.get("name"), "plan": {k: v for k, v in plan.items() if k != "code"}},
        verification=verification,
    )


async def _propose_capability_plan(agent, ctx: Dict[str, Any], missing: str, original_args: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    system = (
        "你是 Engineer。请为缺失的本地工具生成一个最小可用的 Python 纯标准库实现，"
        "定义 def run(**kwargs) -> str，不访问工作区以外的文件，不联网。"
        "工作区根目录必须通过 os.environ.get('SOLAR_TOOL_WORKSPACE', <默认工作区>) 读取，"
        "禁止使用 Path.cwd() 或硬编码绝对路径；相对路径只能落在该工作区内。"
        "run() 必须返回非空字符串结果（不能返回 None）；写入类工具必须真正写入目标文件并返回成功信息。"
        "只返回严格 JSON："
        '{"name":"工具名","description":"描述","parameters":{"type":"object","properties":{},"required":[]},'
        '"code":"def run(**kwargs): ...","test_args":{...}}'
    )
    user = json.dumps({
        "source_agent": ctx.get("source_agent"),
        "instruction": ctx.get("instruction"),
        "error": ctx.get("current_error") or ctx.get("error"),
        "missing_tool": missing,
        "original_args": original_args,
    }, ensure_ascii=False, default=str)[:5000]
    obj = await _heal_llm_json(agent, system, user)
    if isinstance(obj, dict):
        if isinstance(obj.get("tool_plan"), dict):
            return obj["tool_plan"]
        if obj.get("code"):
            return obj
        for a in obj.get("actions") or []:
            if isinstance(a, dict) and (a.get("code") or a.get("type") in ("generate_local_tool", "generate_tool")):
                return a
    return _fallback_capability_plan(ctx, missing, original_args)


def _fallback_capability_plan(ctx: Dict[str, Any], missing: str, original_args: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """离线/LLM 输出不合格时的确定性兜底（write/read/base64 模式）。"""
    try:
        from engineer.repair import _fallback_actions
        error_log = {
            "agent": ctx.get("source_agent"),
            "original_task": ctx.get("instruction"),
            "error": {
                "type": "tool_missing",
                "message": ctx.get("current_error") or ctx.get("error") or "",
                "tool": missing,
                "args": original_args,
            },
        }
        for action in _fallback_actions(error_log, ctx.get("source_agent", "creator")):
            if action.get("type") == "generate_local_tool":
                if missing:
                    action["name"] = missing
                return action
    except Exception:
        pass
    return None


async def _usage_plan(agent, ctx: Dict[str, Any], data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if isinstance(data.get("plan"), dict):
        data = data["plan"]
    revised = data.get("revised_instruction")
    patch = data.get("tool_patch") or data.get("tool_meta_patch")
    rag_replan = data.get("rag_replan")
    if revised or patch or rag_replan:
        return {"revised_instruction": revised, "tool_patch": patch, "rag_replan": rag_replan}
    source = ctx.get("source_agent", "")
    candidates = []
    try:
        from shared.evolution import rag_lifecycle
        candidates = rag_lifecycle.list_rag_candidates(
            source, instruction=str(ctx.get("instruction") or ""), limit=12,
        )
    except Exception:
        candidates = []
    system = (
        "你是 Engineer，正在处理“用法错误”（参数错/选错工具/任务编排错）。请结合失败子任务指令、"
        "工具调用输入输出、注入过的参考经验和错误信息，给出最小修正方案。不要修改其他子 Agent 的经验库；"
        "但如果失败与参考经验不匹配/提示组织不佳相关，可以输出 rag_replan 重新选择目标 Agent 相关的经验辅助"
        "（selected_experience_ids 只能从 rag_candidates 中选择，guidance 可选）。"
        "只返回严格 JSON："
        '{"diagnosis":"...","revised_instruction":"修正后的完整子任务指令（可省略）",'
        '"tool_patch":{"tool_name":"...","description":"可选","parameters":{...可选}}|null,'
        '"rag_replan":{"selected_experience_ids":[1,2],"guidance":"如何组织这些经验的简要提示"}|null}'
    )
    user = json.dumps({
        "source_agent": ctx.get("source_agent"),
        "task_id": ctx.get("task_id"),
        "instruction": ctx.get("instruction"),
        "error": ctx.get("current_error") or ctx.get("error"),
        "tool_events": (ctx.get("context") or {}).get("tool_events"),
        "reference_experience": (ctx.get("context") or {}).get("reference_experience"),
        "error_history": ctx.get("error_history"),
        "rag_candidates": candidates,
    }, ensure_ascii=False, default=str)[:12000]
    obj = await _heal_llm_json(agent, system, user)
    if not isinstance(obj, dict):
        return None
    if obj.get("revised_instruction") or obj.get("tool_patch") or obj.get("rag_replan"):
        return {
            "revised_instruction": obj.get("revised_instruction"),
            "tool_patch": obj.get("tool_patch"),
            "rag_replan": obj.get("rag_replan"),
        }
    return None


async def handle_heal_usage(agent, task, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    ctx = _ctx(task)
    ctx["error_type"] = ERROR_USAGE
    source = ctx.get("source_agent", "")
    plan = await _usage_plan(agent, ctx, data or {})
    if not plan:
        return _final_result_failed(agent, task, "用法错误未能生成有效修正方案", ERROR_USAGE)
    verification: Dict[str, Any] = {}
    rag_replan = plan.get("rag_replan")
    if isinstance(rag_replan, dict):
        ids = rag_replan.get("selected_experience_ids") or rag_replan.get("experience_ids") or rag_replan.get("ids") or []
        if not isinstance(ids, list):
            ids = []
        clean_ids = []
        for x in ids:
            try:
                clean_ids.append(int(x))
            except Exception:
                continue
        if clean_ids:
            try:
                from shared.evolution import rag_lifecycle
                built = rag_lifecycle.build_replan_context(
                    source, clean_ids, str(rag_replan.get("guidance") or ""),
                )
            except Exception as e:
                built = {"ok": False, "error": str(e)}
            if not built.get("ok"):
                return _final_result_failed(
                    agent, task, f"RAG 重规划辅助验证未通过: {built.get('error')}", ERROR_USAGE,
                )
            try:
                rag_lifecycle.record_engineer_replan_usage(
                    source, built["experience_ids"], str(ctx.get("task_id") or getattr(task, "task_id", "")),
                )
            except Exception:
                pass
            ctx["rag_replan"] = {
                "agent": source,
                "experience_ids": built["experience_ids"],
                "guidance": built.get("guidance", ""),
                "text": built["text"],
            }
            verification["rag_replan"] = {
                "ok": True, "experience_ids": built["experience_ids"],
                "guidance": built.get("guidance", ""),
            }
            plan["rag_replan"] = ctx["rag_replan"]
    patch = plan.get("tool_patch")
    if isinstance(patch, dict) and patch.get("tool_name"):
        tool_name = str(patch.get("tool_name"))
        meta_res = schema_gate.apply_tool_meta_patch(
            source, tool_name,
            description=patch.get("description"),
            parameters=patch.get("parameters"),
            repair_id=ctx.get("repair_id", ""),
            task_id=str(ctx.get("task_id") or getattr(task, "task_id", "")),
        )
        verification["tool_patch"] = meta_res
        if not meta_res.get("ok"):
            return _final_result_failed(
                agent, task, f"工具 schema/描述修正验证未通过: {meta_res.get('error') or meta_res.get('errors')}",
                ERROR_USAGE,
            )
    ctx["verification"] = verification
    revised = plan.get("revised_instruction") or ctx.get("instruction", getattr(task, "instruction", ""))
    action_type = "rag_replan" if (ctx.get("rag_replan") and not (isinstance(patch, dict) and patch.get("tool_name"))) else "usage_replan"
    return await _retry_and_handle(
        agent, task, str(revised),
        action_type=action_type,
        action_detail={"plan": plan, "rag_replan": ctx.get("rag_replan")},
        verification=verification,
    )


async def _propose_code_edits(agent, ctx: Dict[str, Any], data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if isinstance(data.get("edits"), list) and data["edits"]:
        return {"edits": data["edits"], "tests": data.get("test_command")}
    if isinstance(ctx.get("code_edits"), list) and ctx["code_edits"]:
        return {"edits": ctx["code_edits"], "tests": ctx.get("test_command")}
    error_text = str(ctx.get("current_error") or ctx.get("error") or "")
    from shared.config import ROOT
    m = re.search(r"((?:conductor|creator|scavenger|engineer|shared|evolution|tests)[/\\][^\s\"']+\.py)", error_text)
    if not m:
        return None
    rel = m.group(1).replace("\\", "/")
    try:
        from shared.selfheal.verify.code_gate import _normalize_rel
        rel = _normalize_rel(rel)
        if not rel:
            return None
        content = (ROOT / rel).read_text(encoding="utf-8")[:16000]
    except Exception:
        return None
    system = (
        "你是 Engineer，正在修复框架自身代码缺陷。只返回严格 JSON："
        '{"diagnosis":"...","edits":[{"path":"相对路径","old_text":"原文唯一片段","new_text":"替换内容"}],'
        '"test_command":["python","-m","unittest","tests/test_xxx.py"]|null}。只做最小修改，路径必须在允许目录。'
    )
    user = json.dumps({
        "error": error_text[:3000],
        "source_agent": ctx.get("source_agent"),
        "instruction": ctx.get("instruction"),
        "file_path": rel,
        "file_content": content,
    }, ensure_ascii=False, default=str)[:15000]
    obj = await _heal_llm_json(agent, system, user)
    if isinstance(obj, dict) and isinstance(obj.get("edits"), list):
        return obj
    return None


async def handle_heal_code(agent, task, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    ctx = _ctx(task)
    ctx["error_type"] = ERROR_CODE
    task_id = str(ctx.get("task_id") or getattr(task, "task_id", ""))
    repair_id = ctx.get("repair_id", "")
    proposal = await _propose_code_edits(agent, ctx, data or {})
    if not proposal or not proposal.get("edits"):
        # 无补丁方案：记录待人工处理并彻底失败（不自动改源码）
        try:
            store.record_heal_experience(
                task_id=task_id, repair_id=repair_id, source_agent=ctx.get("source_agent", ""),
                error_type=ERROR_CODE, attempt_no=int(ctx.get("attempt_no", 1) or 1),
                state_path=_state_path(task), outcome="pending_manual",
                context={"error": ctx.get("current_error"), "reason": "无可用代码补丁方案"},
            )
        except Exception:
            pass
        return _final_result_failed(agent, task, "框架代码缺陷已记录，暂无可用且通过验证的补丁，转人工处理", ERROR_CODE)

    edits = proposal.get("edits")
    test_cmd = data.get("test_command") or proposal.get("test_command") or ctx.get("test_command")
    if isinstance(test_cmd, str):
        test_cmd = [test_cmd]
    run_tests = data.get("run_tests", proposal.get("run_tests", True))
    timeout = int(data.get("timeout", proposal.get("timeout", 180)) or 180)
    verification = code_gate.verify_code_patch(
        edits, test_command=test_cmd, timeout=timeout, run_tests=bool(run_tests),
    )
    ctx["verification"] = verification
    patch_id = verification.get("patch_id") or f"patch_{uuid.uuid4().hex[:10]}"
    if not verification.get("ok"):
        try:
            code_gate.remember_verified_patch(
                edits, patch_id, repair_id=repair_id, task_id=task_id,
                verification=verification, status="verification_failed",
            )
        except Exception:
            pass
        return _final_result_failed(
            agent, task, f"代码补丁未通过验证闸门: {verification.get('errors') or verification.get('stage')}", ERROR_CODE,
        )

    if str(os.getenv("SOLAR_SELFHEAL_LIVE_CODE_PATCH", "1")).lower() not in ("1", "true", "on", "yes"):
        code_gate.remember_verified_patch(
            edits, patch_id, repair_id=repair_id, task_id=task_id,
            verification=verification, status="verified_pending_human",
        )
        return _final_result_failed(
            agent, task,
            "代码补丁已通过验证闸门，但当前未开启实装写入（SOLAR_SELFHEAL_LIVE_CODE_PATCH=0），已记录待人工处理",
            ERROR_CODE,
        )

    active = recovery.has_active_tasks(exclude=[("engineer", str(getattr(task, "task_id", "")))])
    if active:
        code_gate.remember_verified_patch(
            edits, patch_id, repair_id=repair_id, task_id=task_id,
            verification=verification, status="verified_pending_idle",
        )
        return _final_result_failed(
            agent, task,
            f"系统内仍有 {len(active)} 个进行中任务，补丁已验证但暂不热应用",
            ERROR_CODE,
        )

    applied = code_gate.apply_verified_patch(
        edits, patch_id, repair_id=repair_id, task_id=task_id,
        verification=verification, status="applied",
    )
    if not applied.get("ok"):
        return _final_result_failed(agent, task, f"代码补丁应用失败: {applied.get('error')}", ERROR_CODE)
    # 若修改了 Judge 也会用到的代码，写入一次性 Judge 待重启标记（不会循环重启）
    try:
        changed_paths = [str(e.get("path") or "") for e in (edits or []) if isinstance(e, dict)]
        if any(p.startswith(("shared/", "judge/")) for p in changed_paths):
            from shared.judge import store as judge_store
            judge_store.mark_judge_pending_restart(patch_id, changed_paths)
    except Exception:
        pass
    restart = recovery.schedule_subagent_restart(reason=f"code_defect:{repair_id}")
    try:
        store.record_heal_experience(
            task_id=task_id, repair_id=repair_id, source_agent=ctx.get("source_agent", ""),
            error_type=ERROR_CODE, attempt_no=int(ctx.get("attempt_no", 1) or 1),
            state_path=_state_path(task), outcome="patch_applied",
            context={
                "patch_id": patch_id, "backup_dir": applied.get("backup_dir"),
                "restart": restart, "verification": verification,
            },
        )
    except Exception:
        pass
    return _final_result_failed(
        agent, task,
        f"代码补丁已通过验证并应用（patch_id={patch_id}），子 Agent 重启/断电恢复后将继续任务"
        + ("" if restart.get("scheduled") else "；自动重启未开启，请重启子 Agent 以恢复检查点任务"),
        ERROR_CODE,
    )


def ensure_engineer_states(mysql_config: Optional[Dict[str, Any]] = None) -> None:
    """向 agent_states 注册 Engineer 的统一状态机状态（含自愈状态与 LLM 参考提示）。"""
    from shared.states.registry import StateRegistry
    from shared.config import get_mysql_config
    import pymysql

    cfg = dict(mysql_config) if mysql_config else get_mysql_config()
    reg = StateRegistry()
    reg.init_mysql(cfg)
    rows = [
        ("call_tool", "调用工具执行操作，data 包含 tool_name 和 args", "shared.states.handlers.call_tool", "handle_call_tool", 1, 0, 1),
        ("wait", "等待长时间工具完成，data 可包含 tool_name 和 wait_time", "shared.states.handlers.wait", "handle_wait", 1, 0, 2),
        ("reply", "任务完成并返回结果，data 包含 content", "shared.states.handlers.reply", "handle_reply", 1, 1, 3),
        ("fail", "任务失败，data 包含 error", "shared.states.handlers.fail", "handle_fail", 1, 1, 4),
        (
            "heal_transient",
            "【错误类型1 瞬时错误】超时/429/连接失败/暂时不可用：等待退避后重试原任务（不改结构）；"
            "重试仍失败由状态机继续判断，第3次仍失败直接彻底失败。data 可选 wait_seconds。",
            "shared.selfheal.states", "handle_heal_transient", 1, 0, 10,
        ),
        (
            "heal_capability",
            "【错误类型2 能力缺口】工具不存在/缺少能力：优先复用已有内置/MCP工具；缺失时通过 MCP Broker "
            "从百炼/腾讯云能力市场按需搜索、验证、注册只读 MCP 给目标子 Agent 并热重载；仍无合适 MCP 时本地生成工具"
            "并经过验证闸门（语法/schema/冒烟/原参数重放）注册到目标子 Agent。",
            "shared.selfheal.states", "handle_heal_capability", 1, 0, 11,
        ),
        (
            "heal_usage",
            "【错误类型3 用法错误】结合工具输入输出、子任务指令与注入过的参考经验，修正任务指令或工具 schema/描述后重试；"
            "不要修改其他子 Agent 的经验库。data 可包含 revised_instruction、tool_patch。",
            "shared.selfheal.states", "handle_heal_usage", 1, 0, 12,
        ),
        (
            "heal_config",
            "【错误类型4 配置/环境】在工作区与允许配置位置查找所需配置/环境变量；找不到就直接彻底失败并把缺失项返回，"
            "不再内部消化。",
            "shared.selfheal.states", "handle_heal_config", 1, 0, 13,
        ),
        (
            "heal_code",
            "【错误类型5 框架代码缺陷】只有通过验证闸门（路径白名单/隔离副本编译/测试）且可备份回滚的补丁才允许应用；"
            "应用前确认无其他进行中任务；否则记录待人工并彻底失败。",
            "shared.selfheal.states", "handle_heal_code", 1, 0, 14,
        ),
    ]
    conn = pymysql.connect(
        host=cfg.get("host", "localhost"), port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"), password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"), charset="utf8mb4", autocommit=True,
    )
    try:
        cur = conn.cursor()
        for state_id, desc, mod, handler, level, is_final, order in rows:
            cur.execute(
                """
                INSERT INTO agent_states
                    (agent_name, state_id, description, handler_module, handler_name,
                     estimated_duration, permission_level, execution_count, is_final, is_available, `order`)
                VALUES ('engineer', %s, %s, %s, %s, 1.0, %s, 0, %s, 1, %s)
                ON DUPLICATE KEY UPDATE
                    description=VALUES(description), handler_module=VALUES(handler_module),
                    handler_name=VALUES(handler_name), permission_level=VALUES(permission_level),
                    is_final=VALUES(is_final), is_available=1, `order`=VALUES(`order`), updated_at=NOW()
                """,
                (state_id, desc, mod, handler, level, is_final, order),
            )
        cur.close()
    finally:
        conn.close()
