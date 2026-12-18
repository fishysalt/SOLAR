"""Judge 变更能力层：直接使用共享验证/回滚能力，不产生 Engineer 任务。"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import pymysql

from shared.config import get_mysql_config
from shared.experience import ensure_agent_experience_schema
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


def _rag_key(agent: str, category: str) -> str:
    return f"rag:{agent}:{category or 'all'}"


def _rag_cooldown_hours() -> float:
    try:
        return float(os.getenv("JUDGE_RAG_COOLDOWN_HOURS", "12"))
    except Exception:
        return 12.0


def _in_cooldown(target_key: str, hours: float, mysql_config=None) -> bool:
    if hours <= 0:
        return False
    opts = store.list_optimizations(limit=5, target_key=target_key, mysql_config=mysql_config)
    for o in opts:
        if o.get("rolled_back"):
            continue
        created = o.get("created_at")
        if isinstance(created, datetime):
            age_h = (datetime.now() - created).total_seconds() / 3600.0
            if age_h < hours:
                return True
            break
    return False


def _tool_names(events: Any) -> set:
    names = set()
    if isinstance(events, str):
        try:
            events = json.loads(events)
        except Exception:
            return names
    if isinstance(events, list):
        for ev in events:
            if isinstance(ev, dict) and (ev.get("tool") or ev.get("tool_name")):
                names.add(str(ev.get("tool") or ev.get("tool_name")))
    return names


def _error_snippets(events: Any) -> List[str]:
    out = []
    if isinstance(events, str):
        try:
            events = json.loads(events)
        except Exception:
            return out
    if isinstance(events, list):
        for ev in events:
            if isinstance(ev, dict) and ev.get("error"):
                s = str(ev["error"])
                if s:
                    out.append(s[:80])
    return out


def compress_rag(
    agent: str,
    entries: List[Dict[str, Any]],
    preserved_facts: List[str],
    reason: str,
    eval_no: int,
    mysql_config=None,
) -> Dict[str, Any]:
    try:
        from shared.experience.taxonomy import is_valid_agent
        valid_agent = is_valid_agent(str(agent or ""))
    except Exception:
        valid_agent = agent in ("conductor", "creator", "scavenger", "engineer", "analyst")
    if not valid_agent:
        return {"ok": False, "error": f"非法 Agent: {agent}"}
    if not isinstance(entries, list) or not entries:
        return {"ok": False, "error": "entries 为空"}
    ensure_agent_experience_schema(agent, mysql_config)
    table = f"rag_experiences_{agent}"
    cfg = _cfg(mysql_config)
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        categories = set()
        snapshots = []
        updates = []
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("id"):
                return {"ok": False, "error": "entry 缺少 id"}
            eid = int(entry["id"])
            cur.execute(f"SELECT * FROM `{table}` WHERE id=%s", (eid,))
            row = cur.fetchone()
            if not row:
                return {"ok": False, "error": f"经验不存在: {eid}"}
            categories.add(row.get("category") or "all")
            old_instruction = row.get("instruction") or ""
            old_events = row.get("events_json") or "[]"
            new_instruction = str(entry.get("instruction", old_instruction))
            new_events_raw = entry.get("events", entry.get("events_json", None))
            if new_events_raw is None:
                new_events_obj = json.loads(old_events) if old_events else []
            elif isinstance(new_events_raw, str):
                try:
                    new_events_obj = json.loads(new_events_raw)
                except Exception:
                    return {"ok": False, "error": f"entry {eid} events 不是合法 JSON"}
            else:
                new_events_obj = new_events_raw
            if not isinstance(new_events_obj, list):
                return {"ok": False, "error": f"entry {eid} events 必须是数组"}
            new_events_json = json.dumps(new_events_obj, ensure_ascii=False, default=str)
            old_blob = str(old_instruction) + str(old_events)
            new_blob = new_instruction + new_events_json
            if len(new_blob) >= len(old_blob):
                return {"ok": False, "error": f"entry {eid} 未实现有效压缩（长度未减少）"}
            # 有效信息保留校验：工具名、错误片段、Judge 声明的保留事实
            old_tools = _tool_names(old_events)
            new_tools = _tool_names(new_events_obj)
            missing_tools = sorted(t for t in old_tools if t not in new_tools)
            if missing_tools:
                return {"ok": False, "error": f"entry {eid} 丢失工具信息: {missing_tools}"}
            for snippet in _error_snippets(old_events):
                if snippet and snippet not in new_events_json and snippet not in new_instruction:
                    return {"ok": False, "error": f"entry {eid} 丢失错误信息: {snippet[:60]}"}
            for fact in preserved_facts or []:
                if fact and fact not in new_blob:
                    return {"ok": False, "error": f"entry {eid} 丢失声明的保留事实: {fact[:80]}"}
            snapshots.append({
                "id": eid, "before_instruction": old_instruction, "before_events_json": old_events,
                "before_chars": len(old_blob), "after_chars": len(new_blob),
            })
            updates.append((new_instruction, new_events_json, eid))
        # 冷却：同一 Agent+类别近期已优化过则避免连续压缩
        for cat in categories:
            key = _rag_key(agent, cat)
            if _in_cooldown(key, _rag_cooldown_hours(), mysql_config):
                return {"ok": False, "error": f"RAG 优化冷却中，避免连续压缩: {key}"}
        for new_i, new_e, eid in updates:
            cur.execute(f"UPDATE `{table}` SET instruction=%s, events_json=%s WHERE id=%s", (new_i, new_e, eid))
        cur.close()
    finally:
        conn.close()
    target_key = _rag_key(agent, sorted(categories)[0] if len(categories) == 1 else "mixed")
    verification = {
        "ok": True, "agent": agent, "entries": len(updates),
        "before_total_chars": sum(s["before_chars"] for s in snapshots),
        "after_total_chars": sum(s["after_chars"] for s in snapshots),
        "tool_names_preserved": True, "error_snippets_preserved": True,
        "preserved_facts": list(preserved_facts or []), "reason": reason,
    }
    opt_id = store.record_optimization(
        eval_no, "rag_compress", target_key,
        before=snapshots, after=[{"id": u[2], "chars": len(u[0]) + len(u[1])} for u in updates],
        snapshot={"agent": agent, "table": table, "rows": snapshots},
        verification=verification, status="success", mysql_config=mysql_config,
    )
    return {"ok": True, "action_type": "rag_compress", "target_key": target_key, "verification": verification,
            "optimization_id": opt_id}


def apply_judge_action(
    action: Dict[str, Any],
    eval_no: int,
    task_id: str = "",
    mysql_config=None,
) -> Dict[str, Any]:
    if not isinstance(action, dict):
        return {"ok": False, "error": "action 格式非法"}
    atype = str(action.get("action") or action.get("type") or "").strip()
    if atype in ("", "none", "no_action"):
        return {"ok": True, "action_type": "none", "status": "skipped", "message": "无需修改"}
    if atype == "rag_compress":
        res = compress_rag(
            action.get("agent"), action.get("entries") or [],
            action.get("preserved_facts") or [], str(action.get("reason") or ""),
            eval_no, mysql_config=mysql_config,
        )
        res.setdefault("action_type", "rag_compress")
        if not res.get("ok") and res.get("error"):
            store.record_optimization(
                eval_no, "rag_compress", _rag_key(str(action.get("agent") or ""), "unknown"),
                action, {}, None, {"ok": False, "error": res["error"]}, "failed", mysql_config=mysql_config,
            )
        return res
    if atype == "tool_meta_patch":
        from shared.selfheal.verify.schema_gate import apply_tool_meta_patch
        res = apply_tool_meta_patch(
            action.get("agent") or action.get("agent_name"), action.get("tool_name"),
            description=action.get("description"), parameters=action.get("parameters"),
            repair_id=f"judge:{eval_no}", task_id=task_id, mysql_config=mysql_config,
        )
        target_key = f"tool_meta:{action.get('agent') or action.get('agent_name')}:{action.get('tool_name')}"
        opt_id = store.record_optimization(
            eval_no, "tool_meta_patch", target_key,
            before={"description": action.get("old_description")}, after=res,
            snapshot={"version_id": res.get("version_id")}, verification=res,
            status="success" if res.get("ok") else "failed", mysql_config=mysql_config,
        )
        return {"ok": bool(res.get("ok")), "action_type": atype, "target_key": target_key,
                "verification": res, "optimization_id": opt_id, "error": res.get("error")}
    if atype == "generate_local_tool":
        from shared.selfheal.verify.tool_gate import verify_and_register_local_tool
        plan = action.get("tool_plan") or action
        target_agent = action.get("target_agent") or action.get("agent") or "creator"
        res = verify_and_register_local_tool(
            plan, target_agent=target_agent, original_args=action.get("original_args"),
            mysql_config=mysql_config,
        )
        target_key = f"tool_generate:{target_agent}:{plan.get('name', '') if isinstance(plan, dict) else ''}"
        opt_id = store.record_optimization(
            eval_no, atype, target_key, before=None,
            after={"tool_name": res.get("tool_name") if res.get("ok") else (plan.get("name") if isinstance(plan, dict) else "")},
            snapshot=None, verification=res, status="success" if res.get("ok") else "failed",
            mysql_config=mysql_config,
        )
        return {"ok": bool(res.get("ok")), "action_type": atype, "target_key": target_key,
                "verification": res, "optimization_id": opt_id, "error": res.get("error")}
    if atype == "reuse_existing_tool":
        from shared.selfheal.verify.tool_gate import reuse_existing_tool
        target_agent = action.get("target_agent") or action.get("agent") or "creator"
        res = reuse_existing_tool(action.get("tool_name"), target_agent, mysql_config=mysql_config)
        target_key = f"tool_reuse:{target_agent}:{action.get('tool_name')}"
        opt_id = store.record_optimization(
            eval_no, atype, target_key, before=None, after=res, snapshot=None,
            verification=res, status="success" if res.get("ok") else "failed", mysql_config=mysql_config,
        )
        return {"ok": bool(res.get("ok")), "action_type": atype, "target_key": target_key,
                "verification": res, "optimization_id": opt_id, "error": res.get("error")}
    if atype == "state_meta_patch":
        agent_name = action.get("agent_name") or action.get("agent")
        state_id = action.get("state_id")
        new_desc = str(action.get("description") or "")
        if not agent_name or not state_id or not new_desc.strip():
            return {"ok": False, "action_type": atype, "error": "state_meta_patch 缺少参数"}
        from shared.selfheal import store as heal_store
        heal_store.ensure_selfheal_tables(mysql_config)
        cfg = _cfg(mysql_config)
        conn = _connect(cfg)
        try:
            cur = conn.cursor()
            cur.execute("SELECT description FROM agent_states WHERE agent_name=%s AND state_id=%s", (agent_name, state_id))
            row = cur.fetchone()
            if not row:
                cur.close()
                return {"ok": False, "action_type": atype, "error": "状态不存在"}
            old_desc = row["description"]
            cur.execute("UPDATE agent_states SET description=%s, updated_at=NOW() WHERE agent_name=%s AND state_id=%s",
                        (new_desc[:2000], agent_name, state_id))
            cur.close()
        finally:
            conn.close()
        target_key = f"state_meta:{agent_name}:{state_id}"
        opt_id = store.record_optimization(
            eval_no, atype, target_key, before={"description": old_desc},
            after={"description": new_desc}, snapshot={"agent_name": agent_name, "state_id": state_id, "description": old_desc},
            verification={"ok": True}, status="success", mysql_config=mysql_config,
        )
        return {"ok": True, "action_type": atype, "target_key": target_key, "optimization_id": opt_id,
                "verification": {"ok": True, "state": state_id}}
    if atype == "code_patch":
        from shared.selfheal.verify import code_gate
        from shared.selfheal import recovery
        edits = action.get("edits") or []
        verification = code_gate.verify_code_patch(
            edits, test_command=action.get("test_command"),
            timeout=int(action.get("timeout", 180) or 180),
            run_tests=bool(action.get("run_tests", True)),
        )
        patch_id = verification.get("patch_id") or f"judge_patch_{eval_no}_{int(__import__('time').time())}"
        target_key = f"code_patch:{patch_id}"
        if not verification.get("ok"):
            code_gate.remember_verified_patch(edits, patch_id, repair_id=f"judge:{eval_no}", task_id=task_id,
                                              verification=verification, status="verification_failed")
            opt_id = store.record_optimization(
                eval_no, atype, target_key, before=None, after={"patch_id": patch_id},
                snapshot=None, verification=verification, status="failed", mysql_config=mysql_config,
            )
            return {"ok": False, "action_type": atype, "target_key": target_key, "verification": verification,
                    "optimization_id": opt_id, "error": "代码补丁未通过验证"}
        active = recovery.has_active_tasks(include_conductor=True)
        if active:
            code_gate.remember_verified_patch(edits, patch_id, repair_id=f"judge:{eval_no}", task_id=task_id,
                                              verification=verification, status="verified_pending_idle")
            opt_id = store.record_optimization(
                eval_no, atype, target_key, before=None, after={"patch_id": patch_id},
                snapshot=None, verification={**verification, "active_tasks": len(active)},
                status="skipped_busy", mysql_config=mysql_config,
            )
            return {"ok": True, "action_type": atype, "target_key": target_key, "optimization_id": opt_id,
                    "status": "skipped_busy", "message": f"系统内仍有 {len(active)} 个进行中任务，补丁已验证暂不应用",
                    "verification": verification}
        applied = code_gate.apply_verified_patch(
            edits, patch_id, repair_id=f"judge:{eval_no}", task_id=task_id,
            verification=verification, status="applied",
        )
        paths = [e.get("path") for e in edits if isinstance(e, dict)]
        restart_info = {}
        if applied.get("ok"):
            if any(str(p).startswith(("shared/", "judge/")) for p in paths):
                store.mark_judge_pending_restart(patch_id, paths)
            restart_info = recovery.schedule_subagent_restart(reason=f"judge_code_patch:{eval_no}")
        opt_id = store.record_optimization(
            eval_no, atype, target_key, before=None,
            after={"patch_id": patch_id, "applied": applied}, snapshot={"patch_id": patch_id},
            verification={**verification, "restart": restart_info},
            status="success" if applied.get("ok") else "failed", mysql_config=mysql_config,
        )
        return {"ok": bool(applied.get("ok")), "action_type": atype, "target_key": target_key,
                "verification": verification, "optimization_id": opt_id,
                "restart": restart_info, "error": applied.get("error")}
    if atype in ("guard_replace", "guard_keep"):
        from shared.evolution import guards
        res = guards.apply_judge_guard_decision(action, eval_no=eval_no, mysql_config=mysql_config)
        return res
    if atype == "rag_maintenance":
        from shared.evolution import rag_lifecycle
        agent = action.get("agent") or action.get("agent_name")
        category = action.get("category")
        if agent and category:
            res = rag_lifecycle.maintain_rag_category(agent, category, eval_no=eval_no, mysql_config=mysql_config)
        else:
            agents = [agent] if agent else None
            res = {"ok": True, "action_type": "rag_maintenance", "results": rag_lifecycle.maintain_all_rag(agents=agents, eval_no=eval_no, mysql_config=mysql_config)}
        res.setdefault("action_type", "rag_maintenance")
        return res
    return {"ok": False, "action_type": atype, "error": f"不支持的优化动作: {atype}"}


def rollback_optimization(opt_id: int, mysql_config=None) -> Dict[str, Any]:
    opt = store.get_optimization(opt_id, mysql_config=mysql_config)
    if not opt:
        return {"ok": False, "error": "优化记录不存在"}
    if opt.get("rolled_back"):
        return {"ok": False, "error": "已回滚"}
    atype = opt.get("action_type")
    snap = opt.get("snapshot") or {}
    if atype == "rag_compress" and isinstance(snap, dict) and snap.get("rows"):
        table = snap.get("table") or f"rag_experiences_{snap.get('agent')}"
        conn = _connect(_cfg(mysql_config))
        try:
            cur = conn.cursor()
            for r in snap["rows"]:
                cur.execute(
                    f"UPDATE `{table}` SET instruction=%s, events_json=%s WHERE id=%s",
                    (r["before_instruction"], r["before_events_json"], r["id"]),
                )
            cur.close()
        finally:
            conn.close()
        store.mark_optimization_rolled_back(opt_id, mysql_config=mysql_config)
        return {"ok": True, "action_type": atype, "restored": len(snap["rows"])}
    if atype == "tool_meta_patch" and isinstance(snap, dict) and snap.get("version_id"):
        from shared.selfheal.verify.schema_gate import rollback_tool_meta
        res = rollback_tool_meta(int(snap["version_id"]), mysql_config=mysql_config)
        if res.get("ok"):
            store.mark_optimization_rolled_back(opt_id, mysql_config=mysql_config)
        return res
    if atype == "code_patch" and isinstance(snap, dict) and snap.get("patch_id"):
        from shared.selfheal.verify import code_gate
        res = code_gate.rollback_code_patch(snap["patch_id"], mysql_config=mysql_config)
        if res.get("ok"):
            store.mark_optimization_rolled_back(opt_id, mysql_config=mysql_config)
        return res
    if atype == "state_meta_patch" and isinstance(snap, dict) and snap.get("state_id"):
        conn = _connect(_cfg(mysql_config))
        try:
            cur = conn.cursor()
            cur.execute("UPDATE agent_states SET description=%s, updated_at=NOW() WHERE agent_name=%s AND state_id=%s",
                        (snap.get("description", ""), snap.get("agent_name"), snap.get("state_id")))
            cur.close()
        finally:
            conn.close()
        store.mark_optimization_rolled_back(opt_id, mysql_config=mysql_config)
        return {"ok": True, "action_type": atype}
    if atype == "rag_maintenance":
        from shared.evolution import rag_lifecycle
        return rag_lifecycle.rollback_rag_maintenance(opt_id, mysql_config=mysql_config)
    return {"ok": False, "error": f"该动作不支持自动回滚: {atype}"}
