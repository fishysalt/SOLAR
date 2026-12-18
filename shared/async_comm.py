"""Agent 间真正异步通信：提交即返回 + 结果持久化/回调/断电恢复查询。

职责：
- 子 Agent `/api/task` 的 async_mode：登记任务后立即返回 accepted，后台执行；
- 最终结果写入共享表 agent_async_results，并尽力回调 Conductor；
- Conductor 等待时按 task_id 接收回调或轮询结果表，不持有长 HTTP 连接，
  因此子 Agent 重启/热补丁/断电恢复都不会打断等待逻辑。
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional

import aiohttp
import pymysql

from shared.config import get_mysql_config

_ENSURED = set()
_LOCK = threading.Lock()
_BG_TASKS = set()

FINAL_STATUSES = ("success", "failed", "cancelled", "error", "completed")


def _cfg(mysql_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return dict(mysql_config) if mysql_config else get_mysql_config()


def _connect(cfg: Dict[str, Any]):
    return pymysql.connect(
        host=cfg.get("host", "localhost"),
        port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"),
        password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"),
        charset="utf8mb4",
        autocommit=True,
        cursorclass=pymysql.cursors.DictCursor,
    )


def ensure_async_results_table(mysql_config: Optional[Dict[str, Any]] = None) -> None:
    cfg = _cfg(mysql_config)
    key = (cfg.get("host"), cfg.get("port"), cfg.get("database"))
    with _LOCK:
        if key in _ENSURED:
            return
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_async_results (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                agent_name VARCHAR(50) NOT NULL,
                task_id VARCHAR(120) NOT NULL,
                status VARCHAR(40) NOT NULL,
                result_json LONGTEXT,
                error TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                UNIQUE KEY uk_agent_task (agent_name, task_id),
                KEY idx_status (status)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.close()
    finally:
        conn.close()
    with _LOCK:
        _ENSURED.add(key)


def reset_schema_cache():
    with _LOCK:
        _ENSURED.clear()


def set_async_result(
    agent_name: str,
    task_id: str,
    status: str,
    result: Optional[Dict[str, Any]] = None,
    error: str = "",
    mysql_config: Optional[Dict[str, Any]] = None,
) -> None:
    ensure_async_results_table(mysql_config)
    try:
        result_json = json.dumps(result or {}, ensure_ascii=False, default=str)
    except Exception:
        result_json = json.dumps({"status": status, "error": str(error)}, ensure_ascii=False)
    if len(result_json) > 200_000:
        result_json = result_json[:200_000]
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO agent_async_results (agent_name, task_id, status, result_json, error)
            VALUES (%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE
                status=VALUES(status), result_json=VALUES(result_json),
                error=VALUES(error), updated_at=NOW()
            """,
            (agent_name, str(task_id), str(status), result_json, str(error or "")[:4000]),
        )
        cur.close()
    finally:
        conn.close()


def get_async_result(
    agent_name: str,
    task_id: str,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    ensure_async_results_table(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT * FROM agent_async_results WHERE agent_name=%s AND task_id=%s",
            (agent_name, str(task_id)),
        )
        row = cur.fetchone()
        cur.close()
        if not row:
            return None
        try:
            row["result"] = json.loads(row.get("result_json") or "{}")
        except Exception:
            row["result"] = {}
        return row
    finally:
        conn.close()


def find_async_result_by_task(
    task_id: str,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """按 task_id（不指定 agent）查找异步结果（用于已由结果表处理后的重复回调去噪）。"""
    ensure_async_results_table(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM agent_async_results WHERE task_id=%s ORDER BY id DESC LIMIT 1", (str(task_id),))
        row = cur.fetchone()
        cur.close()
        if row:
            try:
                row["result"] = json.loads(row.get("result_json") or "{}")
            except Exception:
                row["result"] = {}
        return row
    finally:
        conn.close()


def _callback_status(result_status: str) -> str:
    s = str(result_status or "").lower()
    if s in ("success", "completed"):
        return "completed"
    if s in ("cancelled", "canceled"):
        return "cancelled"
    return "failed"


async def deliver_async_result(
    agent,
    task_id: str,
    result: Optional[Dict[str, Any]],
    callback_url: Optional[str] = None,
    subtask_id: str = "",
) -> Dict[str, Any]:
    """落库最终结果（供轮询/断电恢复）并尽力回调 Conductor（失败不影响落库）。"""
    if not isinstance(result, dict):
        result = {"status": "failed", "error": str(result), "task_id": task_id}
    result.setdefault("task_id", task_id)
    raw_status = str(result.get("status") or "failed")
    try:
        set_async_result(agent.name, task_id, raw_status, result=result, error=str(result.get("error") or ""))
    except Exception as e:
        print(f"[async_comm] 保存异步结果失败 {agent.name}/{task_id}: {e}")
    if not callback_url:
        return {"stored": True, "callback": False}
    callback_payload = {
        "task_id": task_id,
        "subtask_id": subtask_id or "",
        "status": _callback_status(raw_status),
        "result": result.get("message") or result.get("final_result") or "",
        "error": result.get("error") or "",
        "output_files": result.get("output_files") or [],
    }
    timeout = float(os.getenv("SOLAR_CALLBACK_TIMEOUT", "10"))
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            async with session.post(callback_url, json=callback_payload) as resp:
                ok = resp.status == 200
                if not ok:
                    text = await resp.text()
                    print(f"[async_comm] 回调返回 {resp.status}: {text[:160]}")
                return {"stored": True, "callback": ok}
    except Exception as e:
        print(f"[async_comm] 回调失败（已落库可轮询）{agent.name}/{task_id}: {type(e).__name__}: {e}")
        return {"stored": True, "callback": False}


async def _run_async_agent_task(agent, params: Dict[str, Any]) -> None:
    task_id = params["task_id"]
    try:
        set_async_result(agent.name, task_id, "running")
    except Exception:
        pass
    try:
        result = await agent.handle_task(
            instruction=params["instruction"],
            input_files=params.get("input_files") or [],
            task_id=task_id,
            subtask_id=params.get("subtask_id") or "",
            callback_url=params.get("callback_url"),
            user_id=params.get("user_id") or "default",
            skip_heal=bool(params.get("skip_heal", False)),
            attempt_no=int(params.get("attempt_no") or 1),
            repair_id=params.get("repair_id") or "",
            parent_task_id=params.get("parent_task_id") or "",
            rag_replan=params.get("rag_replan"),
            async_mode=True,
        )
    except TypeError:
        # 兼容未实现 async_mode 参数的 Agent（当前三个子 Agent 均已支持）
        try:
            result = await agent.handle_task(
                instruction=params["instruction"],
                input_files=params.get("input_files") or [],
                task_id=task_id,
                subtask_id=params.get("subtask_id") or "",
                callback_url=params.get("callback_url"),
                user_id=params.get("user_id") or "default",
            )
        except Exception as e:
            result = {"status": "failed", "error": f"异步任务执行异常: {type(e).__name__}: {e}", "task_id": task_id}
    except Exception as e:
        result = {"status": "failed", "error": f"异步任务执行异常: {type(e).__name__}: {e}", "task_id": task_id}
    await deliver_async_result(
        agent, task_id, result,
        callback_url=params.get("callback_url"),
        subtask_id=params.get("subtask_id") or "",
    )


async def submit_agent_task_async(
    agent,
    *,
    instruction: str,
    input_files: Optional[List[str]] = None,
    task_id: Optional[str] = None,
    subtask_id: str = "",
    callback_url: Optional[str] = None,
    user_id: str = "default",
    skip_heal: bool = False,
    attempt_no: int = 1,
    repair_id: str = "",
    parent_task_id: str = "",
    rag_replan: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """提交子任务并立即返回 accepted；后台执行最终结果落库并回调 Conductor。"""
    try:
        ensure_async_results_table()
    except Exception:
        pass
    if not task_id:
        try:
            task_id = agent._generate_task_id()
        except Exception:
            task_id = f"async_{agent.name}_{int(time.time() * 1000)}"
    try:
        existing = get_async_result(agent.name, task_id)
    except Exception:
        existing = None
    if existing:
        # 幂等：同 task_id 已受理/执行中/已有结果时不再重复启动
        return {
            "status": "accepted",
            "task_id": task_id,
            "accepted": True,
            "idempotent": True,
            "existing_status": existing.get("status"),
        }
    try:
        set_async_result(agent.name, task_id, "accepted")
    except Exception:
        pass
    params = {
        "instruction": instruction,
        "input_files": input_files or [],
        "task_id": task_id,
        "subtask_id": subtask_id,
        "callback_url": callback_url,
        "user_id": user_id,
        "skip_heal": skip_heal,
        "attempt_no": attempt_no,
        "repair_id": repair_id,
        "parent_task_id": parent_task_id,
        "rag_replan": rag_replan,
    }
    bg = asyncio.create_task(_run_async_agent_task(agent, params))
    _BG_TASKS.add(bg)
    bg.add_done_callback(_BG_TASKS.discard)
    # 让后台任务先完成建任务/写检查点，再返回 accepted
    await asyncio.sleep(0)
    return {"status": "accepted", "task_id": task_id, "accepted": True}
