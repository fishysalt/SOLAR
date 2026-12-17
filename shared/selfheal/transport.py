"""Agent 间通信传输层（Engineer 修复调用 & 同 task_id 重试子 Agent）。

默认使用 HTTP（与现有 Agent API 一致）；测试可注入自定义 transport，零网络成本。
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional

AGENT_PORTS = {"conductor": 7860, "creator": 7861, "scavenger": 7862, "engineer": 7863}


class HTTPTransport:
    async def _post(self, url: str, payload: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        import aiohttp

        try:
            timeout_cfg = aiohttp.ClientTimeout(total=timeout, connect=min(30, timeout))
            async with aiohttp.ClientSession(timeout=timeout_cfg) as session:
                async with session.post(url, json=payload) as resp:
                    text = await resp.text()
                    if resp.status == 200:
                        try:
                            return await resp.json()
                        except Exception:
                            return {"status": "success", "message": text}
                    return {"status": "error", "error": f"HTTP {resp.status}: {text[:500]}"}
        except Exception as e:
            return {"status": "error", "error": f"transport_error: {type(e).__name__}: {e}"}

    async def call_engineer(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return await self._post(
            os.getenv("ENGINEER_API_URL", "http://localhost:7863").rstrip("/") + "/api/heal",
            payload,
            float(os.getenv("SOLAR_HEAL_TIMEOUT", "300")),
        )

    async def retry_subagent(self, agent_name: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        port = AGENT_PORTS.get(agent_name)
        if not port:
            return {"status": "failed", "error": f"未知目标 Agent: {agent_name}"}
        base = os.getenv(f"{agent_name.upper()}_API_URL", f"http://localhost:{port}")
        return await self._post(
            base.rstrip("/") + "/api/task",
            payload,
            float(os.getenv("SOLAR_RETRY_TIMEOUT", "300")),
        )


_transport: Any = HTTPTransport()


def get_transport():
    return _transport


def set_transport(transport) -> None:
    global _transport
    _transport = transport if transport is not None else HTTPTransport()
