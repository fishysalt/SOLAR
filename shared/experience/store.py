"""经验/知识线的 MySQL 存储、检索、价值评估与任务钩子（零 LLM）。"""

from __future__ import annotations

import json
import math
import re
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import pymysql

from shared.config import get_mysql_config
from .taxonomy import AGENTS, category_for_tool, default_categories, default_keywords

_SCHEMA_ENSURED: set = set()
_SCHEMA_LOCK = threading.Lock()


def reset_schema_cache():
    with _SCHEMA_LOCK:
        _SCHEMA_ENSURED.clear()


def _normalize_category(category: Optional[str]) -> str:
    raw = str(category or "").strip().lower()
    clean = re.sub(r"[^a-z0-9_]+", "_", raw).strip("_")
    return clean or "general"


def _agent(agent: str) -> str:
    if agent not in AGENTS:
        raise ValueError(f"unsupported experience agent: {agent}")
    return agent


def _tables(agent: str) -> Dict[str, str]:
    a = _agent(agent)
    return {
        "categories": f"rag_categories_{a}",
        "experiences": f"rag_experiences_{a}",
        "usage": f"rag_experience_usage_{a}",
        "tool_categories": f"rag_tool_categories_{a}",
    }


def _cfg(agent: str, mysql_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return dict(mysql_config) if mysql_config else get_mysql_config(agent)


def _connect(cfg: Dict[str, Any]):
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


def ensure_agent_experience_schema(agent: str, mysql_config: Optional[Dict[str, Any]] = None) -> None:
    """为单个 Agent 创建隔离的经验表，并写入默认类别。"""
    a = _agent(agent)
    cfg = _cfg(a, mysql_config)
    key = (cfg.get("host"), cfg.get("port"), cfg.get("database"), a)
    with _SCHEMA_LOCK:
        if key in _SCHEMA_ENSURED:
            return
    t = _tables(a)
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS `{t['categories']}` (
                id INT NOT NULL AUTO_INCREMENT,
                name VARCHAR(100) NOT NULL,
                description VARCHAR(500) DEFAULT '',
                keywords TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (id),
                UNIQUE KEY uk_name (name)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS `{t['tool_categories']}` (
                tool_name VARCHAR(150) NOT NULL,
                category VARCHAR(100) NOT NULL,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (tool_name)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS `{t['experiences']}` (
                id BIGINT NOT NULL AUTO_INCREMENT,
                segment_id VARCHAR(100) NOT NULL,
                parent_task_id VARCHAR(100) DEFAULT '',
                user_id VARCHAR(64) DEFAULT '',
                category VARCHAR(100) NOT NULL,
                instruction TEXT,
                events_json LONGTEXT,
                success TINYINT(1) NOT NULL DEFAULT 0,
                is_error TINYINT(1) NOT NULL DEFAULT 0,
                error TEXT,
                elapsed FLOAT DEFAULT 0,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (id),
                KEY idx_category_created (category, created_at),
                KEY idx_segment (segment_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS `{t['usage']}` (
                id BIGINT NOT NULL AUTO_INCREMENT,
                experience_id BIGINT NOT NULL,
                segment_id VARCHAR(100) NOT NULL,
                injected_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                outcome TINYINT DEFAULT NULL,
                finished_at DATETIME DEFAULT NULL,
                PRIMARY KEY (id),
                KEY idx_exp (experience_id),
                KEY idx_segment (segment_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        for cat in default_categories(a):
            cur.execute(
                f"INSERT IGNORE INTO `{t['categories']}` (name, description, keywords) VALUES (%s, %s, %s)",
                (cat, cat, json.dumps(default_keywords(cat), ensure_ascii=False)),
            )
        cur.close()
    finally:
        conn.close()
    with _SCHEMA_LOCK:
        _SCHEMA_ENSURED.add(key)


def _ensure_category_row(cur, table: str, category: str, keywords=None, description: str = None):
    cat = _normalize_category(category)
    kws = keywords if keywords is not None else default_keywords(cat)
    if not kws and cat != "general":
        kws = [cat.replace("_", " ")]
    cur.execute(
        f"INSERT IGNORE INTO `{table}` (name, description, keywords) VALUES (%s, %s, %s)",
        (cat, description or cat, json.dumps(list(kws or []), ensure_ascii=False)),
    )
    return cat


def register_tool_category(
    agent: str,
    tool_name: str,
    category: Optional[str] = None,
    keywords: Optional[List[str]] = None,
    description: str = None,
    mysql_config: Optional[Dict[str, Any]] = None,
    mirror_to_conductor: bool = True,
) -> str:
    """工具录入/加载时调用：创建或分配类别，并写入 Agent 自己的工具→类别映射。

    子 Agent 的能力类别会同步镜像一份到 conductor 的类别表（conductor 把子 Agent 视为复合工具）。
    """
    a = _agent(agent)
    ensure_agent_experience_schema(a, mysql_config)
    name = str(tool_name or "").strip()
    if not name:
        return "general"
    cat = _normalize_category(category) if category else category_for_tool(a, name)
    cfg = _cfg(a, mysql_config)
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        t = _tables(a)
        _ensure_category_row(cur, t["categories"], cat, keywords=keywords, description=description)
        cur.execute(
            f"""
            INSERT INTO `{t['tool_categories']}` (tool_name, category)
            VALUES (%s, %s)
            ON DUPLICATE KEY UPDATE category=VALUES(category), updated_at=NOW()
            """,
            (name, cat),
        )
        cur.close()
    finally:
        conn.close()

    if mirror_to_conductor and a != "conductor":
        try:
            ensure_agent_experience_schema("conductor", mysql_config)
            # conductor 与子 Agent 的类别词表一致（使用同一类别的默认关键词）
            ct = _tables("conductor")
            conn = _connect(_cfg("conductor", mysql_config))
            try:
                cur = conn.cursor()
                _ensure_category_row(cur, ct["categories"], cat, keywords=keywords, description=description)
                cur.close()
            finally:
                conn.close()
        except Exception:
            pass
    return cat


def get_tool_categories(agent: str, tool_name: str, mysql_config: Optional[Dict[str, Any]] = None) -> List[str]:
    """取工具绑定的类别列表（单类别返回 [cat]）；未录入的工具按静态规则自动补登记。"""
    a = _agent(agent)
    ensure_agent_experience_schema(a, mysql_config)
    t = _tables(a)
    cfg = _cfg(a, mysql_config)
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT category FROM `{t['tool_categories']}` WHERE tool_name=%s", (tool_name,))
        row = cur.fetchone()
        cur.close()
    finally:
        conn.close()
    if row:
        return [row["category"]]
    derived = category_for_tool(a, tool_name)
    register_tool_category(a, tool_name, category=derived, mysql_config=mysql_config)
    return [derived]


categories_for_tool = get_tool_categories


def load_categories(agent: str, mysql_config: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    a = _agent(agent)
    ensure_agent_experience_schema(a, mysql_config)
    t = _tables(a)
    conn = _connect(_cfg(a, mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT name, description, keywords FROM `{t['categories']}` ORDER BY id ASC")
        rows = cur.fetchall()
        cur.close()
        return rows
    finally:
        conn.close()


def _keyword_match(instruction: str, keyword: str) -> bool:
    kw = str(keyword or "").strip().lower()
    if not kw:
        return False
    text = instruction.lower()
    if re.search(r"[\u4e00-\u9fff]", kw):
        return kw in text
    return bool(re.search(r"(?<![a-z0-9_])" + re.escape(kw) + r"(?![a-z0-9_])", text))


def match_categories(agent: str, instruction: str, mysql_config: Optional[Dict[str, Any]] = None) -> List[str]:
    """按类别关键词对当前子任务指令做确定性的类别匹配；无命中返回 []。"""
    if not instruction:
        return []
    rows = load_categories(agent, mysql_config)
    scored: List[Tuple[int, str]] = []
    for row in rows:
        try:
            kws = json.loads(row.get("keywords") or "[]")
        except Exception:
            kws = []
        hits = sum(1 for kw in kws if _keyword_match(instruction, kw))
        if hits > 0:
            scored.append((hits, row["name"]))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [name for _, name in scored]


def _truncate_obj(obj: Any, limit: int = 6000) -> Any:
    if isinstance(obj, str):
        return obj if len(obj) <= limit else obj[:limit] + "...(truncated)"
    if isinstance(obj, dict):
        return {str(k): _truncate_obj(v, limit) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_truncate_obj(v, limit) for v in obj]
    if isinstance(obj, (int, float, bool)) or obj is None:
        return obj
    return _truncate_obj(str(obj), limit)


def record_experience(
    agent: str,
    segment_id: str,
    category: str,
    instruction: str,
    events: List[Dict[str, Any]],
    success: bool,
    *,
    error: str = "",
    elapsed: float = 0.0,
    user_id: str = "",
    parent_task_id: str = "",
    mysql_config: Optional[Dict[str, Any]] = None,
) -> int:
    """写入一条按类别拆分的经验（纯结构化数据，无 LLM）。"""
    a = _agent(agent)
    ensure_agent_experience_schema(a, mysql_config)
    cat = _normalize_category(category)
    t = _tables(a)
    cfg = _cfg(a, mysql_config)
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        _ensure_category_row(cur, t["categories"], cat)
        safe_events = _truncate_obj(events or [])
        cur.execute(
            f"""
            INSERT INTO `{t['experiences']}`
                (segment_id, parent_task_id, user_id, category, instruction, events_json,
                 success, is_error, error, elapsed)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                str(segment_id),
                str(parent_task_id or ""),
                str(user_id or ""),
                cat,
                str(instruction or "")[:4000],
                json.dumps(safe_events, ensure_ascii=False, default=str),
                1 if success else 0,
                0 if success else 1,
                str(error or "")[:4000],
                float(elapsed or 0.0),
            ),
        )
        exp_id = int(cur.lastrowid)
        cur.close()
        return exp_id
    finally:
        conn.close()


def _task_elapsed(task: Any) -> float:
    created = getattr(task, "created_at", None)
    completed = getattr(task, "completed_at", None) or datetime.now()
    try:
        if isinstance(created, datetime):
            return max(0.0, (completed - created).total_seconds())
    except Exception:
        pass
    return 0.0


def record_task_experience(
    agent: str,
    task: Any,
    success: bool,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> List[int]:
    """任务段结束时按实际调用工具的类别自动写入经验，返回写入的经验 id 列表。"""
    a = _agent(agent)
    events = list(getattr(task, "tool_events", None) or [])
    instruction = str(getattr(task, "instruction", "") or "")
    segment_id = str(getattr(task, "task_id", "") or "")
    user_id = str(getattr(task, "user_id", "") or "")
    parent_task_id = str(getattr(task, "parent_task_id", "") or "")
    error_text = str(getattr(task, "error", "") or "")

    groups: Dict[str, List[Dict[str, Any]]] = {}
    for ev in events:
        if not isinstance(ev, dict):
            continue
        cats = ev.get("categories") or []
        if isinstance(cats, str):
            cats = [cats]
        for cat in cats:
            c = _normalize_category(cat)
            groups.setdefault(c, []).append(ev)
    if not groups:
        if not success:
            # 失败但没有任何工具调用：落入 general 兜底经验（general 无检索关键词，不会被注入）
            groups["general"] = []
        else:
            return []

    ids: List[int] = []
    elapsed = _task_elapsed(task)
    for cat, cat_events in groups.items():
        err = error_text
        if not err:
            for ev in cat_events:
                if ev.get("error"):
                    err = str(ev["error"])[:500]
                    break
        exp_id = record_experience(
            a,
            segment_id=segment_id,
            category=cat,
            instruction=instruction,
            events=cat_events,
            success=success,
            error=err,
            elapsed=elapsed,
            user_id=user_id,
            parent_task_id=parent_task_id,
            mysql_config=mysql_config,
        )
        ids.append(exp_id)
    return ids


def extract_used_categories(agent: str, task: Any) -> List[str]:
    """从 task.tool_events 中提取本次任务实际用到的类别集合（保序去重）。"""
    out: List[str] = []
    for ev in list(getattr(task, "tool_events", None) or []):
        if not isinstance(ev, dict):
            continue
        cats = ev.get("categories") or []
        if isinstance(cats, str):
            cats = [cats]
        for cat in cats:
            c = _normalize_category(cat)
            if c not in out:
                out.append(c)
    return out


def record_injection(
    agent: str,
    experience_ids: List[int],
    segment_id: str,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> int:
    """记录某条经验被注入到哪个任务段（outcome 待任务结束时回填）。"""
    if not experience_ids:
        return 0
    a = _agent(agent)
    ensure_agent_experience_schema(a, mysql_config)
    t = _tables(a)
    conn = _connect(_cfg(a, mysql_config))
    count = 0
    try:
        cur = conn.cursor()
        for eid in dict.fromkeys(int(x) for x in experience_ids):
            cur.execute(
                f"INSERT INTO `{t['usage']}` (experience_id, segment_id, outcome) VALUES (%s, %s, NULL)",
                (eid, str(segment_id)),
            )
            count += 1
        cur.close()
    finally:
        conn.close()
    return count


def finalize_injection_outcomes(
    agent: str,
    segment_id: str,
    success: bool,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> int:
    """任务段结束时回填：本次注入的经验对本次任务是帮助成功还是失败。"""
    a = _agent(agent)
    ensure_agent_experience_schema(a, mysql_config)
    t = _tables(a)
    conn = _connect(_cfg(a, mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            f"""
            UPDATE `{t['usage']}`
            SET outcome=%s, finished_at=NOW()
            WHERE segment_id=%s AND outcome IS NULL
            """,
            (1 if success else 0, str(segment_id)),
        )
        changed = cur.rowcount
        cur.close()
        return int(changed)
    finally:
        conn.close()


def _tokenize(text: str) -> List[str]:
    text = str(text or "").lower()
    words = re.findall(r"[a-z0-9_]{2,}", text)
    zh = re.findall(r"[\u4e00-\u9fff]+", text)
    grams: List[str] = []
    for seg in zh:
        if len(seg) == 1:
            grams.append(seg)
        else:
            grams.extend(seg[i:i + 2] for i in range(len(seg) - 1))
    seen = set()
    out = []
    for tok in words + grams:
        if tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def _overlap(q_tokens: List[str], doc: str) -> float:
    q = set(q_tokens)
    d = set(_tokenize(doc))
    if not q or not d:
        return 0.0
    inter = q & d
    if not inter:
        return 0.0
    raw = sum(min(len(t), 8) for t in inter)
    denom = sum(min(len(t), 8) for t in q)
    return raw / max(1.0, denom)


def _recent_usage_stats(conn, usage_table: str, exp_ids: List[int]) -> Dict[int, Tuple[int, int]]:
    """返回 experience_id -> (最近10次已结束使用中的成功数, 总次数)。"""
    if not exp_ids:
        return {}
    ph = ",".join(["%s"] * len(exp_ids))
    cur = conn.cursor()
    cur.execute(
        f"SELECT experience_id, outcome FROM `{usage_table}` "
        f"WHERE experience_id IN ({ph}) AND outcome IS NOT NULL ORDER BY id DESC",
        tuple(exp_ids),
    )
    rows = cur.fetchall()
    cur.close()
    stats: Dict[int, List[int]] = {}
    for row in rows:
        eid = int(row["experience_id"])
        lst = stats.setdefault(eid, [])
        if len(lst) < 10:
            lst.append(1 if int(row["outcome"]) == 1 else 0)
    return {eid: (sum(lst), len(lst)) for eid, lst in stats.items()}


def _format_event_line(ev: Dict[str, Any], budget: int = 260) -> str:
    tool = ev.get("tool") or ev.get("tool_name") or "unknown"
    args = ev.get("args")
    try:
        args_s = json.dumps(args, ensure_ascii=False, default=str)
    except Exception:
        args_s = str(args)
    args_s = args_s[:160]
    if ev.get("success") is False or ev.get("error"):
        detail = f"失败: {str(ev.get('error') or 'unknown')[:220]}"
    else:
        detail = f"输出: {str(ev.get('result') or '')[:300]}"
    line = f"{tool}({args_s}) -> {detail}"
    return line[:budget]


def _format_experience_block(row: Dict[str, Any], max_len: int = 480) -> str:
    label = "反面经验" if int(row.get("is_error") or 0) else "成功经验"
    try:
        events = json.loads(row.get("events_json") or "[]")
    except Exception:
        events = []
    if isinstance(events, dict):
        events = [events]
    lines = [f"[{row.get('category')}][{label}] 历史任务：{str(row.get('instruction') or '')[:180]}"]
    for ev in (events or [])[:3]:
        if isinstance(ev, dict):
            lines.append("  " + _format_event_line(ev))
    if not events and row.get("error"):
        lines.append(f"  错误：{str(row.get('error'))[:240]}")
    text = "\n".join(lines)
    return text[:max_len]


def retrieve_experience_context(
    agent: str,
    instruction: str,
    segment_id: str,
    *,
    per_category: int = 2,
    max_chars: int = 1500,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> Tuple[str, List[int]]:
    """按指令匹配类别 → 每个命中类别独立取高价值经验 → 组装参考上下文并登记注入。

    无类别命中时返回 ("", [])，不注入任何经验。
    """
    a = _agent(agent)
    ensure_agent_experience_schema(a, mysql_config)
    matched = match_categories(a, instruction, mysql_config)
    if not matched:
        return "", []

    t = _tables(a)
    cfg = _cfg(a, mysql_config)
    q_tokens = _tokenize(instruction)
    now = datetime.now()
    blocks: List[str] = []
    selected_ids: List[int] = []
    total_chars = 0

    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        for cat in matched:
            cur.execute(
                f"""
                SELECT id, category, instruction, events_json, success, is_error, error, created_at
                FROM `{t['experiences']}`
                WHERE category=%s
                ORDER BY id DESC
                LIMIT 200
                """,
                (cat,),
            )
            rows = cur.fetchall()
            if not rows:
                continue
            ids = [int(r["id"]) for r in rows]
            stats = _recent_usage_stats(conn, t["usage"], ids)
            scored = []
            for r in rows:
                eid = int(r["id"])
                succ, attempts = stats.get(eid, (0, 0))
                help_score = (succ + 1.0) / (attempts + 2.0)  # 平滑先验 0.5
                doc = f"{r.get('instruction') or ''} {str(r.get('events_json') or '')[:2000]}"
                relevance = _overlap(q_tokens, doc)
                created = r.get("created_at")
                age_days = 0.0
                if isinstance(created, datetime):
                    age_days = max(0.0, (now - created).total_seconds() / 86400.0)
                recency = math.exp(-age_days / 30.0)
                score = 0.55 * help_score + 0.25 * relevance + 0.20 * recency
                scored.append((score, eid, r))
            scored.sort(key=lambda x: (-x[0], -x[1]))
            for _, eid, row in scored[:per_category]:
                if eid in selected_ids:
                    continue
                remaining = max_chars - total_chars
                if remaining <= 80:
                    break
                block = _format_experience_block(row, max_len=min(480, remaining))
                blocks.append(block)
                selected_ids.append(eid)
                total_chars += len(block)
        cur.close()
    finally:
        conn.close()

    if not blocks:
        return "", []
    header = "【历史经验参考（按能力类别自动检索）】"
    text = header + "\n" + "\n".join(blocks)
    record_injection(a, selected_ids, segment_id, mysql_config=mysql_config)
    return text, selected_ids


def append_experience_context(
    agent_obj: Any,
    task: Any,
    *,
    per_category: int = 2,
    max_chars: int = 1500,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> List[int]:
    """任务创建时：检索经验并注入 task.isolated_memory（插在最后一条 user 消息前）。"""
    agent_name = getattr(agent_obj, "name")
    text, ids = retrieve_experience_context(
        agent_name,
        getattr(task, "instruction", ""),
        getattr(task, "task_id", ""),
        per_category=per_category,
        max_chars=max_chars,
        mysql_config=mysql_config,
    )
    if text:
        mem = getattr(task, "isolated_memory", None)
        if mem is None:
            task.isolated_memory = mem = []
        idx = max(0, len(mem) - 1)
        mem.insert(idx, {"role": "system", "content": text})
    task.injected_experience_ids = list(ids)
    return ids


def finalize_task_experience(
    agent_obj: Any,
    task: Any,
    success: bool,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> List[int]:
    """任务段结束时：回填注入经验的战绩 + 按类别记录本次任务经验（幂等）。"""
    flag = f"_exp_finalized_{getattr(agent_obj, 'name', 'agent')}"
    if getattr(task, flag, False):
        return []
    setattr(task, flag, True)
    agent_name = getattr(agent_obj, "name")
    finalize_injection_outcomes(agent_name, getattr(task, "task_id", ""), bool(success), mysql_config=mysql_config)
    return record_task_experience(agent_name, task, bool(success), mysql_config=mysql_config)


def safe_append_experience_context(agent_obj: Any, task: Any) -> List[int]:
    try:
        return append_experience_context(agent_obj, task)
    except Exception as e:
        try:
            from conductor.utils import log_with_timestamp
            log_with_timestamp(getattr(agent_obj, "name", "experience"), "WARNING", f"经验检索/注入失败: {e}")
        except Exception:
            print(f"[experience] 经验检索/注入失败: {e}")
        try:
            task.injected_experience_ids = []
        except Exception:
            pass
        return []


def safe_finalize_task_experience(agent_obj: Any, task: Any, success: bool) -> List[int]:
    try:
        return finalize_task_experience(agent_obj, task, success)
    except Exception as e:
        try:
            from conductor.utils import log_with_timestamp
            log_with_timestamp(getattr(agent_obj, "name", "experience"), "WARNING", f"经验记录失败: {e}")
        except Exception:
            print(f"[experience] 经验记录失败: {e}")
        return []
