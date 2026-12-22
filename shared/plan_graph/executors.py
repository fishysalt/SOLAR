"""Node executors for Conductor and local execution agents."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import time
import uuid
from contextlib import nullcontext
from typing import Any, Awaitable, Callable, Dict, List, Optional

from .models import (
    PlanNode, ResultEnvelope, PlanExecutionError,
    NODE_STATUS_SUCCESS, NODE_STATUS_FAILED, NODE_STATUS_CANCELLED,
)


def _clip(v: Any, limit: int = 4000) -> str:
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
    return s if len(s) <= limit else s[:limit] + "...(截断)"


def _dep_payload(deps: Dict[str, ResultEnvelope], max_total: int = 6000) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    used = 0
    for nid, env in deps.items():
        piece = {
            "status": env.status,
            "output": _clip(env.output, 2200),
            "error": _clip(env.error, 800),
            "error_type": env.error_type,
            "artifacts": list(env.artifacts or [])[:10],
            "subtask_id": env.subtask_id,
        }
        raw = json.dumps(piece, ensure_ascii=False, default=str)
        if used + len(raw) > max_total:
            out[nid] = {"status": env.status, "error": env.error, "truncated": True}
            used += 200
        else:
            out[nid] = piece
            used += len(raw)
    return out


# ---------- rule / merge executor ----------

async def execute_rule_node(node: PlanNode, deps: Dict[str, ResultEnvelope], ctx: Any) -> ResultEnvelope:
    op = (node.operation or "collect").strip().lower()
    node_id = node.id
    try:
        resolved_args = ctx.resolve_args()
    except PlanExecutionError as e:
        return ResultEnvelope.failure(node_id, str(e), error_type=e.error_type)
    if op == "collect":
        output = {
            "deps": {
                nid: {
                    "status": env.status, "output": env.output, "error": env.error,
                    "error_type": env.error_type, "subtask_id": env.subtask_id,
                    "artifacts": list(env.artifacts or []),
                } for nid, env in deps.items()
            },
            "statuses": {nid: env.status for nid, env in deps.items()},
        }
        if resolved_args.get("require_all_success") and any(not e.ok for e in deps.values()):
            return ResultEnvelope.failure(node_id, "not all dependencies succeeded", error_type="dependency_failed")
        return ResultEnvelope.success(node_id, output)
    if op == "all_success":
        ok = all(e.ok for e in deps.values()) if deps else False
        out = {"all_success": ok, "statuses": {nid: e.status for nid, e in deps.items()}}
        if ok:
            return ResultEnvelope.success(node_id, out)
        return ResultEnvelope.failure(node_id, "not all dependencies succeeded", error_type="dependency_failed")
    if op == "any_success":
        ok = any(e.ok for e in deps.values())
        out = {"any_success": ok, "statuses": {nid: e.status for nid, e in deps.items()}}
        return ResultEnvelope.success(node_id, out) if ok else ResultEnvelope.failure(
            node_id, "no dependency succeeded", error_type="dependency_failed")
    if op == "concat":
        sep = str(resolved_args.get("sep", resolved_args.get("separator", "\n")))
        vals = []
        for nid in node.depends_on:
            env = deps.get(nid)
            if env is not None and env.ok:
                vals.append(env.output if isinstance(env.output, str) else json.dumps(env.output, ensure_ascii=False, default=str))
        return ResultEnvelope.success(node_id, sep.join(vals))
    if op in ("compare", "compare_numbers"):
        values: List[Any] = []
        if isinstance(resolved_args.get("values"), list):
            values = list(resolved_args.get("values"))
        elif resolved_args.get("a") is not None or resolved_args.get("b") is not None:
            values = [resolved_args.get("a"), resolved_args.get("b")]
        else:
            for nid in node.depends_on:
                env = deps.get(nid)
                if env is not None:
                    values.append(env.output)
        if len(values) < 2:
            raise PlanExecutionError("compare requires at least two values", error_type="plan_error")
        if op == "compare" and resolved_args.get("numeric") is not True:
            a_txt = str(values[0]).strip()
            b_txt = str(values[1]).strip()
            return ResultEnvelope.success(node_id, {
                "equal": a_txt == b_txt, "a": a_txt, "b": b_txt,
            })
        def _num(x: Any) -> float:
            if isinstance(x, (int, float)):
                return float(x)
            import re
            m = re.search(r"-?\d+(?:\.\d+)?", str(x))
            if not m:
                raise PlanExecutionError(f"compare value is not numeric: {x}", error_type="plan_error")
            return float(m.group(0))
        try:
            a, b = _num(values[0]), _num(values[1])
        except PlanExecutionError as e:
            return ResultEnvelope.failure(node_id, str(e), error_type=e.error_type)
        result = "a>b" if a > b else ("a<b" if a < b else "a==b")
        return ResultEnvelope.success(node_id, {"result": result, "a": a, "b": b})
    if op in ("text", "final"):
        if op == "text":
            val = resolved_args.get("text", resolved_args.get("value", ""))
            return ResultEnvelope.success(node_id, val)
        # final: prefer explicitly supplied value/text; else pass through deps
        if "value" in resolved_args or "text" in resolved_args:
            return ResultEnvelope.success(node_id, resolved_args.get("value", resolved_args.get("text")))
        if len(deps) == 1:
            env = next(iter(deps.values()))
            if env.ok:
                return ResultEnvelope.success(node_id, env.output, artifacts=list(env.artifacts or []))
            return ResultEnvelope.failure(node_id, env.error or "dependency failed",
                                          error_type=env.error_type or "dependency_failed")
        if deps:
            return ResultEnvelope.success(node_id, {
                nid: {"status": env.status, "output": env.output, "error": env.error,
                      "error_type": env.error_type}
                for nid, env in deps.items()
            })
        return ResultEnvelope.success(node_id, "")
    return ResultEnvelope.failure(node_id, f"unsupported rule operation: {op}", error_type="plan_error")


# ---------- LLM node executor ----------

async def call_agent_llm_text(agent: Any, task: Any, system_prompt: str,
                              user_prompt: str, *, max_tokens: int = 1800,
                              temperature: float = 0.2, purpose: str = "plan_node") -> str:
    """Call agent LLM in thread pool; accumulate usage when possible."""
    client = getattr(agent, "client", None)
    model = getattr(agent, "model", None)
    if client is None or not model:
        raise PlanExecutionError("agent has no LLM client", error_type="runtime_error")

    def _sync_call() -> str:
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=temperature,
            max_tokens=max_tokens,
        )
        try:
            from shared.judge.metrics import accumulate_usage
            accumulate_usage(task, resp, agent_name=getattr(agent, "name", "agent"), model=model)
        except Exception:
            pass
        return (resp.choices[0].message.content or "").strip()

    loop = asyncio.get_running_loop()
    with concurrent.futures.ThreadPoolExecutor() as executor:
        return await loop.run_in_executor(executor, _sync_call)


def make_llm_executor(agent: Any, task: Any) -> Callable[..., Awaitable[ResultEnvelope]]:
    async def _exec(node: PlanNode, deps: Dict[str, ResultEnvelope], ctx: Any) -> ResultEnvelope:
        dep_payload = _dep_payload(deps)
        instruction = str(node.instruction or "").strip()
        if not instruction:
            return ResultEnvelope.failure(node.id, "llm node missing instruction", error_type="plan_error")
        try:
            resolved_args = ctx.resolve_args()
        except PlanExecutionError as e:
            return ResultEnvelope.failure(node.id, str(e), error_type=e.error_type)
        expect_json = bool(resolved_args.get("json") or resolved_args.get("expect_json"))
        user_prompt = ""
        if dep_payload:
            user_prompt += "【上游节点结果】\n" + json.dumps(dep_payload, ensure_ascii=False, default=str)[:6000] + "\n\n"
        user_prompt += "【当前节点任务】\n" + _clip(instruction, 4000)
        if resolved_args.get("args"):
            user_prompt += "\n\n【节点参数】\n" + json.dumps(resolved_args.get("args"), ensure_ascii=False, default=str)[:1500]
        system_prompt = (
            "你是计划图中的一个 LLM 分析/合并节点。只完成当前节点任务，"
            "基于提供的上游结构化结果行动，不要虚构未提供的文件/工具结果。"
            + ("只输出严格 JSON，不要 markdown 或解释。" if expect_json else "给出简洁、可直接供后续节点使用的结果。")
        )
        try:
            text = await call_agent_llm_text(
                agent, task, system_prompt, user_prompt,
                max_tokens=int(resolved_args.get("max_tokens") or 1800),
                purpose=f"plan_llm:{node.id}",
            )
        except Exception as e:
            return ResultEnvelope.failure(node.id, f"LLM node failed: {type(e).__name__}: {e}",
                                          error_type="llm_error", metadata={"retryable": True})
        if expect_json:
            try:
                from shared.llm_json import extract_json_dict
                parsed = extract_json_dict(text)
                if parsed is None:
                    return ResultEnvelope.failure(node.id, "LLM node did not return valid JSON",
                                                  error_type="llm_error")
                text = parsed
            except Exception as e:
                return ResultEnvelope.failure(node.id, f"LLM node JSON parse failed: {e}",
                                              error_type="llm_error")
        try:
            task.isolated_memory.append({
                "role": "assistant",
                "content": f"[计划节点 {node.id} 输出] " + _clip(text, 3000),
            })
        except Exception:
            pass
        return ResultEnvelope.success(node.id, text)
    return _exec


# ---------- tool node executor (local agents) ----------

WRITE_HINTS = ("write", "delete", "remove", "move", "copy", "save", "create", "mkdir", "upload", "patch", "replace")


def infer_tool_resources(node: PlanNode) -> List[str]:
    if node.type != "tool" or not node.tool:
        return []
    name = str(node.tool).lower()
    if any(h in name for h in WRITE_HINTS):
        return ["workspace"]
    return []


def _record_tool_event(task: Any, agent_name: str, node: PlanNode,
                       args: Dict[str, Any], output: Any, *,
                       success: bool, error: str = "", elapsed: float = 0.0) -> None:
    try:
        from shared.experience import get_tool_categories
        try:
            cats = get_tool_categories(agent_name, node.tool)
        except Exception:
            cats = ["general"]
        events = getattr(task, "tool_events", None)
        if events is None:
            events = []
            task.tool_events = events
        events.append({
            "tool": node.tool,
            "args": args if isinstance(args, dict) else {"raw": str(args)},
            "result": str(output if success else ""),
            "success": bool(success),
            "error": str(error or ""),
            "elapsed": float(elapsed or 0.0),
            "categories": cats,
            "plan_node_id": node.id,
        })
    except Exception:
        pass
    try:
        from shared.evolution import wait_estimates
        wait_estimates.observe_tool_event(task, agent_name, node.tool, args,
                                          str(output if success else ""), success, elapsed)
    except Exception:
        pass


def make_tool_executor(agent: Any, task: Any) -> Callable[..., Awaitable[ResultEnvelope]]:
    agent_name = str(getattr(agent, "name", "agent"))

    async def _exec(node: PlanNode, deps: Dict[str, ResultEnvelope], ctx: Any) -> ResultEnvelope:
        tools_obj = getattr(agent, "tools", None)
        tool = None
        try:
            tool = tools_obj.get_tool(node.tool) if tools_obj and hasattr(tools_obj, "get_tool") else None
        except Exception:
            tool = None
        if tool is None:
            return ResultEnvelope.failure(node.id, f"tool not found: {node.tool}", error_type="plan_error")
        try:
            args = ctx.resolve_args()
            if not isinstance(args, dict):
                raise PlanExecutionError("tool args must be an object", error_type="plan_error")
        except PlanExecutionError as e:
            return ResultEnvelope.failure(node.id, str(e), error_type=e.error_type)
        task.isolated_memory.append({
            "role": "assistant",
            "content": f"[计划节点 {node.id}] 调用工具: {node.tool} {json.dumps(args, ensure_ascii=False, default=str)[:800]}",
        })
        try:
            raw = tools_obj.execute(node.tool, **args)
            if asyncio.iscoroutine(raw):
                raw = await raw
            if isinstance(raw, tuple) and len(raw) == 2:
                result, elapsed = raw
            else:
                result, elapsed = raw, 0.0
        except Exception as e:
            err = f"工具执行失败: {e}"
            _record_tool_event(task, agent_name, node, args, "", success=False, error=err)
            task.isolated_memory.append({"role": "tool", "content": err})
            try:
                from evolution.recorder import record_error
                record_error(
                    agent=agent_name, original_task=str(getattr(task, "instruction", "")),
                    error_type="tool_execution_error", message=err, tool_name=node.tool,
                    args=args if isinstance(args, dict) else {"raw": str(args)},
                    task_id=str(getattr(task, "task_id", "")),
                    user_id=str(getattr(task, "user_id", "default")),
                    context={"plan_node_id": node.id, "plan_subtask_id": ctx.subtask_id},
                    source_file=__file__, auto_dispatch=False,
                )
            except Exception:
                pass
            return ResultEnvelope.failure(node.id, err, error_type="tool_error", metadata={"retryable": True})
        result_str = str(result)
        if result_str.lstrip().startswith(("❌", "Error:", "ERROR:")):
            _record_tool_event(task, agent_name, node, args, result_str, success=False,
                               error=result_str, elapsed=float(elapsed or 0.0))
            task.isolated_memory.append({"role": "tool", "content": result_str[:2000]})
            try:
                from evolution.recorder import record_error
                record_error(
                    agent=agent_name, original_task=str(getattr(task, "instruction", "")),
                    error_type="tool_execution_error", message=result_str[:1000],
                    tool_name=node.tool, args=args if isinstance(args, dict) else {"raw": str(args)},
                    task_id=str(getattr(task, "task_id", "")),
                    user_id=str(getattr(task, "user_id", "default")),
                    context={"plan_node_id": node.id, "plan_subtask_id": ctx.subtask_id},
                    source_file=__file__, auto_dispatch=False,
                )
            except Exception:
                pass
            return ResultEnvelope.failure(node.id, result_str, error_type="tool_error",
                                          metadata={"retryable": True})
        _record_tool_event(task, agent_name, node, args, result_str, success=True,
                           elapsed=float(elapsed or 0.0))
        task.isolated_memory.append({
            "role": "tool", "content": result_str[:2000],
            "tool_name": node.tool, "elapsed": float(elapsed or 0.0),
        })
        return ResultEnvelope.success(node.id, result_str, artifacts=[], elapsed_s=float(elapsed or 0.0))
    return _exec


# ---------- Conductor subagent executor ----------

def make_subagent_executor(conductor: Any, task: Any) -> Callable[..., Awaitable[ResultEnvelope]]:
    async def _exec(node: PlanNode, deps: Dict[str, ResultEnvelope], ctx: Any) -> ResultEnvelope:
        agent_name = str(node.agent or "").strip().lower()
        if not agent_name:
            return ResultEnvelope.failure(node.id, "subagent node missing agent", error_type="plan_error")
        dep_payload = _dep_payload(deps)
        instruction = str(node.instruction or "").strip()
        if dep_payload:
            instruction += "\n\n【上游节点结果（供参考）】\n" + json.dumps(dep_payload, ensure_ascii=False, default=str)[:4000]
        child_task_id = ctx.subtask_id
        pending = {
            "agent_name": agent_name,
            "instruction": instruction,
            "child_task_id": child_task_id,
            "subtask_id": child_task_id,
            "started_at": time.time(),
        }
        try:
            result = await conductor._wait_for_subtask_result(task, pending)
        except Exception as e:
            return ResultEnvelope.failure(node.id, f"subagent dispatch failed: {type(e).__name__}: {e}",
                                          error_type="subagent_error", subtask_id=child_task_id)
        result = result if isinstance(result, dict) else {"status": "failed", "error": str(result)}
        lock = getattr(conductor, "_task_lock", None)
        try:
            with (lock if lock is not None else nullcontext()):
                conductor._apply_call_agent_result(task, pending, result)
        except Exception:
            pass
        status = str(result.get("status") or "").lower()
        if status in ("success", "completed", "completed_task"):
            msg = result.get("message") or result.get("result") or "子任务完成"
            return ResultEnvelope.success(
                node.id, msg,
                artifacts=list(result.get("output_files") or []),
                subtask_id=child_task_id,
                metadata={"agent": agent_name, "raw_status": status,
                          "repaired": bool(result.get("repaired"))},
            )
        if status in ("cancelled", "canceled"):
            return ResultEnvelope.failure(node.id, result.get("error") or "子任务取消",
                                          error_type="cancelled", status=NODE_STATUS_CANCELLED,
                                          subtask_id=child_task_id, metadata={"agent": agent_name})
        return ResultEnvelope.failure(
            node.id, result.get("error") or result.get("message") or f"子 Agent {agent_name} 失败",
            error_type=str(result.get("error_type") or "subagent_error"),
            subtask_id=child_task_id,
            metadata={"agent": agent_name, "terminal_failed": bool(result.get("terminal_failed"))},
        )
    return _exec


def default_resource_resolver(node: PlanNode) -> List[str]:
    return list(node.resources or []) or infer_tool_resources(node)
