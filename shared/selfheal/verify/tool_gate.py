"""本地工具生成/复用验证闸门：语法、schema、注册、冒烟与原参数重放，失败回滚。"""

from __future__ import annotations

import ast
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import pymysql

from shared.config import ROOT, get_mysql_config
from shared.selfheal import store as heal_store


def _cfg(mysql_config=None):
    return dict(mysql_config) if mysql_config else get_mysql_config()


def _connect(cfg):
    return pymysql.connect(
        host=cfg.get("host", "localhost"), port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"), password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"), charset="utf8mb4",
        autocommit=True, cursorclass=pymysql.cursors.DictCursor,
    )


def _replay_tool(tool_name: str, args: Dict[str, Any], timeout: int = 20) -> Dict[str, Any]:
    args_literal = repr(json.dumps(args or {}, ensure_ascii=False, default=str))
    script = (
        "import json, sys, importlib\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        f"m = importlib.import_module('shared.tools.generated.{tool_name}')\n"
        f"args = json.loads({args_literal})\n"
        "from shared.tools.registry import _normalize_tool_kwargs\n"
        "args = _normalize_tool_kwargs(getattr(m.TOOL, 'func', None), getattr(m.TOOL, 'parameters', None), args)\n"
        "print('__RESULT__' + str(m.TOOL.func(**args)))\n"
    )
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    temp_ws = None
    ws = os.getenv("SOLAR_TOOL_WORKSPACE")
    if ws and Path(ws).exists():
        try:
            temp_ws = tempfile.mkdtemp(prefix="solar_heal_replay_")
            shutil.copytree(ws, temp_ws, dirs_exist_ok=True)
            env["SOLAR_TOOL_WORKSPACE"] = temp_ws
        except Exception:
            temp_ws = None
    try:
        proc = subprocess.run(
            [sys.executable, "-c", script], cwd=(temp_ws or str(ROOT)), capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=timeout, env=env,
        )
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        if temp_ws:
            shutil.rmtree(temp_ws, ignore_errors=True)
    if proc.returncode != 0 or "__RESULT__" not in proc.stdout:
        return {"ok": False, "returncode": proc.returncode, "stderr": proc.stderr[-1000:]}
    output = proc.stdout.split("__RESULT__", 1)[1].strip()
    bad = re.match(r"^\s*(error\b|❌|not found\b|missing\b|文件不存在|拒绝访问|failed\b)", output, re.I)
    placeholder = output.strip().lower() in ("", "none", "null", "undefined")
    return {"ok": bool(output) and not placeholder and not bad, "output": output[:1000]}


def verify_and_register_local_tool(
    plan: Dict[str, Any],
    target_agent: str,
    original_args: Optional[Dict[str, Any]] = None,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    from shared.tools.factory import generate_local_tool, rollback_generated_tool

    cfg = _cfg(mysql_config)
    if not isinstance(plan, dict):
        return {"ok": False, "error": "工具计划格式非法"}
    name = str(plan.get("name") or plan.get("tool_name") or "").strip()
    code = str(plan.get("code") or "")
    description = str(plan.get("description") or name)
    parameters = plan.get("parameters")
    if isinstance(parameters, str):
        try:
            parameters = json.loads(parameters)
        except Exception:
            parameters = None
    parameters = parameters or {"type": "object", "properties": {}, "required": []}
    test_args = plan.get("test_args") or plan.get("args") or {}
    if isinstance(test_args, str):
        try:
            test_args = json.loads(test_args)
        except Exception:
            test_args = {}
    if not name or not re.match(r"^[A-Za-z_][A-Za-z0-9_]{0,59}$", name):
        return {"ok": False, "error": "工具名非法（需为合法标识符）"}
    if not code.strip():
        return {"ok": False, "error": "工具代码为空"}
    if not isinstance(parameters, dict) or parameters.get("type") != "object" or not isinstance(parameters.get("properties", {}), dict):
        return {"ok": False, "error": "parameters 必须是合法 object JSON Schema"}
    try:
        ast.parse(code)
    except SyntaxError as e:
        return {"ok": False, "error": f"代码语法错误: {e}"}
    if "def run(" not in code:
        return {"ok": False, "error": "生成工具必须定义 def run(**kwargs)"}

    agents = plan.get("target_agents")
    try:
        from shared.agent_catalog import functional_agent_names
        supported_targets = set(functional_agent_names())
    except Exception:
        supported_targets = {"creator", "scavenger", "analyst"}
    if not isinstance(agents, list) or target_agent not in agents:
        agents = [target_agent] if target_agent in supported_targets else (agents if isinstance(agents, list) else [target_agent])
    try:
        raw = generate_local_tool(
            name=name, description=description, code=code, parameters=parameters,
            target_agents=agents, test_args=test_args, mysql_config=cfg,
        )
        res = json.loads(raw) if isinstance(raw, str) else raw
    except Exception as e:
        return {"ok": False, "error": f"工具生成异常: {type(e).__name__}: {e}"}
    if res.get("status") != "ok":
        try:
            rollback_generated_tool(name, agents, mysql_config=cfg)
        except Exception:
            pass
        return {"ok": False, "error": f"生成/冒烟测试失败: {res}"}

    # 注册行检查
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        for a in agents:
            cur.execute(
                "SELECT is_available FROM builtin_agent_tools WHERE agent_name=%s AND tool_name=%s",
                (a, name),
            )
            row = cur.fetchone()
            if not row or not row.get("is_available"):
                cur.close()
                rollback_generated_tool(name, agents, mysql_config=cfg)
                return {"ok": False, "error": f"工具未成功注册到 {a}"}
        cur.close()
    finally:
        conn.close()

    replay = None
    if original_args:
        replay = _replay_tool(name, original_args if isinstance(original_args, dict) else {})
        if not replay.get("ok"):
            try:
                rollback_generated_tool(name, agents, mysql_config=cfg)
            except Exception:
                pass
            return {"ok": False, "error": "原参数重放验证失败", "replay": replay, "rolled_back": True}
    return {"ok": True, "tool_name": name, "target_agents": agents, "smoke": res.get("smoke"), "replay": replay}


def find_existing_tool(tool_name: str, mysql_config: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    cfg = _cfg(mysql_config)
    out = []
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        for table in ("builtin_agent_tools", "mcp_agent_tools"):
            cur.execute(
                f"SELECT * FROM `{table}` WHERE tool_name=%s AND is_available=1 ORDER BY id ASC",
                (tool_name,),
            )
            for row in cur.fetchall():
                row["_table"] = table
                out.append(row)
        cur.close()
    finally:
        conn.close()
    return out


def reuse_existing_tool(
    tool_name: str,
    target_agent: str,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    rows = find_existing_tool(tool_name, mysql_config)
    if not rows:
        return {"ok": False, "error": f"未找到可复用的已有工具: {tool_name}"}
    # 优先使用内置本地工具，其次已配置的 MCP 工具（不安装外部 MCP）
    row = rows[0]
    if any(r["_table"] == "builtin_agent_tools" and r.get("agent_name") == target_agent for r in rows):
        return {"ok": True, "tool_name": tool_name, "reused": True, "already_bound": True}
    cfg = _cfg(mysql_config)
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        table = row["_table"]
        if table == "builtin_agent_tools":
            cur.execute(
                """
                INSERT INTO builtin_agent_tools
                    (agent_name, tool_name, module_name, object_name, description, parameters, is_available, extra_metadata)
                VALUES (%s,%s,%s,%s,%s,%s,1,%s)
                ON DUPLICATE KEY UPDATE is_available=1, updated_at=NOW()
                """,
                (target_agent, tool_name, row["module_name"], row["object_name"],
                 row["description"], row["parameters"], row.get("extra_metadata")),
            )
        else:
            cur.execute(
                """
                INSERT INTO mcp_agent_tools
                    (agent_name, server_name, tool_name, description, parameters, is_available, timeout, extra_metadata)
                VALUES (%s,%s,%s,%s,%s,1,%s,%s)
                ON DUPLICATE KEY UPDATE is_available=1, updated_at=NOW()
                """,
                (target_agent, row["server_name"], tool_name, row["description"],
                 row["parameters"], row.get("timeout", 240), row.get("extra_metadata")),
            )
        cur.close()
    finally:
        conn.close()
    try:
        from shared.tools.factory import notify_agents_reload
        notify_agents_reload([target_agent], timeout=1.0)
    except Exception:
        pass
    return {"ok": True, "tool_name": tool_name, "reused": True, "source_table": table}
