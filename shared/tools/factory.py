"""本地工具自生成、验证、注册与回滚。

Engineer 生成一个只包含 `def run(**kwargs) -> str` 的 Python 模块；
本模块负责落盘、子进程冒烟测试、注册到 builtin_agent_tools，
并通知目标 Agent 热重载工具；若注册失败或验证失败则回滚。
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pymysql

from shared.config import ROOT, get_mysql_config


GENERATED_DIR = ROOT / "shared" / "tools" / "generated"
AGENT_API_PORTS = {"conductor": 7860, "creator": 7861, "scavenger": 7862, "engineer": 7863, "analyst": 7864}


def _agent_api_url(agent: str) -> str:
    try:
        from shared.agent_catalog import resolve_agent_api_url
        url = resolve_agent_api_url(agent)
        if url:
            return url
    except Exception:
        pass
    port = AGENT_API_PORTS.get(agent)
    return f"http://localhost:{port}" if port else ""


def _functional_agent_names():
    try:
        from shared.agent_catalog import functional_agent_names
        return set(functional_agent_names())
    except Exception:
        return {"creator", "scavenger", "analyst"}


def sanitize_tool_name(name: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_]", "_", str(name).strip()).lower()
    clean = re.sub(r"_+", "_", clean).strip("_")
    if not clean or clean[0].isdigit():
        clean = "tool_" + clean
    return clean[:60]


def _wrap_module_source(name: str, description: str, parameters: Dict[str, Any], code: str) -> str:
    """把 LLM 生成的代码包装为可被注册表加载的标准模块。"""
    header = (
        f'"""Auto-generated local tool: {name}\n\n{description}\n"""\n\n'
        "from shared.tools.models import ToolInfo, ToolType\n\n"
    )
    footer = (
        "\n\nTOOL = ToolInfo(\n"
        f"    name={name!r},\n"
        f"    description={description!r},\n"
        f"    parameters={parameters!r},\n"
        "    tool_type=ToolType.BUILTIN,\n"
        "    estimated_wait_time=0.05,\n"
        "    func=run,\n"
        "    is_async=False,\n"
        ")\n"
    )
    return header + textwrap.dedent(code).strip() + footer


def _smoke_test(module_path: Path, test_args: Dict[str, Any], timeout: int = 20) -> Dict[str, Any]:
    """在独立子进程中导入工具并执行一次冒烟测试。"""
    module_name = f"shared.tools.generated.{module_path.stem}"
    args_json_literal = repr(json.dumps(test_args, ensure_ascii=False))
    script = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        f"import importlib; m = importlib.import_module({module_name!r})\n"
        f"args = json.loads({args_json_literal})\n"
        "res = m.TOOL.func(**args)\n"
        "print('__RESULT__' + str(res))\n"
    )
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    try:
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
        ok = proc.returncode == 0 and "__RESULT__" in proc.stdout
        output = ""
        if "__RESULT__" in proc.stdout:
            output = proc.stdout.split("__RESULT__", 1)[1].strip()
        if ok and output.strip().lower() in ("", "none", "null", "undefined"):
            ok = False
            output = f"工具必须返回非空字符串结果，实际为: {output!r}"
        return {
            "ok": ok,
            "output": output[:1000],
            "stdout": proc.stdout[-1000:],
            "stderr": proc.stderr[-1500:],
            "returncode": proc.returncode,
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"冒烟测试超时 ({timeout}s)"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def register_builtin_tool_rows(
    tool_name: str,
    module_name: str,
    object_name: str,
    description: str,
    parameters: Dict[str, Any],
    target_agents: List[str],
    mysql_config: Optional[Dict[str, Any]] = None,
) -> None:
    cfg = mysql_config or get_mysql_config()
    conn = pymysql.connect(
        host=cfg.get("host", "localhost"),
        port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"),
        password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"),
        charset="utf8mb4",
        autocommit=True,
    )
    try:
        cur = conn.cursor()
        for agent in target_agents:
            cur.execute(
                """
                INSERT INTO builtin_agent_tools
                    (agent_name, tool_name, module_name, object_name, description, parameters, is_available, extra_metadata)
                VALUES (%s, %s, %s, %s, %s, %s, 1, %s)
                ON DUPLICATE KEY UPDATE
                    module_name=VALUES(module_name), object_name=VALUES(object_name),
                    description=VALUES(description), parameters=VALUES(parameters),
                    is_available=1, updated_at=NOW()
                """,
                (
                    agent,
                    tool_name,
                    module_name,
                    object_name,
                    description,
                    json.dumps(parameters, ensure_ascii=False),
                    json.dumps({"generated": True, "generated_at": time.strftime("%Y-%m-%d %H:%M:%S")}),
                ),
            )
        cur.close()
    finally:
        conn.close()


def notify_agents_reload(target_agents: List[str], timeout: float = 3.0) -> Dict[str, Any]:
    """通知目标 Agent 热重载工具（进程未启动时静默失败，后续任务启动/创建时也会自动加载）。"""
    import urllib.request

    results = {}
    for agent in target_agents:
        base_url = _agent_api_url(agent)
        if not base_url:
            continue
        try:
            req = urllib.request.Request(
                f"{base_url.rstrip('/')}/api/tools/reload",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                results[agent] = resp.status == 200
        except Exception as e:
            results[agent] = f"unreachable: {type(e).__name__}"
    return results


def generate_local_tool(
    name: str,
    description: str,
    code: str,
    parameters: Dict[str, Any],
    target_agents: List[str],
    test_args: Optional[Dict[str, Any]] = None,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> str:
    """生成并验证本地工具；成功才注册，失败回滚文件。"""
    clean = sanitize_tool_name(name)
    if not clean:
        return json.dumps({"status": "error", "error": "非法工具名"}, ensure_ascii=False)
    if not code or "def run" not in code:
        return json.dumps({"status": "error", "error": "代码必须定义 def run(**kwargs) -> str"}, ensure_ascii=False)
    if not isinstance(parameters, dict):
        parameters = {"type": "object", "properties": {}, "required": []}
    allowed_targets = _functional_agent_names()
    target_agents = [a for a in (target_agents or []) if a in allowed_targets]
    if not target_agents:
        return json.dumps({"status": "error", "error": "target_agents 为空或非法"}, ensure_ascii=False)
    test_args = test_args or {}

    GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    module_path = GENERATED_DIR / f"{clean}.py"
    backup_src = module_path.read_text(encoding="utf-8") if module_path.exists() else None
    source = _wrap_module_source(clean, description or clean, parameters, code)
    try:
        module_path.write_text(source, encoding="utf-8")
        # 语法检查
        compile(source, str(module_path), "exec")
    except Exception as e:
        if backup_src is not None:
            module_path.write_text(backup_src, encoding="utf-8")
        elif module_path.exists():
            module_path.unlink()
        return json.dumps({"status": "error", "error": f"语法检查失败: {e}"}, ensure_ascii=False)

    smoke = _smoke_test(module_path, test_args)
    if not smoke.get("ok"):
        # 回滚：恢复旧文件或删除新文件，不注册
        if backup_src is not None:
            module_path.write_text(backup_src, encoding="utf-8")
        elif module_path.exists():
            module_path.unlink()
        return json.dumps(
            {"status": "error", "error": "冒烟测试失败，已回滚", "smoke": smoke},
            ensure_ascii=False,
        )

    module_name = f"shared.tools.generated.{clean}"
    try:
        register_builtin_tool_rows(
            tool_name=clean,
            module_name=module_name,
            object_name="TOOL",
            description=description or clean,
            parameters=parameters,
            target_agents=target_agents,
            mysql_config=mysql_config,
        )
    except Exception as e:
        if backup_src is not None:
            module_path.write_text(backup_src, encoding="utf-8")
        elif module_path.exists():
            module_path.unlink()
        return json.dumps({"status": "error", "error": f"注册失败，已回滚: {e}"}, ensure_ascii=False)

    reload_result = notify_agents_reload(target_agents)
    return json.dumps(
        {
            "status": "ok",
            "tool_name": clean,
            "module": module_name,
            "target_agents": target_agents,
            "smoke": smoke,
            "reload": reload_result,
            "path": str(module_path),
        },
        ensure_ascii=False,
    )


def rollback_generated_tool(name: str, target_agents: Optional[List[str]] = None, mysql_config: Optional[Dict[str, Any]] = None) -> str:
    """删除生成的工具文件与注册行（用于验证失败/mark_fixed 回滚）。"""
    clean = sanitize_tool_name(name)
    module_path = GENERATED_DIR / f"{clean}.py"
    removed_file = False
    if module_path.exists():
        module_path.unlink()
        removed_file = True
    cfg = mysql_config or get_mysql_config()
    conn = pymysql.connect(
        host=cfg.get("host", "localhost"),
        port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"),
        password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"),
        charset="utf8mb4",
        autocommit=True,
    )
    removed_rows = 0
    try:
        cur = conn.cursor()
        if target_agents:
            for agent in target_agents:
                cur.execute(
                    "DELETE FROM builtin_agent_tools WHERE agent_name=%s AND tool_name=%s",
                    (agent, clean),
                )
                removed_rows += cur.rowcount
        else:
            cur.execute("DELETE FROM builtin_agent_tools WHERE tool_name=%s", (clean,))
            removed_rows = cur.rowcount
        cur.close()
    finally:
        conn.close()
    if target_agents:
        notify_agents_reload(target_agents)
    return json.dumps({"status": "ok", "removed_file": removed_file, "removed_rows": removed_rows}, ensure_ascii=False)


def list_generated_tools() -> List[str]:
    if not GENERATED_DIR.exists():
        return []
    return sorted(p.stem for p in GENERATED_DIR.glob("*.py") if p.stem != "__init__")
