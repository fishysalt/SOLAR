"""MCP 配置验证与数据库同步工具（本地运维脚本，不进入运行时主流程）。

用途：
- 读取各 Agent 的 tools/mcp/config.json（本地忽略文件，读取环境变量占位符）；
- 实际握手验证 HTTP / stdio MCP Server 并发现工具；
- 将可用配置与工具同步到 mcp_server_configs / mcp_agent_tools；
- 禁用并清理不在配置中的过期 MCP 配置与工具；
- 不输出任何密钥/header/env 值。

用法：
    python -m shared.tools.mcp.sync_configs [--dry-run] [--timeout 60]
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pymysql
import yaml

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shared.config import get_mysql_config

AGENT_CONFIG_FILES = {
    "creator": ROOT / "creator" / "tools" / "mcp" / "config.json",
    "scavenger": ROOT / "scavenger" / "tools" / "mcp" / "config.json",
    "engineer": ROOT / "engineer" / "tools" / "mcp" / "config.json",
}


def _load_env_file(path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not path.exists():
        return out
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except Exception:
        pass
    return out


def _agent_env(agent: str) -> Dict[str, str]:
    env = dict(os.environ)
    env.update(_load_env_file(ROOT / ".env"))
    env.update(_load_env_file(ROOT / agent / ".env"))
    return env


def _resolve(v: Any, env: Dict[str, str]) -> Any:
    if isinstance(v, str):
        return re.sub(r"\$\{([^}]+)\}", lambda m: env.get(m.group(1), ""), v)
    if isinstance(v, dict):
        return {k: _resolve(x, env) for k, x in v.items()}
    if isinstance(v, list):
        return [_resolve(x, env) for x in v]
    return v


def _connect(mysql_config=None):
    cfg = dict(mysql_config) if mysql_config else get_mysql_config()
    return pymysql.connect(
        host=cfg.get("host", "localhost"), port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"), password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"), charset="utf8mb4",
        autocommit=True, cursorclass=pymysql.cursors.DictCursor,
    )


def _discover_http(base_url: str, headers: Dict[str, str], timeout: float = 25.0) -> Tuple[bool, List[Dict[str, Any]], str]:
    import requests
    def send(method: str, params: Dict[str, Any], rid: Any = "auto"):
        body: Dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if rid != "none":
            body["id"] = str(time.time_ns()) if rid == "auto" else rid
        resp = requests.post(base_url.rstrip("/"), headers=headers, json=body, timeout=timeout)
        if resp.status_code != 200:
            return None, f"HTTP {resp.status_code}: {resp.text[:180]}"
        try:
            data = resp.json()
        except Exception as e:
            return None, f"非 JSON 响应: {e}"
        if isinstance(data, dict) and "error" in data:
            return None, str(data["error"])[:300]
        return data.get("result") if isinstance(data, dict) else None, ""
    try:
        init_res, err = send("initialize", {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "solar-mcp-sync", "version": "1.0"},
        })
        if err or not init_res:
            return False, [], err or "initialize 无响应"
        send("notifications/initialized", {}, rid="none")
        tools_res, err = send("tools/list", {})
        if err or tools_res is None:
            return False, [], err or "tools/list 无响应"
        tools = tools_res.get("tools", []) if isinstance(tools_res, dict) else []
        return True, tools, ""
    except Exception as e:
        return False, [], f"{type(e).__name__}: {e}"


def _discover_stdio(command: str, args: List[str], env: Dict[str, str], timeout: float = 60.0) -> Tuple[bool, List[Dict[str, Any]], str]:
    merged_env = {**os.environ, **{k: v for k, v in env.items() if isinstance(v, str)}}
    proc = None
    t0 = time.time()
    try:
        proc = subprocess.Popen(
            [command] + list(args or []), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="ignore", env=merged_env,
        )
        outq: "queue.Queue[str]" = queue.Queue()
        stderr_lines: List[str] = []

        def _out():
            try:
                for line in proc.stdout:
                    outq.put(line)
            except Exception:
                pass

        def _err():
            try:
                for line in proc.stderr:
                    stderr_lines.append(line.rstrip())
                    if len(stderr_lines) > 30:
                        stderr_lines.pop(0)
            except Exception:
                pass

        threading.Thread(target=_out, daemon=True).start()
        threading.Thread(target=_err, daemon=True).start()

        def send(msg: Dict[str, Any]):
            proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
            proc.stdin.flush()

        def wait_id(rid: str, tmo: float) -> Optional[Dict[str, Any]]:
            end = time.time() + tmo
            while time.time() < end:
                try:
                    line = outq.get(timeout=max(0.1, end - time.time()))
                except queue.Empty:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if obj.get("id") == rid:
                    return obj
            return None

        send({"jsonrpc": "2.0", "id": "init", "method": "initialize",
              "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                         "clientInfo": {"name": "solar-mcp-sync", "version": "1.0"}}})
        init_res = wait_id("init", timeout)
        if not init_res or "error" in init_res:
            detail = ""
            if stderr_lines:
                detail = " | stderr: " + " ".join(stderr_lines[-3:])[:250]
            return False, [], f"initialize 超时/失败{detail}"
        send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        send({"jsonrpc": "2.0", "id": "tools", "method": "tools/list", "params": {}})
        tl = wait_id("tools", max(10.0, timeout * 0.5))
        if not tl or "error" in tl:
            return False, [], f"tools/list 失败: {str((tl or {}).get('error') or 'timeout')[:200]}"
        tools = (tl.get("result") or {}).get("tools", []) if isinstance(tl.get("result"), dict) else []
        return True, tools, ""
    except Exception as e:
        return False, [], f"{type(e).__name__}: {e}"
    finally:
        if proc is not None:
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=8)
                else:
                    proc.kill()
            except Exception:
                pass
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    stream.close()
                except Exception:
                    pass


def _normalize_schema(schema: Any) -> Dict[str, Any]:
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    out = schema.copy()
    if "type" not in out:
        out["type"] = "object"
    if out.get("type") == "object" and "properties" not in out:
        out["properties"] = {}
    return out


def sync_all(dry_run: bool = False, timeout: float = 60.0, mysql_config=None) -> Dict[str, Any]:
    cfg = dict(mysql_config) if mysql_config else get_mysql_config()
    report: Dict[str, Any] = {"agents": {}, "removed_stale": [], "backup": ""}
    # 备份当前 MCP 表（包含本地密钥，只写 _history 且不上传）
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM mcp_server_configs")
        old_servers = cur.fetchall()
        cur.execute("SELECT * FROM mcp_agent_tools")
        old_tools = cur.fetchall()
        cur.close()
    finally:
        conn.close()
    backup_path = ROOT / "_history" / f"mcp_db_backup_{time.strftime('%Y%m%d_%H%M%S')}.json"
    try:
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        backup_path.write_text(json.dumps({"mcp_server_configs": old_servers, "mcp_agent_tools": old_tools},
                                          ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        report["backup"] = str(backup_path.relative_to(ROOT))
    except Exception as e:
        report["backup_error"] = str(e)

    # 读取所有配置并验证
    desired: Dict[str, List[Dict[str, Any]]] = {}
    for agent, path in AGENT_CONFIG_FILES.items():
        agent_report: List[Dict[str, Any]] = []
        env = _agent_env(agent)
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except Exception as e:
            agent_report.append({"server": "CONFIG", "status": "config_error", "error": str(e)})
            desired[agent] = []
            report["agents"][agent] = {"servers": agent_report}
            continue
        servers = data.get("servers", []) if isinstance(data, dict) else []
        enabled_results = []
        for s in servers:
            if not isinstance(s, dict):
                continue
            name = str(s.get("name") or "").strip()
            if not name:
                continue
            enabled = bool(s.get("enabled", False))
            stype = str(s.get("type") or "stdio").lower()
            headers = _resolve(s.get("headers") or {}, env) if isinstance(s.get("headers"), dict) else {}
            env_extra = _resolve(s.get("env") or {}, env) if isinstance(s.get("env"), dict) else {}
            args = _resolve(s.get("args") or [], env) if isinstance(s.get("args"), list) else []
            command = _resolve(s.get("command") or "", env) if isinstance(s.get("command"), str) else ""
            base_url = _resolve(s.get("baseUrl") or "", env) if isinstance(s.get("baseUrl"), str) else ""
            entry: Dict[str, Any] = {
                "agent_name": agent, "server_name": name, "server_type": stype,
                "command": command, "args": args, "base_url": base_url,
                "headers": headers, "env": env_extra,
                "is_enabled": 0, "timeout": int(s.get("timeout", 240) or 240),
                "extra_metadata": {"description": s.get("description", "")},
                "status": "disabled", "tool_count": 0, "error": "",
            }
            if enabled:
                if stype == "http":
                    ok, tools, err = _discover_http(base_url, headers, timeout=min(timeout, 30.0))
                else:
                    ok, tools, err = _discover_stdio(command, args, {**env, **env_extra}, timeout=timeout)
                entry["enabled_requested"] = True
                if ok:
                    entry["is_enabled"] = 1
                    entry["status"] = "working"
                    entry["tool_count"] = len(tools)
                    entry["tools"] = [
                        {
                            "name": t.get("name", ""),
                            "description": t.get("description", ""),
                            "input_schema": _normalize_schema(t.get("inputSchema", {})),
                        }
                        for t in tools if isinstance(t, dict) and t.get("name")
                    ]
                else:
                    entry["status"] = "discovery_failed_disabled"
                    entry["error"] = err[:300]
            enabled_results.append(entry)
        desired[agent] = enabled_results
        report["agents"][agent] = {"servers": [
            {k: v for k, v in e.items() if k not in ("headers", "env", "tools", "args", "command", "base_url")}
            for e in enabled_results
        ]}

    if dry_run:
        report["dry_run"] = True
        return report

    # 写入数据库
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        desired_pairs = set()
        for agent, entries in desired.items():
            for e in entries:
                if e["is_enabled"]:
                    desired_pairs.add((agent, e["server_name"]))
        # 清理不在启用集合中的旧配置/工具（含 conductor 等陈旧配置）
        cur.execute("SELECT agent_name, server_name, is_enabled FROM mcp_server_configs")
        for row in cur.fetchall():
            pair = (row["agent_name"], row["server_name"])
            if pair not in desired_pairs:
                if int(row.get("is_enabled") or 0):
                    report["removed_stale"].append({"agent": row["agent_name"], "server": row["server_name"]})
                cur.execute("DELETE FROM mcp_server_configs WHERE agent_name=%s AND server_name=%s", pair)
                cur.execute("DELETE FROM mcp_agent_tools WHERE agent_name=%s AND server_name=%s", pair)
        # 写入启用配置与工具
        for agent, entries in desired.items():
            for e in entries:
                if not e["is_enabled"]:
                    continue
                cur.execute(
                    """
                    INSERT INTO mcp_server_configs
                        (agent_name, server_name, server_type, command, args, base_url, headers, env,
                         timeout, is_enabled, extra_metadata)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON DUPLICATE KEY UPDATE
                        server_type=VALUES(server_type), command=VALUES(command), args=VALUES(args),
                        base_url=VALUES(base_url), headers=VALUES(headers), env=VALUES(env),
                        timeout=VALUES(timeout), is_enabled=VALUES(is_enabled),
                        extra_metadata=VALUES(extra_metadata), updated_at=NOW()
                    """,
                    (
                        agent, e["server_name"], e["server_type"], e.get("command") or None,
                        json.dumps(e.get("args") or [], ensure_ascii=False),
                        e.get("base_url") or None,
                        json.dumps(e.get("headers") or {}, ensure_ascii=False),
                        json.dumps(e.get("env") or {}, ensure_ascii=False),
                        int(e.get("timeout") or 240), 1,
                        json.dumps(e.get("extra_metadata") or {}, ensure_ascii=False),
                    ),
                )
                # 替换该 server 下的工具
                cur.execute("DELETE FROM mcp_agent_tools WHERE agent_name=%s AND server_name=%s",
                            (agent, e["server_name"]))
                for t in e.get("tools") or []:
                    cur.execute(
                        """
                        INSERT INTO mcp_agent_tools
                            (agent_name, server_name, tool_name, description, parameters, timeout, is_available)
                        VALUES (%s,%s,%s,%s,%s,%s,1)
                        ON DUPLICATE KEY UPDATE
                            server_name=VALUES(server_name), description=VALUES(description),
                            parameters=VALUES(parameters), timeout=VALUES(timeout), is_available=1,
                            updated_at=NOW()
                        """,
                        (
                            agent, e["server_name"], t["name"], t.get("description", ""),
                            json.dumps(t.get("input_schema") or {}, ensure_ascii=False),
                            int(e.get("timeout") or 240),
                        ),
                    )
        cur.close()
    finally:
        conn.close()
    return report


def main():
    parser = argparse.ArgumentParser(description="校验并同步本地 MCP 配置到 MySQL")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--timeout", type=float, default=60.0)
    args = parser.parse_args()
    rep = sync_all(dry_run=args.dry_run, timeout=args.timeout)
    print(json.dumps(rep, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
