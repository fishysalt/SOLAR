"""用户反馈闭环：把任务满意度写入数据库，并可作为经验/错误信号回流。"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import pymysql

from shared.config import get_mysql_config


def _connect(mysql_config: Optional[Dict[str, Any]] = None):
    cfg = mysql_config or get_mysql_config()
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


def ensure_feedback_table(mysql_config: Optional[Dict[str, Any]] = None) -> None:
    conn = _connect(mysql_config)
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS solar_evolution_feedback (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                task_id VARCHAR(80) NOT NULL,
                agent VARCHAR(50) DEFAULT '',
                user_id VARCHAR(64) DEFAULT '',
                rating VARCHAR(20) NOT NULL,
                comment TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                INDEX idx_task (task_id),
                INDEX idx_agent (agent)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.close()
    finally:
        conn.close()


def record_feedback(
    task_id: str,
    rating: str,
    comment: str = "",
    *,
    agent: str = "",
    user_id: str = "",
    instruction: str = "",
    mysql_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """保存用户反馈；负反馈同时写入目标 Agent 的自进化经验（若提供 agent）。"""
    ensure_feedback_table(mysql_config)
    rating_norm = str(rating).strip().lower()
    negative = rating_norm in ("unsatisfied", "bad", "fail", "failed", "不满意", "差", "重试", "retry", "1")
    conn = _connect(mysql_config)
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO solar_evolution_feedback (task_id, agent, user_id, rating, comment) VALUES (%s,%s,%s,%s,%s)",
            (task_id, agent, user_id, rating_norm, comment or ""),
        )
        fid = cur.lastrowid
        cur.close()
    finally:
        conn.close()
    lesson_id = None
    if negative and agent and agent != "engineer":
        try:
            from evolution.experience import save_lesson
            from shared.text_match import tokenize

            lesson = f"用户对任务 {task_id} 的结果不满意：{comment or '无补充说明'}。请避免重复同样的问题，必要时先确认需求或调用工具核实。"
            lesson_id = save_lesson(
                target_agent=agent,
                instruction_hint=instruction or task_id,
                lesson=lesson,
                error_id=f"feedback_{fid}",
                keywords=tokenize(f"{instruction} {comment}")[:60],
                mysql_config=mysql_config,
            )
        except Exception:
            lesson_id = None
    return {"status": "ok", "feedback_id": fid, "negative": negative, "lesson_id": lesson_id}


def list_feedback(limit: int = 100, mysql_config: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    try:
        ensure_feedback_table(mysql_config)
        conn = _connect(mysql_config)
        try:
            cur = conn.cursor()
            cur.execute("SELECT * FROM solar_evolution_feedback ORDER BY id DESC LIMIT %s", (int(limit),))
            rows = cur.fetchall()
            cur.close()
            return rows
        finally:
            conn.close()
    except Exception:
        return []
