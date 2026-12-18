"""任务评分落库、异步调度与触发检查。"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime
from typing import Any, Dict, Optional, Set

from . import lingdt, store, metrics, triggers

_BG_TASKS: Set[asyncio.Task] = set()


def _json_safe(v: Any, limit: int = 4000) -> Any:
    if isinstance(v, str):
        return v if len(v) <= limit else v[:limit] + "...(截断)"
    if isinstance(v, dict):
        return {str(k): _json_safe(val, limit) for k, val in v.items()}
    if isinstance(v, (list, tuple)):
        return [_json_safe(x, limit) for x in v[:20]]
    if isinstance(v, (int, float, bool)) or v is None:
        return v
    return _json_safe(str(v), limit)


def snapshot_task_info(agent_name: str, task: Any, result: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    result = result if isinstance(result, dict) else {}
    task_id = str(getattr(task, "task_id", "") or result.get("task_id", ""))
    parent_id = str(getattr(task, "parent_task_id", "") or "")
    if not parent_id and "_ca_" in task_id:
        parent_id = task_id.split("_ca_", 1)[0]
    events = _json_safe(list(getattr(task, "tool_events", None) or [])[-20:])
    if not events and isinstance(result.get("tool_events"), list):
        events = _json_safe(result["tool_events"][-20:])
    status = str(result.get("status") or ("success" if not getattr(task, "error", None) else "failed"))
    message = result.get("message") or getattr(task, "final_result", "") or ""
    error = result.get("error") or getattr(task, "error", "") or ""
    if status not in ("success", "failed", "cancelled", "error", "completed"):
        status = "success" if status in ("completed",) else status
    m = metrics.collect_task_metrics(task, agent_name)
    return {
        "task_id": task_id,
        "parent_task_id": parent_id,
        "agent_name": agent_name,
        "instruction": str(getattr(task, "instruction", "") or result.get("instruction", "")),
        "result": str(message),
        "message": str(message),
        "error": str(error),
        "status": status,
        "tool_events": events,
        "duration_ms": m["duration_ms"],
        "iteration_count": m["iteration_count"],
        "tool_calls": m["tool_calls"],
        "input_tokens": m["input_tokens"],
        "output_tokens": m["output_tokens"],
        "llm_calls": m.get("llm_calls", 0),
        "state_calls": m.get("state_calls", 0),
        "repair_count": m.get("repair_count", 0),
        "model": m.get("model", ""),
    }


async def score_and_record_task_async(
    agent_name: str,
    task_info: Dict[str, Any],
    *,
    check_trigger: bool = True,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    task_id = str(task_info.get("task_id") or "")
    if not task_id or not agent_name:
        return {"status": "skipped", "reason": "missing task_id/agent"}
    if store.has_task_score(agent_name, task_id, mysql_config=mysql_config):
        return {"status": "skipped", "reason": "already_scored"}
    record = await asyncio.to_thread(lingdt.call_lingdt_score, agent_name, task_info)
    record["task_id"] = task_id
    record["parent_task_id"] = str(task_info.get("parent_task_id", "") or "")
    record["agent_name"] = agent_name
    record_id = store.insert_scoring_record(record, mysql_config=mysql_config)
    score_id = store.insert_score(
        agent_name, task_id, record.get("parent_task_id", ""), float(record.get("score", 0) or 0),
        record_id, mysql_config=mysql_config,
    )
    m = {
        "input_tokens": int(task_info.get("input_tokens", 0) or 0),
        "output_tokens": int(task_info.get("output_tokens", 0) or 0),
        "total_tokens": int(task_info.get("input_tokens", 0) or 0) + int(task_info.get("output_tokens", 0) or 0),
        "duration_ms": int(task_info.get("duration_ms", 0) or 0),
        "iteration_count": int(task_info.get("iteration_count", 0) or 0),
        "tool_calls": int(task_info.get("tool_calls", 0) or 0),
        "error_count": 1 if task_info.get("status") != "success" else 0,
        "llm_calls": int(task_info.get("llm_calls", 0) or 0),
        "state_calls": int(task_info.get("state_calls", 0) or 0),
        "repair_count": int(task_info.get("repair_count", 0) or 0),
        "model": str(task_info.get("model", "") or ""),
        "status": str(task_info.get("status") or "success"),
    }
    store.upsert_task_metrics(agent_name, task_id, str(task_info.get("parent_task_id", "") or ""), m, mysql_config=mysql_config)
    try:
        from shared.evolution import task_chains
        task_chains.on_task_scored(agent_name, task_id, float(record.get("score", 0) or 0), mysql_config=mysql_config)
    except Exception:
        pass
    try:
        from shared.evolution import guards
        guards.on_task_scored(agent_name, task_id, float(record.get("score", 0) or 0), mysql_config=mysql_config)
    except Exception:
        pass
    trigger_id = None
    if score_id is not None and check_trigger:
        try:
            trigger_id = triggers.on_agent_score_recorded(agent_name, score_id, mysql_config=mysql_config)
        except Exception as e:
            print(f"[judge] 触发检查失败: {e}")
    return {
        "status": record.get("status"),
        "score": record.get("score", 0),
        "score_id": score_id,
        "scoring_record_id": record_id,
        "trigger_id": trigger_id,
        "error": record.get("error", ""),
    }


async def _bg_score(agent_name: str, task_info: Dict[str, Any]) -> None:
    try:
        await score_and_record_task_async(agent_name, task_info)
    except Exception as e:
        print(f"[judge] 异步评分失败 {agent_name}/{task_info.get('task_id')}: {e}")


def spawn_task_scoring(
    agent_name: str,
    task: Any,
    result: Optional[Dict[str, Any]] = None,
    *,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> bool:
    """在任务结束后以快照方式异步评分（不阻塞任务返回）。"""
    if str(os.getenv("SOLAR_DISABLE_JUDGE_SCORING", "0")).lower() in ("1", "true", "on", "yes"):
        return False
    try:
        info = snapshot_task_info(agent_name, task, result)
        if not info.get("task_id"):
            return False
    except Exception as e:
        print(f"[judge] 任务快照失败: {e}")
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    bg = loop.create_task(_bg_score(agent_name, info))
    _BG_TASKS.add(bg)
    bg.add_done_callback(_BG_TASKS.discard)
    return True
