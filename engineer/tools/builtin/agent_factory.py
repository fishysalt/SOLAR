"""Engineer 内置工具：创建同级功能子 Agent、请求 Judge 审查、查看子 Agent 列表。"""

from __future__ import annotations

import json
import re
from typing import Any


def _json(obj: Any) -> str:
    try:
        return json.dumps(obj, ensure_ascii=False, default=str)
    except Exception:
        return str(obj)


def create_subagent(
    name: str,
    display_name: str = "",
    description: str = "",
    persona: str = "",
    capabilities: str = "",
    capability_query: str = "",
    start: bool = True,
) -> str:
    """创建一个新的同级功能子 Agent（克隆模板、注册目录/状态/RAG、启动并可选获取 MCP，随后触发 Judge 审查）。"""
    try:
        from shared.agent_scaffold import provision_agent, rollback_agent, start_agent_service, validate_spec
        from shared.judge.triggers import request_agent_review
        from shared.tools.mcp.broker import get_broker
        spec = {
            "name": str(name or "").strip(),
            "display_name": str(display_name or "").strip(),
            "description": str(description or "").strip(),
            "persona": str(persona or "").strip(),
            "capabilities": str(capabilities or ""),
            "created_by": "engineer",
            "kind": "functional",
        }
        # 先校验名称/端口，避免内置名字或已占用端口
        clean = validate_spec(spec, allow_builtin=False)
        prov = provision_agent(spec, register=True, seed_db=True, overwrite=False, allow_builtin=False)
        started = {"ok": True, "skipped": True}
        if start:
            started = start_agent_service(clean["name"])
            if not started.get("ok"):
                try:
                    rollback_agent(clean["name"], remove_files=True)
                except Exception:
                    pass
                return _json({"ok": False, "error": f"Agent 启动失败，已回滚: {started.get('error')}",
                              "name": clean["name"]})
        mcp_res = None
        if capability_query:
            try:
                mcp_res = get_broker().auto_acquire(
                    str(capability_query), missing_tool="", target_agent=clean["name"], max_try=3
                )
            except Exception as e:
                mcp_res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        review_id = None
        try:
            review_id = request_agent_review(
                clean["name"],
                reason=f"Engineer 创建子 Agent：{clean.get('description', '')}；能力缺口查询：{capability_query or '无'}",
            )
        except Exception:
            pass
        return _json({
            "ok": True,
            "name": clean["name"],
            "display_name": clean["display_name"],
            "api_port": clean["api_port"],
            "ui_port": clean["ui_port"],
            "started": started,
            "mcp_attach": mcp_res,
            "judge_review_trigger_id": review_id,
            "note": "已创建并启动同级子 Agent；Judge 审查已入队，后续可通过 mcp_market_acquire 继续补充只读 MCP 工具。",
        })
    except Exception as e:
        return _json({"ok": False, "error": f"{type(e).__name__}: {e}"})


def request_agent_review(agent_name: str, reason: str = "") -> str:
    """请求 Judge 立即审查/优化指定子 Agent。"""
    try:
        from shared.agent_catalog import get_agent_spec
        from shared.judge.triggers import request_agent_review as _enqueue
        spec = get_agent_spec(str(agent_name or ""))
        if not spec:
            return _json({"ok": False, "error": f"Agent 不存在: {agent_name}"})
        tid = _enqueue(spec["name"], reason=reason or "Engineer 请求 Judge 审查")
        return _json({"ok": bool(tid), "trigger_id": tid, "agent_name": spec["name"]})
    except Exception as e:
        return _json({"ok": False, "error": f"{type(e).__name__}: {e}"})


def list_subagents() -> str:
    """列出当前所有功能/支持子 Agent（含动态创建）。"""
    try:
        from shared.agent_catalog import list_agents
        items = []
        for a in list_agents():
            if a.get("kind") not in ("functional", "support"):
                continue
            items.append({
                "name": a.get("name"), "display_name": a.get("display_name"),
                "description": a.get("description"), "capabilities": a.get("capabilities"),
                "api_port": a.get("api_port"), "ui_port": a.get("ui_port"),
                "created_by": a.get("created_by"), "kind": a.get("kind"),
            })
        return _json({"ok": True, "agents": items})
    except Exception as e:
        return _json({"ok": False, "error": f"{type(e).__name__}: {e}"})


def attach_local_mcp(
    agent_name: str,
    server_name: str = "AnalystDataMCP",
    description: str = "",
    command: str = "",
    args_json: str = "",
    env_json: str = "{}",
    tool_names: str = "",
    read_only_only: bool = True,
) -> str:
    """为 function 子 Agent 挂载本地 stdio MCP Server（默认 AnalystDataMCP：CSV/计算/文本/正则/JSON 分析工具）。"""
    try:
        import sys
        from shared.agent_catalog import get_agent_spec
        from shared.tools.mcp import broker as bmod
        spec = get_agent_spec(str(agent_name or ""))
        if not spec or spec.get("kind") not in ("functional", "support"):
            return _json({"ok": False, "error": f"Agent 不存在或不是功能子 Agent: {agent_name}"})
        target = spec["name"]
        sn = str(server_name or "AnalystDataMCP").strip()
        if not sn or not re.match(r"^[A-Za-z_][A-Za-z0-9_\-]{1,39}$", sn):
            return _json({"ok": False, "error": "server_name 非法"})
        if command:
            cmd = command
            args = json.loads(args_json) if args_json else []
        else:
            cmd = sys.executable
            args = ["-m", "shared.tools.mcp.analyst_data_server"]
        if not isinstance(args, list):
            return _json({"ok": False, "error": "args_json 必须是 JSON 数组"})
        try:
            env = json.loads(env_json or "{}")
            if not isinstance(env, dict):
                env = {}
        except Exception:
            env = {}
        ok, tools, err = bmod._probe_stdio_mcp(cmd, args, env, timeout=40.0)
        if not ok:
            return _json({"ok": False, "error": f"本地 MCP 探测失败: {err}"})
        wanted = {x.strip() for x in str(tool_names or "").split(",") if x.strip()}
        selected = []
        for t in tools:
            if not isinstance(t, dict) or not t.get("name"):
                continue
            tn = str(t["name"])
            if wanted and tn not in wanted:
                continue
            if read_only_only and not bmod._read_only_tool(tn, str(t.get("description") or "")):
                continue
            selected.append({
                "name": tn,
                "description": str(t.get("description") or "")[:2000],
                "input_schema": bmod._normalize_schema(t.get("inputSchema") or {}),
            })
        if not selected:
            return _json({"ok": False, "error": "没有符合只读策略的工具"})
        cfg = {
            "server_type": "stdio", "command": cmd, "args": args, "env": env,
            "headers": {}, "timeout": 240, "tools": selected, "server_name": sn,
            "provider_server_ref": sn,
        }
        broker = bmod.get_broker()
        reg = broker._register_to_agent(target, "local", sn, sn, cfg)
        if not reg.get("ok"):
            return _json({"ok": False, "error": f"注册失败: {reg.get('error')}", "registration": reg})
        return _json({
            "ok": True, "target_agent": target, "server_name": sn,
            "description": description or "本地 MCP Server",
            "tools": [t["name"] for t in selected],
            "registration": reg,
        })
    except Exception as e:
        return _json({"ok": False, "error": f"{type(e).__name__}: {e}"})


AGENT_FACTORY_TOOLS = [
    {
        "name": "create_subagent",
        "description": "让 Engineer 创建一个同级功能子 Agent：需要提供 name/display_name/description/persona/capabilities；会克隆功能 Agent 模板、初始化状态/RAG/目录、启动 API/UI、可选按 capability_query 通过 MCP Broker 自动补充只读 MCP 工具，并自动入队 Judge 审查。",
        "func": create_subagent,
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "小写英文标识，3~32位字母数字下划线，不以保留内置名命名"},
                "display_name": {"type": "string", "description": "显示名，如 📊 Analyst（析析）"},
                "description": {"type": "string", "description": "职责描述"},
                "persona": {"type": "string", "description": "人设/身份/职责边界（至少20字）"},
                "capabilities": {"type": "string", "description": "能力列表，逗号分隔，如 data_analysis,document_processing"},
                "capability_query": {"type": "string", "description": "可选：用于 MCP Broker 自动搜索并挂载只读 MCP 的能力需求"},
                "start": {"type": "boolean", "description": "是否立即启动服务，默认 true"},
            },
            "required": ["name", "description", "persona"],
        },
    },
    {
        "name": "request_agent_review",
        "description": "让 Engineer 请求 Judge 立即对指定子 Agent 进行审查与优化（trigger_type=agent_created）。",
        "func": request_agent_review,
        "parameters": {
            "type": "object",
            "properties": {
                "agent_name": {"type": "string"},
                "reason": {"type": "string", "description": "审查原因，可留空"},
            },
            "required": ["agent_name"],
        },
    },
    {
        "name": "list_subagents",
        "description": "列出当前所有功能/支持子 Agent（含动态创建），返回名称、职责、能力、端口与创建者。",
        "func": list_subagents,
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "attach_local_mcp",
        "description": "为功能子 Agent 挂载本地 stdio MCP Server 并热重载；默认挂载 AnalystDataMCP（analyze_table_csv / calculate_expression / text_metrics / regex_extract / json_extract）。",
        "func": attach_local_mcp,
        "parameters": {
            "type": "object",
            "properties": {
                "agent_name": {"type": "string", "description": "目标功能子 Agent，如 analyst"},
                "server_name": {"type": "string", "description": "MCP Server 名称，默认 AnalystDataMCP"},
                "description": {"type": "string"},
                "command": {"type": "string", "description": "可选：自定义 stdio 命令，留空使用内置 AnalystDataMCP"},
                "args_json": {"type": "string", "description": "可选：自定义命令参数 JSON 数组"},
                "env_json": {"type": "string", "description": "可选：子进程环境变量 JSON 对象"},
                "tool_names": {"type": "string", "description": "可选：逗号分隔限定工具"},
                "read_only_only": {"type": "boolean", "description": "默认只保留只读工具"},
            },
            "required": ["agent_name"],
        },
    },
]
