"""任务 token 与效率指标采集辅助。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict


def accumulate_usage(task: Any, response: Any) -> None:
    """从 OpenAI/兼容响应对象提取 usage，累加到 task.token_usage。"""
    try:
        usage = getattr(response, "usage", None)
        if usage is None and isinstance(response, dict):
            usage = response.get("usage")
        if usage is None:
            return
        if isinstance(usage, dict):
            prompt = int(usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0)
            completion = int(usage.get("completion_tokens", usage.get("output_tokens", 0)) or 0)
        else:
            prompt = int(getattr(usage, "prompt_tokens", getattr(usage, "input_tokens", 0)) or 0)
            completion = int(getattr(usage, "completion_tokens", getattr(usage, "output_tokens", 0)) or 0)
        acc = getattr(task, "token_usage", None)
        if not isinstance(acc, dict):
            acc = {"input_tokens": 0, "output_tokens": 0}
            task.token_usage = acc
        acc["input_tokens"] = int(acc.get("input_tokens", 0) or 0) + prompt
        acc["output_tokens"] = int(acc.get("output_tokens", 0) or 0) + completion
    except Exception:
        pass


def collect_task_metrics(task: Any, agent_name: str = "") -> Dict[str, Any]:
    usage = getattr(task, "token_usage", None) or {}
    input_tokens = int(usage.get("input_tokens", 0) or 0) if isinstance(usage, dict) else 0
    output_tokens = int(usage.get("output_tokens", 0) or 0) if isinstance(usage, dict) else 0
    duration_ms = 0
    try:
        created = getattr(task, "created_at", None)
        completed = getattr(task, "completed_at", None) or datetime.now()
        if isinstance(created, datetime):
            duration_ms = max(0, int((completed - created).total_seconds() * 1000))
    except Exception:
        duration_ms = 0
    events = list(getattr(task, "tool_events", None) or [])
    error_count = sum(1 for ev in events if isinstance(ev, dict) and (ev.get("success") is False or ev.get("error")))
    if not error_count and getattr(task, "error", None):
        error_count = 1
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "duration_ms": duration_ms,
        "iteration_count": int(getattr(task, "iteration_count", 0) or 0),
        "tool_calls": len(events),
        "error_count": error_count,
    }
