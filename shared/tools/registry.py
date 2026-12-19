"""统一工具注册器 - 支持 MCP Server 配置与工具分离，并规范化 MCP schema"""

import json
import time
import threading
import pymysql
import importlib
import inspect
import asyncio
import functools
import os
import re
import inspect
from typing import Optional, Dict, Any, List, Callable, Tuple
from .models import ToolInfo, ToolType


def _normalize_tool_kwargs(func, parameters, kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """将 LLM 常见的近义参数名映射到工具 schema/函数签名，避免 path/file_path、query/keyword 等小误差直接失败。"""
    if not isinstance(kwargs, dict):
        return kwargs or {}
    props = {}
    try:
        props = (parameters or {}).get("properties") or {}
    except Exception:
        props = {}
    sig_params = {}
    has_var_kw = False
    try:
        sig = inspect.signature(func)
        for pname, p in sig.parameters.items():
            if p.kind == inspect.Parameter.VAR_KEYWORD:
                has_var_kw = True
            elif p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY):
                sig_params[pname] = p
    except Exception:
        pass
    allowed = set(props.keys()) | set(sig_params.keys())
    if not allowed or (has_var_kw and not props):
        return kwargs
    groups = [
        {"path", "file_path", "filename", "file", "filepath", "rel_path"},
        {"name", "tool_name", "tool", "func_name", "function_name"},
        {"keyword", "query", "q", "search", "search_query", "term"},
        {"text", "content", "input", "raw_text", "data"},
        {"message", "error", "error_message", "err"},
        {"description", "desc"},
        {"parameters", "params", "schema", "args_schema"},
        {"target_agents", "targets", "agents", "target_agent", "agent"},
        {"category", "cat", "kind"},
        {"code", "source", "implementation"},
    ]
    alias_for = {}
    for group in groups:
        present = sorted(group & allowed)
        if not present:
            continue
        canonical = present[0]
        for a in group:
            alias_for.setdefault(a, canonical)
    out: Dict[str, Any] = {}
    unknown: Dict[str, Any] = {}
    for k, v in kwargs.items():
        key = str(k)
        if key in allowed:
            out[key] = v
            continue
        canonical = alias_for.get(key)
        if canonical and canonical not in out:
            out[canonical] = v
            continue
        unknown[key] = v
    required = []
    try:
        required = list((parameters or {}).get("required") or [])
    except Exception:
        required = []
    if not required and len(sig_params) == 1:
        required = list(sig_params.keys())
    missing = [r for r in required if r not in out and r in allowed]
    if len(missing) == 1 and len(unknown) == 1:
        out[missing[0]] = next(iter(unknown.values()))
        unknown = {}
    if not has_var_kw:
        return out
    out.update(unknown)
    return out


class ToolRegistry:
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return
        self._initialized = True

        self._tools: Dict[str, ToolInfo] = {}
        self._agent_tools: Dict[str, List[str]] = {}
        self._lock = threading.Lock()
        self._mysql_config = None
        self._mcp_clients: Dict[str, Any] = {}

        print("🔧 统一工具注册器已初始化（配置-工具分离版）")

    def init_mysql(self, mysql_config: Dict):
        self._mysql_config = mysql_config
        self._ensure_tables()

    def _get_mysql_connection(self):
        if not self._mysql_config:
            raise Exception("MySQL配置未初始化")
        return pymysql.connect(
            host=self._mysql_config.get("host", "localhost"),
            port=self._mysql_config.get("port", 3306),
            user=self._mysql_config.get("user", "solar_ma"),
            password=self._mysql_config.get("password", ""),
            database=self._mysql_config.get("database", "solar_ma"),
            charset='utf8mb4',
            autocommit=True
        )

    def _ensure_tables(self):
        try:
            conn = self._get_mysql_connection()
            cursor = conn.cursor()

            # builtin_agent_tools
            cursor.execute("SHOW TABLES LIKE 'builtin_agent_tools'")
            if not cursor.fetchone():
                cursor.execute("""
                    CREATE TABLE `builtin_agent_tools` (
                        `id` bigint NOT NULL AUTO_INCREMENT,
                        `agent_name` varchar(50) NOT NULL,
                        `tool_name` varchar(100) NOT NULL,
                        `module_name` varchar(255) NOT NULL,
                        `object_name` varchar(100) NOT NULL,
                        `description` text,
                        `parameters` json DEFAULT NULL,
                        `estimated_wait_time` float NOT NULL DEFAULT 0,
                        `execution_count` int NOT NULL DEFAULT 0,
                        `success_count` int NOT NULL DEFAULT 0,
                        `success_rate` float NOT NULL DEFAULT 0,
                        `is_available` tinyint(1) NOT NULL DEFAULT 1,
                        `timeout` int unsigned NOT NULL DEFAULT 240,
                        `last_error` text,
                        `extra_metadata` json DEFAULT NULL,
                        `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        `updated_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                        PRIMARY KEY (`id`),
                        UNIQUE KEY `uk_agent_tool` (`agent_name`,`tool_name`),
                        KEY `idx_agent_name` (`agent_name`)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """)

            # mcp_server_configs
            cursor.execute("SHOW TABLES LIKE 'mcp_server_configs'")
            if not cursor.fetchone():
                cursor.execute("""
                    CREATE TABLE `mcp_server_configs` (
                        `id` bigint NOT NULL AUTO_INCREMENT,
                        `agent_name` varchar(50) NOT NULL,
                        `server_name` varchar(50) NOT NULL,
                        `server_type` enum('stdio','http') NOT NULL,
                        `command` varchar(255) DEFAULT NULL,
                        `args` json DEFAULT NULL,
                        `base_url` varchar(512) DEFAULT NULL,
                        `headers` json DEFAULT NULL,
                        `env` json DEFAULT NULL,
                        `timeout` int unsigned NOT NULL DEFAULT 240,
                        `is_enabled` tinyint(1) NOT NULL DEFAULT 1,
                        `extra_metadata` json DEFAULT NULL,
                        `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        `updated_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                        PRIMARY KEY (`id`),
                        UNIQUE KEY `uk_agent_server` (`agent_name`,`server_name`),
                        KEY `idx_agent_name` (`agent_name`)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """)

            # mcp_agent_tools
            cursor.execute("SHOW TABLES LIKE 'mcp_agent_tools'")
            if not cursor.fetchone():
                cursor.execute("""
                    CREATE TABLE `mcp_agent_tools` (
                        `id` bigint NOT NULL AUTO_INCREMENT,
                        `agent_name` varchar(50) NOT NULL,
                        `server_name` varchar(50) NOT NULL,
                        `tool_name` varchar(100) NOT NULL,
                        `description` text,
                        `parameters` json DEFAULT NULL,
                        `estimated_wait_time` float NOT NULL DEFAULT 0,
                        `execution_count` int NOT NULL DEFAULT 0,
                        `success_count` int NOT NULL DEFAULT 0,
                        `success_rate` float NOT NULL DEFAULT 0,
                        `is_available` tinyint(1) NOT NULL DEFAULT 1,
                        `timeout` int unsigned NOT NULL DEFAULT 240,
                        `last_error` text,
                        `extra_metadata` json DEFAULT NULL,
                        `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        `updated_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                        PRIMARY KEY (`id`),
                        UNIQUE KEY `uk_agent_tool` (`agent_name`,`tool_name`),
                        KEY `idx_agent_name` (`agent_name`),
                        KEY `idx_server_name` (`server_name`)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """)

            cursor.close()
            conn.close()
            print("✅ 工具表已就绪")
        except Exception as e:
            print(f"⚠️ 表检查失败: {e}")

    # ========== 规范化 schema ==========

    def _normalize_schema(self, schema: Dict) -> Dict:
        """
        递归规范化 JSON Schema，移除 anyOf/oneOf/allOf 等复杂关键字，
        将非标准类型转换为标准类型，确保每个字段有 type 且为基本类型。
        """
        if not isinstance(schema, dict):
            return {"type": "object", "properties": {}}

        # 处理 anyOf/oneOf/allOf：取第一个有效的 schema
        for key in ["anyOf", "oneOf", "allOf"]:
            if key in schema and isinstance(schema[key], list) and len(schema[key]) > 0:
                first = schema[key][0]
                if isinstance(first, dict):
                    return self._normalize_schema(first)
                else:
                    return {"type": "object", "properties": {}}

        # 复制一份，避免修改原数据
        new_schema = schema.copy()

        # 处理 type 字段
        if "type" in new_schema:
            t = new_schema["type"]
            # 如果 type 是列表，取第一个非 null 类型
            if isinstance(t, list):
                types = [x for x in t if x != "null"]
                if types:
                    new_schema["type"] = types[0]
                else:
                    new_schema["type"] = "object"
            # 如果 type 是字符串，映射非标准类型
            elif isinstance(t, str):
                if t.lower() == "bool":
                    new_schema["type"] = "boolean"
                # 可扩展其他映射
        else:
            # 如果没有 type，推断为 object
            new_schema["type"] = "object"

        # 递归处理 properties
        if "properties" in new_schema and isinstance(new_schema["properties"], dict):
            for prop_name, prop_schema in new_schema["properties"].items():
                if isinstance(prop_schema, dict):
                    new_schema["properties"][prop_name] = self._normalize_schema(prop_schema)
                elif isinstance(prop_schema, bool):
                    # 如果 prop_schema 是 bool，转换为 object
                    new_schema["properties"][prop_name] = {"type": "object", "properties": {}}
                else:
                    new_schema["properties"][prop_name] = {"type": "object", "properties": {}}

        # 处理 items（数组类型）
        if new_schema.get("type") == "array" and "items" in new_schema:
            if isinstance(new_schema["items"], dict):
                new_schema["items"] = self._normalize_schema(new_schema["items"])
            elif isinstance(new_schema["items"], bool):
                new_schema["items"] = {"type": "object", "properties": {}}
            else:
                new_schema["items"] = {"type": "object", "properties": {}}

        # 移除复杂关键字
        for key in ["anyOf", "oneOf", "allOf", "not", "if", "then", "else"]:
            new_schema.pop(key, None)

        # 如果是 object，确保有 properties
        if new_schema.get("type") == "object" and "properties" not in new_schema:
            new_schema["properties"] = {}

        # 如果是基本类型，移除 properties（如果有）
        if new_schema.get("type") in ["string", "number", "integer", "boolean", "array"]:
            new_schema.pop("properties", None)

        return new_schema
    # ========== 核心加载方法 ==========

    def load_tools_for_agent(self, agent_name: str) -> int:
        # 重新加载时清空该 Agent 的工具归属，保证被停用/删除的生成工具立即失效
        with self._lock:
            self._agent_tools[agent_name] = []
        count = self._load_builtin_tools(agent_name) + self._load_mcp_tools(agent_name)
        print(f"📋 Agent '{agent_name}' 加载了 {count} 个工具")
        return count

    def reload_agent_tools(self, agent_name: str) -> int:
        """热重载某 Agent 的工具（用于自进化生成/修复工具后即时生效）。"""
        return self.load_tools_for_agent(agent_name)

    def _load_builtin_tools(self, agent_name: str) -> int:
        try:
            conn = self._get_mysql_connection()
            cursor = conn.cursor(pymysql.cursors.DictCursor)
            cursor.execute("""
                SELECT * FROM builtin_agent_tools
                WHERE agent_name = %s AND is_available = TRUE
            """, (agent_name,))
            rows = cursor.fetchall()
            cursor.close()
            conn.close()
        except Exception as e:
            print(f"⚠️ 加载内置工具失败: {e}")
            return 0

        count = 0
        for row in rows:
            try:
                module = importlib.import_module(row['module_name'])
                tool_obj = getattr(module, row['object_name'], None)
                if tool_obj is None:
                    print(f"⚠️ 无法加载工具 {row['tool_name']}: 对象不存在")
                    continue

                # 兼容两种格式：ToolInfo 对象 / dict
                if isinstance(tool_obj, dict):
                    tool_name = tool_obj.get("name", row['tool_name'])
                    desc = row['description'] or tool_obj.get('description', '')
                    params = row['parameters'] or tool_obj.get('parameters', {})
                    func = tool_obj.get('func')
                    if not callable(func):
                        print(f"⚠️ 无法加载工具 {row['tool_name']}: func 不可调用")
                        continue
                else:
                    tool_name = getattr(tool_obj, "name", row['tool_name'])
                    desc = row['description'] or getattr(tool_obj, "description", '')
                    params = row['parameters'] or getattr(tool_obj, "parameters", {})
                    func = getattr(tool_obj, "func", None)
                    if not callable(func):
                        print(f"⚠️ 无法加载工具 {row['tool_name']}: func 不可调用")
                        continue

                tool_info = ToolInfo(
                    name=tool_name,
                    description=desc,
                    func=func,
                    parameters=(json.loads(params) if isinstance(params, str) else params) or {},
                    tool_type=ToolType.BUILTIN,
                    estimated_wait_time=row.get('estimated_wait_time', 0.0),
                    is_async=inspect.iscoroutinefunction(func),
                    last_execution_time=0.0,
                    execution_count=row.get('execution_count', 0),
                    success_count=row.get('success_count', 0),
                    success_rate=row.get('success_rate', 0.0),
                    is_available=row.get('is_available', True),
                    timeout=row.get('timeout', 240),
                    last_error=row.get('last_error'),
                    extra_metadata=row.get('extra_metadata', {})
                )
                with self._lock:
                    self._tools[tool_info.name] = tool_info
                    if agent_name not in self._agent_tools:
                        self._agent_tools[agent_name] = []
                    if tool_info.name not in self._agent_tools[agent_name]:
                        self._agent_tools[agent_name].append(tool_info.name)
                self._register_experience_category(agent_name, tool_info)
                count += 1
                print(f"   🔧 内置: {tool_info.name}")
            except Exception as e:
                print(f"⚠️ 注册内置工具 {row['tool_name']} 失败: {e}")
        return count

    def _load_mcp_tools(self, agent_name: str) -> int:
        # 1. 查询已启用 Server 配置（唯一权威来源：禁用/删除的 Server 立即失效）
        try:
            conn = self._get_mysql_connection()
            cursor = conn.cursor(pymysql.cursors.DictCursor)
            cursor.execute("""
                SELECT * FROM mcp_server_configs
                WHERE agent_name = %s AND is_enabled = TRUE
            """, (agent_name,))
            configs = cursor.fetchall()
            cursor.close()
            conn.close()
        except Exception as e:
            print(f"⚠️ 查询 MCP Server 配置失败: {e}")
            return 0

        if not configs:
            print(f"   ℹ️ Agent '{agent_name}' 没有配置 MCP Server")
            return 0

        enabled_names = {c['server_name'] for c in configs}
        # 2. 查询已有工具，只保留属于启用 Server 的条目
        try:
            conn = self._get_mysql_connection()
            cursor = conn.cursor(pymysql.cursors.DictCursor)
            cursor.execute("""
                SELECT * FROM mcp_agent_tools
                WHERE agent_name = %s AND is_available = TRUE
            """, (agent_name,))
            existing_tools = [r for r in cursor.fetchall() if r.get('server_name') in enabled_names]
            cursor.close()
            conn.close()
        except Exception as e:
            print(f"⚠️ 查询 MCP 工具失败: {e}")
            existing_tools = []
        servers_with_tools = {r.get('server_name') for r in existing_tools}

        # 3. 仅为尚无工具行的启用 Server 做发现（已有行则启动时直接加载，调用时按需懒连接）
        for config in configs:
            if config.get('server_name') in servers_with_tools:
                continue
            try:
                if config.get('args') and isinstance(config['args'], str):
                    config['args'] = json.loads(config['args'])
                if config.get('headers') and isinstance(config['headers'], str):
                    config['headers'] = json.loads(config['headers'])
                if config.get('env') and isinstance(config['env'], str):
                    config['env'] = json.loads(config['env'])
                if config.get('extra_metadata') and isinstance(config['extra_metadata'], str):
                    config['extra_metadata'] = json.loads(config['extra_metadata'])

                tools = self._discover_mcp_tools(config)
                if not tools:
                    print(f"   ⚠️ 未发现工具: {config['server_name']}")
                    continue

                self._save_discovered_mcp_tools(agent_name, config, tools)
                print(f"   ✅ 发现并写入 {len(tools)} 个工具 (server: {config['server_name']})")

            except Exception as e:
                print(f"⚠️ 处理 MCP Server {config.get('server_name')} 失败: {e}")

        # 4. 重新加载
        try:
            conn = self._get_mysql_connection()
            cursor = conn.cursor(pymysql.cursors.DictCursor)
            cursor.execute("""
                SELECT * FROM mcp_agent_tools
                WHERE agent_name = %s AND is_available = TRUE
            """, (agent_name,))
            rows = [r for r in cursor.fetchall() if r.get('server_name') in enabled_names]
            cursor.close()
            conn.close()
            return self._register_mcp_tools_from_rows(agent_name, rows)
        except Exception as e:
            print(f"⚠️ 重新加载 MCP 工具失败: {e}")
            return 0

    def _discover_mcp_tools(self, config: Dict) -> List:
        server_type = config.get('server_type')
        server_name = config['server_name']

        if server_type == 'http':
            from shared.tools.mcp.http_client import HTTPMCPClient
            headers = config.get('headers', {})
            def replace_env(match):
                return os.environ.get(match.group(1), '')
            for key, value in headers.items():
                if isinstance(value, str) and '${' in value:
                    headers[key] = re.sub(r'\${([^}]+)}', replace_env, value)

            client = HTTPMCPClient(
                server_name=server_name,
                base_url=config['base_url'],
                headers=headers
            )
            success = client.initialize()
            if success:
                self._mcp_clients[server_name] = client
                return client.tools
            else:
                print(f"   ⚠️ HTTP MCP Server 连接失败: {server_name}")
                return []

        elif server_type == 'stdio':
            from shared.tools.mcp.client import MCPClient
            env = config.get('env', {})
            merged_env = {**os.environ, **env}
            client = MCPClient(
                server_name=server_name,
                command=config['command'],
                args=config.get('args', []),
                env=merged_env
            )
            success = client.start()
            if success:
                try:
                    client.discover_tools()
                except Exception as e:
                    print(f"   ⚠️ stdio MCP 工具发现失败: {server_name} - {e}")
                self._mcp_clients[server_name] = client
                return client.tools
            else:
                print(f"   ⚠️ stdio MCP Server 启动失败: {server_name}")
                return []
        else:
            return []

    def _save_discovered_mcp_tools(self, agent_name: str, server_config: Dict, tools: List):
        conn = self._get_mysql_connection()
        cursor = conn.cursor()

        for tool in tools:
            cursor.execute(
                "SELECT id FROM mcp_agent_tools WHERE agent_name = %s AND tool_name = %s",
                (agent_name, tool.name)
            )
            if cursor.fetchone():
                continue

            # 规范化 schema
            normalized_schema = self._normalize_schema(tool.input_schema)

            cursor.execute("""
                INSERT INTO mcp_agent_tools
                (agent_name, server_name, tool_name, description, parameters, timeout)
                VALUES (%s, %s, %s, %s, %s, %s)
            """, (
                agent_name,
                server_config['server_name'],
                tool.name,
                tool.description,
                json.dumps(normalized_schema),
                server_config.get('timeout', 240)
            ))

        conn.commit()
        cursor.close()
        conn.close()

    def _register_mcp_tools_from_rows(self, agent_name: str, rows: List[Dict]) -> int:
        count = 0
        for row in rows:
            try:
                if row.get('parameters') and isinstance(row['parameters'], str):
                    row['parameters'] = json.loads(row['parameters'])
                if row.get('extra_metadata') and isinstance(row['extra_metadata'], str):
                    row['extra_metadata'] = json.loads(row['extra_metadata'])

                # 再次规范化（数据库存储时已规范化，但以防万一）
                params = self._normalize_schema(row.get('parameters', {}))

                wrapper = self._create_mcp_call_wrapper(row)
                tool_info = ToolInfo(
                    name=row['tool_name'],
                    description=row.get('description', ''),
                    func=wrapper,
                    parameters=params,
                    tool_type=ToolType.MCP,
                    estimated_wait_time=row.get('estimated_wait_time', 0.0),
                    is_async=True,
                    last_execution_time=0.0,
                    execution_count=row.get('execution_count', 0),
                    success_count=row.get('success_count', 0),
                    success_rate=row.get('success_rate', 0.0),
                    is_available=row.get('is_available', True),
                    timeout=row.get('timeout', 240),
                    last_error=row.get('last_error'),
                    extra_metadata=row.get('extra_metadata', {})
                )
                with self._lock:
                    self._tools[tool_info.name] = tool_info
                    if agent_name not in self._agent_tools:
                        self._agent_tools[agent_name] = []
                    if tool_info.name not in self._agent_tools[agent_name]:
                        self._agent_tools[agent_name].append(tool_info.name)
                self._register_experience_category(agent_name, tool_info)
                count += 1
                print(f"   🔌 MCP: {tool_info.name} (server: {row['server_name']})")
            except Exception as e:
                print(f"⚠️ 注册 MCP 工具 {row.get('tool_name')} 失败: {e}")
        return count

    def _register_experience_category(self, agent_name: str, tool_info: ToolInfo):
        """工具录入/加载时绑定经验类别（可在工具 extra_metadata 中指定 category/keywords）。"""
        try:
            from shared.experience import register_tool_category

            meta = tool_info.extra_metadata
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except Exception:
                    meta = {}
            if not isinstance(meta, dict):
                meta = {}
            category = meta.get("category")
            keywords = meta.get("category_keywords") or meta.get("keywords")
            if isinstance(keywords, str):
                keywords = [keywords]
            register_tool_category(
                agent_name,
                tool_info.name,
                category=category,
                keywords=keywords if isinstance(keywords, list) else None,
                description=tool_info.description,
            )
        except Exception as e:
            print(f"   ⚠️ 经验类别登记失败({agent_name}:{getattr(tool_info, 'name', '?')}): {e}")

    def _create_mcp_call_wrapper(self, row: Dict) -> Callable:
        server_name = row['server_name']
        tool_name = row['tool_name']

        async def wrapper(**kwargs):
            client = self._mcp_clients.get(server_name)
            if client is None:
                try:
                    conn = self._get_mysql_connection()
                    cursor = conn.cursor(pymysql.cursors.DictCursor)
                    cursor.execute("""
                        SELECT * FROM mcp_server_configs
                        WHERE server_name = %s AND is_enabled = TRUE
                    """, (server_name,))
                    config = cursor.fetchone()
                    cursor.close()
                    conn.close()
                    if not config:
                        return f"❌ Server 配置不存在: {server_name}"
                    if config.get('args') and isinstance(config['args'], str):
                        config['args'] = json.loads(config['args'])
                    if config.get('headers') and isinstance(config['headers'], str):
                        config['headers'] = json.loads(config['headers'])
                    if config.get('env') and isinstance(config['env'], str):
                        config['env'] = json.loads(config['env'])

                    tools = self._discover_mcp_tools(config)
                    if not tools:
                        return f"❌ 无法连接 MCP Server: {server_name}"
                    client = self._mcp_clients.get(server_name)
                    if client is None:
                        return f"❌ MCP Server 不可用: {server_name}"
                except Exception as e:
                    return f"❌ 重连 MCP Server 失败: {str(e)}"

            try:
                return client.call_tool(tool_name, kwargs)
            except Exception as e:
                return f"❌ MCP 工具调用失败: {str(e)}"

        return wrapper

    # ========== 执行工具等（以下保持不变） ==========

    async def execute(self, name: str, **kwargs) -> Tuple[Any, float]:
        tool = self.get_tool(name)
        if not tool:
            return f"❌ 工具不存在: {name}", 0.0
        kwargs = _normalize_tool_kwargs(getattr(tool, "func", None), getattr(tool, "parameters", None), kwargs)

        start_time = time.time()
        success = False
        error_msg = None
        result = None
        try:
            if tool.is_async:
                result = await tool.func(**kwargs)
            else:
                loop = asyncio.get_event_loop()
                result = await loop.run_in_executor(None, functools.partial(tool.func, **kwargs))
            success = True
        except Exception as e:
            error_msg = str(e)
            result = f"❌ 工具执行失败: {error_msg}"
        finally:
            elapsed = time.time() - start_time
            asyncio.create_task(self._update_tool_after_execution(name, elapsed, success, error_msg))
        return result, elapsed

    async def _update_tool_after_execution(self, tool_name: str, elapsed: float, success: bool, error_msg: str = None):
        with self._lock:
            tool = self._tools.get(tool_name)
            if not tool:
                return
            tool.execution_count += 1
            if success:
                tool.success_count += 1
            tool.success_rate = tool.success_count / tool.execution_count if tool.execution_count > 0 else 0.0
            if tool.execution_count == 1:
                tool.estimated_wait_time = elapsed
            else:
                tool.estimated_wait_time = tool.estimated_wait_time * 0.9 + elapsed * 0.1
            tool.last_execution_time = elapsed
            tool.last_error = error_msg if error_msg else None
        await asyncio.to_thread(self._update_db_stats, tool_name, tool.estimated_wait_time,
                                tool.execution_count, tool.success_count, tool.success_rate, error_msg)

    def _update_db_stats(self, tool_name: str, estimated_wait: float, exec_count: int,
                         success_count: int, success_rate: float, error_msg: str):
        try:
            conn = self._get_mysql_connection()
            cursor = conn.cursor()
            agent_names = []
            with self._lock:
                for ag, tools in self._agent_tools.items():
                    if tool_name in tools:
                        agent_names.append(ag)
            if not agent_names:
                return
            agent_name = agent_names[0]

            cursor.execute("""
                UPDATE builtin_agent_tools 
                SET estimated_wait_time = %s, execution_count = %s, success_count = %s, 
                    success_rate = %s, last_error = %s, updated_at = NOW()
                WHERE agent_name = %s AND tool_name = %s
            """, (estimated_wait, exec_count, success_count, success_rate, error_msg, agent_name, tool_name))
            if cursor.rowcount == 0:
                cursor.execute("""
                    UPDATE mcp_agent_tools 
                    SET estimated_wait_time = %s, execution_count = %s, success_count = %s, 
                        success_rate = %s, last_error = %s, updated_at = NOW()
                    WHERE agent_name = %s AND tool_name = %s
                """, (estimated_wait, exec_count, success_count, success_rate, error_msg, agent_name, tool_name))
            cursor.close()
            conn.close()
        except Exception as e:
            print(f"⚠️ 更新工具统计失败: {e}")

    def get_tool(self, name: str) -> Optional[ToolInfo]:
        with self._lock:
            return self._tools.get(name)

    def get_agent_tools(self, agent_name: str) -> List[ToolInfo]:
        with self._lock:
            tool_names = self._agent_tools.get(agent_name, [])
            return [self._tools[name] for name in tool_names if name in self._tools]

    def get_schemas(self, agent_name: str = None) -> List[dict]:
        with self._lock:
            if agent_name:
                tool_names = self._agent_tools.get(agent_name, [])
                tools = [self._tools[name] for name in tool_names if name in self._tools]
            else:
                tools = list(self._tools.values())
            return [t.to_schema() for t in tools if t.is_available]

    def list_tools(self, agent_name: str = None) -> List[str]:
        with self._lock:
            if agent_name:
                return self._agent_tools.get(agent_name, []).copy()
            return list(self._tools.keys())

    def get_tools_summary(self, agent_name: str = None) -> str:
        """供 LLM 决策使用的工具清单摘要（可按 Agent 过滤）。"""
        with self._lock:
            if agent_name:
                names = self._agent_tools.get(agent_name, [])
                tools = [self._tools[n] for n in names if n in self._tools]
            else:
                tools = list(self._tools.values())
        if not tools:
            return "（当前没有可用工具）"
        lines = []
        for t in tools:
            props = (t.parameters or {}).get("properties", {}) or {}
            params_desc = ", ".join(
                f"{k}:{v.get('type','any')}" for k, v in props.items() if isinstance(v, dict)
            )
            lines.append(f"- {t.name}({params_desc}): {t.description}")
        return "\n".join(lines)

    def get_wait_time(self, tool_name: str) -> float:
        tool = self.get_tool(tool_name)
        return tool.estimated_wait_time if tool else 0.0

    def is_long_tool(self, tool_name: str, threshold: float = 2.0) -> bool:
        tool = self.get_tool(tool_name)
        return tool.estimated_wait_time > threshold if tool else False

    def get_tool_metrics(self, tool_name: str) -> Dict:
        tool = self.get_tool(tool_name)
        if not tool:
            return {}
        return {
            "estimated_wait_time": tool.estimated_wait_time,
            "last_execution_time": tool.last_execution_time,
            "execution_count": tool.execution_count,
            "success_count": tool.success_count,
            "success_rate": tool.success_rate,
            "is_async": tool.is_async,
            "last_error": tool.last_error
        }


_registry = None

def get_tool_registry() -> ToolRegistry:
    global _registry
    if _registry is None:
        _registry = ToolRegistry()
    return _registry
