"""内置工具：创建新的MCP工具配置（写入 mcp_agent_tools 表）"""

import json
import pymysql
from typing import Optional, Dict, Any


def create_mcp_tool(
    agent_name: str,
    tool_name: str,
    server_name: str,
    server_type: str,          # 'stdio' 或 'http'
    command: Optional[str] = None,
    args: Optional[list] = None,
    base_url: Optional[str] = None,
    headers: Optional[Dict[str, str]] = None,
    description: Optional[str] = None,
    parameters: Optional[Dict] = None,
    timeout: int = 240,
    extra_metadata: Optional[Dict] = None
) -> str:
    """
    创建（或更新）一个MCP工具配置，直接写入 mcp_agent_tools 表。
    
    参数直接对应表字段，唯一键为 (agent_name, tool_name)。
    如果已存在则更新，否则插入。
    
    返回执行结果信息。
    """
    from shared.config import get_mysql_config

    cfg = get_mysql_config()
    try:
        conn = pymysql.connect(
            host=cfg.get("host", "localhost"),
            port=int(cfg.get("port", 3306)),
            user=cfg.get("user", "root"),
            password=str(cfg.get("password", "")),
            database=cfg.get("database", "solar_ma"),
            charset="utf8mb4",
            autocommit=True,
        )
        cursor = conn.cursor()

        # 1) 写入/更新 MCP Server 配置（与真实表结构一致）
        if server_type == "http":
            if not base_url:
                return "❌ http 类型必须提供 base_url"
        elif server_type == "stdio":
            if not command:
                return "❌ stdio 类型必须提供 command"
        else:
            return "❌ server_type 必须是 stdio 或 http"

        cursor.execute("""
            INSERT INTO mcp_server_configs
                (agent_name, server_name, server_type, command, args, base_url, headers, timeout, is_enabled, extra_metadata)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1, %s)
            ON DUPLICATE KEY UPDATE
                server_type=VALUES(server_type), command=VALUES(command), args=VALUES(args),
                base_url=VALUES(base_url), headers=VALUES(headers), timeout=VALUES(timeout),
                is_enabled=1, extra_metadata=VALUES(extra_metadata), updated_at=NOW()
        """, (
            agent_name, server_name, server_type, command,
            json.dumps(args, ensure_ascii=False) if args is not None else None,
            base_url,
            json.dumps(headers, ensure_ascii=False) if headers is not None else None,
            timeout,
            json.dumps(extra_metadata, ensure_ascii=False) if extra_metadata else None,
        ))

        # 2) 写入/更新工具实例行（mcp_agent_tools 真实字段）
        cursor.execute("""
            INSERT INTO mcp_agent_tools
                (agent_name, server_name, tool_name, description, parameters, timeout, is_available, extra_metadata)
            VALUES (%s, %s, %s, %s, %s, %s, 1, %s)
            ON DUPLICATE KEY UPDATE
                server_name=VALUES(server_name), description=VALUES(description),
                parameters=VALUES(parameters), timeout=VALUES(timeout),
                is_available=1, extra_metadata=VALUES(extra_metadata), updated_at=NOW()
        """, (
            agent_name, server_name, tool_name, description or tool_name,
            json.dumps(parameters or {"type": "object", "properties": {}}, ensure_ascii=False),
            timeout,
            json.dumps(extra_metadata, ensure_ascii=False) if extra_metadata else None,
        ))
        result = f"✅ MCP工具 '{tool_name}' 已注册（agent={agent_name}, server={server_name}, type={server_type}）"
        cursor.close()
        conn.close()
        return result
    except Exception as e:
        return f"❌ 创建MCP工具失败: {str(e)}"


# 工具定义（字典格式）
CREATE_MCP_TOOL = {
    "name": "create_mcp_tool",
    "description": "创建或更新MCP工具配置，该配置将写入数据库，使得Agent能动态加载此工具。",
    "func": create_mcp_tool,
    "parameters": {
        "type": "object",
        "properties": {
            "agent_name": {"type": "string", "description": "该工具归属于哪个Agent，如 'creator'"},
            "tool_name": {"type": "string", "description": "工具唯一名称，如 'web_search'"},
            "server_name": {"type": "string", "description": "MCP Server名称，用于分组标识"},
            "server_type": {"type": "string", "enum": ["stdio", "http"], "description": "连接类型"},
            "command": {"type": "string", "description": "stdio类型时必填，启动命令"},
            "args": {"type": "array", "items": {"type": "string"}, "description": "stdio类型时可选，命令参数"},
            "base_url": {"type": "string", "description": "http类型时必填，完整服务URL"},
            "headers": {"type": "object", "description": "http类型时可选，请求头（支持${ENV_VAR}占位符）"},
            "description": {"type": "string", "description": "工具功能描述"},
            "parameters": {"type": "object", "description": "工具参数的JSON Schema"},
            "timeout": {"type": "integer", "description": "超时时间（秒），默认240"},
            "extra_metadata": {"type": "object", "description": "扩展JSON字段，存储自定义属性"}
        },
        "required": ["agent_name", "tool_name", "server_name", "server_type"]
    }
}
