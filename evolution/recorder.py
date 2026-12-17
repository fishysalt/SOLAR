"""错误捕获与自动派单入口。

任何 Agent 的失败（工具失败 / 任务失败 / 异常）统一调用 record_error：
1. 写入 shared.error_logger（含指纹、task_id、上下文）；
2. 在开启自进化时，异步把错误派单给 Engineer（HTTP，不阻塞当前请求）。
"""

from __future__ import annotations

import json
import os
import threading
import traceback as _tb
from typing import Any, Dict, Optional

from shared.error_logger import get_error_logger


def evolution_enabled() -> bool:
    return str(os.getenv("SOLAR_EVOLUTION_ENABLED", "1")).lower() not in ("0", "false", "off", "no")


def auto_repair_enabled() -> bool:
    # 旧的异步 /api/repair 自动派单已由 shared.selfheal 自动失败拦截替代；
    # 仅在显式开启兼容开关时保留旧行为，避免与新自愈线重复处理。
    if str(os.getenv("SOLAR_DISABLE_AUTO_REPAIR", "0")).lower() in ("1", "true", "on"):
        return False
    return str(os.getenv("SOLAR_ENABLE_LEGACY_REPAIR_DISPATCH", "0")).lower() in ("1", "true", "on", "yes")


def engineer_api_url() -> str:
    return os.getenv("ENGINEER_API_URL", "http://localhost:7863").rstrip("/")


def record_error(
    agent: str,
    original_task: str,
    error_type: str,
    message: str,
    *,
    tool_name: Optional[str] = None,
    args: Optional[Dict[str, Any]] = None,
    task_id: str = "",
    user_id: str = "",
    context: Optional[Dict[str, Any]] = None,
    source_file: str = "",
    auto_dispatch: bool = True,
) -> str:
    """记录一次错误，并按配置自动派单给 Engineer。返回 error_id。"""
    error_info: Dict[str, Any] = {
        "type": error_type,
        "message": str(message)[:2000],
    }
    if tool_name:
        error_info["tool"] = tool_name
    if args is not None:
        try:
            error_info["args"] = json.loads(json.dumps(args, ensure_ascii=False, default=str))
        except Exception:
            error_info["args"] = str(args)[:1000]
    if user_id:
        error_info["user_id"] = user_id

    logger = get_error_logger()
    error_id = logger.log_error(
        agent=agent,
        original_task=str(original_task)[:2000],
        error_info=error_info,
        task_id=task_id,
        context_extra=context or {},
        source_file=source_file,
    )
    print(f"[evolution] recorded error {error_id} ({agent}): {error_type}: {str(message)[:120]}")
    if auto_dispatch and agent != "engineer" and auto_repair_enabled():
        dispatch_repair_async(error_id)
    return error_id


def dispatch_repair_async(error_id: str, url: Optional[str] = None) -> None:
    """异步 POST 给 engineer 的 /api/repair，不阻塞失败任务收尾。"""
    def _run():
        import urllib.request

        target = (url or engineer_api_url()).rstrip("/") + "/api/repair"
        payload = json.dumps({"error_id": error_id}).encode("utf-8")
        req = urllib.request.Request(
            target,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=float(os.getenv("SOLAR_REPAIR_HTTP_TIMEOUT", "5"))) as resp:
                body = resp.read().decode("utf-8", errors="replace")
            print(f"[evolution] dispatch {error_id} -> {target}: {body[:200]}")
        except Exception as e:
            print(f"[evolution] dispatch {error_id} failed: {type(e).__name__}: {str(e)[:160]}")

    threading.Thread(target=_run, name=f"repair-dispatch-{error_id}", daemon=True).start()


def format_exception(e: BaseException, limit: int = 1200) -> str:
    return "".join(_tb.format_exception(type(e), e, e.__traceback__))[:limit]
