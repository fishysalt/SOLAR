"""失败拦截网关：子 Agent 失败 → 自动调用 Engineer 内部消化（Conductor 不主动调修复）。"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from .constants import (
    CASE_OPEN,
    CASE_REPAIRING,
    CASE_SUCCESS,
    ERROR_TYPES,
    TERMINAL_FAILED,
)
from .store import (
    add_attempt,
    create_case,
    finish_attempt,
    get_case,
    update_case,
)
from . import transport as transport_mod


def terminal_failure_text(result: Dict[str, Any]) -> str:
    err = result.get("error") or result.get("message") or "任务失败"
    chain = result.get("error_chain") or result.get("attempts")
    if chain:
        try:
            lines = []
            if isinstance(chain, list):
                for item in chain:
                    if isinstance(item, dict):
                        lines.append(
                            f"- 第{item.get('attempt_no', '?')}次 [{item.get('error_type', 'unknown')}] "
                            f"动作={item.get('action_type', '')} 错误={str(item.get('error', ''))[:500]}"
                        )
                    else:
                        lines.append(f"- {str(item)[:500]}")
            else:
                lines.append(str(chain)[:2000])
            chain_text = "\n".join(lines)
            if chain_text and chain_text not in str(err):
                return f"{err}\n【完整错因链】\n{chain_text[:6000]}"
        except Exception:
            pass
    return str(err)


def _trim_result(result: Dict[str, Any]) -> Dict[str, Any]:
    keep = {}
    for k in ("status", "message", "error", "task_id", "used_categories", "output_files"):
        if k in result:
            keep[k] = result[k]
    txt = json.dumps(keep, ensure_ascii=False, default=str)
    if len(txt) > 8000:
        keep["_truncated"] = True
    return keep


def build_context(agent, task, result: Dict[str, Any]) -> Dict[str, Any]:
    """收集发送给 Engineer 的原始工作上下文（工具输入输出、注入过的参考经验等）。"""
    isolated = list(getattr(task, "isolated_memory", None) or [])
    reference_experience = []
    for m in isolated:
        if not isinstance(m, dict):
            continue
        if m.get("role") == "system" and ("历史经验参考" in str(m.get("content", "")) or "进化教训" in str(m.get("content", ""))):
            reference_experience.append(str(m.get("content", ""))[:2400])
    return {
        "source_agent": getattr(agent, "name", ""),
        "task_id": getattr(task, "task_id", ""),
        "user_id": getattr(task, "user_id", ""),
        "instruction": getattr(task, "instruction", ""),
        "state_path": list(getattr(task, "state_path", None) or []),
        "iteration_count": getattr(task, "iteration_count", 0),
        "tool_events": list(getattr(task, "tool_events", None) or [])[-12:],
        "reference_experience": reference_experience,
        "isolated_memory_tail": isolated[-8:],
        "task_error": getattr(task, "error", None),
        "result": _trim_result(result),
        "attempt_no": int(getattr(task, "attempt_no", 1) or 1),
    }


async def intercept_subagent_failure(
    agent,
    task,
    result: Dict[str, Any],
    *,
    transport=None,
) -> Dict[str, Any]:
    """由子 Agent 的 handle_task 在失败结果返回前调用。

    - 不处理 engineer 自身错误、取消、已带 skip_heal 的重试请求、或已彻底失败结果。
    - 调用 Engineer /api/heal；返回修复后的成功结果或彻底失败（附完整错因链）。
    """
    agent_name = getattr(agent, "name", "")
    if agent_name == "engineer" or getattr(task, "skip_heal", False):
        return result
    status = str(result.get("status", ""))
    if status in ("success", "cancelled") or result.get("terminal_failed"):
        return result
    if str(os.getenv("SOLAR_DISABLE_SELFHEAL", "0")).lower() in ("1", "true", "on", "yes"):
        return result

    tr = transport or transport_mod.get_transport()
    repair_id = f"repair_{uuid.uuid4().hex[:12]}"
    task_id = str(getattr(task, "task_id", result.get("task_id", "")))
    context = build_context(agent, task, result)
    error_text = str(result.get("error") or getattr(task, "error", "") or "未知错误")
    try:
        create_case(
            repair_id=repair_id,
            task_id=task_id,
            source_agent=agent_name,
            original_instruction=str(getattr(task, "instruction", "")),
            error_text=error_text,
            context=context,
            error_type="",
            status=CASE_OPEN,
            attempt_no=int(getattr(task, "attempt_no", 1) or 1),
        )
        case = get_case(repair_id)
        try:
            add_attempt(
                repair_id, task_id, agent_name,
                int(getattr(task, "attempt_no", 1) or 1),
                error_type="", deterministic_match=False,
                state_to="intake",
                action_type="initial_failure",
                action={"error": error_text[:2000]},
                result_status="failed", error_message=error_text[:4000],
                finished=True,
            )
        except Exception:
            pass
    except Exception:
        # 审计表不可用时不阻塞主流程，但仍尝试交给 Engineer
        case = {"repair_id": repair_id, "error_chain": [], "attempt_count": 1}

    payload = {
        "repair_id": repair_id,
        "task_id": task_id,
        "source_agent": agent_name,
        "instruction": str(getattr(task, "instruction", "")),
        "attempt_no": int(getattr(task, "attempt_no", 1) or 1),
        "max_attempts": 3,
        "error": error_text,
        "context": context,
        "error_history": list((case or {}).get("error_chain") or []),
    }
    try:
        heal_result = await tr.call_engineer(payload)
    except Exception as e:
        heal_result = {"status": "failed", "error": f"Engineer 调用异常: {e}", "task_id": task_id}

    heal_result = heal_result if isinstance(heal_result, dict) else {"status": "failed", "error": str(heal_result)}
    try:
        from shared.evolution import guards
        guards.record_task_outcome(agent_name, task_id, heal_result.get("status") == "success")
    except Exception:
        pass
    if heal_result.get("status") == "success":
        try:
            update_case(repair_id, status=CASE_SUCCESS, final_error="", attempt_count=heal_result.get("attempts_used", 1))
        except Exception:
            pass
        out = {
            "status": "success",
            "message": heal_result.get("message") or "任务已由 Engineer 修复完成",
            "task_id": task_id,
            "repaired": True,
        }
        if heal_result.get("used_categories"):
            out["used_categories"] = heal_result["used_categories"]
        if heal_result.get("output_files"):
            out["output_files"] = heal_result["output_files"]
        return out

    err_text = terminal_failure_text(heal_result)
    try:
        update_case(
            repair_id,
            status=TERMINAL_FAILED,
            final_error=err_text[:4000],
            attempt_count=int(heal_result.get("attempts_used", heal_result.get("attempt_no", 2)) or 2),
            error_chain=heal_result.get("error_chain") or (case or {}).get("error_chain"),
        )
        update_case(repair_id, status=TERMINAL_FAILED)
    except Exception:
        pass
    return {
        "status": "failed",
        "error": err_text,
        "task_id": task_id,
        "terminal_failed": True,
        "error_type": heal_result.get("error_type") or "",
        "error_chain": heal_result.get("error_chain") or [],
    }


async def finalize_subagent_result(
    agent,
    task,
    result: Dict[str, Any],
    *,
    skip_heal: bool = False,
    transport=None,
) -> Dict[str, Any]:
    """子 Agent 统一收尾：记录本轮经验（含错误经验）→ 失败自动交 Engineer 内部消化。"""
    if not isinstance(result, dict):
        result = {"status": "failed", "error": str(result)}
    try:
        from shared.experience import safe_finalize_task_experience, extract_used_categories
        safe_finalize_task_experience(agent, task, result.get("status") == "success")
        used = extract_used_categories(agent.name, task)
    except Exception:
        used = []
    status = str(result.get("status", ""))
    if (
        status not in ("success", "cancelled")
        and not skip_heal
        and not getattr(task, "skip_heal", False)
        and not result.get("terminal_failed")
        and getattr(agent, "name", "") != "engineer"
    ):
        result = await intercept_subagent_failure(agent, task, result, transport=transport)
        try:
            from shared.states.handlers.common import TaskStatus as SharedTaskStatus
            if result.get("status") == "success":
                task.status = SharedTaskStatus.COMPLETED
                task.final_result = result.get("message") or task.final_result
                task.error = None
            else:
                task.status = SharedTaskStatus.FAILED
                task.error = result.get("error") or task.error
                task.terminal_failed = True
        except Exception:
            pass
    try:
        from shared.selfheal import recovery
        recovery.finish_task_checkpoint(agent.name, task)
    except Exception:
        pass
    # 正式子任务（非内部重试/修复）结束：异步评分
    try:
        try:
            from shared.agent_catalog import functional_agent_names
            functional_names = set(functional_agent_names())
        except Exception:
            functional_names = {"creator", "scavenger", "analyst"}
        if (
            getattr(agent, "name", "") in functional_names
            and not skip_heal
            and not getattr(task, "skip_heal", False)
            and not getattr(task, "heal_context", None)
            and result.get("status") != "cancelled"
        ):
            from shared.judge.scoring import spawn_task_scoring
            spawn_task_scoring(agent.name, task, result)
    except Exception:
        pass
    if result.get("status") == "success":
        if used:
            result.setdefault("used_categories", used)
    else:
        if used:
            result.setdefault("used_categories", used)
    try:
        from shared.judge import metrics
        metrics.finalize_task_metrics(agent, task, result)
    except Exception:
        pass
    return result
