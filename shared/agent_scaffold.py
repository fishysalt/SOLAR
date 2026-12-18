"""功能子 Agent 脚手架：从 Scavenger 模板克隆并配置独立功能子 Agent。

用途：
- 静态生成第三个功能子 Agent（Analyst）；
- 由 Engineer 通过 create_subagent 工具动态创建同级子 Agent；
- 校验名称/端口、写入 Agent 目录、初始化数据库状态/RAG 表、注册 agent_catalog、
  启动服务并可回滚。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pymysql
import requests
import yaml

from shared.agent_catalog import (
    BUILTIN_AGENTS,
    ensure_catalog_table,
    list_agents,
    register_agent,
    remove_agent,
)
from shared.config import get_mysql_config

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE_AGENT = "scavenger"
RESERVED_NAMES = {"conductor", "engineer", "judge", "creator", "scavenger", "analyst", "system", "admin"}


def _cfg(mysql_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return dict(mysql_config) if mysql_config else get_mysql_config()


def _connect(cfg: Dict[str, Any]):
    return pymysql.connect(
        host=cfg.get("host", "localhost"), port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"), password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"), charset="utf8mb4",
        autocommit=True, cursorclass=pymysql.cursors.DictCursor,
    )


def camel_name(name: str) -> str:
    return "".join(part[:1].upper() + part[1:] for part in re.split(r"[_\-]+", name) if part)


def task_prefix(name: str) -> str:
    return (re.sub(r"[^a-z0-9]", "", name.lower())[:3] or "agt") + "_task_"


def _port_free(port: int) -> bool:
    if not port or port < 1024 or port > 65535:
        return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("0.0.0.0", port))
            return True
        except OSError:
            return False


def allocate_ports(mysql_config: Optional[Dict[str, Any]] = None) -> tuple[int, int]:
    used = set()
    try:
        for a in list_agents(mysql_config, include_disabled=True):
            used.add(int(a.get("api_port") or 0))
            used.add(int(a.get("ui_port") or 0))
    except Exception:
        pass
    api_port = 0
    for p in range(7870, 7920):
        if p not in used and _port_free(p):
            api_port = p
            break
    ui_port = 0
    for p in range(7970, 8020):
        if p not in used and _port_free(p):
            ui_port = p
            break
    if not api_port or not ui_port:
        raise RuntimeError("没有可用的 Api/UI 端口（7870-7919 / 7970-8019）")
    return api_port, ui_port


def validate_spec(spec: Dict[str, Any], mysql_config: Optional[Dict[str, Any]] = None,
                  allow_builtin: bool = False) -> Dict[str, Any]:
    name = str(spec.get("name") or "").strip()
    if not re.match(r"^[a-z][a-z0-9_]{2,31}$", name):
        raise ValueError("Agent 名称需为 3~32 位小写字母/数字/下划线，且以字母开头")
    if not allow_builtin and name in BUILTIN_AGENTS:
        raise ValueError(f"Agent 名称 {name} 是内置名称，不可动态创建")
    if not allow_builtin and name in RESERVED_NAMES:
        raise ValueError(f"Agent 名称 {name} 为保留名称")
    display_name = str(spec.get("display_name") or "").strip()
    if not display_name:
        display_name = f"🤖 {camel_name(name)}"
    description = str(spec.get("description") or "").strip()
    if not description:
        raise ValueError("缺少 description")
    persona = str(spec.get("persona") or "").strip()
    if len(persona) < 20:
        raise ValueError("persona 人设描述过短（至少 20 字）")
    caps = spec.get("capabilities") or []
    if isinstance(caps, str):
        caps = [x.strip() for x in re.split(r"[,，、\n]", caps) if x.strip()]
    if not isinstance(caps, list) or not caps:
        caps = ["general"]
    persona = persona[:4000]
    agent_dir = ROOT / name
    api_port = int(spec.get("api_port") or 0)
    ui_port = int(spec.get("ui_port") or 0)
    if not api_port and not ui_port:
        api_port, ui_port = allocate_ports(mysql_config)
    elif not api_port or not ui_port:
        raise ValueError("api_port 和 ui_port 需同时提供或同时留空自动分配")
    else:
        used_ports = {}
        try:
            for a in list_agents(mysql_config, include_disabled=True):
                if a.get("name") != name:
                    used_ports[int(a.get("api_port") or 0)] = a.get("name")
                    used_ports[int(a.get("ui_port") or 0)] = a.get("name")
        except Exception:
            pass
        for p in (api_port, ui_port):
            if p in used_ports:
                raise ValueError(f"端口 {p} 已被 Agent {used_ports[p]} 占用")
            if not _port_free(p):
                raise ValueError(f"端口 {p} 已被其他进程占用")
        if api_port == ui_port:
            raise ValueError("api_port 与 ui_port 不能相同")
    return {
        "name": name,
        "display_name": display_name,
        "description": description,
        "persona": persona,
        "capabilities": [str(x)[:80] for x in caps],
        "api_port": api_port,
        "ui_port": ui_port,
        "kind": "functional",
        "module": name,
        "enabled": True,
        "created_by": str(spec.get("created_by") or "engineer"),
        "extra": dict(spec.get("extra") or {}),
    }


def _render_replacements(text: str, spec: Dict[str, Any]) -> str:
    name = spec["name"]
    cls = camel_name(name)
    upper = name.upper()
    prefix = task_prefix(name)
    api_port = str(spec["api_port"])
    ui_port = str(spec["ui_port"])
    replacements = [
        ("SCAVENGER", upper),
        ("Scavenger", cls),
        ("scavenger", name),
        ("scv_task_", prefix),
        ("7862", api_port),
        ("7962", ui_port),
    ]
    for old, new in replacements:
        text = text.replace(old, new)
    try:
        caps_literal = '["web_search", "data_retrieval"]'
        if caps_literal in text:
            text = text.replace(caps_literal, json.dumps(spec.get("capabilities") or [], ensure_ascii=False))
    except Exception:
        pass
    return text


def _write_persona(agent_dir: Path, spec: Dict[str, Any]) -> None:
    caps = "\n".join(f"  {i + 1}. {c}" for i, c in enumerate(spec.get("capabilities") or []))
    data = {
        "identity": spec["persona"],
        "capabilities": f"你的核心能力：\n{caps}\n\n你可以调用可用工具完成任务；需要额外外部能力时，可反馈能力缺口交由 Engineer 通过 MCP/工具补齐。",
        "communication_protocol": (
            "你收到的任务格式：\n"
            '{\n  "instruction": "任务描述",\n  "input_files": ["文件路径列表"]\n}\n\n'
            "你需要返回 JSON 或清晰结果：\n"
            '{\n  "status": "success" 或 "error" 或 "pending",\n'
            '  "message": "结果描述",\n'
            '  "output_files": ["输出文件路径列表"]\n}\n'
        ),
        "response_style": (
            "- 专业、简洁、清晰\n"
            "- 明确说明做了什么、结果与依据\n"
            "- 遇到问题说明原因与下一步\n"
            "- 使用记忆/知识库时可说明来源\n"
        ),
        "memory": {"short_term_window": 30, "long_term_enabled": True},
        "tool_fallback": {"enabled": True, "max_retries": 3},
    }
    (agent_dir / "memory").mkdir(parents=True, exist_ok=True)
    with open(agent_dir / "memory" / "permanent.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False)


def _write_config(agent_dir: Path, spec: Dict[str, Any]) -> None:
    # 复用现有模型默认配置（如模板 config.yaml 存在）
    model = {"provider": "deepseek", "name": "deepseek-v4-flash", "temperature": 0.7}
    try:
        tpl_cfg = yaml.safe_load((ROOT / TEMPLATE_AGENT / "config.yaml").read_text(encoding="utf-8")) or {}
        if isinstance(tpl_cfg.get("model"), dict):
            model = dict(tpl_cfg["model"])
    except Exception:
        pass
    cfg = {
        "name": spec["name"],
        "display_name": spec["display_name"],
        "description": spec["description"],
        "capabilities": [{"name": str(c), "description": str(c)} for c in spec.get("capabilities") or []],
        "model": model,
        "communication": {"timeout": 60},
        "memory": {"short_term_window": 30, "long_term_enabled": True},
    }
    with open(agent_dir / "config.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False)


def _copy_template(agent_dir: Path, spec: Dict[str, Any]) -> None:
    src_root = ROOT / TEMPLATE_AGENT
    if not src_root.exists():
        raise RuntimeError("缺少 Scavenger 模板目录")
    skip_dirs = {"__pycache__", ".pytest_cache", "data", "logs", "_history", "_archive", "long_term"}
    skip_rel_files = {
        ".env", "config.yaml", "memory/permanent.yaml", "memory/short_term.json",
        "tools/mcp/config.json",
    }
    for src in src_root.rglob("*"):
        rel = src.relative_to(src_root)
        rel_posix = rel.as_posix()
        if any(part in skip_dirs for part in rel.parts):
            continue
        if rel_posix.startswith("rag/") and src.suffix.lower() not in (".py",) and src.name != ".gitkeep":
            continue
        if rel_posix.startswith("tools/mcp/logs"):
            continue
        if src.is_dir():
            if rel_posix in ("memory", "rag", "logs", "tools", "tools/mcp"):
                (agent_dir / rel).mkdir(parents=True, exist_ok=True)
            continue
        if rel_posix in skip_rel_files:
            continue
        dst = agent_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.suffix.lower() in (".py", ".yaml", ".yml", ".json", ".txt", ".md"):
            try:
                text = src.read_text(encoding="utf-8", errors="ignore")
                rendered = _render_replacements(text, spec)
                if rel_posix == "agent.py":
                    rendered = re.sub(
                        r'(self\.display_name\s*=\s*)"[^"]*"',
                        lambda m: m.group(1) + json.dumps(spec.get("display_name") or spec["name"], ensure_ascii=False),
                        rendered, count=1,
                    )
                dst.write_text(rendered, encoding="utf-8")
            except Exception:
                shutil.copy2(src, dst)
        else:
            shutil.copy2(src, dst)
    for d in ("memory", "rag", "data/input", "data/output", "logs", "tools/mcp"):
        (agent_dir / d).mkdir(parents=True, exist_ok=True)
    mcp_cfg = agent_dir / "tools" / "mcp" / "config.json"
    if not mcp_cfg.exists():
        mcp_cfg.write_text(json.dumps({"servers": []}, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_persona(agent_dir, spec)
    _write_config(agent_dir, spec)


def _seed_agent_db(spec: Dict[str, Any], mysql_config: Optional[Dict[str, Any]] = None) -> None:
    cfg = _cfg(mysql_config)
    from shared.experience import store as exp_store
    exp_store.ensure_agent_experience_schema(spec["name"], cfg)
    from shared.selfheal import store as heal_store
    heal_store.ensure_selfheal_tables(cfg)
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_states (
                id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                agent_name VARCHAR(50) NOT NULL,
                state_id VARCHAR(50) NOT NULL,
                description TEXT NOT NULL,
                handler_module VARCHAR(255) NOT NULL,
                handler_name VARCHAR(100) NOT NULL,
                estimated_duration FLOAT DEFAULT 0.0,
                permission_level INT DEFAULT 1,
                execution_count INT DEFAULT 0,
                is_final TINYINT(1) DEFAULT 0,
                is_available BOOLEAN DEFAULT TRUE,
                `order` INT DEFAULT 0,
                extra_metadata JSON NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                UNIQUE KEY uk_agent_state (agent_name, state_id),
                INDEX idx_agent_name (agent_name)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
        """)
        states = [
            ("call_tool", "调用工具执行操作，data 包含 tool_name 和 args", "shared.states.handlers.call_tool", "handle_call_tool", 1, 0, 1),
            ("wait", "等待长时间工具完成，data 需包含 tool_name，wait_time 可选", "shared.states.handlers.wait", "handle_wait", 1, 0, 2),
            ("reply", "任务完成，返回最终结果，data 包含 content", "shared.states.handlers.reply", "handle_reply", 1, 1, 3),
            ("fail", "任务失败，data 包含 error", "shared.states.handlers.fail", "handle_fail", 1, 1, 4),
        ]
        for sid, desc, mod, handler, level, is_final, order in states:
            cur.execute("""
                INSERT INTO agent_states
                    (agent_name, state_id, description, handler_module, handler_name,
                     estimated_duration, permission_level, execution_count, is_final, is_available, `order`)
                VALUES (%s,%s,%s,%s,%s,1.0,%s,0,%s,1,%s)
                ON DUPLICATE KEY UPDATE
                    description=VALUES(description), handler_module=VALUES(handler_module),
                    handler_name=VALUES(handler_name), permission_level=VALUES(permission_level),
                    is_final=VALUES(is_final), is_available=1, `order`=VALUES(`order`), updated_at=NOW()
            """, (spec["name"], sid, desc, mod, handler, level, is_final, order))
        # 默认基础工具（计算/文本统计等），供新功能 Agent 起步使用
        try:
            from shared.tools.builtin.bench_tools import BENCH_TOOLS
            by_name = {t.name: t for t in BENCH_TOOLS}
            for tname in ("calculator", "text_stats", "sorted_words", "text_transform"):
                tool = by_name.get(tname)
                if tool is None:
                    continue
                cur.execute("""
                    INSERT INTO builtin_agent_tools
                        (agent_name, tool_name, module_name, object_name, description, parameters, is_available)
                    VALUES (%s,%s,'shared.tools.builtin.bench_tools',%s,%s,%s,1)
                    ON DUPLICATE KEY UPDATE
                        module_name=VALUES(module_name), object_name=VALUES(object_name),
                        description=VALUES(description), parameters=VALUES(parameters),
                        is_available=1, updated_at=NOW()
                """, (spec["name"], tname, tname.upper() + "_TOOL", tool.description,
                      json.dumps(tool.parameters, ensure_ascii=False)))
        except Exception:
            pass
        cur.close()
    finally:
        conn.close()


def _agent_pids_on_ports(ports: List[int]) -> List[int]:
    pids = set()
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=10).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[3].upper() == "LISTENING" and ":" in parts[1]:
                try:
                    p = int(parts[1].rsplit(":", 1)[1])
                except Exception:
                    continue
                if p in ports and parts[4].isdigit():
                    pids.add(int(parts[4]))
    except Exception:
        pass
    return sorted(pids)


def stop_agent_service(spec: Dict[str, Any]) -> Dict[str, Any]:
    ports = [int(spec.get("api_port") or 0), int(spec.get("ui_port") or 0)]
    ports = [p for p in ports if p]
    killed = []
    name = str(spec.get("name") or "")
    pid_file = ROOT / name / ".runtime_pid" if name else None
    if pid_file and pid_file.exists():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=10)
            killed.append(pid)
        except Exception:
            pass
        try:
            pid_file.unlink()
        except Exception:
            pass
    for _ in range(4):
        pids = _agent_pids_on_ports(ports)
        if not pids:
            break
        for pid in pids:
            try:
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=10)
                killed.append(pid)
            except Exception:
                pass
        time.sleep(0.4)
    return {"killed": killed}


def start_agent_service(name: str, wait_timeout: float = 35.0, mysql_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    from shared.agent_catalog import get_agent_spec
    spec = get_agent_spec(name, mysql_config)
    if not spec:
        return {"ok": False, "error": f"未知 Agent: {name}"}
    api_port = int(spec.get("api_port") or 0)
    ui_port = int(spec.get("ui_port") or 0)
    log_dir = ROOT / "evolution_runs" / "dynamic_agents"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{name}.log"
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["SOLAR_UI_MANAGED_API"] = "1"
    env["NICEGUI_RELOAD"] = "false"
    try:
        # 清理该 Agent 旧端口残留
        stop_agent_service(spec)
        lf = open(log_path, "a", encoding="utf-8")
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "launch.py"), "--agent", name],
            cwd=str(ROOT), env=env, stdout=lf, stderr=lf,
            creationflags=flags, start_new_session=(os.name != "nt"),
        )
        try:
            (ROOT / name / ".runtime_pid").write_text(str(proc.pid), encoding="utf-8")
        except Exception:
            pass
        deadline = time.time() + float(wait_timeout or 35)
        healthy = False
        while time.time() < deadline:
            try:
                r = requests.get(f"http://127.0.0.1:{api_port}/api/health", timeout=2)
                if r.status_code == 200:
                    healthy = True
                    break
            except Exception:
                pass
            time.sleep(0.5)
        if not healthy:
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=10)
                else:
                    proc.terminate()
            except Exception:
                pass
            stop_agent_service(spec)
            return {"ok": False, "error": f"Agent {name} 启动健康检查失败（查看 {log_path}）", "log": str(log_path)}
        return {"ok": True, "name": name, "api_port": api_port, "ui_port": ui_port, "pid": proc.pid, "log": str(log_path)}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def provision_agent(spec: Dict[str, Any], mysql_config: Optional[Dict[str, Any]] = None,
                    register: bool = True, seed_db: bool = True, overwrite: bool = False,
                    allow_builtin: bool = False) -> Dict[str, Any]:
    clean = validate_spec(spec, mysql_config=mysql_config, allow_builtin=allow_builtin)
    agent_dir = ROOT / clean["name"]
    if agent_dir.exists() and not overwrite:
        raise FileExistsError(f"Agent 目录已存在: {agent_dir}")
    if overwrite and agent_dir.exists():
        shutil.rmtree(agent_dir)
    try:
        agent_dir.mkdir(parents=True, exist_ok=True)
        _copy_template(agent_dir, clean)
        if register:
            register_agent(clean, mysql_config)
        if seed_db:
            _seed_agent_db(clean, mysql_config)
        return {"ok": True, **clean, "agent_dir": str(agent_dir)}
    except Exception:
        if register:
            try:
                remove_agent(clean["name"], mysql_config)
            except Exception:
                pass
        try:
            if agent_dir.exists():
                shutil.rmtree(agent_dir, ignore_errors=True)
        except Exception:
            pass
        raise


def rollback_agent(name: str, *, remove_files: bool = True, mysql_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if name in BUILTIN_AGENTS:
        return {"ok": False, "error": "内置 Agent 不可回滚删除"}
    from shared.agent_catalog import get_agent_spec
    spec = get_agent_spec(name, mysql_config)
    stopped = stop_agent_service(spec) if spec else {"killed": []}
    try:
        remove_agent(name, mysql_config)
    except Exception:
        pass
    cfg = _cfg(mysql_config)
    try:
        conn = _connect(cfg)
        try:
            cur = conn.cursor()
            for t in (f"rag_categories_{name}", f"rag_tool_categories_{name}", f"rag_experiences_{name}",
                      f"rag_experiences_{name}_cold", f"rag_experience_usage_{name}"):
                cur.execute(f"DROP TABLE IF EXISTS `{t}`")
            cur.execute("DELETE FROM agent_states WHERE agent_name=%s", (name,))
            cur.execute("DELETE FROM mcp_agent_tools WHERE agent_name=%s", (name,))
            cur.execute("DELETE FROM mcp_server_configs WHERE agent_name=%s", (name,))
            cur.close()
        finally:
            conn.close()
    except Exception:
        pass
    removed = False
    if remove_files and re.match(r"^[a-z][a-z0-9_]{2,31}$", name):
        agent_dir = (ROOT / name).resolve()
        if str(agent_dir).lower().startswith(str(ROOT.resolve()).lower()) and agent_dir.exists():
            shutil.rmtree(agent_dir, ignore_errors=True)
            removed = True
    return {"ok": True, "stopped": stopped, "removed_files": removed}
