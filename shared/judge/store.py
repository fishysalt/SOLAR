"""Judge 相关 MySQL 表与读写（评分、指标、健康窗口、触发、评估记录、优化记录）。"""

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
        host=cfg.get("host", "localhost"), port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"), password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"), charset="utf8mb4",
        autocommit=True, cursorclass=pymysql.cursors.DictCursor,
    )


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def _loads(text: Any, default: Any):
    if text is None or text == "":
        return default
    if isinstance(text, (dict, list)):
        return text
    try:
        return json.loads(text)
    except Exception:
        return default


def ensure_judge_tables(mysql_config: Optional[Dict[str, Any]] = None) -> None:
    cfg = _cfg(mysql_config)
    key = (cfg.get("host"), cfg.get("port"), cfg.get("database"))
    with _LOCK:
        if key in _ENSURED:
            return
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS task_scoring_records (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                task_id VARCHAR(120) NOT NULL,
                parent_task_id VARCHAR(120) DEFAULT '',
                agent_name VARCHAR(50) NOT NULL,
                score FLOAT DEFAULT 0,
                status VARCHAR(30) DEFAULT 'success',
                model VARCHAR(100) DEFAULT '',
                request_id VARCHAR(120) DEFAULT '',
                request_json LONGTEXT,
                response_json LONGTEXT,
                error TEXT,
                input_tokens INT DEFAULT 0,
                output_tokens INT DEFAULT 0,
                latency_ms INT DEFAULT 0,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                KEY idx_agent_task (agent_name, task_id),
                KEY idx_created (created_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_task_scores (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                scoring_record_id BIGINT DEFAULT 0,
                task_id VARCHAR(120) NOT NULL,
                parent_task_id VARCHAR(120) DEFAULT '',
                agent_name VARCHAR(50) NOT NULL,
                score FLOAT DEFAULT 0,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                UNIQUE KEY uk_agent_task (agent_name, task_id),
                KEY idx_agent_id (agent_name, id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_task_metrics (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                agent_name VARCHAR(50) NOT NULL,
                task_id VARCHAR(120) NOT NULL,
                parent_task_id VARCHAR(120) DEFAULT '',
                input_tokens INT DEFAULT 0,
                output_tokens INT DEFAULT 0,
                total_tokens INT DEFAULT 0,
                duration_ms INT DEFAULT 0,
                iteration_count INT DEFAULT 0,
                tool_calls INT DEFAULT 0,
                error_count INT DEFAULT 0,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                UNIQUE KEY uk_agent_task (agent_name, task_id),
                KEY idx_agent_created (agent_name, created_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_health_state (
                agent_name VARCHAR(50) PRIMARY KEY,
                baseline_score_id BIGINT DEFAULT 0,
                low_window_streak INT DEFAULT 0,
                cooldown_until DATETIME NULL,
                last_eval_no BIGINT DEFAULT 0,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS judge_system_state (
                id INT PRIMARY KEY,
                conductor_task_count BIGINT DEFAULT 0,
                last_auto_batch_no BIGINT DEFAULT 0,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("INSERT IGNORE INTO judge_system_state (id) VALUES (1)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS judge_counted_conductor_tasks (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                task_id VARCHAR(120) NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                UNIQUE KEY uk_task_id (task_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS judge_triggers (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                trigger_key VARCHAR(160) NULL,
                trigger_type VARCHAR(40) NOT NULL,
                trigger_target VARCHAR(60) DEFAULT '',
                payload_json LONGTEXT,
                status VARCHAR(20) DEFAULT 'pending',
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                claimed_at DATETIME NULL,
                finished_at DATETIME NULL,
                eval_no BIGINT NULL,
                UNIQUE KEY uk_trigger_key (trigger_key),
                KEY idx_status (status)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS judge_evaluations (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                trigger_type VARCHAR(50) DEFAULT '',
                trigger_target VARCHAR(60) DEFAULT '',
                trigger_reason VARCHAR(300) DEFAULT '',
                trigger_id BIGINT DEFAULT 0,
                window_json LONGTEXT,
                metrics_json LONGTEXT,
                inspected_json LONGTEXT,
                findings_json LONGTEXT,
                actions_json LONGTEXT,
                verification_json LONGTEXT,
                optimization_summary TEXT,
                report_text LONGTEXT,
                status VARCHAR(30) DEFAULT 'running',
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                finished_at DATETIME NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS judge_optimizations (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                eval_no BIGINT DEFAULT 0,
                action_type VARCHAR(60) NOT NULL,
                target_key VARCHAR(240) NOT NULL,
                before_json LONGTEXT,
                after_json LONGTEXT,
                snapshot_json LONGTEXT,
                verification_json LONGTEXT,
                status VARCHAR(30) DEFAULT '',
                rolled_back TINYINT(1) DEFAULT 0,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                KEY idx_target (target_key, created_at),
                KEY idx_eval (eval_no)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS judge_snapshots (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                optimization_id BIGINT DEFAULT 0,
                snapshot_type VARCHAR(40) DEFAULT '',
                target_key VARCHAR(240) DEFAULT '',
                data_json LONGTEXT,
                rolled_back TINYINT(1) DEFAULT 0,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS system_flags (
                flag_key VARCHAR(100) PRIMARY KEY,
                value_json LONGTEXT,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        # 渐进式字段扩展（已有库自动补齐）
        _ensure_columns(cur, "agent_task_metrics", [
            ("llm_calls", "INT DEFAULT 0"),
            ("state_calls", "INT DEFAULT 0"),
            ("repair_count", "INT DEFAULT 0"),
            ("model", "VARCHAR(200) DEFAULT ''"),
            ("status", "VARCHAR(30) DEFAULT ''"),
        ])
        cur.close()
    finally:
        conn.close()
    with _LOCK:
        _ENSURED.add(key)


def _ensure_columns(cur, table: str, columns: List[tuple]) -> None:
    for col, ddl in columns:
        try:
            cur.execute(
                "SELECT COUNT(*) c FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
                (table, col),
            )
            row = cur.fetchone()
            if row and int(row.get("c") or 0) == 0:
                cur.execute(f"ALTER TABLE `{table}` ADD COLUMN `{col}` {ddl}")
        except Exception:
            pass


# ========== 评分记录 / 分数 / 指标 ==========

def insert_scoring_record(record: Dict[str, Any], mysql_config=None) -> int:
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO task_scoring_records
                (task_id, parent_task_id, agent_name, score, status, model, request_id,
                 request_json, response_json, error, input_tokens, output_tokens, latency_ms)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (
                str(record.get("task_id", "")), str(record.get("parent_task_id", "") or ""),
                str(record.get("agent_name", "")), float(record.get("score", 0) or 0),
                str(record.get("status", "success")), str(record.get("model", "") or ""),
                str(record.get("request_id", "") or ""),
                str(record.get("request_json", "") or ""), str(record.get("response_json", "") or ""),
                str(record.get("error", "") or "")[:4000],
                int(record.get("input_tokens", 0) or 0), int(record.get("output_tokens", 0) or 0),
                int(record.get("latency_ms", 0) or 0),
            ),
        )
        rid = int(cur.lastrowid)
        cur.close()
        return rid
    finally:
        conn.close()


def insert_score(
    agent_name: str, task_id: str, parent_task_id: str, score: float,
    scoring_record_id: int, mysql_config=None,
) -> Optional[int]:
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT IGNORE INTO agent_task_scores
                (scoring_record_id, task_id, parent_task_id, agent_name, score)
            VALUES (%s,%s,%s,%s,%s)
            """,
            (scoring_record_id, str(task_id), str(parent_task_id or ""), agent_name, float(score)),
        )
        if cur.rowcount == 0:
            cur.close()
            return None
        sid = int(cur.lastrowid)
        cur.close()
        return sid
    finally:
        conn.close()


def has_task_score(agent_name: str, task_id: str, mysql_config=None) -> bool:
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM agent_task_scores WHERE agent_name=%s AND task_id=%s", (agent_name, str(task_id)))
        row = cur.fetchone()
        cur.close()
        return bool(row)
    finally:
        conn.close()


def upsert_task_metrics(
    agent_name: str, task_id: str, parent_task_id: str, metrics: Dict[str, Any], mysql_config=None,
) -> None:
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO agent_task_metrics
                (agent_name, task_id, parent_task_id, input_tokens, output_tokens, total_tokens,
                 duration_ms, iteration_count, tool_calls, error_count,
                 llm_calls, state_calls, repair_count, model, status)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE
                parent_task_id=VALUES(parent_task_id), input_tokens=VALUES(input_tokens),
                output_tokens=VALUES(output_tokens), total_tokens=VALUES(total_tokens),
                duration_ms=VALUES(duration_ms), iteration_count=VALUES(iteration_count),
                tool_calls=VALUES(tool_calls), error_count=VALUES(error_count),
                llm_calls=VALUES(llm_calls), state_calls=VALUES(state_calls),
                repair_count=VALUES(repair_count), model=VALUES(model), status=VALUES(status)
            """,
            (
                agent_name, str(task_id), str(parent_task_id or ""),
                int(metrics.get("input_tokens", 0) or 0), int(metrics.get("output_tokens", 0) or 0),
                int(metrics.get("total_tokens", 0) or 0), int(metrics.get("duration_ms", 0) or 0),
                int(metrics.get("iteration_count", 0) or 0), int(metrics.get("tool_calls", 0) or 0),
                int(metrics.get("error_count", 0) or 0),
                int(metrics.get("llm_calls", 0) or 0),
                int(metrics.get("state_calls", 0) or 0),
                int(metrics.get("repair_count", 0) or 0),
                str(metrics.get("model", "") or "")[:200],
                str(metrics.get("status", "") or "")[:30],
            ),
        )
        cur.close()
    finally:
        conn.close()


# ========== 健康窗口 / 触发 ==========

def get_health_state(agent_name: str, mysql_config=None) -> Dict[str, Any]:
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute("INSERT IGNORE INTO agent_health_state (agent_name) VALUES (%s)", (agent_name,))
        cur.execute("SELECT * FROM agent_health_state WHERE agent_name=%s", (agent_name,))
        row = cur.fetchone()
        cur.close()
        return row
    finally:
        conn.close()


def update_health_state(agent_name: str, **fields) -> None:
    ensure_judge_tables()
    get_health_state(agent_name)
    if not fields:
        return
    cols = []
    vals = []
    for k, v in fields.items():
        if k in ("baseline_score_id", "low_window_streak", "last_eval_no", "cooldown_until"):
            cols.append(f"{k}=%s")
            vals.append(v)
    if not cols:
        return
    vals.append(agent_name)
    conn = _connect(_cfg())
    try:
        cur = conn.cursor()
        cur.execute(f"UPDATE agent_health_state SET {', '.join(cols)} WHERE agent_name=%s", tuple(vals))
        cur.close()
    finally:
        conn.close()


def recent_agent_scores(agent_name: str, after_id: int = 0, limit: int = 3, mysql_config=None) -> List[Dict[str, Any]]:
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT * FROM agent_task_scores
            WHERE agent_name=%s AND id > %s
            ORDER BY id DESC LIMIT %s
            """,
            (agent_name, int(after_id), int(limit)),
        )
        rows = cur.fetchall()
        cur.close()
        return rows
    finally:
        conn.close()


def enqueue_trigger(
    trigger_type: str, trigger_target: str, payload: Dict[str, Any],
    trigger_key: Optional[str] = None, mysql_config=None,
) -> Optional[int]:
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        if trigger_key:
            cur.execute("SELECT id FROM judge_triggers WHERE trigger_key=%s", (trigger_key,))
            if cur.fetchone():
                cur.close()
                return None
        cur.execute(
            """
            INSERT INTO judge_triggers (trigger_key, trigger_type, trigger_target, payload_json, status)
            VALUES (%s,%s,%s,%s,'pending')
            """,
            (trigger_key, trigger_type, trigger_target or "", _dumps(payload)),
        )
        tid = int(cur.lastrowid)
        cur.close()
        return tid
    finally:
        conn.close()


def list_pending_triggers_for_target(trigger_type: str, trigger_target: str, mysql_config=None) -> List[Dict[str, Any]]:
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT * FROM judge_triggers WHERE trigger_type=%s AND trigger_target=%s AND status IN ('pending','running') ORDER BY id",
            (trigger_type, trigger_target or ""),
        )
        rows = cur.fetchall()
        cur.close()
        for r in rows:
            r["payload"] = _loads(r.get("payload_json"), {})
        return rows
    finally:
        conn.close()


def claim_next_trigger(mysql_config=None) -> Optional[Dict[str, Any]]:
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM judge_triggers WHERE status='pending' ORDER BY id ASC LIMIT 1")
        row = cur.fetchone()
        if not row:
            cur.close()
            return None
        cur.execute("UPDATE judge_triggers SET status='running', claimed_at=NOW() WHERE id=%s AND status='pending'", (row["id"],))
        if cur.rowcount == 0:
            cur.close()
            return None
        row["status"] = "running"
        row["payload"] = _loads(row.get("payload_json"), {})
        cur.close()
        return row
    finally:
        conn.close()


def finish_trigger(trigger_id: int, status: str, eval_no: Optional[int] = None, mysql_config=None) -> None:
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            "UPDATE judge_triggers SET status=%s, eval_no=%s, finished_at=NOW() WHERE id=%s",
            (status, eval_no, int(trigger_id)),
        )
        cur.close()
    finally:
        conn.close()


def count_pending_triggers(mysql_config=None) -> int:
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) c FROM judge_triggers WHERE status IN ('pending','running')")
        row = cur.fetchone()
        cur.close()
        return int(row["c"] if row else 0)
    finally:
        conn.close()


# ========== Conductor 任务计数 / 系统状态 ==========

def get_system_state(mysql_config=None) -> Dict[str, Any]:
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute("INSERT IGNORE INTO judge_system_state (id) VALUES (1)")
        cur.execute("SELECT * FROM judge_system_state WHERE id=1")
        row = cur.fetchone()
        cur.close()
        return row
    finally:
        conn.close()


def update_system_state(mysql_config=None, **fields) -> None:
    ensure_judge_tables(mysql_config)
    get_system_state(mysql_config)
    cols, vals = [], []
    for k, v in fields.items():
        if k in ("conductor_task_count", "last_auto_batch_no"):
            cols.append(f"{k}=%s")
            vals.append(v)
    if not cols:
        return
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(f"UPDATE judge_system_state SET {', '.join(cols)} WHERE id=1", tuple(vals))
        cur.close()
    finally:
        conn.close()


def register_conductor_task_done(task_id: str, mysql_config=None) -> Optional[int]:
    """登记一个 Conductor 主任务完成；每 20 个返回 batch_no 并确保只入队一次。"""
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    inserted = False
    counter = 0
    try:
        cur = conn.cursor()
        cur.execute("INSERT IGNORE INTO judge_counted_conductor_tasks (task_id) VALUES (%s)", (str(task_id),))
        inserted = cur.rowcount > 0
        cur.execute("SELECT * FROM judge_system_state WHERE id=1")
        st = cur.fetchone() or {"conductor_task_count": 0, "last_auto_batch_no": 0}
        counter = int(st.get("conductor_task_count") or 0)
        last_batch = int(st.get("last_auto_batch_no") or 0)
        if inserted:
            counter += 1
            cur.execute("UPDATE judge_system_state SET conductor_task_count=%s WHERE id=1", (counter,))
        cur.close()
    finally:
        conn.close()
    if not inserted:
        return None
    if counter > 0 and counter % 20 == 0:
        batch_no = counter // 20
        if batch_no > last_batch:
            update_system_state(last_auto_batch_no=batch_no)
            # 取最近 20 个已计数的 conductor 任务
            conn = _connect(_cfg(mysql_config))
            try:
                cur = conn.cursor()
                cur.execute("SELECT task_id FROM judge_counted_conductor_tasks ORDER BY id DESC LIMIT 20")
                task_ids = [r["task_id"] for r in cur.fetchall()][::-1]
                cur.close()
            finally:
                conn.close()
            enqueue_trigger(
                "auto_inspection", "", {"window_task_ids": task_ids, "batch_no": batch_no},
                trigger_key=f"auto_inspection:{batch_no}", mysql_config=mysql_config,
            )
            return batch_no
    return None


def reset_agent_health_after_eval(
    agent_name: Optional[str], baseline_score_id: int, eval_no: int, cooldown_seconds: int = 300,
    mysql_config=None,
) -> None:
    if not agent_name:
        return
    ensure_judge_tables(mysql_config)
    get_health_state(agent_name, mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE agent_health_state
            SET baseline_score_id=%s, low_window_streak=0, last_eval_no=%s,
                cooldown_until=DATE_ADD(NOW(), INTERVAL %s SECOND)
            WHERE agent_name=%s
            """,
            (int(baseline_score_id or 0), int(eval_no or 0), int(cooldown_seconds or 0), agent_name),
        )
        cur.close()
    finally:
        conn.close()


# ========== 评估记录 / 优化记录 / 标记 ==========

def create_evaluation_placeholder(trigger: Dict[str, Any], mysql_config=None) -> int:
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        reason = ""
        if trigger.get("trigger_type") == "agent_unhealthy":
            reason = f"agent_unhealthy:{trigger.get('trigger_target', '')}"
        elif trigger.get("trigger_type") == "auto_inspection":
            reason = f"auto_inspection:{trigger.get('payload', {}).get('batch_no', '')}"
        cur.execute(
            """
            INSERT INTO judge_evaluations
                (trigger_type, trigger_target, trigger_reason, trigger_id, status)
            VALUES (%s,%s,%s,%s,'running')
            """,
            (trigger.get("trigger_type", ""), trigger.get("trigger_target", ""), reason,
             int(trigger.get("id") or 0)),
        )
        ev = int(cur.lastrowid)
        cur.close()
        return ev
    finally:
        conn.close()


def update_evaluation(eval_no: int, mysql_config=None, **fields) -> None:
    ensure_judge_tables(mysql_config)
    mapping = {
        "window": "window_json", "metrics": "metrics_json", "inspected": "inspected_json",
        "findings": "findings_json", "actions": "actions_json", "verification": "verification_json",
        "optimization_summary": "optimization_summary", "report_text": "report_text",
        "status": "status",
    }
    cols, vals = [], []
    for k, v in fields.items():
        col = mapping.get(k)
        if not col:
            continue
        if k in ("window", "metrics", "inspected", "findings", "actions", "verification"):
            v = _dumps(v)
        cols.append(f"{col}=%s")
        vals.append(v)
    if not cols:
        return
    cols.append("finished_at=NOW()")
    vals.append(int(eval_no))
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(f"UPDATE judge_evaluations SET {', '.join(cols)} WHERE id=%s", tuple(vals))
        cur.close()
    finally:
        conn.close()


def get_latest_evaluation(mysql_config=None) -> Optional[Dict[str, Any]]:
    evals = list_evaluations(limit=1, mysql_config=mysql_config)
    return evals[0] if evals else None


def list_evaluations(limit: int = 20, mysql_config=None) -> List[Dict[str, Any]]:
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM judge_evaluations ORDER BY id DESC LIMIT %s", (int(limit),))
        rows = cur.fetchall()
        cur.close()
        for r in rows:
            for key, col in [
                ("window", "window_json"), ("metrics", "metrics_json"), ("inspected", "inspected_json"),
                ("findings", "findings_json"), ("actions", "actions_json"), ("verification", "verification_json"),
            ]:
                r[key] = _loads(r.get(col), [] if key in ("findings", "actions") else {})
        return rows
    finally:
        conn.close()


def record_optimization(
    eval_no: int,
    action_type: str,
    target_key: str,
    before: Any,
    after: Any,
    snapshot: Any,
    verification: Any,
    status: str,
    mysql_config=None,
) -> int:
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO judge_optimizations
                (eval_no, action_type, target_key, before_json, after_json, snapshot_json, verification_json, status)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (int(eval_no or 0), action_type, target_key, _dumps(before), _dumps(after),
             _dumps(snapshot), _dumps(verification), status),
        )
        oid = int(cur.lastrowid)
        if snapshot is not None:
            cur.execute(
                "INSERT INTO judge_snapshots (optimization_id, snapshot_type, target_key, data_json) VALUES (%s,%s,%s,%s)",
                (oid, action_type, target_key, _dumps(snapshot)),
            )
        cur.close()
        return oid
    finally:
        conn.close()


def list_optimizations(limit: int = 20, target_key: Optional[str] = None, mysql_config=None) -> List[Dict[str, Any]]:
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        if target_key:
            cur.execute(
                "SELECT * FROM judge_optimizations WHERE target_key=%s ORDER BY id DESC LIMIT %s",
                (target_key, int(limit)),
            )
        else:
            cur.execute("SELECT * FROM judge_optimizations ORDER BY id DESC LIMIT %s", (int(limit),))
        rows = cur.fetchall()
        cur.close()
        for r in rows:
            r["verification"] = _loads(r.get("verification_json"), {})
        return rows
    finally:
        conn.close()


def get_optimization(opt_id: int, mysql_config=None) -> Optional[Dict[str, Any]]:
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM judge_optimizations WHERE id=%s", (int(opt_id),))
        row = cur.fetchone()
        if row:
            row["snapshot"] = _loads(row.get("snapshot_json"), None)
            row["before"] = _loads(row.get("before_json"), None)
            row["after"] = _loads(row.get("after_json"), None)
        cur.execute("SELECT * FROM judge_snapshots WHERE optimization_id=%s", (int(opt_id),))
        row_s = cur.fetchone() if row else None
        cur.close()
        if row and row_s:
            row["snapshot"] = _loads(row_s.get("data_json"), row.get("snapshot"))
            row["snapshot_id"] = row_s["id"]
        return row
    finally:
        conn.close()


def mark_optimization_rolled_back(opt_id: int, mysql_config=None) -> None:
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute("UPDATE judge_optimizations SET rolled_back=1 WHERE id=%s", (int(opt_id),))
        cur.execute("UPDATE judge_snapshots SET rolled_back=1 WHERE optimization_id=%s", (int(opt_id),))
        cur.close()
    finally:
        conn.close()


def set_system_flag(flag_key: str, value: Any, mysql_config=None) -> None:
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO system_flags (flag_key, value_json) VALUES (%s,%s)
            ON DUPLICATE KEY UPDATE value_json=VALUES(value_json), updated_at=NOW()
            """,
            (flag_key, _dumps(value)),
        )
        cur.close()
    finally:
        conn.close()


def get_system_flag(flag_key: str, mysql_config=None) -> Any:
    ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute("SELECT value_json FROM system_flags WHERE flag_key=%s", (flag_key,))
        row = cur.fetchone()
        cur.close()
        return _loads(row["value_json"], None) if row else None
    finally:
        conn.close()


def mark_judge_pending_restart(patch_id: str, paths: List[str], mysql_config=None) -> None:
    set_system_flag("judge_pending_restart", {
        "patch_id": patch_id, "paths": list(paths or []), "at": datetime.now().isoformat(),
    }, mysql_config=mysql_config)


def claim_judge_restart_marker(mysql_config=None) -> Optional[Dict[str, Any]]:
    """一次性消费 Judge 待重启标记；同 patch 不会重复触发，防止重启循环。"""
    marker = get_system_flag("judge_pending_restart", mysql_config=mysql_config)
    if not isinstance(marker, dict):
        return None
    pid = str(marker.get("patch_id") or "")
    if not pid:
        return None
    consumed = get_system_flag("judge_consumed_restart_patch", mysql_config=mysql_config) or {}
    consumed_ids = consumed.get("patch_ids") if isinstance(consumed, dict) else []
    if not isinstance(consumed_ids, list):
        consumed_ids = []
    if pid in consumed_ids:
        return None
    consumed_ids = (consumed_ids + [pid])[-50:]
    set_system_flag("judge_consumed_restart_patch", {"patch_ids": consumed_ids}, mysql_config=mysql_config)
    return marker
