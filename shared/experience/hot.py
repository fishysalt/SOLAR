"""跨 Agent 热门 RAG 经验条目（带统一价值分数），供前端展示。"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Dict, List, Optional

from . import store
from shared.agent_catalog import agent_names


def _tool_names(events_json: Any) -> List[str]:
    names: List[str] = []
    try:
        rows = json.loads(events_json) if isinstance(events_json, str) else (events_json or [])
        if isinstance(rows, list):
            for ev in rows:
                if isinstance(ev, dict):
                    n = str(ev.get("tool") or ev.get("tool_name") or "").strip()
                    if n and n not in names:
                        names.append(n)
    except Exception:
        pass
    return names[:6]


def get_hot_experiences(
    limit: int = 12,
    agents: Optional[List[str]] = None,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """按战绩帮助率 + 时效 + 吸收权重（不含查询相关性）计算价值分并排序。"""
    limit = max(1, min(50, int(limit or 12)))
    known = agent_names(include_judge=False, mysql_config=mysql_config)
    chosen = [a for a in (agents or known) if a in known]
    out: List[Dict[str, Any]] = []
    for agent in chosen:
        try:
            store.ensure_agent_experience_schema(agent, mysql_config)
            tables = store._tables(agent)
            conn = store._connect(store._cfg(agent, mysql_config))
            try:
                cur = conn.cursor()
                cur.execute(
                    f"SELECT id, category, instruction, events_json, success, elapsed, "
                    f"hint_text, is_hint, absorption_credit, fused_help_rate, fused_at, created_at "
                    f"FROM `{tables['experiences']}` ORDER BY id DESC LIMIT 200"
                )
                rows = cur.fetchall()
                cur.close()
                ids = [int(r["id"]) for r in rows]
                usage_map = store.load_usage_rows(conn, tables["usage"], ids)
            finally:
                conn.close()
            now = datetime.now()
            for row in rows:
                eid = int(row["id"])
                usages = usage_map.get(eid, [])
                vals = store.compute_experience_value(
                    row, usages, q_tokens=None, now=now, include_relevance=False
                )
                text = str(row.get("hint_text") or row.get("instruction") or "").strip()
                if not text:
                    text = f"[{row.get('category') or 'general'}] 经验条目"
                out.append({
                    "agent": agent,
                    "id": eid,
                    "category": row.get("category") or "general",
                    "title": text[:300],
                    "preview": text[:300],
                    "is_hint": bool(row.get("is_hint")),
                    "score": round(float(vals["value"]), 4),
                    "raw_score": round(float(vals["raw_value"]), 4),
                    "help_score": round(float(vals["help_score"]), 4),
                    "recency": round(float(vals["recency"]), 4),
                    "absorption_credit": round(float(vals["credit"]), 4),
                    "success": bool(row.get("success")),
                    "success_weight": round(float(vals["succ_weight"]), 3),
                    "total_weight": round(float(vals["total_weight"]), 3),
                    "usage_count": len(usages),
                    "elapsed": float(row.get("elapsed") or 0.0),
                    "tools": _tool_names(row.get("events_json")),
                    "created_at": str(row.get("created_at") or ""),
                })
        except Exception:
            continue
    out.sort(key=lambda x: (-float(x.get("score") or 0.0), str(x.get("created_at") or "")), reverse=False)
    return out[:limit]
