"""断电恢复 / 热补丁衔接：任务检查点持久化、恢复查询与重启辅助。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from .store import ensure_selfheal_tables, _cfg, _connect, _dumps, _loads
from .verify.recovery_gate import verify_checkpoint_row

ACTIVE_STATUSES = ("created", "planning", "running", "waiting")


def save_task_checkpoint(
    agent_name: str,
    task: Any,
    *,
    extra: Optional[Dict[str, Any]] = None,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> bool:
    """在每次状态执行后保存可恢复现场（isolated_memory 到当前最后输出）。"""
    try:
        ensure_selfheal_tables(mysql_config)
        status = getattr(getattr(task, "status", None), "value", None) or str(getattr(task, "status", ""))
        state_path = list(getattr(task, "state_path", None) or [])
        mem = list(getattr(task, "isolated_memory", None) or [])
        extra_all = dict(extra or {})
        # 将 Engineer heal 上下文等可序列化字段一起保存
        for attr in ("heal_context", "attempt_no", "skip_heal", "async_mode", "pending_call",
                     "parent_task_id", "rag_replan", "root_task_id", "plan_graph",
                     "plan_state", "plan_run_id", "plan_version"):
            if hasattr(task, attr):
                extra_all.setdefault(attr, getattr(task, attr))
        conn = _connect(_cfg(mysql_config))
        try:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO selfheal_checkpoints
                    (agent_name, task_id, status, instruction, user_id, isolated_memory_json,
                     state_path_json, iteration_count, level, attempt_no, subtask_id, callback_url,
                     final_result, error, extra_json)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON DUPLICATE KEY UPDATE
                    status=VALUES(status), instruction=VALUES(instruction), user_id=VALUES(user_id),
                    isolated_memory_json=VALUES(isolated_memory_json), state_path_json=VALUES(state_path_json),
                    iteration_count=VALUES(iteration_count), level=VALUES(level), attempt_no=VALUES(attempt_no),
                    subtask_id=VALUES(subtask_id), callback_url=VALUES(callback_url),
                    final_result=VALUES(final_result), error=VALUES(error), extra_json=VALUES(extra_json),
                    updated_at=NOW()
                """,
                (
                    agent_name, str(getattr(task, "task_id", "")), status,
                    str(getattr(task, "instruction", ""))[:8000], str(getattr(task, "user_id", ""))[:80],
                    _dumps(mem), _dumps(state_path), int(getattr(task, "iteration_count", 0) or 0),
                    int(getattr(task, "level", 1) or 1), int(getattr(task, "attempt_no", 1) or 1),
                    str(getattr(task, "subtask_id", "") or ""), str(getattr(task, "callback_url", "") or ""),
                    str(getattr(task, "final_result", "") or ""), str(getattr(task, "error", "") or ""),
                    _dumps(extra_all),
                ),
            )
            cur.close()
        finally:
            conn.close()
        return True
    except Exception:
        return False


def finish_task_checkpoint(
    agent_name: str,
    task: Any,
    status: Optional[str] = None,
    *,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> None:
    try:
        ensure_selfheal_tables(mysql_config)
        st = status or getattr(getattr(task, "status", None), "value", None) or str(getattr(task, "status", "failed"))
        save_task_checkpoint(agent_name, task, mysql_config=mysql_config)
        conn = _connect(_cfg(mysql_config))
        try:
            cur = conn.cursor()
            cur.execute(
                "UPDATE selfheal_checkpoints SET status=%s, updated_at=NOW() WHERE agent_name=%s AND task_id=%s",
                (st, agent_name, str(getattr(task, "task_id", ""))),
            )
            cur.close()
        finally:
            conn.close()
    except Exception:
        pass


def list_resumable(
    agent_name: str,
    *,
    include_waiting: bool = True,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    ensure_selfheal_tables(mysql_config)
    statuses = ["created", "planning", "running"]
    if include_waiting:
        statuses.append("waiting")
    ph = ",".join(["%s"] * len(statuses))
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            f"SELECT * FROM selfheal_checkpoints WHERE agent_name=%s AND status IN ({ph}) ORDER BY updated_at ASC",
            (agent_name, *statuses),
        )
        rows = cur.fetchall()
        cur.close()
        out = []
        for r in rows:
            parsed = {
                "agent_name": r["agent_name"],
                "task_id": r["task_id"],
                "status": r["status"],
                "isolated_memory": _loads(r.get("isolated_memory_json"), []),
                "state_path": _loads(r.get("state_path_json"), []),
                "extra": _loads(r.get("extra_json"), {}),
                "row": r,
            }
            gate = verify_checkpoint_row(r["agent_name"], r["task_id"], {
                "isolated_memory": r.get("isolated_memory_json"),
                "state_path": r.get("state_path_json"),
            })
            if gate.get("ok"):
                out.append(parsed)
        return out
    finally:
        conn.close()


def list_awaiting_confirmation(
    agent_name: str,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """读取处于等待用户确认状态的任务检查点（用于启动后恢复倒计时/自动结束）。"""
    ensure_selfheal_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT * FROM selfheal_checkpoints WHERE agent_name=%s AND status='awaiting_confirmation' "
            "ORDER BY updated_at ASC",
            (agent_name,),
        )
        rows = cur.fetchall()
        cur.close()
        out = []
        for r in rows:
            out.append({
                "agent_name": r["agent_name"],
                "task_id": r["task_id"],
                "status": r["status"],
                "isolated_memory": _loads(r.get("isolated_memory_json"), []),
                "state_path": _loads(r.get("state_path_json"), []),
                "extra": _loads(r.get("extra_json"), {}),
                "row": r,
            })
        return out
    finally:
        conn.close()


def has_active_tasks(
    exclude: Optional[List[Tuple[str, str]]] = None,
    include_conductor: bool = False,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """检查是否还有正在进行的任务（除当前 Engineer 修复任务本身）。"""
    ensure_selfheal_tables(mysql_config)
    exclude = set(exclude or [])
    try:
        from shared.agent_catalog import functional_agent_names
        agents = list(functional_agent_names()) + ["engineer"]
    except Exception:
        agents = ["creator", "scavenger", "analyst", "engineer"]
    if include_conductor:
        agents.append("conductor")
    ph = ",".join(["%s"] * len(agents))
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            f"SELECT agent_name, task_id, status, updated_at FROM selfheal_checkpoints "
            f"WHERE agent_name IN ({ph}) AND status IN ('created','planning','running','waiting')",
            tuple(agents),
        )
        rows = cur.fetchall()
        cur.close()
        return [r for r in rows if (r["agent_name"], r["task_id"]) not in exclude]
    finally:
        conn.close()


def schedule_subagent_restart(port: str = "", reason: str = "selfheal_hotfix") -> Dict[str, Any]:
    """调度重启其他子 Agent（不动 Conductor）；默认只在显式允许时执行。"""
    if str(os.getenv("SOLAR_SELFHEAL_AUTO_RESTART", "0")).lower() not in ("1", "true", "on", "yes"):
        return {"ok": False, "scheduled": False, "reason": "auto restart disabled (SOLAR_SELFHEAL_AUTO_RESTART=0)"}
    script = os.path.join(os.path.dirname(__file__), "restart_subagents.py")
    try:
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen([sys.executable, script, reason], cwd=str(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))), creationflags=flags)
        return {"ok": True, "scheduled": True, "script": script}
    except Exception as e:
        return {"ok": False, "scheduled": False, "error": str(e)}
