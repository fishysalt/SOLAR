"""长耗时 MCP / 异步任务等待估计：

1. 记录 Wan26 视频生成（submit → fetch 完成）以及通用异步工具（submit → fetch/query 完成）的总耗时；
2. 普通长工具继续使用工具注册表的 estimated_wait_time（EMA）学习；
3. Judge 巡检时自动统计最近样本，更新 Creator 的 wait 状态描述（多工具估计）；
4. wait 处理器使用对应工具的估计作为默认等待秒数，并在等待后自动调用 fetch/query 获取真实状态。
"""

from __future__ import annotations

import json
import math
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

import pymysql

from shared.config import get_mysql_config


def _cfg(mysql_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return dict(mysql_config) if mysql_config else get_mysql_config()


def _connect(cfg: Dict[str, Any]):
    return pymysql.connect(
        host=cfg.get("host", "localhost"), port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"), password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"), charset="utf8mb4",
        autocommit=True, cursorclass=pymysql.cursors.DictCursor,
    )


def ensure_tables(mysql_config: Optional[Dict[str, Any]] = None) -> None:
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_tool_timings (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                agent_name VARCHAR(50) NOT NULL,
                task_id VARCHAR(100) DEFAULT '',
                tool_name VARCHAR(120) NOT NULL,
                server_name VARCHAR(120) DEFAULT '',
                status VARCHAR(30) DEFAULT 'success',
                duration_ms BIGINT DEFAULT 0,
                meta_json LONGTEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                KEY idx_agent_tool (agent_name, tool_name, created_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.close()
    finally:
        conn.close()


# ========== 工具分类 ==========

def is_wan_video_submit(tool_name: str) -> bool:
    n = str(tool_name or "").lower()
    return ("video" in n or "wan" in n) and ("submit" in n) and "fetch" not in n


def is_wan_video_fetch(tool_name: str) -> bool:
    n = str(tool_name or "").lower()
    return ("video" in n or "wan" in n) and any(k in n for k in ("fetch", "result", "query"))


def is_wan_video_tool(tool_name: str) -> bool:
    n = str(tool_name or "").lower()
    return ("video" in n) or ("wan" in n and any(k in n for k in ("fetch", "result", "query")))


def is_async_submit(tool_name: str) -> bool:
    n = str(tool_name or "").lower()
    if is_wan_video_submit(tool_name):
        return True
    return any(k in n for k in ("submit", "async_submit", "create_task", "start_task")) and not any(
        k in n for k in ("fetch", "query", "result", "status")
    )


def is_status_query_tool(tool_name: str) -> bool:
    n = str(tool_name or "").lower()
    if is_wan_video_fetch(tool_name):
        return True
    return any(k in n for k in ("fetch", "query", "result", "status", "check_task", "poll"))


def _looks_like_async_submit_result(result_text: Any) -> bool:
    """工具结果看起来像异步任务受理（有 task_id 且状态为 PENDING/RUNNING 等）。"""
    status = _extract_status(result_text)
    tid = _extract_task_id(result_text)
    return bool(tid and status in ("pending", "running", "queued", "processing", "submitted", "accepted", "async", "running_task"))


def _clean_tokens(name: str) -> List[str]:
    base = re.sub(r"(?i)(submit_task|submit|create_task|create|start_task|start|async|task)$", "", str(name or ""))
    raw = re.findall(r"[a-z0-9]{2,}|[\u4e00-\u9fff]{2,}", base.lower())
    stop = {"mcp", "tool", "modelstudio", "model", "studio", "modelstudio"}
    return [t for t in raw if t not in stop]


def infer_fetch_tool_name(submit_tool: str, available_names: Optional[List[str]] = None) -> str:
    """根据 submit 工具名在可用工具中推断对应的 fetch/query/result 工具。"""
    if is_wan_video_submit(submit_tool):
        return "modelstudio_wan_video_fetch_result"
    names = [str(n) for n in (available_names or [])]
    candidates = [n for n in names if is_status_query_tool(n)]
    if not candidates:
        return ""
    sub_tokens = set(_clean_tokens(submit_tool))
    best, best_score = "", -1
    for n in candidates:
        tokens = set(_clean_tokens(n))
        score = len(sub_tokens & tokens)
        # 优先同前缀/同主题词（如 video/image/task）
        for kw in ("video", "image", "audio", "task", "doc", "file", "render"):
            if kw in str(submit_tool).lower() and kw in n.lower():
                score += 2
        if score > best_score:
            best, best_score = n, score
    return best if best_score > 0 else ""


# ========== 结果解析 ==========

def _extract_status(result_text: Any) -> str:
    text = str(result_text or "")
    try:
        obj = json.loads(text) if isinstance(text, str) else text
        if isinstance(obj, dict):
            for key in ("task_status", "status", "state", "task_state"):
                if obj.get(key) is not None:
                    return str(obj.get(key)).strip().lower()
            for v in obj.values():
                if isinstance(v, dict):
                    s = _extract_status(v)
                    if s and s not in ("unknown",):
                        return s
    except Exception:
        pass
    m = re.search(r'(?i)"?(?:task_status|status|state)"?\s*[:=]\s*"?([A-Za-z_]+)', text)
    if m:
        return m.group(1).lower()
    return ""


def _is_completed(result_text: Any) -> bool:
    status = _extract_status(result_text)
    if status in ("succeeded", "success", "successed", "successful", "completed", "done", "finished", "complete"):
        return True
    if status in ("pending", "running", "queued", "processing", "submitted", "failed", "error", "cancelled"):
        return False
    low = str(result_text or "").lower()
    return ("video_url" in low or "output_video_url" in low or ".mp4" in low) and "error" not in low[:50]


def _is_failed(result_text: Any) -> bool:
    status = _extract_status(result_text)
    return status in ("failed", "error", "cancelled", "canceled")


def _extract_task_id(result_text: Any) -> str:
    text = str(result_text or "")
    try:
        obj = json.loads(text) if isinstance(text, str) else text
        if isinstance(obj, dict):
            for key in ("task_id", "taskId", "job_id", "jobId"):
                if obj.get(key):
                    return str(obj[key])
            for v in obj.values():
                if isinstance(v, dict):
                    tid = _extract_task_id(v)
                    if tid:
                        return tid
    except Exception:
        pass
    m = re.search(r'(?i)"?(?:task_id|taskId|job_id)"?\s*[:=]\s*"?([A-Za-z0-9_\-]{4,})', text)
    return m.group(1) if m else ""


def _pending(task: Any) -> Optional[Dict[str, Any]]:
    job = getattr(task, "_pending_async_job", None)
    return job if isinstance(job, dict) else None


def _set_pending(task: Any, job: Optional[Dict[str, Any]]) -> None:
    try:
        setattr(task, "_pending_async_job", job)
    except Exception:
        pass


# ========== 记录 / 观察 ==========

def record_total(agent_name: str, task_id: str, duration_ms: int,
                 server_name: str = "Wan26Media", meta: Optional[Dict[str, Any]] = None,
                 mysql_config: Optional[Dict[str, Any]] = None,
                 tool_key: str = "wan26_video_total") -> None:
    try:
        ensure_tables(mysql_config)
        conn = _connect(_cfg(mysql_config))
        try:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO agent_tool_timings (agent_name, task_id, tool_name, server_name, status, duration_ms, meta_json) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (agent_name, task_id or "", tool_key, server_name or "Wan26Media",
                 "success", int(max(0, duration_ms)), json.dumps(meta or {}, ensure_ascii=False)),
            )
            cur.close()
        finally:
            conn.close()
    except Exception:
        pass


def record_async_total(agent_name: str, task_id: str, duration_ms: int, fetch_tool: str,
                       meta: Optional[Dict[str, Any]] = None,
                       mysql_config: Optional[Dict[str, Any]] = None) -> None:
    key = f"async_total:{fetch_tool}"
    record_total(agent_name, task_id, duration_ms, server_name="", meta=meta,
                 mysql_config=mysql_config, tool_key=key)


def observe_tool_event(task: Any, agent_name: str, tool_name: str, tool_args: Any,
                       result: Any, success: bool, elapsed: float) -> None:
    """跟踪异步任务 submit→fetch 生命周期并记录总耗时样本。"""
    try:
        name = str(tool_name or "")
        text = str(result or "")
        if success and (is_async_submit(name) or _looks_like_async_submit_result(text)):
            tid = _extract_task_id(text)
            # 通用 submit 工具需要看到 task_id 才视为异步任务；Wan26 视频 submit 直接识别
            if (tid or is_wan_video_submit(name)) and (
                is_async_submit(name) or _looks_like_async_submit_result(text)
            ):
                is_wan = is_wan_video_submit(name)
                job = {
                    "submit_tool": name,
                    "task_id": tid,
                    "started_at": time.time(),
                    "fetch_tool": infer_fetch_tool_name(name),
                    "fetch_args": {"task_id": tid} if tid else {},
                    "server_name": "Wan26Media" if is_wan else "",
                    "is_wan_video": is_wan,
                }
                _set_pending(task, job)
                if is_wan:
                    try:
                        setattr(task, "_wan_video_submit_at", job["started_at"])
                        setattr(task, "_wan_video_submit_tool", name)
                    except Exception:
                        pass
                return

        pending = _pending(task)
        if pending and success and name != pending.get("submit_tool"):
            is_fetch = is_status_query_tool(name)
            # Wan26 兼容路径：只有 _wan_video_submit_at 没有 pending 时也能工作
            if not pending and getattr(task, "_wan_video_submit_at", None) and is_wan_video_fetch(name):
                pending = {
                    "submit_tool": getattr(task, "_wan_video_submit_tool", ""),
                    "task_id": _extract_task_id(text) or "",
                    "started_at": getattr(task, "_wan_video_submit_at", None),
                    "fetch_tool": name,
                    "fetch_args": tool_args if isinstance(tool_args, dict) else {},
                    "is_wan_video": True,
                }
            if pending and is_fetch:
                pending["fetch_tool"] = name
                if isinstance(tool_args, dict) and tool_args:
                    pending["fetch_args"] = dict(tool_args)
                if _is_completed(text):
                    started = pending.get("started_at") or getattr(task, "_wan_video_submit_at", None)
                    duration_ms = int((time.time() - float(started)) * 1000) if started else int((elapsed or 0) * 1000)
                    meta = {
                        "submit_tool": pending.get("submit_tool", ""),
                        "fetch_tool": name,
                        "task_id": pending.get("task_id", ""),
                        "args": tool_args if isinstance(tool_args, dict) else {"raw": str(tool_args)},
                    }
                    if pending.get("is_wan_video") or is_wan_video_fetch(name):
                        record_total(agent_name, str(getattr(task, "task_id", "") or ""),
                                     duration_ms, server_name="Wan26Media", meta=meta)
                    else:
                        record_async_total(agent_name, str(getattr(task, "task_id", "") or ""),
                                           duration_ms, name, meta=meta)
                    _set_pending(task, None)
                    try:
                        setattr(task, "_wan_video_submit_at", None)
                    except Exception:
                        pass
                elif _is_failed(text):
                    _set_pending(task, None)
                    try:
                        setattr(task, "_wan_video_submit_at", None)
                    except Exception:
                        pass
                return

        # 旧逻辑兼容：任务对象上仅设置了 _wan_video_submit_at
        if is_wan_video_fetch(name) and success and getattr(task, "_wan_video_submit_at", None):
            if _is_completed(text):
                started = getattr(task, "_wan_video_submit_at", None)
                duration_ms = int((time.time() - float(started)) * 1000)
                record_total(agent_name, str(getattr(task, "task_id", "") or ""), duration_ms,
                             server_name="Wan26Media",
                             meta={"submit_tool": getattr(task, "_wan_video_submit_tool", ""),
                                   "fetch_tool": name})
                try:
                    setattr(task, "_wan_video_submit_at", None)
                except Exception:
                    pass
            elif _is_failed(text):
                try:
                    setattr(task, "_wan_video_submit_at", None)
                except Exception:
                    pass
    except Exception:
        pass


# ========== 估计计算 ==========

def _percentile(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    vals = sorted(values)
    if len(vals) == 1:
        return vals[0]
    pos = (len(vals) - 1) * max(0.0, min(1.0, p))
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return vals[lo]
    return vals[lo] + (vals[hi] - vals[lo]) * (pos - lo)


def _fmt_duration(ms: float) -> str:
    s = max(0.0, float(ms or 0.0) / 1000.0)
    if s >= 60:
        return f"{int(s // 60)}分{int(round(s % 60))}秒"
    return f"{round(s, 1)}秒"


def _query_samples(agent_name: str, key: Optional[str], limit: int,
                   mysql_config: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    try:
        ensure_tables(mysql_config)
        conn = _connect(_cfg(mysql_config))
        try:
            cur = conn.cursor()
            if key:
                cur.execute(
                    "SELECT duration_ms, created_at, tool_name FROM agent_tool_timings "
                    "WHERE agent_name=%s AND tool_name=%s AND status='success' "
                    "ORDER BY id DESC LIMIT %s",
                    (agent_name, key, limit),
                )
            else:
                cur.execute(
                    "SELECT duration_ms, created_at, tool_name FROM agent_tool_timings "
                    "WHERE agent_name=%s AND status='success' "
                    "AND (tool_name='wan26_video_total' OR tool_name LIKE 'async_total:%%') "
                    "ORDER BY id DESC LIMIT %s",
                    (agent_name, limit),
                )
            rows = cur.fetchall()
            cur.close()
            return list(rows or [])
        finally:
            conn.close()
    except Exception:
        return []

def _estimate_from_rows(rows: List[Dict[str, Any]], agent_name: str, key: str) -> Dict[str, Any]:
    vals = [float(r["duration_ms"]) for r in rows if r.get("duration_ms") is not None and float(r["duration_ms"]) > 0]
    if not vals:
        return {
            "agent": agent_name,
            "tool_key": key,
            "sample_count": 0,
            "samples_ms": [],
            "avg_ms": None,
            "p50_ms": None,
            "p90_ms": None,
            "recommended_wait_s": 60,
            "fallback": True,
            "summary": "暂无历史成功样本，使用保守默认等待 60 秒",
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
    p50 = _percentile(vals, 0.50)
    p75 = _percentile(vals, 0.75)
    p90 = _percentile(vals, 0.90)
    avg = sum(vals) / len(vals)
    recommended = max(15, min(300, int(round(p75 / 1000.0))))
    return {
        "agent": agent_name,
        "tool_key": key,
        "sample_count": len(vals),
        "samples_ms": [int(v) for v in vals],
        "avg_ms": int(round(avg)),
        "p50_ms": int(round(p50)),
        "p90_ms": int(round(p90)),
        "recommended_wait_s": recommended,
        "fallback": False,
        "summary": (
            f"最近 {len(vals)} 次总用时：平均 {_fmt_duration(avg)}，"
            f"P50 {_fmt_duration(p50)}，P90 {_fmt_duration(p90)}；建议等待 {recommended} 秒"
        ),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }


def get_estimate(agent_name: str = "creator", limit: int = 8,
                 mysql_config: Optional[Dict[str, Any]] = None,
                 tool_name: Optional[str] = None) -> Dict[str, Any]:
    """获取估计；tool_name 为空时聚合所有异步工具样本（兼容旧调用）。"""
    limit = max(1, min(30, int(limit or 8)))
    key = _resolve_tool_key(tool_name) if tool_name else "all_async"
    rows = _query_samples(agent_name, None if tool_name is None else key, limit, mysql_config)
    return _estimate_from_rows(rows, agent_name, key)


def _resolve_tool_key(tool_name: str) -> str:
    n = str(tool_name or "")
    if n.startswith("async_total:"):
        return n
    if is_wan_video_tool(n) or n == "wan26_video_total":
        return "wan26_video_total"
    return f"async_total:{n}"


def get_tool_estimate(agent_name: str, tool_name: str, limit: int = 8,
                      mysql_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    limit = max(1, min(30, int(limit or 8)))
    key = _resolve_tool_key(tool_name)
    rows = _query_samples(agent_name, key, limit, mysql_config)
    est = _estimate_from_rows(rows, agent_name, key)
    est["tool_name"] = tool_name
    return est


def list_async_estimates(agent_name: str = "creator", limit: int = 8,
                         mysql_config: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """返回该 Agent 所有异步工具（Wan26 视频 + 通用 async_total:*）的估计列表。"""
    limit = max(1, min(30, int(limit or 8)))
    keys: List[str] = []
    try:
        ensure_tables(mysql_config)
        conn = _connect(_cfg(mysql_config))
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT tool_name, MAX(id) mid FROM agent_tool_timings "
                "WHERE agent_name=%s AND status='success' "
                "AND (tool_name='wan26_video_total' OR tool_name LIKE 'async_total:%%') "
                "GROUP BY tool_name ORDER BY mid DESC",
                (agent_name,),
            )
            keys = [str(r["tool_name"]) for r in cur.fetchall()]
            cur.close()
        finally:
            conn.close()
    except Exception:
        keys = []
    # 优先展示 Wan26 视频
    keys.sort(key=lambda k: (0 if k == "wan26_video_total" else 1, k))
    out = []
    for key in keys:
        rows = _query_samples(agent_name, key, limit, mysql_config)
        est = _estimate_from_rows(rows, agent_name, key)
        if key == "wan26_video_total":
            est["tool_name"] = "modelstudio_wan_video_fetch_result"
            est["label"] = "Wan26 视频生成"
        else:
            fetch_tool = key.split(":", 1)[1] if ":" in key else key
            est["tool_name"] = fetch_tool
            est["label"] = f"{fetch_tool} 异步任务"
        out.append(est)
    return out


def resolve_fetch_tool(agent: Any, pending: Dict[str, Any]) -> str:
    names: List[str] = []
    try:
        tools = getattr(agent, "tools", None)
        if tools is not None:
            if hasattr(tools, "get_agent_tools"):
                try:
                    items = tools.get_agent_tools(getattr(agent, "name", ""))
                    names = [getattr(t, "name", str(t)) for t in items]
                except Exception:
                    names = []
            if not names and hasattr(tools, "list_tools"):
                try:
                    try:
                        items = tools.list_tools(getattr(agent, "name", ""))
                    except TypeError:
                        items = tools.list_tools()
                    names = [getattr(t, "name", t) for t in (items or [])]
                except Exception:
                    names = []
    except Exception:
        names = []
    explicit = str(pending.get("fetch_tool") or "")
    if explicit and (not names or explicit in names):
        return explicit
    inferred = infer_fetch_tool_name(str(pending.get("submit_tool") or ""), names)
    if inferred:
        return inferred
    return explicit


def resolve_fetch_args(pending: Dict[str, Any]) -> Dict[str, Any]:
    args = pending.get("fetch_args")
    if isinstance(args, dict) and args:
        return dict(args)
    tid = pending.get("task_id")
    return {"task_id": tid} if tid else {}


WAIT_STATE_BASE = (
    "等待长时间工具完成。data 必须包含 tool_name；可用 data.wait_time 指定等待秒数（1~300，未指定时使用动态估计/默认值）。"
)


def build_wait_description(est: Dict[str, Any], all_estimates: Optional[List[Dict[str, Any]]] = None) -> str:
    rec = int(est.get("recommended_wait_s") or 60)
    summary = est.get("summary") or ""
    generic = [e for e in (all_estimates or []) if e.get("tool_key") != "wan26_video_total"]
    lines = [
        WAIT_STATE_BASE,
        "【Wan26 视频生成等待指导（Judge 巡检自动维护）】",
        f"{summary}。",
        f"Wan26 视频建议首次 wait_time={rec}（或按该状态描述中的估计秒数）。",
        "执行流程：调用视频提交工具后，下一步调用 modelstudio_wan_video_fetch_result 查询；"
        "若返回 PENDING/RUNNING，选择 wait 并设置 data.wait_time；等待处理器会在等待结束后自动调用 fetch/query 查询并把真实结果写入上下文；"
        "下一轮 LLM 根据最新结果决定 reply 或继续 wait，禁止连续多次只选 wait 而不查询。",
    ]
    if generic:
        lines.append("【其他异步工具等待估计（Judge 巡检自动维护）】")
        for e in generic[:6]:
            tool = e.get("tool_name") or ""
            lines.append(f"- {tool}: {e.get('summary') or ''}。")
        lines.append("其他异步工具流程相同：submit 后若返回 task_id，等待结束后系统会自动调用对应的 fetch/query 工具；"
                     "也可在 wait 时把 tool_name 填为对应的 fetch/query 工具以使用上面的估计。")
    else:
        lines.append("其他异步工具：若工具存在 submit→fetch/query 流程，等待处理器会在 wait 后自动调用对应查询工具并记录总耗时，"
                     "后续巡检会自动补充估计。")
    lines.append("说明：该描述由 Judge 巡检根据最近异步工具总用时自动优化，支持回滚。")
    return "\n".join(lines)


def refresh_creator_wait_state(eval_no: int, mysql_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Judge 巡检时调用：根据最近异步工具耗时自动更新 Creator 的 wait 状态描述。"""
    cfg = _cfg(mysql_config)
    all_est = list_async_estimates("creator", limit=8, mysql_config=cfg)
    primary = None
    for e in all_est:
        if e.get("tool_key") == "wan26_video_total":
            primary = e
            break
    if primary is None:
        if all_est:
            primary = all_est[0]
        else:
            primary = get_estimate("creator", limit=8, mysql_config=cfg)
    new_desc = build_wait_description(primary, all_est or None)
    old_desc = ""
    try:
        conn = _connect(cfg)
        try:
            cur = conn.cursor()
            cur.execute("SELECT description FROM agent_states WHERE agent_name='creator' AND state_id='wait'")
            row = cur.fetchone()
            old_desc = str((row or {}).get("description") or "")
            cur.close()
        finally:
            conn.close()
    except Exception as e:
        return {"ok": False, "action_type": "wait_estimate_patch", "changed": False, "error": f"读取 wait 状态失败: {e}"}
    if old_desc.strip() == new_desc.strip():
        return {"ok": True, "action_type": "wait_estimate_patch", "changed": False, "status": "skipped",
                "target_key": "state_meta:creator:wait", "estimate": primary, "estimates": all_est}
    try:
        from shared.judge import capabilities
        res = capabilities.apply_judge_action(
            {"action": "state_meta_patch", "agent_name": "creator", "state_id": "wait", "description": new_desc},
            eval_no=eval_no, task_id="judge_auto_inspection", mysql_config=mysql_config,
        )
        res = dict(res or {})
        res["action_type"] = "state_meta_patch"
        res["changed"] = True
        res["estimate"] = primary
        res["estimates"] = all_est
        res["auto_optimization"] = "creator_wait_estimate"
        return res
    except Exception as e:
        return {"ok": False, "action_type": "wait_estimate_patch", "changed": False,
                "error": f"{type(e).__name__}: {e}", "estimate": primary, "estimates": all_est}
