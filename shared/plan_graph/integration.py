"""Integration between SOLAR agents and the plan graph runtime.

Feature flag: SOLAR_PLAN_GRAPH_ENABLED=1 (global) or
SOLAR_PLAN_GRAPH_AGENTS=conductor,creator,... .  When disabled or when the
planner fails before execution, callers return None and fall back to the
legacy state machine.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from shared.states.handlers.common import TaskStatus

from .executors import (
    execute_rule_node, make_llm_executor, make_tool_executor,
    make_subagent_executor, default_resource_resolver,
)
from .models import PlanGraph, ResultEnvelope, NODE_STATUS_SUCCESS, NODE_STATUS_FAILED
from .prompting import (
    plan_graph_enabled, generate_conductor_plan, generate_local_plan,
)
from .repair import plan_repair_context
from .runtime import PlanRuntime
from .store import get_plan_store
from . import templates as plan_templates


def _message_from_output(env: ResultEnvelope) -> str:
    out = env.output
    if isinstance(out, str):
        return out
    if out is None:
        return "任务完成"
    try:
        return json.dumps(out, ensure_ascii=False, default=str)
    except Exception:
        return str(out)


def _task_plan_event_factory(task: Any, agent: Any):
    def _on_event(event: str, node_id: str, payload: Dict[str, Any]) -> None:
        try:
            state = getattr(task, "plan_state", None)
            if not isinstance(state, dict):
                state = {"events": [], "nodes": {}}
                task.plan_state = state
            events = state.setdefault("events", [])
            if event in ("node_started", "node_completed", "node_failed", "resource_wait",
                         "plan_repair_requested", "plan_patched", "run_finished"):
                events.append({"event": event, "node_id": node_id, "ts": time.time(),
                               **{k: payload[k] for k in list(payload.keys())[:10]}})
                if len(events) > 200:
                    del events[:-200]
            if node_id:
                node_state = state.setdefault("nodes", {}).get(node_id) or {}
                if event == "node_started":
                    node_state["status"] = "running"
                    task.iteration_count = int(getattr(task, "iteration_count", 0) or 0) + 1
                    try:
                        task.state_path.append(f"plan:{node_id}")
                    except Exception:
                        pass
                elif event == "node_waiting":
                    node_state["status"] = "waiting"
                elif event == "node_completed":
                    node_state["status"] = "success"
                    node_state["subtask_id"] = payload.get("subtask_id", "")
                elif event == "node_failed":
                    node_state["status"] = "failed"
                    node_state["subtask_id"] = payload.get("subtask_id", "")
                    node_state["error"] = payload.get("error", "")
                elif event == "plan_patched":
                    if isinstance(payload.get("plan"), dict):
                        task.plan_graph = payload.get("plan")
                    task.plan_version = payload.get("version", getattr(task, "plan_version", 1))
                state["nodes"][node_id] = node_state
            state["version"] = getattr(task, "plan_version", state.get("version", 1))
            state["status"] = "running"
            task.plan_state = state
        except Exception:
            pass
        if event in ("node_completed", "node_failed", "plan_patched", "run_finished"):
            try:
                from shared.selfheal import recovery
                recovery.save_task_checkpoint(str(getattr(agent, "name", "agent")), task)
            except Exception:
                pass
    return _on_event


async def request_engineer_plan_repair(agent: Any, task: Any, runtime: PlanRuntime,
                                       node: Any, env: ResultEnvelope, attempt_no: int) -> Optional[Dict[str, Any]]:
    if str(os.getenv("SOLAR_PLAN_REPAIR_ENABLED", "1")).lower() in ("0", "false", "off", "no"):
        return None
    dep_results = {}
    try:
        for nid in node.depends_on:
            r = runtime.results.get(nid)
            if r is not None:
                dep_results[nid] = {
                    "status": r.status, "output": r.output, "error": r.error,
                    "error_type": r.error_type, "artifacts": r.artifacts,
                }
    except Exception:
        dep_results = {}
    plan_ctx = plan_repair_context(runtime.plan, node.id, env.error,
                                   dependency_results=dep_results)
    source_agent = str(getattr(agent, "name", "agent"))
    payload = {
        "mode": "plan_repair",
        "repair_id": f"planrepair_{uuid.uuid4().hex[:12]}",
        "task_id": str(getattr(task, "task_id", runtime.task_id)),
        "source_agent": source_agent,
        "instruction": str(getattr(task, "instruction", "")),
        "attempt_no": attempt_no,
        "error": env.error,
        "error_type": env.error_type,
        "plan_context": plan_ctx,
        "context": {
            "task_id": str(getattr(task, "task_id", runtime.task_id)),
            "root_task_id": str(getattr(task, "root_task_id", runtime.root_task_id)),
            "parent_task_id": str(getattr(task, "parent_task_id", runtime.parent_task_id)),
            "source_agent": source_agent,
            "instruction": str(getattr(task, "instruction", "")),
            "plan_context": plan_ctx,
            "memory_tail": [
                str(m.get("content") or "")[:800]
                for m in (list(getattr(task, "isolated_memory", None) or [])[-4:])
                if isinstance(m, dict)
            ],
        },
    }
    url = str(os.getenv("ENGINEER_API_URL", "http://localhost:7863")).rstrip("/") + "/api/heal"
    timeout_s = float(os.getenv("SOLAR_PLAN_REPAIR_TIMEOUT", "90") or 90)
    try:
        import aiohttp
        client_timeout = aiohttp.ClientTimeout(total=timeout_s, connect=5)
        async with aiohttp.ClientSession(timeout=client_timeout) as session:
            async with session.post(url, json=payload) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(content_type=None)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    patch = data.get("plan_patch")
    if isinstance(patch, dict) and (patch.get("nodes") or patch.get("replace_nodes") or patch.get("add_nodes")):
        return patch
    return None


def _update_task_plan_fields(task: Any, plan: Optional[PlanGraph], run_id: str, state: Optional[Dict[str, Any]] = None) -> None:
    try:
        if plan is not None:
            task.plan_graph = plan.to_dict()
            task.plan_version = plan.version
        task.plan_run_id = run_id
        if state is not None:
            task.plan_state = state
    except Exception:
        pass


async def maybe_execute_local_plan(agent: Any, task: Any) -> Optional[Dict[str, Any]]:
    """Execute a tool-level plan for a functional agent; return None to fallback."""
    if getattr(task, "_plan_graph_attempted", False):
        return None
    task._plan_graph_attempted = True
    name = str(getattr(agent, "name", "agent"))
    if not plan_graph_enabled(name):
        return None
    try:
        plan = await generate_local_plan(agent, task)
    except Exception:
        plan = None
    if plan is None:
        return None
    root_id = str(getattr(task, "parent_task_id", "") or getattr(task, "root_task_id", "") or task.task_id)
    # Keep the active execution id as the(sub)task id; root lineage is retained.
    try:
        task.root_task_id = root_id
        task.parent_task_id = str(getattr(task, "parent_task_id", "") or "")
    except Exception:
        pass
    run_id = f"pr_{task.task_id}_{plan.plan_id}"[:96]
    store = get_plan_store()
    executors = {
        "tool": make_tool_executor(agent, task),
        "llm": make_llm_executor(agent, task),
        "rule": execute_rule_node,
        "merge": execute_rule_node,
    }
    runtime_holder: Dict[str, Any] = {}

    async def _repair(rt, node, env, attempt):
        runtime_holder["runtime"] = rt
        return await request_engineer_plan_repair(agent, task, rt, node, env, attempt)

    runtime = PlanRuntime(
        plan, executors, store=store, run_id=run_id,
        agent_name=name, root_task_id=root_id, task_id=str(task.task_id),
        parent_task_id=str(getattr(task, "parent_task_id", "") or ""),
        repair_handler=_repair, resource_resolver=default_resource_resolver,
        on_event=_task_plan_event_factory(task, agent),
    )
    runtime_holder["runtime"] = runtime
    _update_task_plan_fields(task, plan, run_id)
    try:
        from shared.selfheal import recovery
        recovery.save_task_checkpoint(name, task)
    except Exception:
        pass
    env = await runtime.run()
    _update_task_plan_fields(task, runtime.plan, run_id, runtime.last_state)
    success = env.ok
    message = _message_from_output(env) if success else ""
    error = "" if success else (env.error or "计划执行失败")
    try:
        plan_templates.save_successful_plan(name, task, runtime.plan, success=success)
    except Exception:
        pass
    try:
        if success:
            task.final_result = message
            task.error = None
            task.completed_at = getattr(task, "completed_at", None) or datetime.now()
            return await agent._finalize_task(task, True, message=message)
        task.error = error
        task.completed_at = getattr(task, "completed_at", None) or datetime.now()
        return await agent._finalize_task(task, False, error=error)
    except Exception as e:
        return {"status": "success" if success else "failed",
                "message": message if success else "",
                "error": error or str(e),
                "task_id": str(task.task_id)}


async def maybe_execute_conductor_plan(conductor: Any, task: Any) -> Optional[Dict[str, Any]]:
    """Execute a subagent-level plan for Conductor; return None to fallback."""
    if getattr(task, "_plan_graph_attempted", False):
        return None
    task._plan_graph_attempted = True
    if not plan_graph_enabled(str(getattr(conductor, "name", "conductor"))):
        return None
    try:
        plan = await generate_conductor_plan(conductor, task)
    except Exception:
        plan = None
    if plan is None:
        return None
    try:
        task.root_task_id = str(getattr(task, "root_task_id", "") or task.task_id)
    except Exception:
        pass
    root_id = str(task.task_id)
    run_id = f"pr_{task.task_id}_{plan.plan_id}"[:96]
    store = get_plan_store()
    executors = {
        "subagent": make_subagent_executor(conductor, task),
        "llm": make_llm_executor(conductor, task),
        "rule": execute_rule_node,
        "merge": execute_rule_node,
    }

    async def _repair(rt, node, env, attempt):
        return await request_engineer_plan_repair(conductor, task, rt, node, env, attempt)

    runtime = PlanRuntime(
        plan, executors, store=store, run_id=run_id,
        agent_name="conductor", root_task_id=root_id, task_id=str(task.task_id),
        parent_task_id="", repair_handler=_repair,
        on_event=_task_plan_event_factory(task, conductor),
    )
    _update_task_plan_fields(task, plan, run_id)
    try:
        from shared.selfheal import recovery
        recovery.save_task_checkpoint("conductor", task)
    except Exception:
        pass
    env = await runtime.run()
    _update_task_plan_fields(task, runtime.plan, run_id, runtime.last_state)
    success = env.ok
    message = _message_from_output(env) if success else ""
    error = "" if success else (env.error or "计划执行失败")
    try:
        plan_templates.save_successful_plan("conductor", task, runtime.plan, success=success)
    except Exception:
        pass
    try:
        task.completed_at = getattr(task, "completed_at", None) or datetime.now()
        if success:
            task.final_result = message
            task.error = None
            task.status = TaskStatus.COMPLETED
            return await conductor._finalize_task(task, True, message=message)
        task.error = error
        task.status = TaskStatus.FAILED
        return await conductor._finalize_task(task, False, error=error)
    except Exception as e:
        return {"status": "success" if success else "failed",
                "message": message if success else "",
                "error": error or str(e),
                "task_id": str(task.task_id)}
