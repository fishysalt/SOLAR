"""工具自生成 / MCP 配置修复工具（Engineer 专属）。"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from shared.config import get_mysql_config
from shared.tools.factory import (
    generate_local_tool as _generate_local_tool,
    list_generated_tools,
    rollback_generated_tool,
)
from shared.tools.builtin.create_mcp_tool import create_mcp_tool as _create_mcp_tool


def _as_obj(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return value
    return value


def generate_local_tool(
    name: str,
    description: str,
    code: str,
    parameters: Any = None,
    target_agents: Any = None,
    test_args: Any = None,
) -> str:
    """生成一个本地工具，自动验证、注册到目标 Agent 并触发热重载。"""
    params = _as_obj(parameters) if parameters is not None else {"type": "object", "properties": {}, "required": []}
    agents = _as_obj(target_agents) if target_agents is not None else ["creator"]
    if isinstance(agents, str):
        agents = [a.strip() for a in agents.split(",") if a.strip()]
    targs = _as_obj(test_args) if test_args is not None else {}
    if not isinstance(params, dict) or not isinstance(targs, dict) or not isinstance(agents, list):
        return json.dumps({"status": "error", "error": "parameters/test_args/target_agents 类型错误"}, ensure_ascii=False)
    return _generate_local_tool(
        name=name,
        description=description,
        code=code,
        parameters=params,
        target_agents=agents,
        test_args=targs,
        mysql_config=get_mysql_config("engineer"),
    )


def create_mcp_tool(
    agent_name: str,
    tool_name: str,
    server_name: str,
    server_type: str = "stdio",
    command: Optional[str] = None,
    args: Any = None,
    base_url: Optional[str] = None,
    headers: Any = None,
    description: Optional[str] = None,
    parameters: Any = None,
    timeout: int = 240,
    extra_metadata: Any = None,
) -> str:
    return _create_mcp_tool(
        agent_name=agent_name,
        tool_name=tool_name,
        server_name=server_name,
        server_type=server_type,
        command=command,
        args=_as_obj(args),
        base_url=base_url,
        headers=_as_obj(headers),
        description=description,
        parameters=_as_obj(parameters) if parameters is not None else {"type": "object", "properties": {}},
        timeout=timeout,
        extra_metadata=_as_obj(extra_metadata),
    )


def normalize_mcp_config(config_json: Any) -> str:
    """校验并规范化 MCP Server 配置（返回 JSON 字符串）。"""
    cfg = _as_obj(config_json)
    if not isinstance(cfg, dict):
        return json.dumps({"status": "error", "error": "config_json 必须是 JSON 对象"}, ensure_ascii=False)
    name = cfg.get("name") or cfg.get("server_name")
    stype = (cfg.get("type") or cfg.get("server_type") or "stdio").lower()
    if not name:
        return json.dumps({"status": "error", "error": "缺少 name/server_name"}, ensure_ascii=False)
    if stype not in ("stdio", "http"):
        return json.dumps({"status": "error", "error": "type 必须是 stdio 或 http"}, ensure_ascii=False)
    normalized: Dict[str, Any] = {"name": name, "type": stype, "enabled": bool(cfg.get("enabled", True))}
    if stype == "stdio":
        if not cfg.get("command"):
            return json.dumps({"status": "error", "error": "stdio 配置缺少 command"}, ensure_ascii=False)
        normalized["command"] = cfg["command"]
        normalized["args"] = list(cfg.get("args") or [])
        normalized["env"] = dict(cfg.get("env") or {})
    else:
        if not (cfg.get("baseUrl") or cfg.get("base_url")):
            return json.dumps({"status": "error", "error": "http 配置缺少 baseUrl/base_url"}, ensure_ascii=False)
        normalized["baseUrl"] = cfg.get("baseUrl") or cfg.get("base_url")
        normalized["headers"] = dict(cfg.get("headers") or {})
    return json.dumps({"status": "ok", "config": normalized}, ensure_ascii=False)


def rollback_generated_tool_tool(name: str, target_agents: Any = None) -> str:
    agents = _as_obj(target_agents)
    if isinstance(agents, str):
        agents = [a.strip() for a in agents.split(",") if a.strip()]
    return rollback_generated_tool(name, agents, mysql_config=get_mysql_config("engineer"))


def list_generated_tools_tool() -> str:
    return json.dumps({"tools": list_generated_tools()}, ensure_ascii=False)


GENERATE_LOCAL_TOOL = {
    "name": "generate_local_tool",
    "description": (
        "生成并注册一个新的本地工具。code 必须定义 def run(**kwargs) -> str；"
        "会做语法检查与冒烟测试（test_args），通过后写入 builtin_agent_tools 并通知目标 Agent 热重载。"
    ),
    "func": generate_local_tool,
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "工具名（snake_case）"},
            "description": {"type": "string", "description": "工具功能描述"},
            "code": {"type": "string", "description": "Python 代码，必须包含 def run(**kwargs) -> str"},
            "parameters": {"type": "object", "description": "工具的 JSON Schema 参数定义"},
            "target_agents": {"type": "array", "items": {"type": "string"}, "description": "目标 Agent 列表"},
            "test_args": {"type": "object", "description": "冒烟测试参数"},
        },
        "required": ["name", "description", "code", "parameters", "target_agents", "test_args"],
    },
}

CREATE_MCP_TOOL_FOR_ENGINEER = {
    "name": "create_mcp_tool",
    "description": "注册或更新一个 MCP 工具配置到目标 Agent（写入 mcp_server_configs 与 mcp_agent_tools）。",
    "func": create_mcp_tool,
    "parameters": {
        "type": "object",
        "properties": {
            "agent_name": {"type": "string"},
            "tool_name": {"type": "string"},
            "server_name": {"type": "string"},
            "server_type": {"type": "string", "enum": ["stdio", "http"]},
            "command": {"type": "string"},
            "args": {"type": "array", "items": {"type": "string"}},
            "base_url": {"type": "string"},
            "headers": {"type": "object"},
            "description": {"type": "string"},
            "parameters": {"type": "object"},
            "timeout": {"type": "integer"},
            "extra_metadata": {"type": "object"},
        },
        "required": ["agent_name", "tool_name", "server_name", "server_type"],
    },
}

NORMALIZE_MCP_CONFIG_TOOL = {
    "name": "normalize_mcp_config",
    "description": "校验并规范化 MCP Server 配置 JSON。",
    "func": normalize_mcp_config,
    "parameters": {
        "type": "object",
        "properties": {"config_json": {"type": "object"}},
        "required": ["config_json"],
    },
}

ROLLBACK_GENERATED_TOOL = {
    "name": "rollback_generated_tool",
    "description": "回滚删除已生成的本地工具（文件 + 注册行）。",
    "func": rollback_generated_tool_tool,
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "target_agents": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["name"],
    },
}

LIST_GENERATED_TOOLS_TOOL = {
    "name": "list_generated_tools",
    "description": "列出当前所有已生成的本地工具。",
    "func": list_generated_tools_tool,
    "parameters": {"type": "object", "properties": {}, "required": []},
}

TOOL_GEN_TOOLS = [
    GENERATE_LOCAL_TOOL,
    CREATE_MCP_TOOL_FOR_ENGINEER,
    NORMALIZE_MCP_CONFIG_TOOL,
    ROLLBACK_GENERATED_TOOL,
    LIST_GENERATED_TOOLS_TOOL,
]
