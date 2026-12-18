"""任务 token 与效率指标采集辅助（按 agent_name + task_id 持续落库）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional


def _ensure(task: Any, agent_name: str = "") -> Dict[str, Any]:
    if agent_name:
        setattr(task, "_metrics_agent", agent_name)
    m = getattr(task, "_metrics", None)
    if not isinstance(m, dict):
        m = {
            "input_tokens": 0, "output_tokens": 0, "total_tokens": 0,
            "llm_calls": 0, "state_calls": 0, "repair_count": 0,
            "models": [], "started_at": datetime.now(),
            "finalized": False, "status": "",
        }
        setattr(task, "_metrics", m)
    return m


def accumulate_usage(task: Any, response: Any, agent_name: str = "", model: str = "") -> None:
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
        m = _ensure(task, agent_name)
        m["input_tokens"] = int(m.get("input_tokens", 0) or 0) + prompt
        m["output_tokens"] = int(m.get("output_tokens", 0) or 0) + completion
        m["total_tokens"] = int(m.get("input_tokens", 0) or 0) + int(m.get("output_tokens", 0) or 0)
        m["llm_calls"] = int(m.get("llm_calls", 0) or 0) + 1
        models = m.get("models")
        if not isinstance(models, list):
            models = []
            m["models"] = models
        mdl = str(model or getattr(task, "_metrics_model", "") or "")
        if mdl and mdl not in models:
            models.append(mdl)
        # 每次 LLM 调用后增量落库，任务中断也能保留已消耗指标
        try:
            persist_task_metrics(task, agent_name=agent_name, status="running")
        except Exception:
            pass
    except Exception:
        pass


def record_state_task_metric(task: Any, state_id: str = "", success: Optional[bool] = None) -> None:
    try:
        m = _ensure(task)
        m["state_calls"] = int(m.get("state_calls", 0) or 0) + 1
    except Exception:
        pass


def record_repair_attempt(task: Any, count: int = 1) -> None:
    try:
        m = _ensure(task)
        m["repair_count"] = int(m.get("repair_count", 0) or 0) + max(0, int(count or 0))
    except Exception:
        pass


def persist_task_metrics(
    task: Any, agent_name: str = "", status: Optional[str] = None,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    m = _ensure(task, agent_name)
    agent = agent_name or getattr(task, "_metrics_agent", "") or getattr(task, "agent_name", "")
    task_id = str(getattr(task, "task_id", "") or "")
    if not agent or not task_id:
        return m
    created = getattr(task, "created_at", None)
    completed = getattr(task, "completed_at", None) or m.get("started_at") or datetime.now()
    duration_ms = 0
    try:
        if isinstance(created, datetime):
            duration_ms = max(0, int((completed - created).total_seconds() * 1000))
    except Exception:
        duration_ms = 0
    events = list(getattr(task, "tool_events", None) or [])
    tool_error_count = sum(1 for ev in events if isinstance(ev, dict) and (ev.get("success") is False or ev.get("error")))
    st = str(status or m.get("status") or "")
    if not st:
        st = "failed" if getattr(task, "error", None) else ("completed" if getattr(task, "completed_at", None) else "running")
    m["status"] = st
    metrics = {
        "input_tokens": int(m.get("input_tokens", 0) or 0),
        "output_tokens": int(m.get("output_tokens", 0) or 0),
        "total_tokens": int(m.get("total_tokens", 0) or 0) or (int(m.get("input_tokens", 0) or 0) + int(m.get("output_tokens", 0) or 0)),
        "duration_ms": duration_ms,
        "iteration_count": int(getattr(task, "iteration_count", 0) or 0),
        "tool_calls": len(events),
        "error_count": tool_error_count + (1 if getattr(task, "error", None) and tool_error_count == 0 else 0),
        "llm_calls": int(m.get("llm_calls", 0) or 0),
        "state_calls": int(m.get("state_calls", 0) or 0),
        "repair_count": int(m.get("repair_count", 0) or 0),
        "model": ",".join(str(x) for x in (m.get("models") or []))[:200],
        "status": st,
    }
    from . import store
    store.upsert_task_metrics(
        agent, task_id, str(getattr(task, "parent_task_id", "") or ""), metrics, mysql_config=mysql_config,
    )
    m["last_persisted"] = datetime.now()
    return metrics


def finalize_task_metrics(
    task: Any, agent_name: str = "", result: Optional[Dict[str, Any]] = None,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    result = result if isinstance(result, dict) else {}
    st = str(result.get("status") or "")
    if not st:
        st = "success" if not getattr(task, "error", None) else "failed"
    if not getattr(task, "completed_at", None):
        try:
            task.completed_at = datetime.now()
        except Exception:
            pass
    return persist_task_metrics(task, agent_name=agent_name, status=st, mysql_config=mysql_config)


def get_task_metrics(agent_name: str, task_id: str, mysql_config=None) -> Optional[Dict[str, Any]]:
    from . import store
    import pymysql
    cfg = dict(mysql_config) if mysql_config else None
    from shared.config import get_mysql_config
    cfg = cfg or get_mysql_config()
    conn = pymysql.connect(
        host=cfg.get("host", "localhost"), port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"), password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"), charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
    )
    try:
        store.ensure_judge_tables(cfg)
        cur = conn.cursor()
        cur.execute("SELECT * FROM agent_task_metrics WHERE agent_name=%s AND task_id=%s", (agent_name, task_id))
        row = cur.fetchone()
        cur.close()
        return row
    finally:
        conn.close()


def collect_task_metrics(task: Any, agent_name: str = "") -> Dict[str, Any]:
    m = _ensure(task, agent_name)
    usage = getattr(task, "token_usage", None) or {}
    input_tokens = int(m.get("input_tokens", 0) or 0) or (int(usage.get("input_tokens", 0) or 0) if isinstance(usage, dict) else 0)
    output_tokens = int(m.get("output_tokens", 0) or 0) or (int(usage.get("output_tokens", 0) or 0) if isinstance(usage, dict) else 0)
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
        "llm_calls": int(m.get("llm_calls", 0) or 0),
        "state_calls": int(m.get("state_calls", 0) or 0),
        "repair_count": int(m.get("repair_count", 0) or 0),
        "model": ",".join(str(x) for x in (m.get("models") or []))[:200],
    }
