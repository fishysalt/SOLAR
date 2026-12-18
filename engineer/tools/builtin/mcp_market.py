"""Engineer 内置工具：通过 MCP Broker 按需搜索/获取/调用外部 MCP 能力。

这些工具让 Engineer 自己能够使用阿里云百炼、腾讯云 MCP 广场（Local 白名单），
而不是依赖人工配置；函数返回 JSON 字符串，不包含任何密钥。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List


def _broker():
    from shared.tools.mcp.broker import get_broker
    return get_broker()


def _json(obj: Any) -> str:
    try:
        return json.dumps(obj, ensure_ascii=False, default=str)
    except Exception:
        return str(obj)


def mcp_market_search(query: str = "", provider: str = "", top_n: int = 6) -> str:
    """按自然语言能力需求搜索可获取的外部 MCP（百炼推荐 + 腾讯云白名单）。"""
    try:
        candidates = _broker().search(str(query or ""), provider=str(provider or ""), top_n=int(top_n or 6))
        slim = []
        for c in candidates[:12]:
            slim.append({
                "provider": c.get("provider"),
                "server_ref": c.get("server_ref"),
                "server_name": c.get("server_name"),
                "tool_name": c.get("tool_name"),
                "description": str(c.get("description") or "")[:220],
                "server_status": c.get("server_status"),
                "risk": c.get("risk"),
                "read_only": c.get("read_only"),
            })
        return _json({"ok": True, "query": query, "candidates": slim})
    except Exception as e:
        return _json({"ok": False, "error": f"{type(e).__name__}: {e}"})


def mcp_market_acquire(
    provider: str,
    server_ref: str,
    target_agent: str = "",
    tool_names: str = "",
    allow_paid: bool = False,
) -> str:
    """获取并验证指定 MCP；target_agent 非空时注册给该 Agent 并热重载。"""
    try:
        names = [x.strip() for x in str(tool_names or "").split(",") if x.strip()]
        res = _broker().acquire(
            str(provider or ""), str(server_ref or ""),
            target_agent=str(target_agent or ""),
            tool_names=names or None,
            allow_paid=bool(allow_paid),
            allow_activate=True,
            register=bool(str(target_agent or "").strip()),
        )
        return _json(res)
    except Exception as e:
        return _json({"ok": False, "error": f"{type(e).__name__}: {e}"})


def mcp_market_call(
    provider: str,
    server_ref: str,
    tool_name: str,
    arguments_json: str = "{}",
) -> str:
    """立即通过 Broker 调用一次已获取/已开通的只读安全 MCP 工具。"""
    try:
        try:
            args = json.loads(arguments_json or "{}")
        except Exception:
            return _json({"ok": False, "error": "arguments_json 不是合法 JSON"})
        if not isinstance(args, dict):
            return _json({"ok": False, "error": "arguments_json 必须是 JSON 对象"})
        res = _broker().call_tool(str(provider or ""), str(server_ref or ""), str(tool_name or ""), args)
        return _json(res)
    except Exception as e:
        return _json({"ok": False, "error": f"{type(e).__name__}: {e}"})


def mcp_market_rollback(target_agent: str, provider: str, server_ref: str) -> str:
    """回滚某个已注册到目标 Agent 的 Broker MCP 配置并热重载。"""
    try:
        res = _broker().rollback(str(target_agent or ""), str(provider or ""), str(server_ref or ""))
        return _json(res)
    except Exception as e:
        return _json({"ok": False, "error": f"{type(e).__name__}: {e}"})


MCP_MARKET_TOOLS = [
    {
        "name": "mcp_market_search",
        "description": "让 Engineer 按能力需求搜索外部 MCP 能力市场（阿里云百炼官方 MCP 推荐、腾讯云官方 MCP 白名单）。返回 provider/server_ref/工具描述，不包含密钥。",
        "func": mcp_market_search,
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "能力需求，例如：查询实时天气、查看腾讯云 CVM 实例、对象存储文件查询"},
                "provider": {"type": "string", "description": "可选 bailian 或 tencent；留空表示两边都搜索"},
                "top_n": {"type": "integer", "description": "返回候选数量，默认 6"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "mcp_market_acquire",
        "description": "让 Engineer 获取/验证一个外部 MCP 工具（只读安全工具优先；付费生成类默认拒绝）。可指定 target_agent 注册给 Creator/Scavenger/Engineer 并热重载。",
        "func": mcp_market_acquire,
        "parameters": {
            "type": "object",
            "properties": {
                "provider": {"type": "string", "description": "bailian 或 tencent"},
                "server_ref": {"type": "string", "description": "搜索返回的 server_ref（百炼 mcp_code 或腾讯云 tencent-cvm 等）"},
                "target_agent": {"type": "string", "description": "可选：注册给 creator/scavenger/engineer 并热重载"},
                "tool_names": {"type": "string", "description": "可选：逗号分隔的工具名，限定获取/注册哪些工具"},
                "allow_paid": {"type": "boolean", "description": "是否允许付费/高风险工具（默认 false）"},
            },
            "required": ["provider", "server_ref"],
        },
    },
    {
        "name": "mcp_market_call",
        "description": "让 Engineer 直接通过 Broker 调用一个已获取或已开通的只读安全 MCP 工具；返回工具输出。",
        "func": mcp_market_call,
        "parameters": {
            "type": "object",
            "properties": {
                "provider": {"type": "string", "description": "bailian 或 tencent"},
                "server_ref": {"type": "string", "description": "MCP server 标识"},
                "tool_name": {"type": "string", "description": "工具名"},
                "arguments_json": {"type": "string", "description": "工具参数 JSON 字符串"},
            },
            "required": ["provider", "server_ref", "tool_name"],
        },
    },
    {
        "name": "mcp_market_rollback",
        "description": "回滚从 Broker 注册给目标 Agent 的 MCP 配置并从工具表移除。",
        "func": mcp_market_rollback,
        "parameters": {
            "type": "object",
            "properties": {
                "target_agent": {"type": "string"},
                "provider": {"type": "string"},
                "server_ref": {"type": "string"},
            },
            "required": ["target_agent", "provider", "server_ref"],
        },
    },
]

