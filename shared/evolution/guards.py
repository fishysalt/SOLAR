"""统一动态防线/拦截规则库（确定性执行，Judge 按分数门控介入更换）。

作用域：
- agent_state: 每个子 Agent 每个状态最多 1 条活跃规则，可作用于该状态的提示词精简提示；
- engineer_intake: Engineer 最多 3 条活跃规则，作用于失败入口拦截与确定性自动处理。

分数：近期战绩/时效性量化；成功稳定加分，错杀/误导重扣分；无命中随时效衰减。
Judge 仅当非当勤（候选/待命）规则分数超过现任规则时，才综合分析近期任务决定是否更换。
同一 task_id 最多被防线拦截一次；拦截后仍失败则下一次直接走正常 Engineer 流程。
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import pymysql

from shared.config import get_mysql_config

_ENSURED = set()
_LOCK = threading.Lock()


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


def _loads(v, default):
    try:
        if isinstance(v, (dict, list)):
            return v
        return json.loads(v) if v else default
    except Exception:
        return default


def ensure_guard_tables(mysql_config=None) -> None:
    cfg = _cfg(mysql_config)
    key = (cfg.get("host"), cfg.get("port"), cfg.get("database"))
    with _LOCK:
        if key in _ENSURED:
            return
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS evolution_guards (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                scope_type VARCHAR(30) NOT NULL,
                agent_name VARCHAR(50) DEFAULT '',
                state_id VARCHAR(100) DEFAULT '',
                status VARCHAR(20) DEFAULT 'candidate',
                failure_signature VARCHAR(240) DEFAULT '',
                condition_json LONGTEXT,
                action_type VARCHAR(50) DEFAULT '',
                action_json LONGTEXT,
                score FLOAT NOT NULL DEFAULT 0.5,
                evidence_count INT DEFAULT 0,
                success_count INT DEFAULT 0,
                fail_count INT DEFAULT 0,
                recent_json TEXT,
                last_used_at DATETIME NULL,
                created_by_eval_no BIGINT DEFAULT 0,
                version INT DEFAULT 1,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                KEY idx_scope (scope_type, agent_name, state_id, status),
                KEY idx_status (status)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS evolution_guard_usage (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                guard_id BIGINT NOT NULL,
                task_id VARCHAR(120) NOT NULL,
                agent_name VARCHAR(50) DEFAULT '',
                scope_type VARCHAR(30) DEFAULT '',
                state_id VARCHAR(100) DEFAULT '',
                hit_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                outcome TINYINT DEFAULT NULL,
                task_score FLOAT NULL,
                meta_json LONGTEXT,
                finished_at DATETIME NULL,
                KEY idx_guard (guard_id),
                KEY idx_task (task_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS evolution_guard_task_hits (
                task_id VARCHAR(120) PRIMARY KEY,
                guard_id BIGINT NOT NULL,
                scope_type VARCHAR(30) DEFAULT '',
                agent_name VARCHAR(50) DEFAULT '',
                state_id VARCHAR(100) DEFAULT '',
                hit_at DATETIME DEFAULT CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.close()
    finally:
        conn.close()
    with _LOCK:
        _ENSURED.add(key)


# ========== 分数与时效 ==========

def effective_guard_score(rule: Dict[str, Any]) -> float:
    score = max(0.0, min(1.0, float(rule.get("score") or 0.0)))
    last = rule.get("last_used_at") or rule.get("updated_at") or rule.get("created_at")
    if isinstance(last, datetime):
        days = max(0.0, (datetime.now() - last).total_seconds() / 86400.0)
        decay_days = _env_float("GUARD_RECENCY_DAYS", 30.0)
        score *= math.exp(-days / max(1.0, decay_days))
    return score


def _is_blocked(conn, task_id: str) -> bool:
    if not task_id:
        return False
    cur = conn.cursor()
    cur.execute("SELECT guard_id FROM evolution_guard_task_hits WHERE task_id=%s", (str(task_id),))
    row = cur.fetchone()
    cur.close()
    return bool(row)


def is_task_guard_blocked(task_id: str, mysql_config=None) -> bool:
    try:
        ensure_guard_tables(mysql_config)
        conn = _connect(_cfg(mysql_config))
        try:
            return _is_blocked(conn, str(task_id))
        finally:
            conn.close()
    except Exception:
        return False


def record_guard_hit(
    guard: Dict[str, Any], task_id: str, agent_name: str,
    state_id: str = "", meta: Optional[Dict[str, Any]] = None, mysql_config=None,
) -> bool:
    """记录一次拦截命中；同一 task_id 只允许命中一次（返回 False 表示已拦截过）。"""
    ensure_guard_tables(mysql_config)
    if not task_id:
        return False
    conn = _connect(_cfg(mysql_config))
    try:
        if _is_blocked(conn, str(task_id)):
            return False
        cur = conn.cursor()
        cur.execute(
            """
            INSERT IGNORE INTO evolution_guard_task_hits
                (task_id, guard_id, scope_type, agent_name, state_id)
            VALUES (%s,%s,%s,%s,%s)
            """,
            (str(task_id), int(guard["id"]), guard.get("scope_type", ""), agent_name or "",
             state_id or guard.get("state_id", "")),
        )
        if cur.rowcount == 0:
            cur.close()
            return False
        cur.execute(
            """
            INSERT INTO evolution_guard_usage
                (guard_id, task_id, agent_name, scope_type, state_id, meta_json)
            VALUES (%s,%s,%s,%s,%s,%s)
            """,
            (int(guard["id"]), str(task_id), agent_name or "", guard.get("scope_type", ""),
             state_id or guard.get("state_id", ""), json.dumps(meta or {}, ensure_ascii=False, default=str)[:4000]),
        )
        cur.execute(
            "UPDATE evolution_guards SET last_used_at=NOW(), evidence_count=evidence_count+1 WHERE id=%s",
            (int(guard["id"]),),
        )
        cur.close()
        return True
    finally:
        conn.close()


def record_task_outcome(
    agent_name: str, task_id: str, success: bool, score: Optional[float] = None,
    mysql_config=None,
) -> int:
    """任务结束回填防线战绩：成功稳定小幅加分；失败/误导重扣分。"""
    if not task_id:
        return 0
    try:
        ensure_guard_tables(mysql_config)
        conn = _connect(_cfg(mysql_config))
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT * FROM evolution_guard_usage WHERE task_id=%s AND outcome IS NULL",
                (str(task_id),),
            )
            rows = cur.fetchall()
            if not rows:
                return 0
            success_delta = _env_float("GUARD_SUCCESS_DELTA", 0.02)
            fail_penalty = _env_float("GUARD_FAIL_PENALTY", 0.20)
            for u in rows:
                cur.execute(
                    "UPDATE evolution_guard_usage SET outcome=%s, task_score=%s, finished_at=NOW() WHERE id=%s",
                    (1 if success else 0, score, u["id"]),
                )
                cur.execute("SELECT * FROM evolution_guards WHERE id=%s", (u["guard_id"],))
                g = cur.fetchone()
                if not g:
                    continue
                delta = success_delta if success else -fail_penalty
                new_score = max(0.0, min(1.0, float(g.get("score") or 0.5) + delta))
                try:
                    recent = _loads(g.get("recent_json"), [])
                except Exception:
                    recent = []
                if not isinstance(recent, list):
                    recent = []
                recent.append(1 if success else 0)
                recent = recent[-20:]
                cur.execute(
                    """
                    UPDATE evolution_guards
                    SET score=%s, success_count=success_count+%s, fail_count=fail_count+%s,
                        recent_json=%s, last_used_at=NOW()
                    WHERE id=%s
                    """,
                    (new_score, 1 if success else 0, 0 if success else 1,
                     json.dumps(recent), int(g["id"])),
                )
            cur.close()
            return len(rows)
        finally:
            conn.close()
    except Exception:
        return 0


def on_task_scored(agent_name: str, task_id: str, score: float, mysql_config=None) -> None:
    """评分落库后回填防线使用记录的任务得分（不改已计算的防线战绩方向）。"""
    try:
        ensure_guard_tables(mysql_config)
        conn = _connect(_cfg(mysql_config))
        try:
            cur = conn.cursor()
            cur.execute(
                "UPDATE evolution_guard_usage SET task_score=%s WHERE task_id=%s",
                (float(score), str(task_id)),
            )
            cur.close()
        finally:
            conn.close()
    except Exception:
        pass


# ========== 条件匹配与运行时应用 ==========

def condition_matches(cond: Dict[str, Any], context: Dict[str, Any]) -> bool:
    if not isinstance(cond, dict):
        return False
    cond = cond.get("conditions") if isinstance(cond.get("conditions"), dict) else cond
    ctx = context or {}
    instruction = str(ctx.get("instruction") or "")
    error_text = str(ctx.get("error_text") or ctx.get("error") or "")
    tool_names = [str(x) for x in (ctx.get("tool_names") or []) if x]
    checks = 0
    if cond.get("source_agent"):
        checks += 1
        if str(ctx.get("source_agent") or ctx.get("agent_name") or "") != str(cond["source_agent"]):
            return False
    if cond.get("agent_name"):
        checks += 1
        if str(ctx.get("agent_name") or "") != str(cond["agent_name"]):
            return False
    if cond.get("tool_name"):
        checks += 1
        tn = str(cond["tool_name"])
        if tn not in tool_names and tn.lower() not in instruction.lower():
            return False
    if cond.get("error_type"):
        checks += 1
        et = str(ctx.get("error_type") or "")
        if et != str(cond["error_type"]):
            return False
    if cond.get("error_regex"):
        checks += 1
        try:
            if not re.search(str(cond["error_regex"]), error_text, re.I | re.S):
                return False
        except Exception:
            return False
    if cond.get("instruction_regex"):
        checks += 1
        try:
            if not re.search(str(cond["instruction_regex"]), instruction, re.I | re.S):
                return False
        except Exception:
            return False
    if isinstance(cond.get("instruction_keywords"), list) and cond["instruction_keywords"]:
        checks += 1
        low = instruction.lower()
        if not any(str(kw).lower() in low for kw in cond["instruction_keywords"] if str(kw).strip()):
            return False
    return checks > 0


def _active_rules(scope_type: str, agent_name: Optional[str] = None, state_id: Optional[str] = None,
                  mysql_config=None) -> List[Dict[str, Any]]:
    ensure_guard_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        sql = "SELECT * FROM evolution_guards WHERE status='active' AND scope_type=%s"
        params: List[Any] = [scope_type]
        if agent_name is not None:
            sql += " AND agent_name=%s"
            params.append(agent_name)
        if state_id is not None:
            sql += " AND state_id=%s"
            params.append(state_id)
        cur.execute(sql, tuple(params))
        rows = cur.fetchall()
        cur.close()
        for r in rows:
            r["condition"] = _loads(r.get("condition_json"), {})
            r["action"] = _loads(r.get("action_json"), {})
            r["effective_score"] = effective_guard_score(r)
        rows.sort(key=lambda r: -float(r.get("effective_score") or 0))
        return rows
    finally:
        conn.close()


def _task_guard_context(agent_name: str, task: Any) -> Dict[str, Any]:
    tool_names: List[str] = []
    error_text = str(getattr(task, "error", "") or "")
    error_type = str(getattr(task, "_last_error_type", "") or "")
    events = list(getattr(task, "tool_events", None) or [])
    for ev in events[-6:]:
        if isinstance(ev, dict):
            tn = ev.get("tool") or ev.get("tool_name")
            if tn:
                tool_names.append(str(tn))
            if ev.get("error"):
                error_text = str(ev.get("error"))
                try:
                    from shared.selfheal.classifier import classify_error
                    cls = classify_error(error_text, {})
                    if cls.get("matched"):
                        error_type = cls.get("error_type", "")
                except Exception:
                    pass
    return {
        "agent_name": agent_name,
        "instruction": str(getattr(task, "instruction", "") or ""),
        "error_text": error_text,
        "error_type": error_type,
        "tool_names": tool_names,
        "state_path": list(getattr(task, "state_path", None) or []),
        "source_agent": "",
    }


def collect_prompt_guard_hint(agent_name: str, task: Any, mysql_config=None) -> str:
    """子 Agent 状态提示词前置防线：命中即标记拦截（每个 task_id 最多一次）。"""
    task_id = str(getattr(task, "task_id", "") or "")
    if not task_id:
        return ""
    try:
        if getattr(task, "_guard_hint_applied", False):
            return ""
        if is_task_guard_blocked(task_id, mysql_config=mysql_config):
            return ""
        rules = _active_rules("agent_state", agent_name=agent_name, mysql_config=mysql_config)
        if not rules:
            return ""
        ctx = _task_guard_context(agent_name, task)
        for rule in rules:
            if not condition_matches(rule.get("condition") or {}, ctx):
                continue
            action = rule.get("action") or {}
            hint = str(action.get("hint") or "").strip()
            if not hint:
                continue
            ok = record_guard_hit(rule, task_id, agent_name, rule.get("state_id", ""),
                                  {"stage": "prompt", "hint": hint}, mysql_config=mysql_config)
            if not ok:
                return ""
            try:
                task._guard_hint_applied = True
                task._guard_hit_id = int(rule["id"])
                task._guard_hit_scope = "agent_state"
            except Exception:
                pass
            return f"【状态前置防线提示（{rule.get('state_id') or 'state'}）】{hint}"
        return ""
    except Exception:
        return ""


def check_engineer_intake_guard(
    task: Any, ctx: Dict[str, Any], classification: Dict[str, Any], mysql_config=None,
) -> Optional[Dict[str, Any]]:
    """Engineer 入口拦截/自动处理；返回命中的规则或 None，每个任务最多命中一次。"""
    try:
        task_id = str(ctx.get("task_id") or getattr(task, "task_id", "") or "")
        if not task_id or is_task_guard_blocked(task_id, mysql_config=mysql_config):
            return None
        rules = _active_rules("engineer_intake", mysql_config=mysql_config)
        if not rules:
            return None
        context = ctx.get("context") if isinstance(ctx.get("context"), dict) else {}
        tool_names = []
        for ev in (context.get("tool_events") or [])[-8:]:
            if isinstance(ev, dict) and (ev.get("tool") or ev.get("tool_name")):
                tool_names.append(str(ev.get("tool") or ev.get("tool_name")))
        error_text = str(ctx.get("current_error") or ctx.get("error") or "")
        et = str((classification or {}).get("error_type") or ctx.get("error_type") or "")
        match_ctx = {
            "agent_name": str(ctx.get("source_agent") or ""),
            "source_agent": str(ctx.get("source_agent") or ""),
            "instruction": str(ctx.get("instruction") or ""),
            "error_text": error_text,
            "error_type": et,
            "tool_names": tool_names,
            "state_path": list(context.get("state_path") or []),
        }
        for rule in rules:
            if not condition_matches(rule.get("condition") or {}, match_ctx):
                continue
            ok = record_guard_hit(rule, task_id, str(ctx.get("source_agent") or ""), rule.get("state_id", ""),
                                  {"stage": "engineer_intake", "error_type": et}, mysql_config=mysql_config)
            if not ok:
                return None
            try:
                task._guard_hit_id = int(rule["id"])
                task._guard_hit_scope = "engineer_intake"
            except Exception:
                pass
            return rule
        return None
    except Exception:
        return None


# ========== 候选规则挖掘与 Judge 门控评审 ==========

def _normalize_error_key(error_text: str, error_type: str, tool_names: List[str]) -> str:
    tool_part = ",".join(tool_names[:2]) or "no_tool"
    txt = re.sub(r"\d{2,}", "#", str(error_text or "").lower())
    txt = re.sub(r"\s+", " ", txt).strip()
    return f"{error_type or 'unknown'}|{tool_part}|{txt[:50]}"


def _hint_for_action(action_type: str, tool_name: str = "") -> str:
    mapping = {
        "transient_wait_retry": "外部调用出现瞬时/限流失败时，先退避等待后重试，不要立即改写任务结构。",
        "config_located": "执行前先确认所需配置/环境变量或文件存在，缺失时明确报出缺失项。",
        "reuse_existing_tool": f"工具缺失时优先复用已有工具或 MCP 工具{'（' + tool_name + '）' if tool_name else ''}。",
        "generate_local_tool": f"工具缺失时优先生成最小本地工具并先用原始参数验证{'（' + tool_name + '）' if tool_name else ''}。",
        "usage_replan": "调用工具前先核对参数/工具选择与任务要求，避免重复无效调用。",
        "rag_replan": "参考经验与本任务不匹配时，重新选择更相关的经验并精简提示后再执行。",
        "retry_target_subagent": "重试前先定位上次失败原因并保持任务目标不变。",
    }
    return mapping.get(action_type, "执行本状态前先核对任务输入与上次失败原因，避免重复同类错误。")


def _most_common_action(attempts: List[Dict[str, Any]]) -> str:
    counts: Dict[str, int] = {}
    for a in attempts:
        at = str(a.get("action_type") or "").strip()
        if not at or at == "initial_failure":
            continue
        counts[at] = counts.get(at, 0) + 1
    if not counts:
        return ""
    return max(counts.items(), key=lambda kv: kv[1])[0]


STATE_FOR_ENGINEER_GUARD = {
    "transient": "heal_transient",
    "config_env": "heal_config",
    "capability_gap": "heal_capability",
    "usage_error": "heal_usage",
}


def _insert_or_update_candidate(
    conn, scope_type: str, agent_name: str, state_id: str,
    signature: str, condition: Dict[str, Any], action_type: str, action: Dict[str, Any],
    score: float, success_count: int, fail_count: int, eval_no: int = 0,
) -> Optional[int]:
    cur = conn.cursor()
    cur.execute(
        """
        SELECT * FROM evolution_guards
        WHERE scope_type=%s AND agent_name=%s AND state_id=%s AND failure_signature=%s
          AND status IN ('active','candidate','standby')
        ORDER BY FIELD(status,'active','candidate','standby'), id DESC LIMIT 1
        """,
        (scope_type, agent_name or "", state_id or "", signature),
    )
    existing = cur.fetchone()
    if existing:
        # 现任/待命防线保留真实战绩分数（错杀重扣分不会被历史挖掘重置）
        if existing.get("status") in ("active", "standby"):
            cur.close()
            return int(existing["id"])
        cur.execute(
            """
            UPDATE evolution_guards
            SET condition_json=%s, action_type=%s, action_json=%s, score=%s,
                evidence_count=evidence_count+1, updated_at=NOW()
            WHERE id=%s
            """,
            (json.dumps(condition, ensure_ascii=False), action_type,
             json.dumps(action, ensure_ascii=False), float(score), int(existing["id"])),
        )
        cur.close()
        return int(existing["id"])
    # 同一作用域最多保留 3 条候选，避免候选池无限膨胀
    cur.execute(
        "SELECT id FROM evolution_guards WHERE scope_type=%s AND agent_name=%s AND state_id=%s "
        "AND status='candidate' ORDER BY updated_at ASC",
        (scope_type, agent_name or "", state_id or ""),
    )
    old = [int(r["id"]) for r in cur.fetchall()]
    if len(old) >= 3:
        cur.execute("DELETE FROM evolution_guards WHERE id IN (%s)" % ",".join(["%s"] * (len(old) - 2)), tuple(old[:len(old) - 2]))
    cur.execute(
        """
        INSERT INTO evolution_guards
            (scope_type, agent_name, state_id, status, failure_signature,
             condition_json, action_type, action_json, score, evidence_count,
             success_count, fail_count, created_by_eval_no)
        VALUES (%s,%s,%s,'candidate',%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """,
        (scope_type, agent_name or "", state_id or "", signature,
         json.dumps(condition, ensure_ascii=False), action_type,
         json.dumps(action, ensure_ascii=False), float(score),
         success_count + fail_count, success_count, fail_count, eval_no),
    )
    new_id = int(cur.lastrowid)
    cur.close()
    return new_id


def refresh_candidates(eval_no: int = 0, mysql_config=None) -> Dict[str, int]:
    """从近期自愈案件确定性挖掘高门槛候选防线（无 LLM）。"""
    ensure_guard_tables(mysql_config)
    cfg = _cfg(mysql_config)
    min_occ = _env_int("GUARD_MIN_OCCURRENCES", 2)
    min_success = _env_float("GUARD_MIN_SUCCESS_RATE", 0.7)
    max_per_sig = 20
    conn = _connect(cfg)
    created = updated = 0
    try:
        cur = conn.cursor()
        try:
            cur.execute("SELECT * FROM selfheal_cases ORDER BY id DESC LIMIT 300")
            cases = cur.fetchall()
        except Exception:
            cases = []
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for c in cases:
            ctx = _loads(c.get("context_json"), {})
            if not isinstance(ctx, dict):
                ctx = {}
            context = ctx.get("context") if isinstance(ctx.get("context"), dict) else {}
            state_path = list(ctx.get("state_path") or context.get("state_path") or [])
            target_state = state_path[-1] if state_path else "call_tool"
            if target_state in ("reply", "fail"):
                target_state = "call_tool"
            tool_names = []
            for ev in (context.get("tool_events") or ctx.get("tool_events") or [])[-8:]:
                if isinstance(ev, dict) and (ev.get("tool") or ev.get("tool_name")):
                    if ev.get("success") is False or ev.get("error"):
                        tool_names.append(str(ev.get("tool") or ev.get("tool_name")))
            error_text = str(ctx.get("current_error") or ctx.get("task_error") or ctx.get("error") or c.get("final_error") or "")
            error_type = str(c.get("error_type") or ctx.get("error_type") or "unknown")
            source = str(c.get("source_agent") or ctx.get("source_agent") or "")
            if not source or source == "engineer":
                continue
            sig = _normalize_error_key(error_text, error_type, tool_names)
            groups.setdefault(sig, []).append({
                "case": c, "source": source, "target_state": target_state,
                "tool_name": tool_names[0] if tool_names else "",
                "error_type": error_type, "instruction": str(c.get("original_instruction") or ""),
                "error_text": error_text, "success": str(c.get("status") or "") == "success",
                "repair_id": c.get("repair_id", ""),
            })
        for sig, items in groups.items():
            successes = [x for x in items if x["success"]]
            failures = [x for x in items if not x["success"]]
            succ_n, fail_n = len(successes), len(failures)
            if succ_n < min_occ or succ_n / max(1, succ_n + fail_n) < min_success:
                continue
            source = successes[-1]["source"]
            target_state = successes[-1]["target_state"]
            tool_name = successes[-1]["tool_name"]
            error_type = successes[-1]["error_type"]
            # 成功案例的常见修复动作
            action_counts: Dict[str, int] = {}
            for item in successes[:20]:
                cur.execute("SELECT action_type FROM selfheal_attempts WHERE repair_id=%s", (item["repair_id"],))
                acts = [str((a or {}).get("action_type") or "") for a in cur.fetchall()] if cur else []
                act = ""
                for a in acts:
                    if a and a != "initial_failure":
                        act = a
                        break
                if act:
                    action_counts[act] = action_counts.get(act, 0) + 1
            best_action = max(action_counts.items(), key=lambda kv: kv[1])[0] if action_counts else ""
            score = max(0.05, min(0.95, 0.45 + 0.05 * succ_n - 0.25 * fail_n))
            # 1) Engineer 入口自动处理规则（仅已知确定性错误类型）
            forced_state = STATE_FOR_ENGINEER_GUARD.get(error_type)
            if forced_state:
                cond = {"source_agent": source, "error_type": error_type}
                if tool_name:
                    cond["tool_name"] = tool_name
                action = {"forced_state": forced_state, "classification": {"matched": True, "error_type": error_type, "source": "guard"}, "reason": f"历史高置信模式({succ_n}成功/{fail_n}失败)"}
                rid = _insert_or_update_candidate(
                    conn, "engineer_intake", "engineer", "intake", sig, cond,
                    "engineer_auto_state", action, score, succ_n, fail_n, eval_no,
                )
                if rid:
                    created += 1
            # 2) 子 Agent 状态提示防线（每状态最多1条活跃）
            hint = _hint_for_action(best_action or ("generate_local_tool" if "tool" in error_type or tool_name else "retry_target_subagent"), tool_name)
            cond2: Dict[str, Any] = {"source_agent": source}
            if tool_name:
                cond2["tool_name"] = tool_name
            else:
                kws = [t for t in re.findall(r"[\u4e00-\u9fff]{2,6}|[a-zA-Z_]{3,}", successes[-1]["instruction"])[:2]]
                if kws:
                    cond2["instruction_keywords"] = kws
                else:
                    continue
            action2 = {"hint": hint}
            rid2 = _insert_or_update_candidate(
                conn, "agent_state", source, target_state, sig + "|state", cond2,
                "prompt_hint", action2, score, succ_n, fail_n, eval_no,
            )
            if rid2:
                updated += 1
        cur.close()
    finally:
        conn.close()
    return {"created": created, "updated": updated}


def prepare_guard_review(eval_no: int = 0, mysql_config=None) -> List[Dict[str, Any]]:
    """计算候选 vs 现任分数；仅当候补分数超过现任时生成 Judge 评审提案。"""
    ensure_guard_tables(mysql_config)
    refresh_candidates(eval_no=eval_no, mysql_config=mysql_config)
    min_candidate = _env_float("GUARD_MIN_CANDIDATE_SCORE", 0.55)
    conn = _connect(_cfg(mysql_config))
    proposals: List[Dict[str, Any]] = []
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM evolution_guards WHERE status IN ('active','candidate','standby') ORDER BY id")
        rows = cur.fetchall()
        cur.close()
        for r in rows:
            r["condition"] = _loads(r.get("condition_json"), {})
            r["action"] = _loads(r.get("action_json"), {})
            r["effective_score"] = effective_guard_score(r)
        by_scope: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
        for r in rows:
            by_scope.setdefault((r["scope_type"], r.get("agent_name") or "", r.get("state_id") or ""), []).append(r)
        # 1) agent_state: 每 Agent+状态 1 条现任，候选/待命超过现任才提案
        for (scope_type, agent, state), group in by_scope.items():
            if scope_type != "agent_state":
                continue
            active = [g for g in group if g["status"] == "active"]
            incumbents = active[:1]
            incumbent = incumbents[0] if incumbents else None
            cands = [g for g in group if g["status"] in ("candidate", "standby")]
            if not cands:
                continue
            best_c = max(cands, key=lambda g: g["effective_score"])
            if incumbent is None:
                if best_c["effective_score"] >= min_candidate - 1e-6:
                    proposals.append(_make_proposal(incumbent, best_c, agent, state, scope_type))
            elif best_c["effective_score"] > incumbent["effective_score"]:
                proposals.append(_make_proposal(incumbent, best_c, agent, state, scope_type))
        # 2) engineer_intake: 最多 3 条活跃；候选超过最低现任才提案
        eng = by_scope.get(("engineer_intake", "engineer", "intake"), [])
        active = [g for g in eng if g["status"] == "active"]
        cands = [g for g in eng if g["status"] in ("candidate", "standby")]
        if cands:
            cands_sorted = sorted(cands, key=lambda g: -g["effective_score"])
            if len(active) < 3:
                best_c = cands_sorted[0]
                if best_c["effective_score"] >= min_candidate - 1e-6:
                    proposals.append(_make_proposal(None, best_c, "engineer", "intake", "engineer_intake"))
            else:
                lowest = min(active, key=lambda g: g["effective_score"])
                best_c = cands_sorted[0]
                if best_c["effective_score"] > lowest["effective_score"]:
                    proposals.append(_make_proposal(lowest, best_c, "engineer", "intake", "engineer_intake"))
        # 附加近期任务摘要帮助 Judge 综合分析
        try:
            cur = conn.cursor()
            cur.execute("SELECT task_id, source_agent, error_type, status FROM selfheal_cases ORDER BY id DESC LIMIT 8")
            recent = cur.fetchall()
            cur.close()
            for p in proposals:
                p["recent_tasks"] = [
                    {"task_id": r["task_id"], "source_agent": r["source_agent"],
                     "error_type": r["error_type"], "status": r["status"]} for r in recent
                ]
        except Exception:
            pass
    finally:
        conn.close()
    return proposals


def _make_proposal(incumbent: Optional[Dict[str, Any]], candidate: Dict[str, Any],
                   agent: str, state: str, scope_type: str) -> Dict[str, Any]:
    return {
        "proposal_id": f"{scope_type}:{agent}:{state}:{candidate['id']}",
        "scope_type": scope_type, "agent_name": agent, "state_id": state,
        "candidate_id": int(candidate["id"]),
        "candidate_signature": candidate.get("failure_signature"),
        "candidate_condition": candidate.get("condition"),
        "candidate_action_type": candidate.get("action_type"),
        "candidate_action": candidate.get("action"),
        "candidate_score": round(float(candidate["effective_score"]), 4),
        "incumbent_id": int(incumbent["id"]) if incumbent else None,
        "incumbent_signature": incumbent.get("failure_signature") if incumbent else None,
        "incumbent_action": incumbent.get("action") if incumbent else None,
        "incumbent_score": round(float(incumbent["effective_score"]), 4) if incumbent else 0.0,
    }


def apply_judge_guard_decision(action: Dict[str, Any], eval_no: int, mysql_config=None) -> Dict[str, Any]:
    """Judge 决定替换/启用候选防线；保留前任到 standby 并记录优化历史。"""
    decision = str(action.get("decision") or "replace").lower()
    if decision == "keep":
        return {"ok": True, "action_type": "guard_keep", "status": "skipped", "message": "Judge 决定保持现任防线"}
    candidate_id = action.get("candidate_id")
    incumbent_id = action.get("incumbent_id")
    proposal_id = action.get("proposal_id")
    ensure_guard_tables(mysql_config)
    # 若 Judge 只给了 proposal_id，从当前重新计算的提案中找到对应候选/现任
    if (not candidate_id) and proposal_id:
        for p in prepare_guard_review(eval_no=eval_no, mysql_config=mysql_config):
            if p["proposal_id"] == proposal_id:
                candidate_id = p["candidate_id"]
                incumbent_id = p["incumbent_id"] or incumbent_id
                break
    if not candidate_id:
        return {"ok": False, "action_type": "guard_replace", "error": "缺少 candidate_id/proposal_id"}
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM evolution_guards WHERE id=%s", (int(candidate_id),))
        cand = cur.fetchone()
        if not cand:
            return {"ok": False, "action_type": "guard_replace", "error": "候选防线不存在"}
        if cand.get("status") == "active":
            return {"ok": False, "action_type": "guard_replace", "error": "候选防线已经是现任"}
        scope_type = cand["scope_type"]
        agent = cand.get("agent_name") or ""
        state = cand.get("state_id") or ""
        # 槽位限制
        if scope_type == "agent_state":
            cur.execute(
                "SELECT id FROM evolution_guards WHERE scope_type='agent_state' AND agent_name=%s AND state_id=%s AND status='active'",
                (agent, state),
            )
            slots = cur.fetchall()
        else:
            cur.execute("SELECT id FROM evolution_guards WHERE scope_type='engineer_intake' AND status='active' ORDER BY id")
            slots = cur.fetchall()
        max_slots = 1 if scope_type == "agent_state" else 3
        # 排除已经是候选本身的活跃（不应该）
        active_ids = [int(r["id"]) for r in slots if int(r["id"]) != int(cand["id"])]
        retire_ids: List[int] = []
        if incumbent_id and int(incumbent_id) in active_ids:
            retire_ids = [int(incumbent_id)]
        elif len(active_ids) >= max_slots:
            # 替换最低分的现任
            cur.execute("SELECT * FROM evolution_guards WHERE id IN (%s)" % ",".join(["%s"] * len(active_ids)), tuple(active_ids))
            active_rows = cur.fetchall()
            active_rows.sort(key=effective_guard_score)
            retire_ids = [int(active_rows[0]["id"])]
        for rid in retire_ids:
            cur.execute("UPDATE evolution_guards SET status='standby', updated_at=NOW() WHERE id=%s", (rid,))
        cur.execute("UPDATE evolution_guards SET status='active', version=version+1, updated_at=NOW() WHERE id=%s", (int(cand["id"]),))
        cur.close()
    finally:
        conn.close()
    try:
        from shared.judge import store as judge_store
        opt = judge_store.record_optimization(
            eval_no, "guard_replace", f"guard:{scope_type}:{agent}:{state}",
            before={"retired": retire_ids}, after={"active": int(candidate_id)},
            snapshot={"candidate_id": int(candidate_id), "retired": retire_ids},
            verification={"ok": True}, status="success", mysql_config=mysql_config,
        )
    except Exception:
        opt = None
    return {"ok": True, "action_type": "guard_replace", "target_key": f"guard:{scope_type}:{agent}:{state}",
            "candidate_id": int(candidate_id), "retired": retire_ids, "optimization_id": opt}


def list_guards(mysql_config=None) -> List[Dict[str, Any]]:
    ensure_guard_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM evolution_guards ORDER BY scope_type, agent_name, state_id, status, id")
        rows = cur.fetchall()
        cur.close()
        for r in rows:
            r["condition"] = _loads(r.get("condition_json"), {})
            r["action"] = _loads(r.get("action_json"), {})
            r["effective_score"] = effective_guard_score(r)
        return rows
    finally:
        conn.close()
