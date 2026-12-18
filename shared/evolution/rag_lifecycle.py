"""RAG 经验生命周期：严格近似合并、压缩吸收权重、usage_hint、冷处理、动态槽位配额。

原则：
- 不做子类索引；同类内按工具调用签名与文本高相似度才合并；
- 合并后战绩保持最近 10 次窗口（分母固定 10，加权融合，不无限累计）；
- 每次压缩计算 absorbed_count：吸收多者从吸收少/零吸收者获得少量分数，
  零吸收条目即使近期被调用且任务成功也承受负增长（显著低于其他条目）；
- usage_hint 只看价值不看数量；冷处理在压缩时一并进行（低价值且无法合并的条目）；
- 每次压缩后按超高分数条目数量调整该 (Agent, 类别) 的 RAG 槽位配额。
"""

from __future__ import annotations

import json
import math
import os
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import pymysql

from shared.config import get_mysql_config
from shared.experience import store as exp_store
from shared.experience.store import _tables, _tokenize


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except Exception:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except Exception:
        return default


def cfg_limits() -> Dict[str, float]:
    return {
        "merge_similarity": _env_float("RAG_MERGE_SIMILARITY", 0.80),
        "hint_value_threshold": _env_float("RAG_HINT_VALUE_THRESHOLD", 0.62),
        "super_high_threshold": _env_float("RAG_SUPER_HIGH_THRESHOLD", 0.80),
        "cold_threshold": _env_float("RAG_COLD_THRESHOLD", 0.30),
        "zero_penalty": _env_float("RAG_ZERO_ABSORB_PENALTY", 0.12),
        "low_penalty": _env_float("RAG_LOW_ABSORB_PENALTY", 0.02),
        "absorb_gain_per_item": _env_float("RAG_ABSORB_GAIN_PER_ITEM", 0.03),
        "absorb_gain_cap": _env_float("RAG_ABSORB_GAIN_CAP", 0.25),
        "max_score": _env_float("RAG_MAX_SCORE", 1.0),
        "max_quota": _env_int("RAG_MAX_QUOTA", 8),
        "default_quota": _env_int("RAG_DEFAULT_QUOTA", 3),
    }


def _connect(cfg):
    return pymysql.connect(
        host=cfg.get("host", "localhost"), port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"), password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"), charset="utf8mb4",
        autocommit=True, cursorclass=pymysql.cursors.DictCursor,
    )


def _cfg(mysql_config=None):
    return dict(mysql_config) if mysql_config else get_mysql_config()


def _json_loads(v, default):
    try:
        if isinstance(v, (list, dict)):
            return v
        return json.loads(v) if v else default
    except Exception:
        return default


def _tool_names(events_json: Any) -> List[str]:
    events = _json_loads(events_json, [])
    names: List[str] = []
    if isinstance(events, list):
        for ev in events:
            if isinstance(ev, dict):
                n = ev.get("tool") or ev.get("tool_name")
                if n and str(n) not in names:
                    names.append(str(n))
    return names


def _doc_tokens(row: Dict[str, Any]) -> set:
    text = f"{row.get('instruction') or ''} {row.get('hint_text') or ''} {str(row.get('events_json') or '')[:4000]}"
    return set(_tokenize(text))


def is_high_similarity(a: Dict[str, Any], b: Dict[str, Any], threshold: float) -> bool:
    """同一 Agent+类别内：工具签名一致 + 成败语义一致 + 指令/事件高度重合。"""
    if str(a.get("category")) != str(b.get("category")):
        return False
    if int(a.get("is_error") or 0) != int(b.get("is_error") or 0):
        return False
    ta = _tool_names(a.get("events_json"))
    tb = _tool_names(b.get("events_json"))
    if ta or tb:
        if not ta or not tb:
            return False
        if ta != tb and set(ta) != set(tb):
            return False
    sa, sb = _doc_tokens(a), _doc_tokens(b)
    if not sa or not sb:
        return False
    inter = len(sa & sb)
    union = len(sa | sb)
    jacc = inter / max(1, union)
    return jacc >= threshold


def _build_hint_text(rows: List[Dict[str, Any]]) -> str:
    """确定性提炼简短 usage_hint（无 LLM）：代表指令要点 + 工具 + 结果/错误摘要。"""
    if not rows:
        return ""
    rep = rows[0]
    parts = []
    instr = str(rep.get("instruction") or "").strip()
    if instr:
        parts.append(instr[:220])
    tools = []
    for r in rows:
        for t in _tool_names(r.get("events_json")):
            if t not in tools:
                tools.append(t)
    if tools:
        parts.append("工具:" + ",".join(tools[:8]))
    # 从事件中提取简短结果/错误要点
    snippets = []
    for r in rows:
        events = _json_loads(r.get("events_json"), [])
        if isinstance(events, list):
            for ev in events[:2]:
                if not isinstance(ev, dict):
                    continue
                txt = ev.get("error") if (ev.get("success") is False or ev.get("error")) else ev.get("result")
                txt = str(txt or "").strip().replace("\n", " ")
                if txt and txt[:60] not in snippets:
                    snippets.append(txt[:60])
                if len(snippets) >= 2:
                    break
        if len(snippets) >= 2:
            break
    if snippets:
        parts.append("要点:" + "；".join(snippets))
    if len(rows) > 1:
        parts.append(f"合并{len(rows)}条相似经验")
    return " | ".join(parts)[:500]


def _load_rows(conn, table: str, category: Optional[str] = None) -> List[Dict[str, Any]]:
    cur = conn.cursor()
    if category:
        cur.execute(f"SELECT * FROM `{table}` WHERE category=%s ORDER BY id ASC", (category,))
    else:
        cur.execute(f"SELECT * FROM `{table}` ORDER BY id ASC")
    rows = cur.fetchall()
    cur.close()
    return rows


def _compute_rows(conn, usage_table: str, rows: List[Dict[str, Any]]) -> Dict[int, Dict[str, float]]:
    ids = [int(r["id"]) for r in rows]
    usage_map = exp_store.load_usage_rows(conn, usage_table, ids)
    out = {}
    now = datetime.now()
    for r in rows:
        eid = int(r["id"])
        out[eid] = exp_store.compute_experience_value(
            r, usage_map.get(eid, []), q_tokens=None, now=now, include_relevance=False,
        )
    return out


def _archive_row(conn, agent: str, row: Dict[str, Any], reason: str, merged_into: int = 0) -> None:
    t = _tables(agent)
    cold = f"{t['experiences']}_cold"
    cols = [c for c in row.keys() if c not in ("original_id", "cold_reason", "merged_into", "cold_at")]
    col_sql = ", ".join(f"`{c}`" for c in cols)
    ph = ", ".join(["%s"] * len(cols))
    vals = [row.get(c) for c in cols]
    cur = conn.cursor()
    cur.execute(
        f"INSERT INTO `{cold}` (original_id, cold_reason, merged_into, cold_at, {col_sql}) "
        f"VALUES (%s,%s,%s,NOW(),{ph})",
        tuple([int(row["id"]), reason, int(merged_into or 0)] + vals),
    )
    cur.close()


def _delete_row(conn, table: str, eid: int) -> None:
    cur = conn.cursor()
    cur.execute(f"DELETE FROM `{table}` WHERE id=%s", (int(eid),))
    cur.close()


def _merge_usage_rate(conn, usage_table: str, rows: List[Dict[str, Any]]) -> float:
    """合并时融合最近 10 次战绩：加权平均后仍用 10 次窗口表示。"""
    ids = [int(r["id"]) for r in rows]
    usage_map = exp_store.load_usage_rows(conn, usage_table, ids)
    rates = []
    weights = []
    for r in rows:
        eid = int(r["id"])
        urows = usage_map.get(eid, [])
        vals = exp_store.compute_experience_value(r, urows, include_relevance=False)
        rates.append(vals["help_score"])
        # 使用次数越多的条目权重略高，但整体仍归一化为 10 次窗口
        weights.append(max(1.0, float(vals.get("total_weight") or 0.0)))
    if not rates:
        return 0.5
    total_w = sum(weights) or 1.0
    return sum(r * w for r, w in zip(rates, weights)) / total_w


def maintain_rag_category(
    agent: str,
    category: str,
    *,
    eval_no: int = 0,
    mysql_config=None,
) -> Dict[str, Any]:
    """执行一次 RAG 类压缩/治理：合并、吸收权重、usage_hint、冷处理、配额调整、优化记录。"""
    exp_store.ensure_agent_experience_schema(agent, mysql_config)
    t = _tables(agent)
    cfg = _cfg(mysql_config)
    limits = cfg_limits()
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT retrieval_limit FROM `{t['categories']}` WHERE name=%s", (category,))
        crow = cur.fetchone() or {}
        quota_before = int(crow.get("retrieval_limit") or limits["default_quota"])
        cur.close()
        rows = _load_rows(conn, t["experiences"], category)
        if not rows:
            return {"ok": True, "agent": agent, "category": category, "changed": False, "reason": "empty"}
        before_snapshot = [dict(r) for r in rows]
        values_before = _compute_rows(conn, t["usage"], rows)

        # 1) 严格近似合并（只在高度重合与相似时进行）
        ordered = sorted(rows, key=lambda r: (-values_before[int(r["id"])]["value"], int(r["id"])))
        clusters: List[List[Dict[str, Any]]] = []
        used = set()
        for i, r in enumerate(ordered):
            if int(r["id"]) in used:
                continue
            cluster = [r]
            used.add(int(r["id"]))
            for r2 in ordered[i + 1:]:
                if int(r2["id"]) in used:
                    continue
                if is_high_similarity(r, r2, limits["merge_similarity"]):
                    cluster.append(r2)
                    used.add(int(r2["id"]))
            clusters.append(cluster)

        archived_snapshot: List[Dict[str, Any]] = []
        merged_reps: Dict[int, List[int]] = {}
        for cluster in clusters:
            if len(cluster) < 2:
                continue
            rep = cluster[0]
            absorbed = cluster[1:]
            rep_id = int(rep["id"])
            absorbed_ids = [int(x["id"]) for x in absorbed]
            merged_reps[rep_id] = absorbed_ids
            fused_rate = _merge_usage_rate(conn, t["usage"], cluster)
            hint_text = _build_hint_text(cluster)
            merged_from = list(_json_loads(rep.get("merged_from_json"), []))
            for aid in absorbed_ids:
                if aid not in merged_from:
                    merged_from.append(aid)
            cur = conn.cursor()
            cur.execute(
                f"""
                UPDATE `{t['experiences']}`
                SET hint_text=%s, is_hint=1, absorbed_count=%s, fused_help_rate=%s,
                    fused_at=NOW(), merged_from_json=%s, instruction=%s, events_json=%s
                WHERE id=%s
                """,
                (
                    hint_text, len(absorbed_ids), float(fused_rate),
                    json.dumps(merged_from, ensure_ascii=False),
                    str(rep.get("instruction") or "")[:4000],
                    json.dumps(_merge_events(cluster), ensure_ascii=False, default=str),
                    rep_id,
                ),
            )
            cur.close()
            for a in absorbed:
                archived_snapshot.append({"row": dict(a), "reason": "merged", "merged_into": rep_id})
                _archive_row(conn, agent, a, "merged", rep_id)
                _delete_row(conn, t["experiences"], int(a["id"]))

        survivors = _load_rows(conn, t["experiences"], category)
        absorbed_map: Dict[int, int] = {}
        for r in survivors:
            eid = int(r["id"])
            absorbed_map[eid] = len(merged_reps.get(eid, []))

        # 2) 压缩吸收权重：零/低吸收条目负增长，高分者获得少量转移分（来源为低吸收者）
        zero_penalty = limits["zero_penalty"]
        low_penalty = limits["low_penalty"]
        max_absorbed = max(absorbed_map.values()) if absorbed_map else 0
        abs_nonzero = [v for v in absorbed_map.values() if v > 0]
        min_positive = min(abs_nonzero) if abs_nonzero else 0
        losses: Dict[int, float] = {}
        for eid, ab in absorbed_map.items():
            if ab == 0:
                losses[eid] = zero_penalty
            elif max_absorbed > 0 and ab <= min_positive and len(set(abs_nonzero)) > 1:
                # 吸收偏少且组内存在吸收更多的条目：小额让分
                losses[eid] = low_penalty
            else:
                losses[eid] = 0.0
        total_loss = sum(losses.values())
        gains: Dict[int, float] = {eid: 0.0 for eid in absorbed_map}
        gain_per = limits["absorb_gain_per_item"]
        gain_cap = limits["absorb_gain_cap"]
        for eid, ab in absorbed_map.items():
            if ab > 0:
                # 与吸收条目数量正相关的额外权重分；吸收掉的条目本身退出活跃池即为其来源，
                # 同时零/低吸收存活条目也会让出分数；单轮及总分均封顶。
                gains[eid] = min(gain_cap, gain_per * float(ab))
        deltas: Dict[int, float] = {}
        for eid in absorbed_map:
            delta = gains.get(eid, 0.0) - losses.get(eid, 0.0)
            deltas[eid] = delta
            cur = conn.cursor()
            cur.execute(
                f"UPDATE `{t['experiences']}` SET absorption_credit=GREATEST(-1.0, LEAST(1.0, absorption_credit + %s)), absorbed_count=%s WHERE id=%s",
                (delta, absorbed_map[eid], eid),
            )
            cur.close()

        # 3) 重新计算价值，usage_hint 只看价值；冷处理低价值且无法合并（零吸收）的条目
        survivors = _load_rows(conn, t["experiences"], category)
        values = _compute_rows(conn, t["usage"], survivors)
        cold_rows: List[Dict[str, Any]] = []
        hint_rows: List[int] = []
        for r in survivors:
            eid = int(r["id"])
            val = float(values[eid]["value"])
            ab = int(absorbed_map.get(eid, 0) or 0)
            is_high_value = val >= limits["hint_value_threshold"]
            hint_text = str(r.get("hint_text") or "").strip()
            if not hint_text and is_high_value:
                hint_text = _build_hint_text([r])
            is_hint = 1 if (is_high_value and hint_text) else 0
            cur = conn.cursor()
            cur.execute(
                f"UPDATE `{t['experiences']}` SET is_hint=%s, hint_text=%s WHERE id=%s",
                (is_hint, hint_text[:700] if hint_text else None, eid),
            )
            cur.close()
            if is_hint:
                hint_rows.append(eid)
            # 价值过低且无法合并（本轮零吸收）直接冷处理
            if val < limits["cold_threshold"] and ab == 0:
                cold_rows.append(dict(r))
                _archive_row(conn, agent, r, "low_value", 0)
                _delete_row(conn, t["experiences"], eid)

        # 4) 按超高分数条目数量调整该类别 RAG 槽位配额（只看高分值数量）
        survivors = _load_rows(conn, t["experiences"], category)
        values = _compute_rows(conn, t["usage"], survivors)
        super_high_count = sum(
            1 for r in survivors
            if int(r["id"]) in hint_rows
            and float(values[int(r["id"])]["value"]) >= limits["super_high_threshold"]
        )
        target_quota = max(1, min(limits["max_quota"], super_high_count)) if survivors else 1
        cur = conn.cursor()
        cur.execute(f"UPDATE `{t['categories']}` SET retrieval_limit=%s WHERE name=%s", (target_quota, category))
        cur.close()

        after_rows = _load_rows(conn, t["experiences"], category)
        verification = {
            "ok": True,
            "agent": agent,
            "category": category,
            "merged_clusters": [
                {"rep": rep_id, "absorbed": ids} for rep_id, ids in merged_reps.items()
            ],
            "absorbed_counts": {str(k): v for k, v in absorbed_map.items()},
            "absorption_deltas": {str(k): round(v, 4) for k, v in deltas.items()},
            "hint_ids": hint_rows,
            "cold_ids": [int(r["id"]) for r in cold_rows],
            "quota_before": quota_before,
            "quota_after": target_quota,
            "super_high_count": super_high_count,
            "remaining": len(after_rows),
        }
        snapshot = {
            "agent": agent, "category": category,
            "before_rows": before_snapshot,
            "archived": archived_snapshot + [{"row": r, "reason": "low_value", "merged_into": 0} for r in cold_rows],
            "quota_before": quota_before,
        }
        try:
            from shared.judge import store as judge_store
            opt_id = judge_store.record_optimization(
                eval_no, "rag_maintenance", f"rag:{agent}:{category}",
                before={"rows": len(before_snapshot), "quota": quota_before},
                after={"rows": len(after_rows), "quota": target_quota, "hints": len(hint_rows), "cold": len(cold_rows)},
                snapshot=snapshot, verification=verification, status="success",
                mysql_config=mysql_config,
            )
        except Exception:
            opt_id = None
        return {
            "ok": True, "action_type": "rag_maintenance",
            "agent": agent, "category": category, "changed": True,
            "verification": verification, "optimization_id": opt_id,
        }
    finally:
        conn.close()


def _merge_events(cluster: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """合并簇事件为精简保留：优先代表条目事件，再补充其他条目的工具结果摘要（控长）。"""
    out: List[Dict[str, Any]] = []
    seen_tools = set()
    out_chars = 0
    for r in cluster:
        events = _json_loads(r.get("events_json"), [])
        if not isinstance(events, list):
            continue
        for ev in events[:4]:
            if not isinstance(ev, dict):
                continue
            tool = ev.get("tool") or ev.get("tool_name") or ""
            if tool and tool in seen_tools and len(out) >= 2:
                continue
            if tool:
                seen_tools.add(tool)
            compact = {
                "tool": tool,
                "args_excerpt": str(json.dumps(ev.get("args"), ensure_ascii=False, default=str))[:120],
                "result": str(ev.get("result") or "")[:140],
                "success": ev.get("success", True),
                "error": str(ev.get("error") or "")[:120],
            }
            txt = json.dumps(compact, ensure_ascii=False, default=str)
            if out_chars + len(txt) > 1200 and out:
                break
            out.append(compact)
            out_chars += len(txt)
    return out[:8]


def maintain_all_rag(
    agents: Optional[List[str]] = None,
    *,
    eval_no: int = 0,
    mysql_config=None,
) -> List[Dict[str, Any]]:
    try:
        from shared.agent_catalog import agent_names as _catalog_agent_names
        valid_agents = _catalog_agent_names(include_judge=False, mysql_config=mysql_config)
    except Exception:
        valid_agents = ["conductor", "creator", "scavenger", "engineer", "analyst"]
    agents = agents or valid_agents
    results = []
    for a in agents:
        if a not in valid_agents:
            continue
        try:
            exp_store.ensure_agent_experience_schema(a, mysql_config)
            t = _tables(a)
            conn = _connect(_cfg(mysql_config))
            try:
                cur = conn.cursor()
                cur.execute(f"SELECT DISTINCT category FROM `{t['experiences']}` ORDER BY category")
                cats = [r["category"] for r in cur.fetchall()]
                cur.close()
            finally:
                conn.close()
            for cat in cats:
                try:
                    results.append(maintain_rag_category(a, cat, eval_no=eval_no, mysql_config=mysql_config))
                except Exception as e:
                    results.append({"ok": False, "agent": a, "category": cat, "error": str(e)})
        except Exception as e:
            results.append({"ok": False, "agent": a, "error": str(e)})
    return results


def rollback_rag_maintenance(optimization_id: int, mysql_config=None) -> Dict[str, Any]:
    from shared.judge import store as judge_store
    opt = judge_store.get_optimization(optimization_id, mysql_config=mysql_config)
    if not opt:
        return {"ok": False, "error": "优化记录不存在"}
    if opt.get("rolled_back"):
        return {"ok": False, "error": "已回滚"}
    snap = opt.get("snapshot") or {}
    if not isinstance(snap, dict) or not snap.get("agent") or not snap.get("category"):
        return {"ok": False, "error": "不是 RAG 维护快照"}
    agent = snap["agent"]
    category = snap["category"]
    t = _tables(agent)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(f"DELETE FROM `{t['experiences']}` WHERE category=%s", (category,))
        archived_ids = []
        for item in snap.get("archived") or []:
            row = item.get("row") if isinstance(item, dict) else None
            if isinstance(row, dict) and row.get("id") is not None:
                archived_ids.append(int(row["id"]))
        if archived_ids:
            ph = ",".join(["%s"] * len(archived_ids))
            cur.execute(
                f"DELETE FROM `{t['experiences']}_cold` WHERE category=%s AND original_id IN ({ph})",
                tuple([category] + archived_ids),
            )
        for row in snap.get("before_rows") or []:
            keys = list(row.keys())
            col_sql = ", ".join(f"`{k}`" for k in keys)
            ph = ", ".join(["%s"] * len(keys))
            cur.execute(f"INSERT INTO `{t['experiences']}` ({col_sql}) VALUES ({ph})", tuple(row[k] for k in keys))
        cur.execute(f"UPDATE `{t['categories']}` SET retrieval_limit=%s WHERE name=%s", (int(snap.get("quota_before") or 3), category))
        cur.close()
    finally:
        conn.close()
    judge_store.mark_optimization_rolled_back(optimization_id, mysql_config=mysql_config)
    return {"ok": True, "action_type": "rag_maintenance", "agent": agent, "category": category}


def set_category_quota(agent: str, category: str, quota: int, mysql_config=None) -> None:
    exp_store.ensure_agent_experience_schema(agent, mysql_config)
    t = _tables(agent)
    limits = cfg_limits()
    q = max(1, min(limits["max_quota"], int(quota or limits["default_quota"])))
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(f"UPDATE `{t['categories']}` SET retrieval_limit=%s WHERE name=%s", (q, category))
        cur.close()
    finally:
        conn.close()


def get_category_quota(agent: str, category: str, mysql_config=None) -> int:
    exp_store.ensure_agent_experience_schema(agent, mysql_config)
    t = _tables(agent)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT retrieval_limit FROM `{t['categories']}` WHERE name=%s", (category,))
        row = cur.fetchone()
        cur.close()
        return int(row["retrieval_limit"]) if row and row.get("retrieval_limit") else cfg_limits()["default_quota"]
    finally:
        conn.close()


def record_engineer_replan_usage(agent: str, experience_ids: List[int], task_id: str, mysql_config=None) -> int:
    """Engineer RAG 重规划选中的经验：记高权重 usage，成功加分/失败扣分（不改经验内容）。"""
    weight = _env_float("RAG_REPLAN_USAGE_WEIGHT", 2.0)
    return exp_store.record_injection(
        agent, experience_ids, task_id, mysql_config=mysql_config,
        source="engineer_replan", weight=weight,
    )


def list_rag_candidates(agent: str, instruction: str = "", category: Optional[str] = None,
                        limit: int = 20, mysql_config=None) -> List[Dict[str, Any]]:
    """供 Engineer 做 RAG replan 时读取目标 Agent 的经验（只读）。"""
    exp_store.ensure_agent_experience_schema(agent, mysql_config)
    t = _tables(agent)
    conn = _connect(_cfg(mysql_config))
    try:
        rows = _load_rows(conn, t["experiences"], category)
        if not rows:
            return []
        values = _compute_rows(conn, t["usage"], rows)
        q_tokens = _tokenize(instruction) if instruction else []
        q = set(q_tokens)
        out = []
        now = datetime.now()
        usage_map = exp_store.load_usage_rows(conn, t["usage"], [int(r["id"]) for r in rows])
        for r in rows:
            eid = int(r["id"])
            v = exp_store.compute_experience_value(r, usage_map.get(eid, []), q_tokens, now)
            out.append({
                "id": eid, "category": r.get("category"), "instruction": str(r.get("instruction") or "")[:300],
                "events_json": str(r.get("events_json") or "")[:1200],
                "hint_text": r.get("hint_text"), "is_hint": int(r.get("is_hint") or 0),
                "is_error": int(r.get("is_error") or 0),
                "value": round(v["value"], 4),
            })
        out.sort(key=lambda x: -x["value"])
        return out[:limit]
    finally:
        conn.close()


def build_replan_context(agent: str, experience_ids: List[int], guidance: str = "",
                         mysql_config=None) -> Dict[str, Any]:
    """根据 Engineer 选中的经验 ID 组织任务级 RAG 辅助文本（只读，不改经验内容）。"""
    exp_store.ensure_agent_experience_schema(agent, mysql_config)
    t = _tables(agent)
    ids = list(dict.fromkeys(int(x) for x in (experience_ids or []) if x is not None))
    if not ids:
        return {"ok": False, "error": "未选择经验"}
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        ph = ",".join(["%s"] * len(ids))
        cur.execute(f"SELECT * FROM `{t['experiences']}` WHERE id IN ({ph})", tuple(ids))
        rows = cur.fetchall()
        cur.close()
    finally:
        conn.close()
    by_id = {int(r["id"]): r for r in rows}
    ordered = [by_id[i] for i in ids if i in by_id]
    if not ordered:
        return {"ok": False, "error": "所选经验均不存在或已冷处理"}
    blocks = []
    guidance_txt = str(guidance or "").strip()
    header = "【历史经验参考（Engineer 重规划辅助）】"
    if guidance_txt:
        header += guidance_txt[:400]
    total = len(header)
    for r in ordered:
        block = exp_store._format_experience_block(r, max_len=420)
        if total + len(block) > 1400 and blocks:
            break
        blocks.append(block)
        total += len(block)
    text = header + "\n" + "\n".join(blocks)
    return {
        "ok": True,
        "agent": agent,
        "experience_ids": [int(r["id"]) for r in ordered],
        "guidance": guidance_txt[:400],
        "text": text,
    }
