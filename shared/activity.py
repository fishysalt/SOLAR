"""Conductor 全量经手信息流（最近 100 条窗口，自动清理旧记录）。"""

from __future__ import annotations

import json
import threading
from typing import Any, Dict, List, Optional

import pymysql

from shared.config import get_mysql_config

_ENSURED = set()
_LOCK = threading.Lock()
KEEP = 100


def _connect():
    cfg = get_mysql_config()
    return pymysql.connect(
        host=cfg.get("host", "localhost"), port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"), password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"), charset="utf8mb4",
        autocommit=True, cursorclass=pymysql.cursors.DictCursor,
    )


def ensure_activity_table(mysql_config=None) -> None:
    cfg = dict(mysql_config) if mysql_config else get_mysql_config()
    key = (cfg.get("host"), cfg.get("port"), cfg.get("database"))
    with _LOCK:
        if key in _ENSURED:
            return
    conn = pymysql.connect(
        host=cfg.get("host", "localhost"), port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"), password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"), charset="utf8mb4", autocommit=True,
    )
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS conductor_activity_log (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                category VARCHAR(50) NOT NULL,
                message TEXT,
                meta_json LONGTEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                KEY idx_created (created_at)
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


def log_activity(category: str, message: str, meta: Optional[Dict[str, Any]] = None) -> bool:
    try:
        ensure_activity_table()
        conn = _connect()
        try:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO conductor_activity_log (category, message, meta_json) VALUES (%s,%s,%s)",
                (str(category or "info")[:50], str(message or "")[:1500],
                 json.dumps(meta or {}, ensure_ascii=False, default=str)[:4000]),
            )
            cur.execute(
                "DELETE FROM conductor_activity_log WHERE id NOT IN "
                "(SELECT id FROM (SELECT id FROM conductor_activity_log ORDER BY id DESC LIMIT %s) t)",
                (KEEP,),
            )
            cur.close()
        finally:
            conn.close()
        return True
    except Exception as e:
        print(f"[activity] 写入失败: {e}")
        return False


def get_recent_activities(limit: int = 100) -> List[Dict[str, Any]]:
    try:
        ensure_activity_table()
        limit = max(1, min(int(limit or 100), KEEP))
        conn = _connect()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, category, message, meta_json, created_at FROM conductor_activity_log ORDER BY id DESC LIMIT %s",
                (limit,),
            )
            rows = cur.fetchall()
            cur.close()
            out = []
            for r in reversed(rows):
                try:
                    meta = json.loads(r.get("meta_json") or "{}")
                except Exception:
                    meta = {}
                out.append({
                    "id": r["id"], "category": r["category"], "message": r["message"],
                    "meta": meta, "created_at": str(r.get("created_at")),
                })
            return out
        finally:
            conn.close()
    except Exception:
        return []
