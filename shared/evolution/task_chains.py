"""任务链经验：零 LLM 从已有任务/工具事件/评分构建，多类别任务优先检索。

数据来源：
- Conductor task.tool_events 的 call_agent 序列（agent / 指令 / 结果 / 类别）
- 自愈案件（错误类型/结果）、任务评分、子任务 token 指标
"""

from __future__ import annotations

import json
import math
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import pymysql

from shared.config import get_mysql_config
from shared.experience.store import _tokenize, _overlap

_ENSURED = set()
_LOCK = threading.Lock()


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


def ensure_task_chain_tables(mysql_config=None) -> None:
    cfg = _cfg(mysql_config)
    key = (cfg.get("host"), cfg.get("port"), cfg.get("database"))
    with _LOCK:
        if key in _ENSURED:
            return
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_task_chains (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                parent_task_id VARCHAR(120) NOT NULL,
                agent_name VARCHAR(50) DEFAULT 'conductor',
                categories_json TEXT,
                agents_json TEXT,
                steps_json LONGTEXT,
                keywords TEXT,
                summary TEXT,
                success TINYINT(1) DEFAULT 0,
                score FLOAT NULL,
                total_tokens INT DEFAULT 0,
                duration_ms INT DEFAULT 0,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                UNIQUE KEY uk_parent_task (parent_task_id),
                KEY idx_success (success, id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_task_chain_usage (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                chain_id BIGINT NOT NULL,
                consumer_task_id VARCHAR(120) NOT NULL,
                matched_categories_json TEXT,
                injected_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                outcome TINYINT DEFAULT NULL,
                finished_at DATETIME DEFAULT NULL,
                KEY idx_chain (chain_id),
                KEY idx_consumer (consumer_task_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.close()
    finally:
        conn.close()
    with _LOCK:
        _ENSURED.add(key)


def _json_loads(v, default):
    try:
        if isinstance(v, (list, dict)):
            return v
        return json.loads(v) if v else default
    except Exception:
        return default


def _trim(s: Any, n: int) -> str:
    t = str(s or "")
    return t if len(t) <= n else t[:n] + "..."


def build_task_chain(task: Any, success: Optional[bool] = None, mysql_config=None) -> Optional[int]:
    """从 Conductor 任务的 call_agent 事件构建精简任务链（无 LLM 调用）。"""
    ensure_task_chain_tables(mysql_config)
    parent_id = str(getattr(task, "task_id", "") or "")
    if not parent_id:
        return None
    events = list(getattr(task, "tool_events", None) or [])
    steps: List[Dict[str, Any]] = []
    cats_order: List[str] = []
    agents_order: List[str] = []
    for ev in events[-12:]:
        if not isinstance(ev, dict):
            continue
        tool = str(ev.get("tool") or "")
        if not tool.startswith("call_agent:"):
            continue
        agent = tool.split(":", 1)[1] or "unknown"
        args = ev.get("args") if isinstance(ev.get("args"), dict) else {}
        ev_cats = ev.get("categories") or []
        if isinstance(ev_cats, str):
            ev_cats = [ev_cats]
        ev_cats = [str(c) for c in ev_cats if c]
        step = {
            "agent": agent,
            "categories": ev_cats[:4],
            "instruction": _trim(args.get("instruction") or args.get("prompt") or "", 160),
            "result": _trim(ev.get("result") or ev.get("error") or "", 110),
            "success": bool(ev.get("success", True)),
            "elapsed": float(ev.get("elapsed") or 0.0),
        }
        steps.append(step)
        if agent not in agents_order:
            agents_order.append(agent)
        for c in ev_cats:
            if c not in cats_order:
                cats_order.append(c)
    if not steps:
        return None
    is_success = bool(success) if success is not None else all(s["success"] for s in steps)
    # 子任务指标与修复情况（只为精简链路服务）
    cfg = _cfg(mysql_config)
    child_tokens = 0
    repair_count = 0
    try:
        conn = _connect(cfg)
        try:
            cur = conn.cursor()
            like = f"{parent_id}_ca_%"
            cur.execute("SELECT COALESCE(SUM(total_tokens),0) t FROM agent_task_metrics WHERE task_id LIKE %s", (like,))
            row = cur.fetchone()
            child_tokens = int((row or {}).get("t") or 0)
            try:
                cur.execute("SELECT COUNT(*) c FROM selfheal_cases WHERE task_id LIKE %s", (like,))
                repair_count = int((cur.fetchone() or {}).get("c") or 0)
            except Exception:
                repair_count = 0
            cur.close()
        finally:
            conn.close()
    except Exception:
        pass
    try:
        from shared.judge.metrics import collect_task_metrics
        own_tokens = int(collect_task_metrics(task, "conductor").get("total_tokens", 0) or 0)
    except Exception:
        usage = getattr(task, "token_usage", None) or {}
        own_tokens = int(usage.get("input_tokens", 0) or 0) + int(usage.get("output_tokens", 0) or 0) if isinstance(usage, dict) else 0
    duration_ms = 0
    try:
        created = getattr(task, "created_at", None)
        completed = getattr(task, "completed_at", None) or datetime.now()
        if isinstance(created, datetime):
            duration_ms = max(0, int((completed - created).total_seconds() * 1000))
    except Exception:
        pass
    summary_parts = []
    for i, s in enumerate(steps, 1):
        cat = ",".join(s["categories"][:2])
        summary_parts.append(f"{i}.{s['agent']}[{cat}]:{s['instruction'][:60]} -> {'成功' if s['success'] else '失败'}")
    summary = "；".join(summary_parts)[:900]
    if repair_count:
        summary += f"；修复次数={repair_count}"
    keywords_src = f"{getattr(task, 'instruction', '')} " + " ".join(s["instruction"] for s in steps)
    keywords = " ".join(_tokenize(keywords_src)[:40])
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO agent_task_chains
                (parent_task_id, agent_name, categories_json, agents_json, steps_json,
                 keywords, summary, success, total_tokens, duration_ms)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE
                categories_json=VALUES(categories_json), agents_json=VALUES(agents_json),
                steps_json=VALUES(steps_json), keywords=VALUES(keywords), summary=VALUES(summary),
                success=VALUES(success), total_tokens=VALUES(total_tokens), duration_ms=VALUES(duration_ms),
                updated_at=NOW()
            """,
            (
                parent_id, "conductor",
                json.dumps(cats_order, ensure_ascii=False),
                json.dumps(agents_order, ensure_ascii=False),
                json.dumps(steps, ensure_ascii=False),
                keywords, summary, 1 if is_success else 0,
                own_tokens + child_tokens, duration_ms,
            ),
        )
        cur.execute("SELECT id FROM agent_task_chains WHERE parent_task_id=%s", (parent_id,))
        row = cur.fetchone()
        cid = int(row["id"]) if row else None
        cur.close()
        return cid
    finally:
        conn.close()


def on_task_scored(agent_name: str, task_id: str, score: float, mysql_config=None) -> None:
    """评分落库后回填 Conductor 主任务链的评分。"""
    if agent_name != "conductor" or not task_id:
        return
    try:
        ensure_task_chain_tables(mysql_config)
        conn = _connect(_cfg(mysql_config))
        try:
            cur = conn.cursor()
            cur.execute("UPDATE agent_task_chains SET score=%s WHERE parent_task_id=%s", (float(score), str(task_id)))
            cur.close()
        finally:
            conn.close()
    except Exception:
        pass


def _chain_recent_help(conn, chain_id: int) -> Tuple[float, int]:
    cur = conn.cursor()
    cur.execute(
        "SELECT outcome FROM agent_task_chain_usage WHERE chain_id=%s AND outcome IS NOT NULL ORDER BY id DESC LIMIT 10",
        (int(chain_id),),
    )
    rows = [int(r["outcome"]) for r in cur.fetchall()]
    cur.close()
    if not rows:
        return 0.5, 0
    return (sum(rows) + 1.0) / (len(rows) + 2.0), len(rows)


def retrieve_task_chain_context(
    agent_name: str,
    instruction: str,
    matched_categories: List[str],
    segment_id: str,
    *,
    max_chains: int = 1,
    max_chars: int = 900,
    mysql_config=None,
) -> Tuple[str, List[int]]:
    """多类别任务优先检索同类别序列的高价值任务链；记录链使用情况。"""
    if agent_name != "conductor" or not matched_categories or len(matched_categories) < 2:
        return "", []
    ensure_task_chain_tables(mysql_config)
    cfg = _cfg(mysql_config)
    mc = set(matched_categories)
    q_tokens = _tokenize(instruction)
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM agent_task_chains ORDER BY id DESC LIMIT 200")
        rows = cur.fetchall()
        now = datetime.now()
        scored = []
        for r in rows:
            chain_cats = set(_json_loads(r.get("categories_json"), []))
            inter = mc & chain_cats
            if len(inter) < 2:
                continue
            # 类别序列需覆盖足够比例，避免把完全不同的链路当同类
            if len(inter) / max(1, len(mc)) < 0.5 or len(inter) / max(1, len(chain_cats)) < 0.5:
                continue
            text_for_sim = f"{r.get('keywords') or ''} {r.get('summary') or ''}"
            kw_rel = _overlap(q_tokens, text_for_sim)
            cat_rel = len(inter) / max(1, len(mc | chain_cats))
            help_score, _ = _chain_recent_help(conn, int(r["id"]))
            outcome = 1.0 if int(r.get("success") or 0) else 0.35
            judge_score = (float(r.get("score") or 0) / 100.0) if r.get("score") is not None else outcome
            created = r.get("created_at")
            age_days = max(0.0, (now - created).total_seconds() / 86400.0) if isinstance(created, datetime) else 0.0
            recency = math.exp(-age_days / 45.0)
            score = 0.35 * cat_rel + 0.20 * kw_rel + 0.20 * judge_score + 0.15 * help_score + 0.10 * recency
            scored.append((score, r))
        scored.sort(key=lambda x: (-x[0], -int(x[1]["id"])))
        blocks = []
        chosen: List[int] = []
        total = 0
        for score, r in scored[:max(2, max_chains)]:
            if len(chosen) >= max_chains:
                break
            try:
                steps = _json_loads(r.get("steps_json"), [])
            except Exception:
                steps = []
            lines = [f"[任务链][类别序列: {' → '.join(_json_loads(r.get('categories_json'), []))}]"]
            for i, s in enumerate((steps or [])[:5], 1):
                if not isinstance(s, dict):
                    continue
                lines.append(
                    f"  {i}. {s.get('agent')}[{','.join(s.get('categories') or [])}] "
                    f"{str(s.get('instruction') or '')[:80]} -> {str(s.get('result') or '')[:50]}"
                )
            lines.append(f"  结果: {'成功' if int(r.get('success') or 0) else '失败'}"
                         + (f" | 评分={float(r.get('score')):.1f}" if r.get("score") is not None else ""))
            block = "\n".join(lines)[:max_chars]
            if total + len(block) > max_chars and blocks:
                break
            blocks.append(block)
            chosen.append(int(r["id"]))
            total += len(block)
        if not blocks:
            return "", []
        header = "【历史任务链参考（优先于分类经验，已精简）】"
        for cid in chosen:
            cur.execute(
                "INSERT INTO agent_task_chain_usage (chain_id, consumer_task_id, matched_categories_json) VALUES (%s,%s,%s)",
                (cid, str(segment_id), json.dumps(list(matched_categories), ensure_ascii=False)),
            )
        cur.close()
        return header + "\n" + "\n".join(blocks), chosen
    finally:
        conn.close()


def finalize_task_chain_usage(agent_name: str, task_id: str, success: bool, mysql_config=None) -> int:
    if agent_name != "conductor" or not task_id:
        return 0
    try:
        ensure_task_chain_tables(mysql_config)
        conn = _connect(_cfg(mysql_config))
        try:
            cur = conn.cursor()
            cur.execute(
                "UPDATE agent_task_chain_usage SET outcome=%s, finished_at=NOW() "
                "WHERE consumer_task_id=%s AND outcome IS NULL",
                (1 if success else 0, str(task_id)),
            )
            n = int(cur.rowcount or 0)
            cur.close()
            return n
        finally:
            conn.close()
    except Exception:
        return 0


def get_chain(parent_task_id: str, mysql_config=None) -> Optional[Dict[str, Any]]:
    ensure_task_chain_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM agent_task_chains WHERE parent_task_id=%s", (parent_task_id,))
        row = cur.fetchone()
        cur.close()
        if row:
            for k, col in (("categories", "categories_json"), ("agents", "agents_json"), ("steps", "steps_json")):
                row[k] = _json_loads(row.get(col), [])
        return row
    finally:
        conn.close()
