"""错误自愈线 MySQL 持久化（案件/尝试/Engineer 错误来源经验/补丁/检查点/工具版本）。"""

from __future__ import annotations

import json
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional

import pymysql

from shared.config import get_mysql_config

_ENSURED = set()
_LOCK = threading.Lock()


def reset_schema_cache():
    with _LOCK:
        _ENSURED.clear()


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


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def ensure_selfheal_tables(mysql_config: Optional[Dict[str, Any]] = None) -> None:
    cfg = _cfg(mysql_config)
    key = (cfg.get("host"), cfg.get("port"), cfg.get("database"))
    with _LOCK:
        if key in _ENSURED:
            return
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS selfheal_cases (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                repair_id VARCHAR(80) NOT NULL,
                task_id VARCHAR(120) NOT NULL,
                source_agent VARCHAR(50) NOT NULL,
                error_type VARCHAR(40) DEFAULT '',
                status VARCHAR(40) DEFAULT 'open',
                attempt_count INT DEFAULT 1,
                original_instruction TEXT,
                context_json LONGTEXT,
                error_chain_json LONGTEXT,
                final_error TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                UNIQUE KEY uk_repair_id (repair_id),
                KEY idx_task_id (task_id),
                KEY idx_status (status)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS selfheal_attempts (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                repair_id VARCHAR(80) NOT NULL,
                task_id VARCHAR(120) NOT NULL,
                source_agent VARCHAR(50) DEFAULT '',
                attempt_no INT NOT NULL,
                error_type VARCHAR(40) DEFAULT '',
                deterministic_match TINYINT(1) DEFAULT 0,
                state_from VARCHAR(80) DEFAULT '',
                state_to VARCHAR(80) DEFAULT '',
                action_type VARCHAR(80) DEFAULT '',
                action_json LONGTEXT,
                verification_json LONGTEXT,
                result_status VARCHAR(40) DEFAULT '',
                error_message TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                finished_at DATETIME NULL,
                KEY idx_repair_id (repair_id),
                KEY idx_task_id (task_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS selfheal_experiences (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                task_id VARCHAR(120) NOT NULL,
                repair_id VARCHAR(80) DEFAULT '',
                source_agent VARCHAR(50) DEFAULT '',
                error_type VARCHAR(40) DEFAULT '',
                attempt_no INT DEFAULT 1,
                state_path VARCHAR(500) DEFAULT '',
                outcome VARCHAR(40) DEFAULT '',
                context_json LONGTEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                KEY idx_task_id (task_id),
                KEY idx_source (source_agent, error_type)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS selfheal_checkpoints (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                agent_name VARCHAR(50) NOT NULL,
                task_id VARCHAR(120) NOT NULL,
                status VARCHAR(40) NOT NULL,
                instruction LONGTEXT,
                user_id VARCHAR(80) DEFAULT '',
                isolated_memory_json LONGTEXT,
                state_path_json TEXT,
                iteration_count INT DEFAULT 0,
                level INT DEFAULT 1,
                attempt_no INT DEFAULT 1,
                subtask_id VARCHAR(120) DEFAULT '',
                callback_url VARCHAR(300) DEFAULT '',
                final_result LONGTEXT,
                error TEXT,
                extra_json LONGTEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                UNIQUE KEY uk_agent_task (agent_name, task_id),
                KEY idx_status (agent_name, status)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS selfheal_code_patches (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                patch_id VARCHAR(80) NOT NULL,
                repair_id VARCHAR(80) DEFAULT '',
                task_id VARCHAR(120) DEFAULT '',
                files_json LONGTEXT,
                verification_json LONGTEXT,
                backup_dir VARCHAR(300) DEFAULT '',
                status VARCHAR(40) DEFAULT 'pending',
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                UNIQUE KEY uk_patch_id (patch_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS selfheal_tool_versions (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                agent_name VARCHAR(50) NOT NULL,
                tool_name VARCHAR(150) NOT NULL,
                table_name VARCHAR(80) NOT NULL,
                before_json LONGTEXT,
                after_json LONGTEXT,
                repair_id VARCHAR(80) DEFAULT '',
                task_id VARCHAR(120) DEFAULT '',
                rolled_back TINYINT(1) DEFAULT 0,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                KEY idx_agent_tool (agent_name, tool_name)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.close()
    finally:
        conn.close()
    with _LOCK:
        _ENSURED.add(key)


def create_case(
    repair_id: str,
    task_id: str,
    source_agent: str,
    original_instruction: str,
    error_text: str,
    context: Optional[Dict[str, Any]] = None,
    *,
    error_type: str = "",
    status: str = "open",
    attempt_no: int = 1,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    ensure_selfheal_tables(mysql_config)
    chain = [{
        "attempt_no": attempt_no,
        "error_type": error_type,
        "error": str(error_text or "")[:4000],
        "at": datetime.now().isoformat(),
    }]
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO selfheal_cases
                (repair_id, task_id, source_agent, error_type, status, attempt_count,
                 original_instruction, context_json, error_chain_json, final_error)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (
                repair_id, str(task_id), source_agent, error_type, status, attempt_no,
                str(original_instruction or "")[:8000],
                _dumps(context or {}), _dumps(chain), str(error_text or ""),
            ),
        )
        cur.close()
    finally:
        conn.close()
    return get_case(repair_id, mysql_config=mysql_config)


def get_case(repair_id: str, mysql_config: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    ensure_selfheal_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM selfheal_cases WHERE repair_id=%s", (repair_id,))
        row = cur.fetchone()
        cur.close()
        if row:
            row["context"] = _loads(row.get("context_json"), {})
            row["error_chain"] = _loads(row.get("error_chain_json"), [])
        return row
    finally:
        conn.close()


def _loads(text: Any, default: Any):
    if text is None or text == "":
        return default
    if isinstance(text, (dict, list)):
        return text
    try:
        return json.loads(text)
    except Exception:
        return default


def update_case(
    repair_id: str,
    *,
    error_type: Optional[str] = None,
    status: Optional[str] = None,
    attempt_count: Optional[int] = None,
    final_error: Optional[str] = None,
    context: Optional[Dict[str, Any]] = None,
    error_chain: Optional[List[Dict[str, Any]]] = None,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> None:
    ensure_selfheal_tables(mysql_config)
    fields = []
    params: List[Any] = []
    for col, val in [
        ("error_type", error_type),
        ("status", status),
        ("attempt_count", attempt_count),
        ("final_error", final_error),
    ]:
        if val is not None:
            fields.append(f"{col}=%s")
            params.append(val)
    if context is not None:
        fields.append("context_json=%s")
        params.append(_dumps(context))
    if error_chain is not None:
        fields.append("error_chain_json=%s")
        params.append(_dumps(error_chain))
    if not fields:
        return
    fields.append("updated_at=NOW()")
    params.append(repair_id)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(f"UPDATE selfheal_cases SET {', '.join(fields)} WHERE repair_id=%s", tuple(params))
        cur.close()
    finally:
        conn.close()


def append_error_chain(repair_id: str, item: Dict[str, Any], mysql_config: Optional[Dict[str, Any]] = None) -> None:
    case = get_case(repair_id, mysql_config=mysql_config)
    if not case:
        return
    chain = list(case.get("error_chain") or [])
    chain.append(item)
    update_case(repair_id, error_chain=chain, mysql_config=mysql_config)


def add_attempt(
    repair_id: str,
    task_id: str,
    source_agent: str,
    attempt_no: int,
    *,
    error_type: str = "",
    deterministic_match: bool = False,
    state_from: str = "",
    state_to: str = "",
    action_type: str = "",
    action: Optional[Dict[str, Any]] = None,
    verification: Optional[Dict[str, Any]] = None,
    result_status: str = "",
    error_message: str = "",
    finished: bool = False,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> int:
    ensure_selfheal_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO selfheal_attempts
                (repair_id, task_id, source_agent, attempt_no, error_type,
                 deterministic_match, state_from, state_to, action_type, action_json,
                 verification_json, result_status, error_message, finished_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (
                repair_id, str(task_id), source_agent, int(attempt_no), error_type,
                1 if deterministic_match else 0, state_from, state_to, action_type,
                _dumps(action or {}), _dumps(verification or {}), result_status,
                str(error_message or "")[:4000], datetime.now() if finished else None,
            ),
        )
        aid = int(cur.lastrowid)
        cur.close()
        return aid
    finally:
        conn.close()


def finish_attempt(
    repair_id: str,
    attempt_no: int,
    *,
    error_type: Optional[str] = None,
    result_status: str = "",
    error_message: str = "",
    verification: Optional[Dict[str, Any]] = None,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> None:
    ensure_mysql = _cfg(mysql_config)
    ensure_selfheal_tables(mysql_config)
    sets = ["result_status=%s", "error_message=%s", "finished_at=NOW()"]
    params: List[Any] = [result_status, str(error_message or "")[:4000]]
    if error_type is not None:
        sets.append("error_type=%s")
        params.append(error_type)
    if verification is not None:
        sets.append("verification_json=%s")
        params.append(_dumps(verification))
    params.extend([repair_id, int(attempt_no)])
    conn = _connect(ensure_mysql)
    try:
        cur = conn.cursor()
        cur.execute(
            f"UPDATE selfheal_attempts SET {', '.join(sets)} WHERE repair_id=%s AND attempt_no=%s",
            tuple(params),
        )
        cur.close()
    finally:
        conn.close()


def record_heal_experience(
    task_id: str,
    repair_id: str,
    source_agent: str,
    error_type: str,
    attempt_no: int,
    state_path: Any,
    outcome: str,
    context: Optional[Dict[str, Any]] = None,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> int:
    """Engineer 的错误来源经验：按来源 Agent + 错误类型（来自状态转移/严格匹配）存储，零 LLM。

    这些经验只供未来评估者使用，不参与普通经验注入。
    """
    ensure_selfheal_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO selfheal_experiences
                (task_id, repair_id, source_agent, error_type, attempt_no, state_path, outcome, context_json)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (
                str(task_id), repair_id, source_agent, error_type, int(attempt_no),
                "->".join(state_path) if isinstance(state_path, (list, tuple)) else str(state_path or ""),
                outcome, _dumps(context or {}),
            ),
        )
        eid = int(cur.lastrowid)
        cur.close()
        return eid
    finally:
        conn.close()


def list_heal_experiences(
    source_agent: Optional[str] = None,
    task_id: Optional[str] = None,
    limit: int = 100,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    ensure_selfheal_tables(mysql_config)
    sql = "SELECT * FROM selfheal_experiences WHERE 1=1"
    params: List[Any] = []
    if source_agent:
        sql += " AND source_agent=%s"
        params.append(source_agent)
    if task_id:
        sql += " AND task_id=%s"
        params.append(task_id)
    sql += " ORDER BY id DESC LIMIT %s"
    params.append(int(limit))
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(sql, tuple(params))
        rows = cur.fetchall()
        cur.close()
        for r in rows:
            r["context"] = _loads(r.get("context_json"), {})
        return rows
    finally:
        conn.close()


def list_code_patches(limit: int = 50, mysql_config: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    ensure_selfheal_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM selfheal_code_patches ORDER BY id DESC LIMIT %s", (int(limit),))
        rows = cur.fetchall()
        cur.close()
        for r in rows:
            r["files"] = _loads(r.get("files_json"), [])
            r["verification"] = _loads(r.get("verification_json"), {})
        return rows
    finally:
        conn.close()


def get_code_patch(patch_id: str, mysql_config: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    ensure_selfheal_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM selfheal_code_patches WHERE patch_id=%s", (patch_id,))
        row = cur.fetchone()
        cur.close()
        if row:
            row["files"] = _loads(row.get("files_json"), [])
            row["verification"] = _loads(row.get("verification_json"), {})
        return row
    finally:
        conn.close()


def record_code_patch(
    patch_id: str,
    repair_id: str,
    task_id: str,
    files: List[Dict[str, Any]],
    verification: Dict[str, Any],
    backup_dir: str,
    status: str,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> None:
    ensure_selfheal_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO selfheal_code_patches
                (patch_id, repair_id, task_id, files_json, verification_json, backup_dir, status)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE
                files_json=VALUES(files_json), verification_json=VALUES(verification_json),
                backup_dir=VALUES(backup_dir), status=VALUES(status), updated_at=NOW()
            """,
            (patch_id, repair_id, task_id, _dumps(files), _dumps(verification), backup_dir, status),
        )
        cur.close()
    finally:
        conn.close()
