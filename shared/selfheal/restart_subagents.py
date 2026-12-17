"""独立重启脚本：关闭 Creator/Scavenger/Engineer 进程并重新启动（不触碰 Conductor）。

由 Engineer 在代码热补丁应用后通过 schedule_subagent_restart() 调度；
重启后各子 Agent 启动时会从 selfheal_checkpoints 读取中断任务并继续。
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
PORT_MAP = {
    "creator": [7861, 7961],
    "scavenger": [7862, 7962],
    "engineer": [7863, 7963],
}


def _windows_pids_on_ports(ports):
    pids = set()
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=10).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 5 or parts[3].upper() != "LISTENING":
                continue
            local = parts[1]
            if ":" not in local:
                continue
            try:
                port = int(local.rsplit(":", 1)[1])
            except Exception:
                continue
            if port in ports and parts[4].isdigit():
                pids.add(int(parts[4]))
    except Exception:
        pass
    return pids


def _posix_pids_on_ports(ports):
    pids = set()
    for port in ports:
        for cmd in (["lsof", "-ti", f"tcp:{port}"], ["fuser", f"{port}/tcp"]):
            try:
                out = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
                for tok in out.split():
                    if tok.isdigit():
                        pids.add(int(tok))
            except Exception:
                continue
    return pids


def stop_agents(ports):
    pids = _windows_pids_on_ports(ports) if os.name == "nt" else _posix_pids_on_ports(ports)
    pids.discard(os.getpid())
    for pid in pids:
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=15)
            else:
                os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
    return sorted(pids)


def start_agents():
    started = []
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    for agent in ("creator", "scavenger", "engineer"):
        try:
            flags = 0
            if os.name == "nt":
                flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            log_dir = ROOT / "evolution_runs"
            log_dir.mkdir(parents=True, exist_ok=True)
            log_file = open(log_dir / f"restart_{agent}.log", "a", encoding="utf-8")
            subprocess.Popen(
                [sys.executable, str(ROOT / "launch.py"), f"--{agent}"],
                cwd=str(ROOT), env=env, stdout=log_file, stderr=log_file,
                creationflags=flags, start_new_session=(os.name != "nt"),
            )
            started.append(agent)
        except Exception:
            pass
    return started


def main():
    all_ports = [p for ports in PORT_MAP.values() for p in ports]
    stopped = stop_agents(all_ports)
    time.sleep(2.0)
    started = start_agents()
    print(f"[selfheal-restart] stopped pids={stopped} started={started}", flush=True)


if __name__ == "__main__":
    main()
