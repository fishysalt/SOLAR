"""Judge 触发判定：Agent 连续低分滑窗 + 每 20 个 Conductor 主任务自动巡检 + 冷却。"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional

from . import store


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except Exception:
        return default


def score_threshold() -> float:
    try:
        return float(os.getenv("JUDGE_SCORE_THRESHOLD", "60"))
    except Exception:
        return 60.0


def score_window() -> int:
    return max(1, _env_int("JUDGE_SCORE_WINDOW", 3))


def required_low_windows() -> int:
    return max(1, _env_int("JUDGE_LOW_WINDOW_STREAK", 3))


def cooldown_seconds() -> int:
    return max(0, _env_int("JUDGE_AGENT_COOLDOWN_SECONDS", 300))


def on_agent_score_recorded(agent_name: str, score_id: int, mysql_config=None) -> Optional[int]:
    """每新增一个 Agent 任务分数后检查连续低分滑窗。

    WINDOW=3、连续低分滑窗次数=3：低分窗口 123、234、345 均低 -> 任务 5 后触发。
    """
    if not agent_name or score_id is None:
        return None
    health = store.get_health_state(agent_name, mysql_config=mysql_config)
    baseline = int(health.get("baseline_score_id") or 0)
    streak = int(health.get("low_window_streak") or 0)
    window = score_window()
    rows = store.recent_agent_scores(agent_name, after_id=baseline, limit=window, mysql_config=mysql_config)
    if len(rows) < window:
        return None
    avg = sum(float(r.get("score", 0) or 0) for r in rows) / len(rows)
    if avg < score_threshold():
        streak += 1
    else:
        streak = 0
    store.update_health_state(agent_name, low_window_streak=streak)
    if streak < required_low_windows():
        return None
    # 已有待处理/执行中的该 Agent 评估则不再重复入队
    if store.list_pending_triggers_for_target("agent_unhealthy", agent_name, mysql_config=mysql_config):
        return None
    # 冷却检查
    cooldown_until = health.get("cooldown_until")
    if cooldown_until is not None:
        try:
            from datetime import datetime
            if isinstance(cooldown_until, datetime) and cooldown_until > datetime.now():
                return None
        except Exception:
            pass
    payload = {
        "agent_name": agent_name,
        "average_score": round(avg, 2),
        "threshold": score_threshold(),
        "window": window,
        "required_windows": required_low_windows(),
        "window_scores": [{"id": r["id"], "task_id": r["task_id"], "score": r["score"]} for r in rows],
        "baseline_score_id": int(score_id),
        "triggered_at": __import__("datetime").datetime.now().isoformat(),
    }
    return store.enqueue_trigger(
        "agent_unhealthy", agent_name, payload,
        trigger_key=f"agent_unhealthy:{agent_name}:{score_id}",
        mysql_config=mysql_config,
    )


def register_conductor_task_done(task_id: str, mysql_config=None) -> Optional[int]:
    return store.register_conductor_task_done(task_id, mysql_config=mysql_config)


def request_agent_review(agent_name: str, reason: str = "", mysql_config=None) -> Optional[int]:
    """Engineer 创建/更新子 Agent 后立即入队一次 Judge 审查（trigger_type=agent_created）。"""
    import time as _time
    if not agent_name:
        return None
    payload = {
        "agent_name": agent_name,
        "reason": reason or "子 Agent 新建/变更后审查",
        "requested_at": __import__("datetime").datetime.now().isoformat(),
    }
    return store.enqueue_trigger(
        "agent_created", agent_name, payload,
        trigger_key=f"agent_created:{agent_name}:{int(_time.time())}",
        mysql_config=mysql_config,
    )


def finish_agent_eval_health(trigger: Dict[str, Any], eval_no: int, mysql_config=None) -> None:
    if trigger.get("trigger_type") != "agent_unhealthy":
        return
    agent_name = trigger.get("trigger_target") or (trigger.get("payload") or {}).get("agent_name")
    baseline = int((trigger.get("payload") or {}).get("baseline_score_id") or 0)
    store.reset_agent_health_after_eval(agent_name, baseline, eval_no, cooldown_seconds(), mysql_config=mysql_config)
