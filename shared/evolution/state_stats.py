"""全状态自动统计：选择次数、历史成功率、近期成功率；修复模式无需复杂横向对比。"""

from __future__ import annotations

import json
import threading
from typing import Any, Dict, List, Optional

import pymysql

from shared.config import get_mysql_config

_ENSURED = set()
_LOCK = threading.Lock()
RECENT_WINDOW = 20


def reset_schema_cache():
    with _LOCK:
        _ENSURED.clear()


def _cfg(mysql_config=None):
    return dict(mysql_config) if mysql_config else get_mysql_config()


def _connect(cfg):
    return pymysql.connect(
        host=cfg.get("host", "localhost"), port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"), password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"), charset="utf8mb4",
        autocommit=True, cursorclass=pymysql.cursors.DictCursor,
    )


def ensure_state_stats_table(mysql_config=None) -> None:
    cfg = _cfg(mysql_config)
    key = (cfg.get("host"), cfg.get("port"), cfg.get("database"))
    with _LOCK:
        if key in _ENSURED:
            return
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_state_stats (
                agent_name VARCHAR(50) NOT NULL,
                state_id VARCHAR(100) NOT NULL,
                total_selected BIGINT NOT NULL DEFAULT 0,
                total_finished BIGINT NOT NULL DEFAULT 0,
                total_success BIGINT NOT NULL DEFAULT 0,
                recent_json TEXT,
                last_selected_at DATETIME NULL,
                last_finished_at DATETIME NULL,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (agent_name, state_id),
                KEY idx_agent (agent_name)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.close()
    finally:
        conn.close()
    with _LOCK:
        _ENSURED.add(key)


def record_state_selected(agent_name: str, state_id: str, mysql_config=None) -> None:
    if not agent_name or not state_id:
        return
    try:
        ensure_state_stats_table(mysql_config)
        conn = _connect(_cfg(mysql_config))
        try:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO agent_state_stats (agent_name, state_id, total_selected, last_selected_at)
                VALUES (%s,%s,1,NOW())
                ON DUPLICATE KEY UPDATE total_selected=total_selected+1, last_selected_at=NOW()
                """,
                (str(agent_name), str(state_id)),
            )
            cur.close()
        finally:
            conn.close()
    except Exception:
        pass


def record_state_outcome(agent_name: str, state_id: str, success: bool, mysql_config=None) -> None:
    if not agent_name or not state_id:
        return
    try:
        ensure_state_stats_table(mysql_config)
        conn = _connect(_cfg(mysql_config))
        try:
            cur = conn.cursor()
            cur.execute(
                "INSERT IGNORE INTO agent_state_stats (agent_name, state_id) VALUES (%s,%s)",
                (str(agent_name), str(state_id)),
            )
            cur.execute(
                "SELECT recent_json FROM agent_state_stats WHERE agent_name=%s AND state_id=%s FOR UPDATE",
                (str(agent_name), str(state_id)),
            )
            row = cur.fetchone() or {}
            try:
                recent = json.loads(row.get("recent_json") or "[]")
            except Exception:
                recent = []
            if not isinstance(recent, list):
                recent = []
            recent.append(1 if success else 0)
            recent = recent[-RECENT_WINDOW:]
            cur.execute(
                """
                UPDATE agent_state_stats
                SET total_finished=total_finished+1,
                    total_success=total_success+%s,
                    recent_json=%s,
                    last_finished_at=NOW()
                WHERE agent_name=%s AND state_id=%s
                """,
                (1 if success else 0, json.dumps(recent), str(agent_name), str(state_id)),
            )
            cur.close()
        finally:
            conn.close()
    except Exception:
        pass


def get_state_stats(agent_name: Optional[str] = None, limit: int = 100, mysql_config=None) -> List[Dict[str, Any]]:
    try:
        ensure_state_stats_table(mysql_config)
        conn = _connect(_cfg(mysql_config))
        try:
            cur = conn.cursor()
            if agent_name:
                cur.execute(
                    "SELECT * FROM agent_state_stats WHERE agent_name=%s ORDER BY total_selected DESC LIMIT %s",
                    (agent_name, int(limit)),
                )
            else:
                cur.execute("SELECT * FROM agent_state_stats ORDER BY total_selected DESC LIMIT %s", (int(limit),))
            rows = cur.fetchall()
            cur.close()
            out = []
            for r in rows:
                try:
                    recent = json.loads(r.get("recent_json") or "[]")
                except Exception:
                    recent = []
                hist_fin = int(r.get("total_finished") or 0)
                hist_succ = int(r.get("total_success") or 0)
                recent_rate = (sum(recent) / len(recent)) if recent else None
                out.append({
                    "agent_name": r["agent_name"],
                    "state_id": r["state_id"],
                    "selected_count": int(r.get("total_selected") or 0),
                    "finished_count": hist_fin,
                    "success_count": hist_succ,
                    "historical_success_rate": round(hist_succ / hist_fin, 4) if hist_fin else None,
                    "recent_success_rate": round(recent_rate, 4) if recent_rate is not None else None,
                    "recent_window": len(recent),
                    "last_selected_at": str(r.get("last_selected_at") or ""),
                })
            return out
        finally:
            conn.close()
    except Exception:
        return []


def get_repair_stats(mysql_config=None) -> List[Dict[str, Any]]:
    """修复模式统计：直接汇总 Engineer 自愈状态的近期/历史成功率，不做复杂横向策略对比。"""
    rows = get_state_stats("engineer", limit=50, mysql_config=mysql_config)
    return [r for r in rows if str(r.get("state_id", "")).startswith(("heal_", "repair:"))]


def record_engineer_repair_mode(mode: str, success: bool, mysql_config=None) -> None:
    """修复过程附加统计（保留历史/近期成功率）。"""
    record_state_selected("engineer", f"repair:{mode}", mysql_config=mysql_config)
    record_state_outcome("engineer", f"repair:{mode}", success, mysql_config=mysql_config)
