"""自动多任务量化评测 runner。

用法:
    python -m evolution.runner --arms baseline,evolve --rounds 2
    python -m evolution.runner --arms evolve --rounds 1 --only basic_calc,gap_read_train

每个实验臂使用独立 MySQL 数据库（solar_evo_<arm>）、独立错误目录与 workspace，
通过真实 HTTP API 启动并驱动 SOLAR 的 4 个 Agent 进程，自动判分并输出
results.jsonl / results.json / report.md。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shared.config import get_mysql_config
from evolution.tasks import judge_task, make_tasks, prepare_workspace, render_instruction
from evolution.baselines import run_react, run_vanilla


AGENTS = [
    # (name, module, port)
    ("creator", "creator.api:app", 7861),
    ("scavenger", "scavenger.api:app", 7862),
    ("engineer", "engineer.api:app", 7863),
    ("conductor", "conductor.api:app", 7860),
]


def _http_json(method: str, url: str, payload: Optional[Dict[str, Any]] = None, timeout: float = 60.0):
    data = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    try:
        return json.loads(raw)
    except Exception:
        return {"raw": raw}


def _wait_http(url: str, timeout: float = 90.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            _ = _http_json("GET", url, None, timeout=3)
            return True
        except Exception:
            time.sleep(1.0)
    return False


def _cfg_for_db(db_name: str) -> Dict[str, Any]:
    cfg = dict(get_mysql_config())
    cfg["database"] = db_name
    return cfg


def _reset_db(db_name: str) -> Dict[str, Any]:
    cfg = _cfg_for_db(db_name)
    import pymysql

    conn = pymysql.connect(
        host=cfg.get("host", "localhost"),
        port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"),
        password=str(cfg.get("password", "")),
        charset="utf8mb4",
        autocommit=True,
    )
    try:
        cur = conn.cursor()
        cur.execute(f"DROP DATABASE IF EXISTS `{db_name}`")
        cur.close()
    finally:
        conn.close()
    from evolution.seed import ensure_database

    return ensure_database(cfg)


def _db_conn(cfg: Dict[str, Any]):
    import pymysql

    return pymysql.connect(
        host=cfg.get("host", "localhost"),
        port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"),
        password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"),
        charset="utf8mb4",
        autocommit=True,
        cursorclass=pymysql.cursors.DictCursor,
    )


def _read_index(error_dir: Path) -> Dict[str, Any]:
    idx = error_dir / "index.json"
    if not idx.exists():
        return {"errors": [], "total": 0}
    try:
        return json.loads(idx.read_text(encoding="utf-8"))
    except Exception:
        return {"errors": [], "total": 0}


def _write_index(error_dir: Path, index: Dict[str, Any]) -> None:
    tmp = error_dir / "index.json.tmp"
    tmp.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, error_dir / "index.json")


def _runner_record_error(
    error_dir: Path,
    agent: str,
    task_id: str,
    instruction: str,
    error_type: str,
    message: str,
    auto_dispatch: bool,
    dispatch_url: str = "http://127.0.0.1:7863/api/repair",
) -> str:
    error_dir.mkdir(parents=True, exist_ok=True)
    index = _read_index(error_dir)
    index["total"] = int(index.get("total", 0)) + 1
    error_id = f"runner_error_{index['total']:04d}"
    fp_raw = json.dumps({"agent": agent, "type": error_type, "tool": "", "message": str(message)[:300]}, ensure_ascii=False, sort_keys=True)
    fp = hashlib.sha1(fp_raw.encode("utf-8")).hexdigest()[:16]
    record = {
        "error_id": error_id,
        "timestamp": datetime.now().isoformat(),
        "agent": agent,
        "task_id": task_id,
        "original_task": instruction,
        "error": {"type": error_type, "message": str(message)[:2000]},
        "fingerprint": fp,
        "source_file": "evolution/runner.py",
        "context": {},
        "status": "open",
        "repair": None,
    }
    (error_dir / f"{error_id}.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    index.setdefault("errors", []).append(
        {
            "error_id": error_id,
            "timestamp": record["timestamp"],
            "agent": agent,
            "task_id": task_id,
            "fingerprint": fp,
            "status": "open",
            "file": f"{error_id}.json",
        }
    )
    _write_index(error_dir, index)
    if auto_dispatch:
        import threading

        def _dispatch():
            try:
                _http_json("POST", dispatch_url, {"error_id": error_id, "wait": False}, timeout=10)
            except Exception as e:
                print(f"[runner] dispatch {error_id} failed: {e}")

        threading.Thread(target=_dispatch, daemon=True).start()
    return error_id


class ServiceManager:
    def __init__(self, env: Dict[str, str], log_dir: Path):
        self.env = env
        self.log_dir = log_dir
        self.procs: Dict[str, subprocess.Popen] = {}
        self.log_files = {}

    def start(self) -> None:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        for name, module, port in AGENTS:
            log_path = self.log_dir / f"{name}.log"
            f = open(log_path, "w", encoding="utf-8", errors="replace")
            self.log_files[name] = f
            cmd = [
                sys.executable, "-m", "uvicorn", module,
                "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning",
            ]
            proc = subprocess.Popen(
                cmd,
                cwd=str(ROOT),
                env=self.env,
                stdout=f,
                stderr=subprocess.STDOUT,
            )
            self.procs[name] = proc
            print(f"[runner] started {name} pid={proc.pid} port={port}")
        for name, module, port in AGENTS:
            ok = _wait_http(f"http://127.0.0.1:{port}/api/health", timeout=90)
            print(f"[runner] health {name} ({port}): {'OK' if ok else 'FAIL'}")
            if not ok:
                raise RuntimeError(f"service {name} failed to start; see logs in {self.log_dir}")

    def stop(self) -> None:
        for name, proc in self.procs.items():
            try:
                proc.terminate()
            except Exception:
                pass
        time.sleep(1.5)
        for name, proc in self.procs.items():
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass
        for f in self.log_files.values():
            try:
                f.close()
            except Exception:
                pass


def _call_creator(instruction: str, task_id: str, user_id: str, timeout: float = 360.0) -> Dict[str, Any]:
    return _http_json(
        "POST",
        "http://127.0.0.1:7861/api/task",
        {"instruction": instruction, "input_files": [], "task_id": task_id, "user_id": user_id},
        timeout=timeout,
    )


def _call_conductor(instruction: str, user_id: str, timeout: float = 360.0) -> Dict[str, Any]:
    r = _http_json("POST", "http://127.0.0.1:7860/api/chat", {"user_id": user_id, "message": instruction}, timeout=30)
    task_id = r.get("task_id")
    if not task_id:
        return {"status": "error", "error": f"no task_id: {r}"}
    deadline = time.time() + timeout
    replied = False
    last = {}
    while time.time() < deadline:
        time.sleep(2.0)
        try:
            last = _http_json("GET", f"http://127.0.0.1:7860/api/task/{task_id}", None, timeout=10)
        except Exception as e:
            last = {"status": "polling_error", "error": str(e)}
            continue
        st = last.get("status")
        if st == "awaiting_confirmation" and not replied:
            replied = True
            try:
                _http_json("POST", f"http://127.0.0.1:7860/api/task/{task_id}/reply", {"message": "确认"}, timeout=10)
            except Exception:
                pass
            continue
        if st in ("completed", "failed", "cancelled"):
            msg = last.get("final_result") or last.get("error") or ""
            return {"status": "success" if st == "completed" else "failed", "message": msg, "task_id": task_id, "task": last}
    return {"status": "timeout", "error": f"conductor timeout: {last}", "task_id": task_id}


def _wait_repairs(cfg: Dict[str, Any], error_ids: List[str], timeout: float = 150.0) -> List[Dict[str, Any]]:
    if not error_ids:
        return []
    deadline = time.time() + timeout
    last_rows: List[Dict[str, Any]] = []
    while time.time() < deadline:
        try:
            conn = _db_conn(cfg)
            try:
                cur = conn.cursor()
                placeholders = ",".join(["%s"] * len(error_ids))
                cur.execute(
                    f"SELECT error_id, diagnosis, actions, verification, status FROM solar_evolution_repairs WHERE error_id IN ({placeholders})",
                    tuple(error_ids),
                )
                rows = cur.fetchall()
                cur.close()
            finally:
                conn.close()
        except Exception:
            rows = []
        last_rows = rows
        by_id = {r["error_id"]: r for r in rows}
        if all(eid in by_id and by_id[eid].get("status") in ("fixed", "repair_failed") for eid in error_ids):
            return rows
        time.sleep(2.0)
    return last_rows


def _selfheal_repairs(cfg: Dict[str, Any], task_id: str) -> List[Dict[str, Any]]:
    """读取新 selfheal 自愈链的 case/attempt 记录（自愈在返回最终结果前已完成）。"""
    try:
        conn = _db_conn(cfg)
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT repair_id, status, error_type, attempt_count, final_error, created_at, updated_at "
                "FROM selfheal_cases WHERE task_id=%s ORDER BY id",
                (task_id,),
            )
            cases = cur.fetchall()
            out: List[Dict[str, Any]] = []
            for c in cases:
                cur.execute(
                    "SELECT attempt_no, error_type, state_from, state_to, action_type, action_json, "
                    "verification_json, result_status, error_message FROM selfheal_attempts "
                    "WHERE repair_id=%s ORDER BY id",
                    (c["repair_id"],),
                )
                attempts = cur.fetchall()
                actions = []
                for a in attempts:
                    try:
                        actions.append(json.loads(a.get("action_json") or "{}"))
                    except Exception:
                        actions.append(a.get("action_json"))
                status = "fixed" if c.get("status") == "success" else (
                    "repair_failed" if c.get("status") == "terminal_failed" else c.get("status")
                )
                out.append({
                    "repair_id": c["repair_id"],
                    "error_id": c["repair_id"],
                    "status": status,
                    "error_type": c.get("error_type") or "",
                    "attempt_count": c.get("attempt_count"),
                    "final_error": (c.get("final_error") or "")[:500],
                    "diagnosis": c.get("error_type") or "",
                    "actions": actions,
                    "verification": [a.get("verification_json") for a in attempts if a.get("verification_json")][-1:] or None,
                    "attempts": [
                        {k: a.get(k) for k in ("attempt_no", "error_type", "state_from", "state_to",
                                               "action_type", "result_status", "error_message")}
                        for a in attempts
                    ],
                })
            cur.close()
            return out
        finally:
            conn.close()
    except Exception:
        return []


def _write_error_for_task(error_dir: Path, agent: str, task_id: str, instruction: str, message: str, arm: str) -> str:
    # 新自愈链路在子 Agent 内部自动拦截；runner 只记录未被自愈覆盖的输出错误，不再调用旧 /api/repair
    return _runner_record_error(error_dir, agent, task_id, instruction, "output_mismatch", message, auto_dispatch=False)


def _assert_no_paid_tools(cfg: Dict[str, Any]) -> List[str]:
    """安全闸门：实验隔离库中不允许出现视频/图片生成或外部付费 MCP 工具。"""
    banned_keys = ("modelstudio", "video", "image", "wanx", "wan26", "mcp_market",
                   "amap_", "weather_query", "dashscope", "cos_", "tencent")
    found: List[str] = []
    try:
        conn = _db_conn(cfg)
        try:
            cur = conn.cursor()
            for table in ("builtin_agent_tools", "mcp_agent_tools"):
                try:
                    cur.execute(f"SELECT agent_name, tool_name FROM `{table}` WHERE is_available=1")
                    for row in cur.fetchall():
                        tn = str(row.get("tool_name") or "").lower()
                        if any(k in tn for k in banned_keys):
                            found.append(f"{table}:{row.get('agent_name')}:{tn}")
                except Exception:
                    pass
            cur.close()
        finally:
            conn.close()
    except Exception:
        pass
    if found:
        raise RuntimeError(f"检测到实验禁用工具（可能产生外部费用）: {found[:10]}")
    return found


def _task_tokens(cfg: Dict[str, Any], task_id: str) -> int:
    try:
        conn = _db_conn(cfg)
        try:
            cur = conn.cursor()
            cur.execute("SELECT COALESCE(SUM(total_tokens),0) AS t FROM agent_task_metrics WHERE task_id=%s", (task_id,))
            row = cur.fetchone()
            cur.close()
            return int((row or {}).get("t") or 0)
        finally:
            conn.close()
    except Exception:
        return 0


def sample_tasks(tasks: List[Dict[str, Any]], limit: Optional[int]) -> List[Dict[str, Any]]:
    """按类别轮询采样，保证小样本 smoke 同时覆盖基础工具和能力缺口任务。"""
    if not limit or limit <= 0 or limit >= len(tasks):
        return tasks
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for t in tasks:
        groups.setdefault(t.get("category", "other"), []).append(t)
    order = ["basic_tool", "capability_gap", "heldout", "task_chain"]
    cats = [c for c in order if c in groups] + sorted(c for c in groups if c not in order)
    picked: List[Dict[str, Any]] = []
    idx = 0
    while len(picked) < limit:
        progressed = False
        for c in cats:
            if idx < len(groups[c]):
                picked.append(groups[c][idx])
                progressed = True
                if len(picked) >= limit:
                    break
        if not progressed:
            break
        idx += 1
    return picked


def run_arm(
    arm: str,
    rounds: int,
    run_dir: Path,
    only: Optional[List[str]],
    repair_wait: float,
    limit: Optional[int] = None,
) -> Dict[str, Any]:
    db_name = f"solar_evo_{arm}"
    arm_dir = run_dir / arm
    workspace = arm_dir / "workspace"
    error_dir = arm_dir / "errors"
    log_dir = arm_dir / "logs"
    if arm_dir.exists():
        shutil.rmtree(arm_dir)
    arm_dir.mkdir(parents=True, exist_ok=True)
    cfg = _reset_db(db_name)
    # 隔离自生成工具目录：每臂从干净的空白能力集开始
    gen_dir = ROOT / "shared" / "tools" / "generated"
    if gen_dir.exists():
        for p in gen_dir.glob("*.py"):
            if p.stem != "__init__":
                try:
                    p.unlink()
                except Exception:
                    pass
    print(f"[runner] === arm={arm} db={db_name} rounds={rounds} ===")

    env = os.environ.copy()
    env.update(
        {
            "SOLAR_MYSQL_DB": db_name,
            "SOLAR_ERROR_DIR": str(error_dir),
            "SOLAR_TOOL_WORKSPACE": str(workspace),
            "SOLAR_EVOLUTION_ENABLED": "0" if arm == "baseline" else "1",
            "SOLAR_DISABLE_AUTO_REPAIR": "1" if arm == "baseline" else "0",
            # baseline 关闭新的统一自愈拦截；evolve 开启
            "SOLAR_DISABLE_SELFHEAL": "1" if arm == "baseline" else "0",
            # Phase 1 内部任务不使用任何付费外部 MCP/百炼/腾讯云工具
            "SOLAR_DISABLE_MCP_BROKER": "1",
            "SOLAR_DISABLE_ENGINEER_MCP": "1",
            # 隔离评测关闭 LingDT 评分/Judge worker 与自动代码补丁，避免额外费用和副作用
            "SOLAR_DISABLE_JUDGE_SCORING": "1",
            "SOLAR_DISABLE_JUDGE_WORKER": "1",
            "SOLAR_JUDGE_AUTO_RESTART": "0",
            "SOLAR_SELFHEAL_LIVE_CODE_PATCH": "0",
            "SOLAR_AWAITING_CONFIRMATION_TIMEOUT": "0",
            "ENGINEER_API_URL": "http://127.0.0.1:7863",
            "LANGFUSE_TRACING_ENABLED": "false",
            "LANGFUSE_ENABLED": "false",
            "SOLAR_DISABLE_REDIS": "1",
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
        }
    )

    services = ServiceManager(env, log_dir)
    results: List[Dict[str, Any]] = []
    try:
        services.start()
        _assert_no_paid_tools(cfg)
        for round_idx in range(1, rounds + 1):
            tasks = sample_tasks(make_tasks(workspace, round_idx, only=only), limit)
            prepare_workspace(workspace, tasks)
            _assert_no_paid_tools(cfg)
            print(f"[runner] arm={arm} round={round_idx} tasks={len(tasks)}")
            for task in tasks:
                instr = render_instruction(task)
                task_id = f"evo_{arm}_r{round_idx}_{task['id']}_{uuid.uuid4().hex[:6]}"
                user_id = f"bench_{arm}"
                index_before = _read_index(error_dir)
                seen_error_ids = {e.get("error_id") for e in index_before.get("errors", [])}
                t0 = time.time()
                response: Dict[str, Any] = {}
                call_error = ""
                try:
                    if task["target"] == "conductor":
                        response = _call_conductor(instr, user_id)
                    else:
                        response = _call_creator(instr, task_id, user_id)
                except Exception as e:
                    call_error = f"{type(e).__name__}: {e}"
                    response = {"status": "error", "error": call_error}
                elapsed = round(time.time() - t0, 2)
                answer_text = ""
                if response.get("status") == "success":
                    answer_text = str(response.get("message") or "")
                else:
                    answer_text = str(response.get("error") or response.get("message") or "")
                judge = judge_task(task, answer_text, workspace)
                task_ok = bool(judge.get("ok")) and response.get("status") == "success"

                # 读取本次任务新增的服务端错误记录
                index_after = _read_index(error_dir)
                new_errors = [
                    e for e in index_after.get("errors", [])
                    if e.get("error_id") not in seen_error_ids and e.get("task_id") == task_id
                ]
                # 新统一自愈：按 task_id 读取 selfheal_cases/attempts
                repairs: List[Dict[str, Any]] = []
                if arm != "baseline":
                    repairs = _selfheal_repairs(cfg, task_id)
                # 若任务失败但既无服务端错误记录也无自愈 case（例如模型直接答错），由 runner 记录为 output_mismatch
                if not task_ok and not new_errors and not repairs:
                    eid = _write_error_for_task(
                        error_dir,
                        task["target"],
                        task_id,
                        instr,
                        f"任务输出未通过判分: status={response.get('status')} answer={answer_text[:300]} judge={judge.get('detail')}",
                        arm,
                    )
                    new_errors = [{"error_id": eid, "task_id": task_id}]

                error_ids = [e["error_id"] for e in new_errors]
                if repairs:
                    error_ids = [r["repair_id"] for r in repairs]

                # 汇总本轮后工具/经验数量
                try:
                    conn = _db_conn(cfg)
                    cur = conn.cursor()
                    cur.execute("SELECT tool_name FROM builtin_agent_tools WHERE agent_name=%s AND is_available=1", (task["target"],))
                    tools_now = [r["tool_name"] for r in cur.fetchall()]
                    cur.execute("SELECT COUNT(*) AS c FROM solar_evolution_lessons")
                    lessons_count = cur.fetchone()["c"]
                    cur.execute("SELECT COUNT(*) AS c FROM solar_evolution_repairs WHERE status='fixed'")
                    fixed_count = cur.fetchone()["c"]
                    try:
                        cur.execute("SELECT COUNT(*) AS c FROM selfheal_cases WHERE status='success'")
                        fixed_count += cur.fetchone()["c"]
                    except Exception:
                        pass
                    cur.close()
                    conn.close()
                except Exception:
                    tools_now, lessons_count, fixed_count = [], 0, 0

                row = {
                    "arm": arm,
                    "round": round_idx,
                    "task_id": task_id,
                    "task": task["id"],
                    "category": task["category"],
                    "target": task["target"],
                    "instruction": instr,
                    "status": response.get("status"),
                    "response": response,
                    "answer": answer_text[:1000],
                    "judge": judge,
                    "passed": task_ok,
                    "elapsed_s": elapsed,
                    "error_ids": error_ids,
                    "repairs": [
                        {
                            "error_id": r.get("error_id"),
                            "status": r.get("status"),
                            "diagnosis": r.get("diagnosis"),
                            "actions": r.get("actions"),
                            "verification": r.get("verification"),
                        }
                        for r in repairs
                    ],
                    "tools_after": tools_now,
                    "lessons_count": lessons_count,
                    "fixed_repairs_total": fixed_count,
                    "tokens": _task_tokens(cfg, task_id),
                }
                results.append(row)
                print(
                    f"[runner] {arm} r{round_idx} {task['id']}: {'PASS' if row['passed'] else 'FAIL'} "
                    f"status={row['status']} elapsed={elapsed}s errors={len(error_ids)} repairs={[r.get('status') for r in repairs]}"
                )
                (run_dir / "results.jsonl").write_text(
                    "\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in results) + "\n",
                    encoding="utf-8",
                )
    finally:
        services.stop()
    return {"arm": arm, "db": db_name, "results": results}


def run_light_arm(arm: str, rounds: int, run_dir: Path, only: Optional[List[str]],
                  limit: Optional[int] = None) -> Dict[str, Any]:
    """Vanilla / ReAct 轻量对照臂：不启动 Agent 服务，仅消耗单模型 LLM token。"""
    arm_dir = run_dir / arm
    workspace = arm_dir / "workspace"
    error_dir = arm_dir / "errors"
    if arm_dir.exists():
        shutil.rmtree(arm_dir)
    arm_dir.mkdir(parents=True, exist_ok=True)
    print(f"[runner] === light arm={arm} rounds={rounds} ===")
    results: List[Dict[str, Any]] = []
    for round_idx in range(1, rounds + 1):
        tasks = sample_tasks(make_tasks(workspace, round_idx, only=only), limit)
        prepare_workspace(workspace, tasks)
        print(f"[runner] arm={arm} round={round_idx} tasks={len(tasks)}")
        for task in tasks:
            instr = render_instruction(task)
            task_id = f"evo_{arm}_r{round_idx}_{task['id']}_{uuid.uuid4().hex[:6]}"
            t0 = time.time()
            try:
                resp = run_vanilla(instr) if arm == "vanilla" else run_react(instr)
            except Exception as e:
                resp = {"status": "error", "error": f"{type(e).__name__}: {e}", "usage": {"total_tokens": 0}}
            elapsed = round(time.time() - t0, 2)
            answer_text = str(resp.get("message") or resp.get("error") or "")
            judge = judge_task(task, answer_text, workspace)
            task_ok = bool(judge.get("ok")) and resp.get("status") == "success"
            error_ids: List[str] = []
            if not task_ok:
                eid = _write_error_for_task(
                    error_dir, task["target"], task_id, instr,
                    f"任务输出未通过判分: status={resp.get('status')} answer={answer_text[:300]} judge={judge.get('detail')}",
                    arm,
                )
                error_ids = [eid]
            tokens = int((resp.get("usage") or {}).get("total_tokens", 0) or 0)
            row = {
                "arm": arm,
                "round": round_idx,
                "task_id": task_id,
                "task": task["id"],
                "category": task["category"],
                "target": task["target"],
                "instruction": instr,
                "status": resp.get("status"),
                "response": resp,
                "answer": answer_text[:1000],
                "judge": judge,
                "passed": task_ok,
                "elapsed_s": elapsed,
                "error_ids": error_ids,
                "repairs": [],
                "tools_after": ["calculator", "sorted_words", "text_stats", "text_transform"],
                "lessons_count": 0,
                "fixed_repairs_total": 0,
                "tokens": tokens,
            }
            results.append(row)
            print(
                f"[runner] {arm} r{round_idx} {task['id']}: {'PASS' if row['passed'] else 'FAIL'} "
                f"status={row['status']} elapsed={elapsed}s tokens={tokens}"
            )
            (run_dir / "results.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in results) + "\n",
                encoding="utf-8",
            )
    return {"arm": arm, "db": None, "results": results}


def summarize(all_results: List[Dict[str, Any]], rounds: int) -> Dict[str, Any]:
    summary: Dict[str, Any] = {"arms": {}, "generated_at": datetime.now().isoformat(), "rounds": rounds}
    for arm in sorted({r["arm"] for r in all_results}):
        rows = [r for r in all_results if r["arm"] == arm]
        arm_summary: Dict[str, Any] = {"rounds": {}, "overall": {}}
        for rnd in sorted({r["round"] for r in rows}):
            rr = [r for r in rows if r["round"] == rnd]
            passed = sum(1 for r in rr if r["passed"])
            errors = sum(len(r["error_ids"]) for r in rr)
            fixed = sum(
                1 for r in rr for rep in r["repairs"] if rep.get("status") == "fixed"
            )
            arm_summary["rounds"][str(rnd)] = {
                "total": len(rr),
                "passed": passed,
                "success_rate": round(passed / len(rr), 3) if rr else 0.0,
                "errors": errors,
                "repairs_fixed": fixed,
                "avg_elapsed_s": round(sum(r["elapsed_s"] for r in rr) / len(rr), 2) if rr else 0.0,
                "tokens": sum(int(r.get("tokens") or 0) for r in rr),
                "by_category": {
                    cat: {
                        "passed": sum(1 for r in rr if r["category"] == cat and r["passed"]),
                        "total": sum(1 for r in rr if r["category"] == cat),
                    }
                    for cat in sorted({r["category"] for r in rr})
                },
            }
        total = len(rows)
        passed = sum(1 for r in rows if r["passed"])
        errors = sum(len(r["error_ids"]) for r in rows)
        repaired = sum(1 for r in rows for rep in r["repairs"] if rep.get("status") == "fixed")
        gen_tools = sorted({a.get("name") for r in rows for rep in r["repairs"] for a in (json.loads(rep["actions"]) if isinstance(rep.get("actions"), str) else rep.get("actions") or []) if isinstance(a, dict) and a.get("type") == "generate_local_tool" and a.get("name")})
        arm_summary["overall"] = {
            "total_tasks": total,
            "passed": passed,
            "success_rate": round(passed / total, 3) if total else 0.0,
            "errors": errors,
            "repairs_fixed": repaired,
            "auto_repair_success_rate": round(repaired / errors, 3) if errors else None,
            "generated_tools": gen_tools,
            "avg_elapsed_s": round(sum(r["elapsed_s"] for r in rows) / total, 2) if total else 0.0,
            "tokens": sum(int(r.get("tokens") or 0) for r in rows),
        }
        summary["arms"][arm] = arm_summary
    if "baseline" in summary["arms"] and "evolve" in summary["arms"]:
        b = summary["arms"]["baseline"]
        e = summary["arms"]["evolve"]
        summary["comparison"] = {
            "baseline_success_rate": b["overall"]["success_rate"],
            "evolve_success_rate": e["overall"]["success_rate"],
            "improvement_pp": round((e["overall"]["success_rate"] - b["overall"]["success_rate"]) * 100, 1),
            "baseline_round_success": {k: v["success_rate"] for k, v in b["rounds"].items()},
            "evolve_round_success": {k: v["success_rate"] for k, v in e["rounds"].items()},
            "baseline_later_round_errors": sum(v["errors"] for k, v in b["rounds"].items() if int(k) > 1),
            "evolve_later_round_errors": sum(v["errors"] for k, v in e["rounds"].items() if int(k) > 1),
        }
    return summary


def write_report(run_dir: Path, all_results: List[Dict[str, Any]], summary: Dict[str, Any]) -> Path:
    lines = ["# SOLAR 自进化量化评测报告", "", f"- 生成时间: {summary.get('generated_at')}", f"- 轮次数: {summary.get('rounds')}", ""]
    lines.append("## 总览")
    lines.append("")
    lines.append("| 实验臂 | 任务数 | 通过 | 成功率 | 错误数 | 自动修复成功 | 生成工具 | 平均耗时(s) |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for arm, s in summary["arms"].items():
        o = s["overall"]
        lines.append(
            f"| {arm} | {o['total_tasks']} | {o['passed']} | {o['success_rate']*100:.1f}% | {o['errors']} | "
            f"{o['repairs_fixed']} | {', '.join(o['generated_tools']) or '-'} | {o['avg_elapsed_s']} |"
        )
    lines.append("")
    comp = summary.get("comparison")
    if comp:
        lines.append("## 自进化效果对比（evolve vs baseline）")
        lines.append("")
        lines.append(f"- 总体成功率：baseline {comp['baseline_success_rate']*100:.1f}% → evolve {comp['evolve_success_rate']*100:.1f}%（提升 {comp['improvement_pp']:+.1f} 个百分点）")
        lines.append(f"- 各轮成功率：baseline={comp['baseline_round_success']}，evolve={comp['evolve_round_success']}")
        lines.append(f"- 后续轮次新增错误（复发）：baseline={comp['baseline_later_round_errors']}，evolve={comp['evolve_later_round_errors']}")
        lines.append("")
    for arm, s in summary["arms"].items():
        lines.append(f"## 实验臂: {arm}")
        lines.append("")
        lines.append("| 轮次 | 通过/总数 | 成功率 | 新增错误 | 修复成功 | 平均耗时(s) | 分类结果 |")
        lines.append("|---|---|---|---|---|---|---|")
        for rnd, rs in s["rounds"].items():
            cats = "; ".join(f"{k}:{v['passed']}/{v['total']}" for k, v in rs["by_category"].items())
            lines.append(
                f"| {rnd} | {rs['passed']}/{rs['total']} | {rs['success_rate']*100:.1f}% | {rs['errors']} | "
                f"{rs['repairs_fixed']} | {rs['avg_elapsed_s']} | {cats} |"
            )
        lines.append("")
        lines.append("### 逐任务明细")
        lines.append("")
        lines.append("| 轮次 | 任务 | 类别 | 结果 | 耗时(s) | 错误数 | 修复状态 | 判分说明 |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for r in [x for x in all_results if x["arm"] == arm]:
            rep_status = ",".join(str(x.get("status")) for x in r["repairs"]) or "-"
            lines.append(
                f"| {r['round']} | {r['task']} | {r['category']} | {'PASS' if r['passed'] else 'FAIL'} | {r['elapsed_s']} | "
                f"{len(r['error_ids'])} | {rep_status} | {r['judge'].get('detail','')[:120]} |"
            )
        lines.append("")
    lines.append("## 附注")
    lines.append("")
    lines.append("- `baseline`：关闭自进化（SOLAR_EVOLUTION_ENABLED=0, SOLAR_DISABLE_AUTO_REPAIR=1, SOLAR_DISABLE_SELFHEAL=1），仅记录错误不修复。")
    lines.append("- `evolve`：开启自进化，失败自动记录错误并交给 Engineer 自愈；Engineer 生成工具/经验并验证注册，目标 Agent 下一次任务自动加载。")
    lines.append("- 两臂使用独立数据库（solar_evo_baseline / solar_evo_evolve）、独立错误目录与 workspace，任务与判分规则一致。")
    lines.append("- Phase 1 内部评测统一禁用付费外部 MCP/百炼/腾讯云 Broker、LingDT 评分/Judge worker 与自动代码补丁；所有工具为本地确定性工具，仅消耗 DeepSeek token。")
    report_path = run_dir / "report.md"
    report_path.write_text("\n".join(lines), encoding="utf-8")
    return report_path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--arms", default="baseline,evolve")
    ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--only", default="", help="逗号分隔的任务 id 过滤")
    ap.add_argument("--limit", type=int, default=0, help="每轮按类别分层采样前 N 个任务（0=全量 60 个）")
    ap.add_argument("--list-tasks", action="store_true", help="只打印任务集统计与任务 id，不执行评测")
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--repair-wait", type=float, default=150.0)
    ap.add_argument("--plan-graph", action="store_true",
                    help="保留兼容参数：计划图已是默认主线")
    ap.add_argument("--legacy", action="store_true",
                    help="切回旧状态机支线用于对比；不改变模型/任务/判分")
    args = ap.parse_args()
    os.environ["SOLAR_PLAN_GRAPH_ENABLED"] = "0" if args.legacy else "1"
    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    only = [x.strip() for x in args.only.split(",") if x.strip()] or None
    if args.list_tasks:
        all_tasks = make_tasks(ROOT / "evolution_runs" / "_task_list_workspace", 1, only=only)
        cats: Dict[str, int] = {}
        for t in all_tasks:
            cats[t["category"]] = cats.get(t["category"], 0) + 1
        print(f"total={len(all_tasks)} categories={json.dumps(cats, ensure_ascii=False)}")
        for t in all_tasks:
            print(f"  {t['category']:16s} {t['id']}")
        return
    run_id = args.run_id or datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir = ROOT / "evolution_runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    all_results: List[Dict[str, Any]] = []
    # 备份生产 generated 目录，实验结束后原样恢复，避免评测清空生产已生成工具
    gen_dir = ROOT / "shared" / "tools" / "generated"
    gen_backup = run_dir / ".generated_backup"
    if gen_backup.exists():
        shutil.rmtree(gen_backup, ignore_errors=True)
    if gen_dir.exists():
        shutil.copytree(gen_dir, gen_backup)
    try:
        for arm in arms:
            if arm in ("vanilla", "react"):
                r = run_light_arm(arm, args.rounds, run_dir, only, args.limit or None)
            else:
                r = run_arm(arm, args.rounds, run_dir, only, args.repair_wait, args.limit or None)
            all_results.extend(r["results"])
    finally:
        if gen_backup.exists():
            try:
                if gen_dir.exists():
                    shutil.rmtree(gen_dir)
                shutil.copytree(gen_backup, gen_dir)
                shutil.rmtree(gen_backup, ignore_errors=True)
            except Exception as e:
                print(f"[runner] restore generated tools failed: {e}")
        summary = summarize(all_results, args.rounds)
        (run_dir / "results.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        report_path = write_report(run_dir, all_results, summary)
        latest = ROOT / "evolution_runs" / "latest"
        try:
            if latest.exists() or latest.is_symlink():
                if latest.is_symlink() or latest.is_file():
                    latest.unlink()
                else:
                    shutil.rmtree(latest)
            shutil.copytree(run_dir, latest)
        except Exception:
            pass
        print(f"[runner] report: {report_path}")
        print(json.dumps(summary.get("arms", {}), ensure_ascii=False, indent=2)[:3000])


if __name__ == "__main__":
    main()
