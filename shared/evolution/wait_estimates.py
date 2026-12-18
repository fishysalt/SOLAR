"""长耗时 MCP 等待估计（Wan26 视频生成）：

1. 在工具调用链中记录每次 Wan26 视频生成从 submit 到 fetch 完成的总耗时；
2. Judge 巡检时自动统计最近样本，更新 Creator 的 wait 状态描述（含建议 wait_time）；
3. wait 处理器在未指定 wait_time 时使用该估计作为默认等待秒数。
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


def is_wan_video_submit(tool_name: str) -> bool:
    n = str(tool_name or "").lower()
    return ("video" in n or "wan" in n) and ("submit" in n) and "fetch" not in n


def is_wan_video_fetch(tool_name: str) -> bool:
    n = str(tool_name or "").lower()
    return ("video" in n or "wan" in n) and any(k in n for k in ("fetch", "result", "query"))


def is_wan_video_tool(tool_name: str) -> bool:
    n = str(tool_name or "").lower()
    return ("video" in n) or ("wan" in n and any(k in n for k in ("fetch", "result", "query")))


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


def record_total(agent_name: str, task_id: str, duration_ms: int,
                 server_name: str = "Wan26Media", meta: Optional[Dict[str, Any]] = None,
                 mysql_config: Optional[Dict[str, Any]] = None) -> None:
    try:
        ensure_tables(mysql_config)
        conn = _connect(_cfg(mysql_config))
        try:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO agent_tool_timings (agent_name, task_id, tool_name, server_name, status, duration_ms, meta_json) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (agent_name, task_id or "", "wan26_video_total", server_name or "Wan26Media",
                 "success", int(max(0, duration_ms)), json.dumps(meta or {}, ensure_ascii=False)),
            )
            cur.close()
        finally:
            conn.close()
    except Exception:
        pass


def observe_tool_event(task: Any, agent_name: str, tool_name: str, tool_args: Any,
                       result: Any, success: bool, elapsed: float) -> None:
    """记录 Wan26 视频生成总用时（submit 开始 → fetch 返回完成）。"""
    try:
        name = str(tool_name or "")
        if is_wan_video_submit(name):
            # 以任务对象记录提交时间，fetch 完成时计算总墙钟耗时
            try:
                setattr(task, "_wan_video_submit_at", time.time())
                setattr(task, "_wan_video_submit_tool", name)
            except Exception:
                pass
            return
        if is_wan_video_fetch(name) and success:
            started = getattr(task, "_wan_video_submit_at", None)
            if not started:
                return
            text = str(result or "")
            if _is_completed(text):
                duration_ms = int((time.time() - float(started)) * 1000)
                record_total(
                    agent_name, str(getattr(task, "task_id", "") or ""), duration_ms,
                    server_name="Wan26Media",
                    meta={
                        "submit_tool": getattr(task, "_wan_video_submit_tool", ""),
                        "fetch_tool": name,
                        "args": tool_args if isinstance(tool_args, dict) else {"raw": str(tool_args)},
                    },
                )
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


def get_estimate(agent_name: str = "creator", limit: int = 8,
                 mysql_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """按最近 N 次成功视频生成总用时给出等待估计（p75，限定 15~300 秒）。"""
    limit = max(1, min(30, int(limit or 8)))
    fallback = {
        "agent": agent_name,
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
    try:
        ensure_tables(mysql_config)
        conn = _connect(_cfg(mysql_config))
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT duration_ms, created_at FROM agent_tool_timings "
                "WHERE agent_name=%s AND tool_name='wan26_video_total' AND status='success' "
                "ORDER BY id DESC LIMIT %s",
                (agent_name, limit),
            )
            rows = cur.fetchall()
            cur.close()
        finally:
            conn.close()
    except Exception:
        return fallback
    vals = [float(r["duration_ms"]) for r in rows if r.get("duration_ms") is not None and float(r["duration_ms"]) > 0]
    if not vals:
        return fallback
    p50 = _percentile(vals, 0.50)
    p75 = _percentile(vals, 0.75)
    p90 = _percentile(vals, 0.90)
    avg = sum(vals) / len(vals)
    recommended = int(round(p75 / 1000.0))
    recommended = max(15, min(300, recommended))
    return {
        "agent": agent_name,
        "sample_count": len(vals),
        "samples_ms": [int(v) for v in vals],
        "avg_ms": int(round(avg)),
        "p50_ms": int(round(p50)),
        "p90_ms": int(round(p90)),
        "recommended_wait_s": recommended,
        "fallback": False,
        "summary": (
            f"最近 {len(vals)} 次视频生成总用时：平均 {_fmt_duration(avg)}，"
            f"P50 {_fmt_duration(p50)}，P90 {_fmt_duration(p90)}；建议首次等待 {recommended} 秒"
        ),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }


WAIT_STATE_BASE = (
    "等待长时间工具完成。data 必须包含 tool_name；可用 data.wait_time 指定等待秒数（1~300，未指定时使用动态估计/默认值）。"
)


def build_wait_description(est: Dict[str, Any]) -> str:
    rec = int(est.get("recommended_wait_s") or 60)
    summary = est.get("summary") or ""
    return (
        f"{WAIT_STATE_BASE}\n"
        "【Wan26 视频生成等待指导（Judge 巡检自动维护）】\n"
        f"{summary}。\n"
        f"执行流程：调用 video 提交工具后，下一步调用 modelstudio_wan_video_fetch_result 查询；"
        f"若返回 PENDING/RUNNING，选择 wait 并设置 data.wait_time={rec}（或按该状态描述中的估计秒数）；"
        "等待完成后的下一轮必须再次调用 modelstudio_wan_video_fetch_result 查询实际结果，"
        "禁止连续多次只选 wait 而不查询；若仍为 RUNNING，可继续 wait 并再次 fetch，直到 SUCCEEDED 后直接 reply 输出完整视频链接。\n"
        "说明：该描述由 Judge 巡检根据最近 Wan26 视频生成总用时自动优化，支持回滚。"
    )


def refresh_creator_wait_state(eval_no: int, mysql_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Judge 巡检时调用：根据最近视频生成耗时自动更新 Creator 的 wait 状态描述。"""
    cfg = _cfg(mysql_config)
    est = get_estimate("creator", limit=8, mysql_config=cfg)
    new_desc = build_wait_description(est)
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
                "target_key": "state_meta:creator:wait", "estimate": est}
    try:
        from shared.judge import capabilities
        res = capabilities.apply_judge_action(
            {"action": "state_meta_patch", "agent_name": "creator", "state_id": "wait", "description": new_desc},
            eval_no=eval_no, task_id="judge_auto_inspection", mysql_config=mysql_config,
        )
        res = dict(res or {})
        res["action_type"] = "state_meta_patch"
        res["changed"] = True
        res["estimate"] = est
        res["auto_optimization"] = "creator_wait_estimate"
        return res
    except Exception as e:
        return {"ok": False, "action_type": "wait_estimate_patch", "changed": False,
                "error": f"{type(e).__name__}: {e}", "estimate": est}
