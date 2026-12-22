"""Verified plan-template memory (a thin layer over the existing experience line).

Only plans that completed successfully are stored.  Retrieval is deterministic:
category match + keyword/token overlap + historical success/usage, no LLM and
no new scoring mechanism.  Templates are reference skeletons for planners, not
blindly executable commands.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional

from .models import PlanGraph

_ENSURED = set()
_LOCK = threading.Lock()


def _cfg(mysql_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    from shared.config import get_mysql_config
    return dict(mysql_config) if mysql_config else dict(get_mysql_config())


def _connect(cfg: Dict[str, Any]):
    import pymysql
    return pymysql.connect(
        host=cfg.get("host", "localhost"), port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"), password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"), charset="utf8mb4",
        autocommit=True, cursorclass=pymysql.cursors.DictCursor,
    )


def ensure_template_tables(mysql_config: Optional[Dict[str, Any]] = None) -> None:
    cfg = _cfg(mysql_config)
    key = (cfg.get("host"), cfg.get("port"), cfg.get("database"))
    with _LOCK:
        if key in _ENSURED:
            return
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_plan_templates (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                agent_name VARCHAR(60) DEFAULT '',
                root_task_id VARCHAR(160) DEFAULT '',
                instruction TEXT,
                keywords TEXT,
                categories_json TEXT,
                plan_json LONGTEXT,
                summary TEXT,
                use_count INT DEFAULT 0,
                success_count INT DEFAULT 0,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                UNIQUE KEY uk_agent_root (agent_name, root_task_id),
                KEY idx_agent (agent_name)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.close()
    finally:
        conn.close()
    with _LOCK:
        _ENSURED.add(key)


def _tokenize(text: str) -> List[str]:
    try:
        from shared.experience.store import _tokenize as _tok
        return _tok(text or "")
    except Exception:
        import re
        return [t for t in re.findall(r"[\w\u4e00-\u9fff]+", str(text or "").lower()) if len(t) > 1]


def _overlap(q_tokens: List[str], text: str) -> float:
    if not q_tokens:
        return 0.0
    doc_tokens = _tokenize(text)
    if not doc_tokens:
        return 0.0
    doc_set = set(doc_tokens)
    hits = sum(1 for t in set(q_tokens) if t in doc_set)
    return hits / max(1, len(set(q_tokens)))


def plan_to_template(plan: PlanGraph, max_chars: int = 5000) -> Dict[str, Any]:
    """Build a compact, reusable skeleton from a verified plan."""
    nodes = []
    for n in plan.nodes:
        nodes.append({
            "id": n.id, "type": n.type, "title": n.title,
            "agent": n.agent, "tool": n.tool, "operation": n.operation,
            "instruction": (n.instruction or "")[:400],
            "args_shape": {k: (v if not isinstance(v, (dict, list)) else type(v).__name__)
                           for k, v in (n.args or {}).items()},
            "depends_on": list(n.depends_on),
            "resources": list(n.resources),
            "run_on_failure": bool(n.run_on_failure),
        })
    tpl = {
        "description": plan.description,
        "nodes": nodes,
        "final_node": plan.final_node,
        "version": plan.version,
    }
    raw = json.dumps(tpl, ensure_ascii=False, default=str)
    if len(raw) > max_chars:
        tpl["nodes"] = tpl["nodes"][:30]
        tpl["truncated"] = True
    return tpl


def save_successful_plan(agent_name: str, task: Any, plan: PlanGraph,
                         success: bool = True,
                         mysql_config: Optional[Dict[str, Any]] = None) -> Optional[int]:
    """Persist a verified successful plan as a template (idempotent by task id)."""
    if not success or not isinstance(plan, PlanGraph):
        return None
    try:
        ensure_template_tables(mysql_config)
        cfg = _cfg(mysql_config)
        instruction = str(getattr(task, "instruction", "") or "")
        cats: List[str] = []
        try:
            from shared.experience.store import match_categories
            cats = match_categories(agent_name, instruction, mysql_config=mysql_config)
        except Exception:
            cats = []
        tpl = plan_to_template(plan)
        summary = str(tpl.get("description") or instruction)[:500]
        root = str(getattr(task, "root_task_id", "") or getattr(task, "task_id", "") or plan.root_task_id)
        conn = _connect(cfg)
        try:
            cur = conn.cursor()
            cur.execute(
                """INSERT INTO agent_plan_templates
                   (agent_name, root_task_id, instruction, keywords, categories_json,
                    plan_json, summary, use_count, success_count)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,0,1)
                   ON DUPLICATE KEY UPDATE plan_json=VALUES(plan_json), summary=VALUES(summary),
                   categories_json=VALUES(categories_json), keywords=VALUES(keywords),
                   success_count=success_count+1, updated_at=NOW()""",
                (agent_name, root, instruction[:4000], " ".join(_tokenize(instruction)[:60]),
                 json.dumps(cats, ensure_ascii=False), json.dumps(tpl, ensure_ascii=False, default=str), summary),
            )
            cur.close()
        finally:
            conn.close()
        return 1
    except Exception:
        return None


def retrieve_plan_templates(agent_name: str, instruction: str,
                            limit: int = 3,
                            mysql_config: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Return relevant verified plan templates as reference skeletons."""
    try:
        ensure_template_tables(mysql_config)
        cfg = _cfg(mysql_config)
        q_tokens = _tokenize(instruction)
        cats: List[str] = []
        try:
            from shared.experience.store import match_categories
            cats = match_categories(agent_name, instruction, mysql_config=mysql_config)
        except Exception:
            cats = []
        conn = _connect(cfg)
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, agent_name, root_task_id, instruction, keywords, categories_json, "
                "plan_json, summary, use_count, success_count, created_at "
                "FROM agent_plan_templates WHERE agent_name=%s ORDER BY id DESC LIMIT 150",
                (agent_name,),
            )
            rows = cur.fetchall() or []
            cur.close()
        finally:
            conn.close()
        scored = []
        for r in rows:
            try:
                rc = set(json.loads(r.get("categories_json") or "[]"))
            except Exception:
                rc = set()
            cat_hit = len(set(cats) & rc) / max(1, len(set(cats))) if cats else 0.0
            overlap = _overlap(q_tokens, f"{r.get('instruction') or ''} {r.get('keywords') or ''} {r.get('summary') or ''}")
            score = 0.55 * overlap + 0.35 * cat_hit + 0.1 * min(1.0, float(r.get("success_count") or 0) / 3.0)
            if score <= 0.05:
                continue
            try:
                plan = json.loads(r.get("plan_json") or "{}")
            except Exception:
                continue
            if not isinstance(plan, dict):
                continue
            scored.append((score, r, plan))
        scored.sort(key=lambda x: (-x[0], -int(x[1].get("id") or 0)))
        return [
            {"id": r["id"], "root_task_id": r.get("root_task_id"), "score": round(s, 3),
             "summary": r.get("summary"), "plan": plan}
            for s, r, plan in scored[:max(1, limit)]
        ]
    except Exception:
        return []
