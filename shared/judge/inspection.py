"""Judge 检查能力：聚合指标/错误路径/工具/状态/架构/记忆候选（只读、控量）。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import pymysql

from shared.config import ROOT, get_mysql_config
from . import store


def _cfg(mysql_config=None):
    return dict(mysql_config) if mysql_config else get_mysql_config()


def _connect(cfg):
    return pymysql.connect(
        host=cfg.get("host", "localhost"), port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"), password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"), charset="utf8mb4",
        autocommit=True, cursorclass=pymysql.cursors.DictCursor,
    )


def _trim_text(s: Any, n: int) -> str:
    t = str(s or "")
    return t if len(t) <= n else t[:n] + "...(截断)"


def metrics_summary(agent_name: Optional[str] = None, limit: int = 30, mysql_config=None) -> Dict[str, Any]:
    store.ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        sql = "SELECT * FROM agent_task_metrics WHERE 1=1"
        params = []
        if agent_name:
            sql += " AND agent_name=%s"
            params.append(agent_name)
        sql += " ORDER BY id DESC LIMIT %s"
        params.append(int(limit))
        cur.execute(sql, tuple(params))
        rows = cur.fetchall()
        sql = "SELECT * FROM agent_task_scores WHERE 1=1"
        params = []
        if agent_name:
            sql += " AND agent_name=%s"
            params.append(agent_name)
        sql += " ORDER BY id DESC LIMIT %s"
        params.append(int(limit))
        cur.execute(sql, tuple(params))
        scores = cur.fetchall()
        cur.close()
    finally:
        conn.close()
    by_agent: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        a = r["agent_name"]
        bucket = by_agent.setdefault(a, {"tasks": 0, "total_tokens": 0, "duration_ms": 0, "tool_calls": 0, "iterations": 0, "errors": 0})
        bucket["tasks"] += 1
        bucket["total_tokens"] += int(r.get("total_tokens") or 0)
        bucket["duration_ms"] += int(r.get("duration_ms") or 0)
        bucket["tool_calls"] += int(r.get("tool_calls") or 0)
        bucket["iterations"] += int(r.get("iteration_count") or 0)
        bucket["errors"] += int(r.get("error_count") or 0)
    summary = {}
    for a, b in by_agent.items():
        n = max(1, b["tasks"])
        summary[a] = {
            "tasks": b["tasks"],
            "avg_tokens_per_task": round(b["total_tokens"] / n, 2),
            "avg_duration_ms": round(b["duration_ms"] / n, 2),
            "avg_tool_calls": round(b["tool_calls"] / n, 2),
            "avg_iterations": round(b["iterations"] / n, 2),
            "total_errors": b["errors"],
        }
    score_summary = {}
    score_groups: Dict[str, List[float]] = {}
    for s in scores:
        score_groups.setdefault(s["agent_name"], []).append(float(s.get("score") or 0))
    for a, arr in score_groups.items():
        score_summary[a] = {
            "count": len(arr),
            "avg_score": round(sum(arr) / len(arr), 2),
            "recent_scores": arr[:10],
            "low_count": sum(1 for x in arr if x < 60),
        }
    return {"metrics": summary, "scores": score_summary}


def _scoring_errors(limit: int = 10, mysql_config=None) -> List[Dict[str, Any]]:
    store.ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, task_id, agent_name, status, error, latency_ms, input_tokens, created_at "
            "FROM task_scoring_records WHERE status='error' ORDER BY id DESC LIMIT %s", (int(limit),),
        )
        rows = cur.fetchall()
        cur.close()
        return [{
            "id": r["id"], "task_id": r["task_id"], "agent_name": r["agent_name"],
            "error": _trim_text(r.get("error"), 400), "created_at": str(r.get("created_at")),
        } for r in rows]
    finally:
        conn.close()


def _agent_errors(agent_name: Optional[str] = None, window_ids: Optional[List[str]] = None, limit: int = 12, mysql_config=None) -> Dict[str, Any]:
    store.ensure_judge_tables(mysql_config)
    try:
        from shared.selfheal import store as heal_store
        heal_store.ensure_selfheal_tables(mysql_config)
    except Exception:
        pass
    conn = _connect(_cfg(mysql_config))
    result = {"experiences": [], "cases": []}
    try:
        cur = conn.cursor()
        if agent_name:
            cur.execute(
                "SELECT id, task_id, repair_id, source_agent, error_type, attempt_no, state_path, outcome, context_json, created_at "
                "FROM selfheal_experiences WHERE source_agent=%s ORDER BY id DESC LIMIT %s",
                (agent_name, int(limit)),
            )
        elif window_ids:
            ph = ",".join(["%s"] * len(window_ids))
            like_clauses = " OR ".join(["task_id LIKE %s"] * len(window_ids))
            params = list(window_ids) + [f"{x}_ca_%" for x in window_ids] + [int(limit)]
            cur.execute(
                f"SELECT id, task_id, repair_id, source_agent, error_type, attempt_no, state_path, outcome, context_json, created_at "
                f"FROM selfheal_experiences WHERE task_id IN ({ph}) OR {like_clauses} ORDER BY id DESC LIMIT %s",
                tuple(params),
            )
        else:
            cur.execute(
                "SELECT id, task_id, repair_id, source_agent, error_type, attempt_no, state_path, outcome, context_json, created_at "
                "FROM selfheal_experiences ORDER BY id DESC LIMIT %s", (int(limit),),
            )
        for r in cur.fetchall():
            result["experiences"].append({
                "id": r["id"], "task_id": r["task_id"], "repair_id": r["repair_id"],
                "source_agent": r["source_agent"], "error_type": r["error_type"],
                "attempt_no": r["attempt_no"], "state_path": r["state_path"], "outcome": r["outcome"],
                "context": _trim_text(r.get("context_json"), 700), "created_at": str(r.get("created_at")),
            })
        if agent_name:
            cur.execute(
                "SELECT repair_id, task_id, source_agent, error_type, status, attempt_count, final_error, error_chain_json, created_at "
                "FROM selfheal_cases WHERE source_agent=%s ORDER BY id DESC LIMIT %s",
                (agent_name, min(8, int(limit))),
            )
        elif window_ids:
            ph = ",".join(["%s"] * len(window_ids))
            params = list(window_ids) + [min(8, int(limit))]
            cur.execute(
                f"SELECT repair_id, task_id, source_agent, error_type, status, attempt_count, final_error, error_chain_json, created_at "
                f"FROM selfheal_cases WHERE task_id IN ({ph}) ORDER BY id DESC LIMIT %s",
                tuple(params),
            )
        else:
            cur.execute(
                "SELECT repair_id, task_id, source_agent, error_type, status, attempt_count, final_error, error_chain_json, created_at "
                "FROM selfheal_cases ORDER BY id DESC LIMIT %s", (min(8, int(limit)),),
            )
        for c in cur.fetchall():
            result["cases"].append({
                "repair_id": c["repair_id"], "task_id": c["task_id"], "source_agent": c["source_agent"],
                "error_type": c["error_type"], "status": c["status"], "attempts": c["attempt_count"],
                "final_error": _trim_text(c.get("final_error"), 500),
                "error_chain": _trim_text(c.get("error_chain_json"), 1000),
                "created_at": str(c.get("created_at")),
            })
        cur.close()
    finally:
        conn.close()
    return result


def _window_scores(window_ids: Optional[List[str]] = None, agent_name: Optional[str] = None, limit: int = 50, mysql_config=None) -> Dict[str, Any]:
    store.ensure_judge_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        if agent_name:
            cur.execute(
                "SELECT * FROM agent_task_scores WHERE agent_name=%s ORDER BY id DESC LIMIT %s",
                (agent_name, int(limit)),
            )
        else:
            cur.execute("SELECT * FROM agent_task_scores ORDER BY id DESC LIMIT %s", (int(limit),))
        rows = cur.fetchall()
        cur.close()
    finally:
        conn.close()
    if window_ids:
        wset = set(window_ids)
        rows = [r for r in rows if r["task_id"] in wset or any(str(r["task_id"]).startswith(w + "_ca_") for w in wset)]
    return {
        "items": [{
            "id": r["id"], "task_id": r["task_id"], "parent_task_id": r["parent_task_id"],
            "agent_name": r["agent_name"], "score": r["score"], "created_at": str(r.get("created_at")),
        } for r in rows],
    }


def collect_eval_context(trigger: Dict[str, Any], mysql_config=None) -> Dict[str, Any]:
    store.ensure_judge_tables(mysql_config)
    trig_type = trigger.get("trigger_type", "")
    payload = trigger.get("payload") if isinstance(trigger.get("payload"), dict) else {}
    target = trigger.get("trigger_target", "")
    previous = store.get_latest_evaluation(mysql_config=mysql_config)
    prev_summary = None
    if previous:
        prev_summary = {
            "eval_no": previous.get("id"), "trigger_type": previous.get("trigger_type"),
            "trigger_target": previous.get("trigger_target"), "status": previous.get("status"),
            "findings": _trim_text(json.dumps(previous.get("findings"), ensure_ascii=False), 1200),
            "optimization_summary": _trim_text(previous.get("optimization_summary"), 800),
            "created_at": str(previous.get("created_at")),
        }
    overview = metrics_summary(limit=60, mysql_config=mysql_config)
    context: Dict[str, Any] = {
        "trigger": {
            "id": trigger.get("id"), "type": trig_type, "target": target,
            "payload": payload,
        },
        "previous_evaluation": prev_summary,
        "optimization_history": [
            {
                "id": o["id"], "eval_no": o["eval_no"], "action_type": o["action_type"],
                "target_key": o["target_key"], "status": o["status"], "rolled_back": bool(o["rolled_back"]),
                "created_at": str(o.get("created_at")),
            } for o in store.list_optimizations(limit=12, mysql_config=mysql_config)
        ],
        "scoring_errors": _scoring_errors(limit=10, mysql_config=mysql_config),
        "score_overview": overview.get("scores", {}),
        "efficiency_overview": overview.get("metrics", {}),
    }
    if trig_type in ("agent_unhealthy", "agent_created"):
        context["window"] = {
            "agent": target, "scores": _window_scores(agent_name=target, limit=10, mysql_config=mysql_config),
            "trigger_scores": payload.get("window_scores", []), "average_score": payload.get("average_score"),
            "threshold": payload.get("threshold"),
        }
        context["engineer_errors"] = _agent_errors(agent_name=target, limit=12, mysql_config=mysql_config)
        context["metrics_full"] = metrics_summary(agent_name=target, limit=30, mysql_config=mysql_config)
        if trig_type == "agent_created":
            try:
                from shared.agent_catalog import get_agent_spec
                context["created_agent"] = {
                    "spec": get_agent_spec(target, mysql_config=mysql_config),
                    "reason": payload.get("reason", ""),
                    "review_focus": "新创建的功能子 Agent：请检查其状态机描述、工具/MCP 配置、RAG 记忆与职责边界，必要时给出最小可验证优化（state_meta_patch/tool_meta_patch/rag_maintenance 等）。",
                }
            except Exception:
                context["created_agent"] = {"agent_name": target, "reason": payload.get("reason", "")}
    else:
        window_ids = list(payload.get("window_task_ids") or [])
        context["window"] = {
            "task_ids": window_ids, "batch_no": payload.get("batch_no"),
            "scores": _window_scores(window_ids=window_ids, limit=120, mysql_config=mysql_config),
        }
        context["engineer_errors"] = _agent_errors(window_ids=window_ids, limit=15, mysql_config=mysql_config)
    return context


def _inspect_mcp(mysql_config=None) -> Dict[str, Any]:
    cfg = _cfg(mysql_config)
    out = {"servers": [], "mcp_tool_counts": {}, "builtin_tool_counts": {}}
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        for t in ("mcp_server_configs", "mcp_agent_tools", "builtin_agent_tools"):
            try:
                cur.execute(f"SHOW TABLES LIKE '{t}'")
                if not cur.fetchone():
                    continue
                if t == "mcp_server_configs":
                    cur.execute("SELECT server_name, agent_name, server_type, is_enabled FROM mcp_server_configs")
                    out["servers"] = [dict(r) for r in cur.fetchall()]
                elif t == "mcp_agent_tools":
                    cur.execute("SELECT agent_name, COUNT(*) c FROM mcp_agent_tools GROUP BY agent_name")
                    out["mcp_tool_counts"] = {r["agent_name"]: r["c"] for r in cur.fetchall()}
                elif t == "builtin_agent_tools":
                    cur.execute("SELECT agent_name, COUNT(*) c FROM builtin_agent_tools GROUP BY agent_name")
                    out["builtin_tool_counts"] = {r["agent_name"]: r["c"] for r in cur.fetchall()}
            except Exception:
                continue
        cur.close()
    finally:
        conn.close()
    return out


def _inspect_tools(mysql_config=None) -> Dict[str, Any]:
    cfg = _cfg(mysql_config)
    out = []
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        for table in ("builtin_agent_tools", "mcp_agent_tools"):
            try:
                cur.execute(
                    f"SELECT agent_name, tool_name, description, parameters, is_available FROM `{table}` ORDER BY id DESC LIMIT 80"
                )
                for r in cur.fetchall():
                    params = r.get("parameters")
                    try:
                        pobj = json.loads(params) if isinstance(params, str) else params
                    except Exception:
                        pobj = {}
                    out.append({
                        "table": table, "agent_name": r["agent_name"], "tool_name": r["tool_name"],
                        "available": bool(r["is_available"]),
                        "description_len": len(str(r.get("description") or "")),
                        "description": _trim_text(r.get("description"), 300),
                        "parameters_len": len(json.dumps(pobj, ensure_ascii=False, default=str)),
                    })
            except Exception:
                continue
        cur.close()
    finally:
        conn.close()
    out.sort(key=lambda x: x["description_len"] + x["parameters_len"], reverse=True)
    return {"tools_top": out[:20]}


def _inspect_states(mysql_config=None) -> Dict[str, Any]:
    cfg = _cfg(mysql_config)
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT agent_name, state_id, description, execution_count, is_available FROM agent_states ORDER BY LENGTH(description) DESC LIMIT 60"
        )
        rows = cur.fetchall()
        cur.close()
        return {
            "states_top": [{
                "agent_name": r["agent_name"], "state_id": r["state_id"],
                "description_len": len(str(r.get("description") or "")),
                "description": _trim_text(r.get("description"), 240),
                "execution_count": r["execution_count"], "available": bool(r["is_available"]),
            } for r in rows[:30]]
        }
    finally:
        conn.close()


def _inspect_architecture() -> Dict[str, Any]:
    roots = ["conductor", "creator", "scavenger", "engineer", "analyst", "evolution", "shared", "judge"]
    summary = {}
    large = []
    for top in roots:
        base = ROOT / top
        if not base.exists():
            continue
        files = 0
        lines = 0
        for p in base.rglob("*.py"):
            if "__pycache__" in p.parts:
                continue
            try:
                txt = p.read_text(encoding="utf-8", errors="ignore")
                n = txt.count("\n") + 1
                files += 1
                lines += n
                large.append({"path": p.relative_to(ROOT).as_posix(), "lines": n})
            except Exception:
                continue
        summary[top] = {"py_files": files, "lines": lines}
    large.sort(key=lambda x: x["lines"], reverse=True)
    return {"modules": summary, "largest_files": large[:10]}


def _inspect_memory(limit: int = 6, mysql_config=None) -> Dict[str, Any]:
    from shared.experience import ensure_agent_experience_schema
    out = {}
    try:
        from shared.agent_catalog import agent_names as _catalog_agent_names
        mem_agents = _catalog_agent_names(include_judge=False, mysql_config=mysql_config)
    except Exception:
        mem_agents = ["conductor", "creator", "scavenger", "engineer", "analyst"]
    for agent in mem_agents:
        try:
            ensure_agent_experience_schema(agent, mysql_config)
        except Exception:
            continue
        t = f"rag_experiences_{agent}"
        cfg = _cfg(mysql_config)
        conn = _connect(cfg)
        try:
            cur = conn.cursor()
            cur.execute(
                f"SELECT id, category, instruction, LENGTH(instruction) il, LENGTH(events_json) el "
                f"FROM `{t}` ORDER BY (LENGTH(instruction)+LENGTH(events_json)) DESC LIMIT %s",
                (int(limit),),
            )
            long_rows = cur.fetchall()
            cur.execute(f"SELECT category, COUNT(*) c FROM `{t}` GROUP BY category")
            counts = {r["category"]: r["c"] for r in cur.fetchall()}
            cur.execute(f"SELECT COUNT(*) c, COALESCE(SUM(LENGTH(instruction)+LENGTH(events_json)),0) total FROM `{t}`")
            agg = cur.fetchone() or {}
            cur.execute(f"SELECT COUNT(*) c FROM `{t}` WHERE is_hint=1")
            hint_count = int((cur.fetchone() or {}).get("c") or 0)
            try:
                cur.execute(f"SELECT COUNT(*) c FROM `{t}_cold`")
                cold_count = int((cur.fetchone() or {}).get("c") or 0)
            except Exception:
                cold_count = 0
            try:
                cur.execute(f"SELECT retrieval_limit FROM `rag_categories_{agent}` WHERE name=%s", (rows[0]["category"] if long_rows else "",))
                qrow = cur.fetchone()
                # 类别配额属于每个类别，下面按类补充
            except Exception:
                pass
            candidates = []
            for r in long_rows:
                cur.execute(f"SELECT id, category, instruction, events_json FROM `{t}` WHERE id=%s", (r["id"],))
                full = cur.fetchone()
                if not full:
                    continue
                candidates.append({
                    "id": full["id"], "category": full["category"],
                    "instruction": _trim_text(full.get("instruction"), 1200),
                    "events_json": _trim_text(full.get("events_json"), 2200),
                    "chars": int(r.get("il") or 0) + int(r.get("el") or 0),
                })
            cur.close()
            out[agent] = {
                "categories": counts, "rows": int(agg.get("c") or 0),
                "total_chars": int(agg.get("total") or 0), "long_candidates": candidates,
                "hint_count": hint_count, "cold_count": cold_count,
            }
        except Exception:
            continue
        finally:
            conn.close()
    return out


def inspect_targets(targets: List[str], context: Dict[str, Any], trigger: Dict[str, Any], mysql_config=None) -> Dict[str, Any]:
    valid = {"scores", "efficiency", "engineer_errors", "mcp", "tools", "states", "architecture", "memory"}
    chosen = [t for t in (targets or []) if t in valid]
    inspected: Dict[str, Any] = {"targets": chosen, "details": {}}
    if "scores" in chosen:
        inspected["details"]["scores"] = context.get("window", {}).get("scores") or context.get("score_overview")
    if "efficiency" in chosen:
        inspected["details"]["efficiency"] = context.get("efficiency_overview") or metrics_summary(limit=60, mysql_config=mysql_config)
    if "engineer_errors" in chosen:
        inspected["details"]["engineer_errors"] = context.get("engineer_errors", {})
    if "mcp" in chosen:
        inspected["details"]["mcp"] = _inspect_mcp(mysql_config)
    if "tools" in chosen:
        inspected["details"]["tools"] = _inspect_tools(mysql_config)
    if "states" in chosen:
        inspected["details"]["states"] = _inspect_states(mysql_config)
    if "architecture" in chosen:
        inspected["details"]["architecture"] = _inspect_architecture()
    if "memory" in chosen:
        inspected["details"]["memory"] = _inspect_memory(limit=5, mysql_config=mysql_config)
    return inspected
