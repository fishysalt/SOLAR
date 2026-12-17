"""Judge 空闲自重启脚本（由一次性重启标记触发，避免重启循环）。"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
PORT = 7865


def _pids_on_port():
    pids = set()
    try:
        if os.name == "nt":
            out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=10).stdout
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 5 and parts[3].upper() == "LISTENING" and ":" in parts[1]:
                    try:
                        port = int(parts[1].rsplit(":", 1)[1])
                    except Exception:
                        continue
                    if port == PORT and parts[4].isdigit():
                        pids.add(int(parts[4]))
        else:
            for cmd in (["lsof", "-ti", f"tcp:{PORT}"], ["fuser", f"{PORT}/tcp"]):
                try:
                    out = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
                    for tok in out.split():
                        if tok.isdigit():
                            pids.add(int(tok))
                except Exception:
                    pass
    except Exception:
        pass
    pids.discard(os.getpid())
    return pids


def main():
    for pid in _pids_on_port():
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=15)
            else:
                os.kill(pid, 15)
        except Exception:
            pass
    time.sleep(1.5)
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        log_dir = ROOT / "evolution_runs"
        log_dir.mkdir(parents=True, exist_ok=True)
        lf = open(log_dir / "restart_judge.log", "a", encoding="utf-8")
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen(
            [sys.executable, str(ROOT / "launch.py"), "--judge"],
            cwd=str(ROOT), env=env, stdout=lf, stderr=lf,
            creationflags=flags, start_new_session=(os.name != "nt"),
        )
    except Exception as e:
        print(f"[judge-restart] 启动失败: {e}", flush=True)


if __name__ == "__main__":
    main()
