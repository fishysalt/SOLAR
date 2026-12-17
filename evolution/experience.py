"""自进化经验（课程/治疗记录/修复审计）与 Agent RAG 经验检索。"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, List, Optional

import pymysql

from shared.config import get_mysql_config
from shared.text_match import overlap_score, tokenize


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


def ensure_evolution_tables(mysql_config: Optional[Dict[str, Any]] = None) -> None:
    conn = _connect(mysql_config)
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS solar_evolution_lessons (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                target_agent VARCHAR(50) NOT NULL,
                error_id VARCHAR(64) DEFAULT '',
                fingerprint VARCHAR(64) DEFAULT '',
                instruction_hint VARCHAR(500) DEFAULT '',
                keywords TEXT,
                lesson TEXT NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                INDEX idx_agent (target_agent),
                INDEX idx_fp (fingerprint)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS solar_evolution_repairs (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                error_id VARCHAR(64) NOT NULL,
                fingerprint VARCHAR(64) DEFAULT '',
                agent VARCHAR(50) DEFAULT '',
                original_task TEXT,
                diagnosis TEXT,
                actions JSON,
                verification JSON,
                status VARCHAR(40) DEFAULT 'pending',
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                UNIQUE KEY uk_error_id (error_id),
                INDEX idx_agent (agent),
                INDEX idx_status (status)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.close()
    finally:
        conn.close()


def save_lesson(
    target_agent: str,
    instruction_hint: str,
    lesson: str,
    *,
    error_id: str = "",
    fingerprint: str = "",
    keywords: Optional[List[str]] = None,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> int:
    ensure_evolution_tables(mysql_config)
    kws = keywords or tokenize(f"{instruction_hint} {lesson}")
    conn = _connect(mysql_config)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO solar_evolution_lessons
                (target_agent, error_id, fingerprint, instruction_hint, keywords, lesson)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (
                target_agent,
                error_id,
                fingerprint,
                str(instruction_hint)[:500],
                json.dumps(kws[:80], ensure_ascii=False),
                str(lesson),
            ),
        )
        lesson_id = cur.lastrowid
        cur.close()
        return int(lesson_id)
    finally:
        conn.close()


def get_lessons(
    target_agent: str,
    instruction: str,
    limit: int = 3,
    mysql_config: Optional[Dict[str, Any]] = None,
    min_score: float = 0.08,
) -> List[Dict[str, Any]]:
    try:
        ensure_evolution_tables(mysql_config)
        conn = _connect(mysql_config)
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT id, error_id, instruction_hint, keywords, lesson, created_at
                FROM solar_evolution_lessons
                WHERE target_agent = %s
                ORDER BY id DESC LIMIT 200
                """,
                (target_agent,),
            )
            rows = cur.fetchall()
            cur.close()
        finally:
            conn.close()
    except Exception:
        return []

    q_tokens = tokenize(instruction)
    scored = []
    for r in rows:
        try:
            kws = json.loads(r.get("keywords") or "[]")
        except Exception:
            kws = []
        doc_tokens = list(kws) + tokenize(f"{r.get('instruction_hint','')} {r.get('lesson','')}")
        score = overlap_score(q_tokens, doc_tokens)
        if score >= min_score:
            r["score"] = round(score, 3)
            scored.append(r)
    scored.sort(key=lambda x: (-x["score"], -int(x["id"])))
    return scored[:limit]


def format_lessons_block(lessons: List[Dict[str, Any]]) -> str:
    if not lessons:
        return ""
    lines = ["【历史自进化经验（来自此前失败修复，请优先参考）】"]
    for i, l in enumerate(lessons, 1):
        lines.append(f"{i}. {l.get('lesson', '')}")
    return "\n".join(lines)


def save_repair_record(
    error_id: str,
    *,
    fingerprint: str = "",
    agent: str = "",
    original_task: str = "",
    diagnosis: str = "",
    actions: Optional[List[Dict[str, Any]]] = None,
    verification: Optional[Dict[str, Any]] = None,
    status: str = "pending",
    mysql_config: Optional[Dict[str, Any]] = None,
) -> None:
    ensure_evolution_tables(mysql_config)
    conn = _connect(mysql_config)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO solar_evolution_repairs
                (error_id, fingerprint, agent, original_task, diagnosis, actions, verification, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                diagnosis=VALUES(diagnosis), actions=VALUES(actions),
                verification=VALUES(verification), status=VALUES(status), updated_at=NOW()
            """,
            (
                error_id,
                fingerprint,
                agent,
                str(original_task)[:2000],
                diagnosis,
                json.dumps(actions or [], ensure_ascii=False),
                json.dumps(verification or {}, ensure_ascii=False),
                status,
            ),
        )
        cur.close()
    finally:
        conn.close()


def list_repairs(mysql_config: Optional[Dict[str, Any]] = None, limit: int = 100) -> List[Dict[str, Any]]:
    try:
        ensure_evolution_tables(mysql_config)
        conn = _connect(mysql_config)
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT * FROM solar_evolution_repairs ORDER BY id DESC LIMIT %s",
                (int(limit),),
            )
            rows = cur.fetchall()
            cur.close()
            return rows
        finally:
            conn.close()
    except Exception:
        return []


def search_agent_rag(
    rag_manager: Any,
    agent_name: str,
    instruction: str,
    limit: int = 5,
    per_category: int = 40,
) -> List[Dict[str, Any]]:
    """跨分类检索 Agent 的 MySQL RAG 经验（按相关性+成功优先排序）。"""
    try:
        categories = rag_manager.get_all_categories(agent_name)
    except Exception:
        return []
    q_tokens = tokenize(instruction)
    candidates: List[Dict[str, Any]] = []
    conn = None
    try:
        conn = rag_manager._get_mysql_connection()
        cur = conn.cursor(pymysql.cursors.DictCursor)
        for cat in categories:
            table = rag_manager._get_table_name(agent_name, cat.category)
            if not re.match(r"^[A-Za-z0-9_]+$", table):
                continue
            try:
                cur.execute(
                    f"SELECT task_id, instruction, summary, state_path, result_preview, success, created_at "
                    f"FROM `{table}` ORDER BY created_at DESC LIMIT %s",
                    (per_category,),
                )
                rows = cur.fetchall()
            except Exception:
                continue
            for r in rows:
                doc = f"{r.get('instruction','')} {r.get('summary','')} {r.get('result_preview','')}"
                score = overlap_score(q_tokens, tokenize(doc))
                if score > 0:
                    r["category"] = cat.category
                    r["score"] = score + (0.15 if r.get("success") else 0.0)
                    candidates.append(r)
        cur.close()
    except Exception:
        return []
    finally:
        if conn:
            conn.close()
    candidates.sort(key=lambda x: -x["score"])
    return candidates[:limit]
