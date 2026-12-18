#!/usr/bin/env python
"""SOLAR_MA 统一启动脚本 - 支持主Agent和子Agent的双进程启动"""

import sys
import subprocess
import argparse
import time
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent
sys.path.insert(0, str(PROJECT_ROOT))


# ========== 端口配置 ==========

# 主Agent
CONDUCTOR_API_PORT = 7860
CONDUCTOR_UI_PORT = 7960

# 子Agent
AGENT_PORTS = {
    "creator": {"api": 7861, "ui": 7961},
    "scavenger": {"api": 7862, "ui": 7962},
    "engineer": {"api": 7863, "ui": 7963},
    "analyst": {"api": 7864, "ui": 7964},
}
JUDGE_API_PORT = 7865


def _catalog_agents():
    try:
        from shared.agent_catalog import list_agents
        return {a["name"]: a for a in list_agents() if a.get("name")}
    except Exception:
        return {
            "conductor": {"name": "conductor", "kind": "conductor", "api_port": 7860, "ui_port": 7960},
            "creator": {"name": "creator", "kind": "functional", "api_port": 7861, "ui_port": 7961},
            "scavenger": {"name": "scavenger", "kind": "functional", "api_port": 7862, "ui_port": 7962},
            "engineer": {"name": "engineer", "kind": "support", "api_port": 7863, "ui_port": 7963},
            "analyst": {"name": "analyst", "kind": "functional", "api_port": 7864, "ui_port": 7964},
            "judge": {"name": "judge", "kind": "judge", "api_port": 7865, "ui_port": 0},
        }


def _agent_ports(agent_name: str):
    spec = _catalog_agents().get(agent_name)
    if spec and spec.get("api_port"):
        return {"api": int(spec.get("api_port") or 0), "ui": int(spec.get("ui_port") or 0)}
    return AGENT_PORTS.get(agent_name)


# ========== 启动函数 ==========

def _make_sub_env(agent_name: str, ui: bool = False) -> dict:
    """构建子进程环境变量，清理从父进程继承的 LANGFUSE_* 变量"""
    env = {**os.environ, "AGENT_NAME": agent_name}
    for key in list(env.keys()):
        if key.startswith("LANGFUSE_"):
            del env[key]
    if ui:
        # UI 进程由 launch.py 统一托管 API，避免 UI 再起一套 FastAPI 抢占端口
        env["SOLAR_UI_MANAGED_API"] = "1"
        env["NICEGUI_RELOAD"] = "false"
    return env


def _uvicorn_reload_enabled() -> bool:
    return str(os.getenv("SOLAR_UVICORN_RELOAD", "0")).lower() in ("1", "true", "on", "yes")

def start_agent(agent_name: str, start_api: bool = True, start_ui: bool = True):
    """启动单个Agent的两个服务"""
    ports = _agent_ports(agent_name)
    if not ports:
        print(f"❌ 未知Agent: {agent_name}")
        return []

    processes = []

    # 启动 FastAPI
    if start_api:
        print(f"📡 启动 {agent_name} FastAPI (端口 {ports['api']})...")
        api_cmd = [
            sys.executable, "-m", "uvicorn",
            f"{agent_name}.api:app",
            "--host", "0.0.0.0",
            "--port", str(ports["api"]),
        ]
        if _uvicorn_reload_enabled():
            api_cmd.append("--reload")
        api_proc = subprocess.Popen(
            api_cmd,
            cwd=str(PROJECT_ROOT),
            env=_make_sub_env(agent_name)
        )
        processes.append((f"{agent_name}-api", api_proc))
        time.sleep(1.5)

    # 启动 NiceGUI UI
    ui_entry = PROJECT_ROOT / agent_name / "ui" / "app.py"
    if start_ui and ui_entry.exists() and ports.get("ui"):
        print(f"🖥️ 启动 {agent_name} UI (端口 {ports['ui']})...")
        ui_proc = subprocess.Popen(
            [
                sys.executable, "-m", f"{agent_name}.ui.app"
            ],
            cwd=str(PROJECT_ROOT),
            env=_make_sub_env(agent_name, ui=True)
        )
        processes.append((f"{agent_name}-ui", ui_proc))
        time.sleep(1.0)

    return processes


def start_conductor(start_api: bool = True, start_ui: bool = True):
    """启动主Agent Conductor"""
    processes = []

    # 启动 FastAPI
    if start_api:
        print(f"📡 启动 Conductor FastAPI (端口 {CONDUCTOR_API_PORT})...")
        api_cmd = [
            sys.executable, "-m", "uvicorn",
            "conductor.api:app",
            "--host", "0.0.0.0",
            "--port", str(CONDUCTOR_API_PORT),
        ]
        if _uvicorn_reload_enabled():
            api_cmd.append("--reload")
        api_proc = subprocess.Popen(
            api_cmd,
            cwd=str(PROJECT_ROOT)
        )
        processes.append(("conductor-api", api_proc))
        time.sleep(2)

    # 启动 NiceGUI UI
    if start_ui:
        print(f"🖥️ 启动 Conductor UI (端口 {CONDUCTOR_UI_PORT})...")
        ui_proc = subprocess.Popen(
            [
                sys.executable, "-m", "conductor.ui.app"
            ],
            cwd=str(PROJECT_ROOT),
            env=_make_sub_env("conductor", ui=True)
        )
        processes.append(("conductor-ui", ui_proc))
        time.sleep(1.5)

    return processes


def start_judge():
    """启动 Judge 评估者（仅 API，后台监控触发队列）。"""
    processes = []
    print(f"📡 启动 judge FastAPI (端口 {JUDGE_API_PORT})...")
    api_proc = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn",
            "judge.api:app",
            "--host", "0.0.0.0",
            "--port", str(JUDGE_API_PORT),
        ],
        cwd=str(PROJECT_ROOT),
        env=_make_sub_env("judge"),
    )
    processes.append(("judge-api", api_proc))
    time.sleep(1.5)
    return processes


def stop_processes(processes):
    """停止所有进程"""
    print("\n🛑 正在停止所有服务...")
    for name, proc in processes:
        try:
            proc.terminate()
            print(f"   ⏹️ 停止 {name}")
        except:
            pass
    time.sleep(1)
    for name, proc in processes:
        try:
            proc.kill()
        except:
            pass
    print("✅ 已停止")


def print_summary(processes):
    """打印启动摘要"""
    print("\n" + "=" * 60)
    print("✅ 服务启动完成")
    print("=" * 60)
    print("📡 Conductor API:  http://localhost:7860")
    print("🖥️  Conductor UI:   http://localhost:7960")
    print("")
    print("📡 Creator API:    http://localhost:7861")
    print("🖥️  Creator UI:     http://localhost:7961")
    print("")
    print("📡 Scavenger API:  http://localhost:7862")
    print("🖥️  Scavenger UI:   http://localhost:7962")
    print("")
    print("📡 Engineer API:   http://localhost:7863")
    print("🖥️  Engineer UI:    http://localhost:7963")
    print("")
    for a in _catalog_agents().values():
        if a.get("name") in ("conductor", "creator", "scavenger", "engineer", "judge"):
            continue
        if a.get("api_port"):
            print(f"📡 {a['name']} API:    http://localhost:{a['api_port']}")
        if a.get("ui_port"):
            print(f"🖥️  {a['name']} UI:     http://localhost:{a['ui_port']}")
        print("")
    print("📡 Judge API:      http://localhost:7865")
    print("=" * 60)
    print("💡 按 Ctrl+C 停止所有服务")
    print("=" * 60)


# ========== 主逻辑 ==========

def main():
    parser = argparse.ArgumentParser(description="SOLAR_MA 启动脚本")
    parser.add_argument("--all", action="store_true", help="启动所有Agent（Conductor + Creator + Scavenger + Engineer + Judge）")
    parser.add_argument("--conductor", action="store_true", help="仅启动 Conductor")
    parser.add_argument("--creator", action="store_true", help="仅启动 Creator")
    parser.add_argument("--scavenger", action="store_true", help="仅启动 Scavenger")
    parser.add_argument("--engineer", action="store_true", help="仅启动 Engineer")
    parser.add_argument("--analyst", action="store_true", help="仅启动 Analyst")
    parser.add_argument("--agent", action="append", default=[], help="按 Agent 名称启动（支持动态创建的 Agent，可重复）")
    parser.add_argument("--judge", action="store_true", help="仅启动 Judge 评估者")
    parser.add_argument("--api-only", action="store_true", help="只启动 FastAPI，不启动 UI")
    parser.add_argument("--ui-only", action="store_true", help="只启动 UI，不启动 FastAPI")
    parser.add_argument("--list", action="store_true", help="列出所有服务")

    args = parser.parse_args()

    if args.list:
        print("📋 可用服务:")
        for a in _catalog_agents().values():
            print(f"   {a.get('display_name') or a['name']:<14} - {a.get('description', '')} "
                  f"(API: {a.get('api_port', 0)}, UI: {a.get('ui_port', 0)})")
        return

    # 确定启动哪些Agent
    agents_to_start = []
    start_api = not args.ui_only
    start_ui = not args.api_only

    if args.all:
        catalog = _catalog_agents()
        agents_to_start = ["conductor"]
        for name in ("creator", "scavenger", "analyst", "engineer"):
            if name in catalog:
                agents_to_start.append(name)
        for name, spec in catalog.items():
            if spec.get("kind") == "functional" and name not in agents_to_start:
                agents_to_start.append(name)
        if "judge" in catalog or "judge" not in agents_to_start:
            agents_to_start.append("judge")
    else:
        selected = []
        if args.conductor:
            selected.append("conductor")
        if args.creator:
            selected.append("creator")
        if args.scavenger:
            selected.append("scavenger")
        if args.engineer:
            selected.append("engineer")
        if args.analyst:
            selected.append("analyst")
        if args.judge:
            selected.append("judge")
        for n in args.agent:
            n = str(n or "").strip()
            if n and n in _catalog_agents() and n not in selected:
                selected.append(n)
        # 保持固定启动顺序；支持组合多个参数
        order = ["conductor", "creator", "scavenger", "analyst", "engineer", "judge"]
        for n in selected:
            if n not in order:
                order.append(n)
        agents_to_start = [a for a in order if a in selected] if selected else ["conductor"]

    all_processes = []

    print("=" * 60)
    print("🚀 SOLAR_MA 启动器")
    print("=" * 60)

    try:
        # 启动 Conductor
        if "conductor" in agents_to_start:
            procs = start_conductor(start_api=start_api, start_ui=start_ui)
            all_processes.extend(procs)

        # 启动子Agent
        for agent in agents_to_start:
            if agent != "conductor":
                if agent == "judge":
                    procs = start_judge()
                    all_processes.extend(procs)
                    continue
                procs = start_agent(agent, start_api=start_api, start_ui=start_ui)
                all_processes.extend(procs)

        if not all_processes:
            print("⚠️ 没有启动任何服务")
            return

        print_summary(all_processes)

        # 等待所有进程
        for name, proc in all_processes:
            try:
                proc.wait()
            except:
                pass

    except KeyboardInterrupt:
        stop_processes(all_processes)
    except Exception as e:
        print(f"❌ 启动失败: {e}")
        stop_processes(all_processes)


if __name__ == "__main__":
    main()
