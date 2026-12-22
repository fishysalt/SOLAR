"""Phase 2 自建机制评测 runner。

用法：
  python -m benchmarks.phase2.runner --arms vanilla,react,baseline,evolve \
    --rounds 1 --variants 2 --run-id phase2_pilot_qwen25_7b

实验臂：
- vanilla: 纯 LLM，无工具；
- react: 单 Agent ReAct，原生 tool calling，同初始 7 工具；
- baseline: SOLAR NoEvo（关闭自愈/经验进化）；
- evolve: SOLAR Full（开启 Engineer 自愈 + 工具/经验固化）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent.parent
import sys
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.phase2.baselines import run_react, run_vanilla
from benchmarks.phase2.tasks import judge_task, make_tasks, prepare_task_workspace, render_instruction
from benchmarks.phase2.tools import install_phase2_tools, PHASE2_INITIAL_TOOL_NAMES
from evolution.runner import (
    ServiceManager,
    _assert_no_paid_tools,
    _call_creator,
    _db_conn,
    _read_index,
    _reset_db,
    _selfheal_repairs,
    _task_tokens,
    _write_error_for_task,
)


def _configure_model_env(args) -> None:
    os.environ["LLM_PROVIDER"] = args.provider
    if args.provider == "openai":
        os.environ["OPENAI_API_KEY"] = args.api_key
        os.environ["OPENAI_BASE_URL"] = args.base_url
        os.environ["OPENAI_MODEL"] = args.model
        os.environ["OPENAI_TEMPERATURE"] = str(args.temperature)
        os.environ["OPENAI_MAX_TOKENS"] = str(args.max_tokens)
    else:
        if not os.environ.get("DEEPSEEK_API_KEY"):
            try:
                from dotenv import dotenv_values
                for p in (ROOT / ".env", ROOT / "conductor" / ".env"):
                    if p.exists():
                        d = dotenv_values(p)
                        if d.get("DEEPSEEK_API_KEY"):
                            os.environ["DEEPSEEK_API_KEY"] = d["DEEPSEEK_API_KEY"]
                            break
            except Exception:
                pass
        os.environ["DEEPSEEK_API_KEY"] = os.environ.get("DEEPSEEK_API_KEY", args.api_key)
        os.environ["DEEPSEEK_BASE_URL"] = args.base_url
        os.environ["DEEPSEEK_MODEL"] = args.model
        os.environ["DEEPSEEK_TEMPERATURE"] = str(args.temperature)
        os.environ["DEEPSEEK_MAX_TOKENS"] = str(args.max_tokens)


def _write_fault_plan(path: Path, task_id: str, fault_plan: Optional[Dict[str, Any]]) -> None:
    plan = {"task_id": task_id}
    if isinstance(fault_plan, dict):
        plan.update(fault_plan)
    plan.setdefault("fail_once", {})
    plan.setdefault("fail_always", [])
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _archive_workspace(workspace: Path, dest: Path) -> Dict[str, Any]:
    """保存任务结束后的工作区文件快照与哈希，便于审计复现。"""
    info: Dict[str, Any] = {"files": {}, "hashes": {}}
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True, exist_ok=True)
    if not workspace.exists():
        return info
    for p in sorted(workspace.rglob("*")):
        if not p.is_file():
            continue
        rel = str(p.relative_to(workspace)).replace("\\", "/")
        try:
            raw = p.read_bytes()
            info["hashes"][rel] = hashlib.sha256(raw).hexdigest()
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            if len(raw) <= 4000:
                info["files"][rel] = raw.decode("utf-8", errors="replace")
        except Exception:
            pass
    return info


def _wilson(passed: int, total: int, z: float = 1.96) -> Optional[List[float]]:
    if total <= 0:
        return None
    p = passed / total
    denom = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denom
    half = z * ((p * (1 - p) / total + z * z / (4 * total * total)) ** 0.5) / denom
    return [round(max(0.0, center - half), 4), round(min(1.0, center + half), 4)]


def run_light_arm_phase2(arm: str, rounds: int, run_dir: Path, only: Optional[List[str]],
                         variants: int, args) -> Dict[str, Any]:
    arm_dir = run_dir / arm
    workspace = arm_dir / "workspace"
    fault_file = arm_dir / "fault_plan.json"
    arm_dir.mkdir(parents=True, exist_ok=True)
    os.environ["SOLAR_PHASE2_FAULT_FILE"] = str(fault_file)
    os.environ["SOLAR_TOOL_WORKSPACE"] = str(workspace)
    results: List[Dict[str, Any]] = []
    print(f"[phase2] === light arm={arm} rounds={rounds} variants={variants} ===")
    for round_idx in range(1, rounds + 1):
        tasks = make_tasks(workspace, round_idx, variants)
        if only:
            wanted = {str(x).strip() for x in only}
            tasks = [t for t in tasks if t["id"] in wanted or t["category"] in wanted]
        print(f"[phase2] arm={arm} round={round_idx} tasks={len(tasks)}")
        for task in tasks:
            instr = render_instruction(task)
            model_instr = instr + ("\n/no_think" if "qwen3" in str(args.model).lower() and "/no_think" not in instr else "")
            task_id = f"p2_{arm}_r{round_idx}_{task['id']}_{uuid.uuid4().hex[:6]}"
            prepare_task_workspace(workspace, task)
            _write_fault_plan(fault_file, task_id, task.get("fault_plan"))
            t0 = time.time()
            try:
                resp = run_vanilla(model_instr) if arm == "vanilla" else run_react(model_instr)
            except Exception as e:
                resp = {"status": "error", "error": f"{type(e).__name__}: {e}",
                        "usage": {"total_tokens": 0}, "steps": 0}
            elapsed = round(time.time() - t0, 2)
            answer = str(resp.get("message") or resp.get("error") or "")
            judge = judge_task(task, answer, workspace)
            task_ok = bool(judge.get("ok")) and (resp.get("status") == "success" or bool(task.get("allow_failure_status")))
            snapshot = _archive_workspace(workspace, arm_dir / "task_artifacts" / task_id)
            tokens = int((resp.get("usage") or {}).get("total_tokens", 0) or 0)
            row = {
                "arm": arm,
                "round": round_idx,
                "task_id": task_id,
                "task": task["id"],
                "category": task["category"],
                "instruction": instr,
                "status": resp.get("status"),
                "answer": answer[:1500],
                "judge": judge,
                "passed": task_ok,
                "elapsed_s": elapsed,
                "steps": resp.get("steps"),
                "tokens": tokens,
                "usage": resp.get("usage"),
                "fault_plan": task.get("fault_plan") or {},
                "artifacts": snapshot.get("files", {}),
                "artifact_hashes": snapshot.get("hashes", {}),
            }
            results.append(row)
            print(f"[phase2] {arm} r{round_idx} {task['id']}: {'PASS' if task_ok else 'FAIL'} "
                  f"status={resp.get('status')} elapsed={elapsed}s tokens={tokens} steps={resp.get('steps')}")
            _append_results(arm_dir, results)
    return {"arm": arm, "results": results}


def run_solar_arm_phase2(arm: str, rounds: int, run_dir: Path, only: Optional[List[str]],
                         variants: int, args) -> Dict[str, Any]:
    db_name = f"solar_p2_{arm}"
    arm_dir = run_dir / arm
    workspace = arm_dir / "workspace"
    error_dir = arm_dir / "errors"
    log_dir = arm_dir / "logs"
    fault_file = arm_dir / "fault_plan.json"
    if arm_dir.exists():
        shutil.rmtree(arm_dir)
    arm_dir.mkdir(parents=True, exist_ok=True)
    cfg = _reset_db(db_name)
    install_phase2_tools(cfg)
    # 清空自生成工具目录（每臂独立，从标准初始工具集起步）
    gen_dir = ROOT / "shared" / "tools" / "generated"
    if gen_dir.exists():
        for p in gen_dir.glob("*.py"):
            if p.stem != "__init__":
                try:
                    p.unlink()
                except Exception:
                    pass
    print(f"[phase2] === solar arm={arm} db={db_name} rounds={rounds} variants={variants} ===")
    env = os.environ.copy()
    env.update({
        "SOLAR_MYSQL_DB": db_name,
        "SOLAR_ERROR_DIR": str(error_dir),
        "SOLAR_TOOL_WORKSPACE": str(workspace),
        "SOLAR_PHASE2_FAULT_FILE": str(fault_file),
        "SOLAR_EVOLUTION_ENABLED": "0" if arm == "baseline" else "1",
        "SOLAR_DISABLE_AUTO_REPAIR": "1" if arm == "baseline" else "0",
        "SOLAR_DISABLE_SELFHEAL": "1" if arm == "baseline" else "0",
        "SOLAR_DISABLE_MCP_BROKER": "1",
        "SOLAR_DISABLE_ENGINEER_MCP": "1",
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
    })
    services = ServiceManager(env, log_dir)
    results: List[Dict[str, Any]] = []
    try:
        services.start()
        _assert_no_paid_tools(cfg)
        for round_idx in range(1, rounds + 1):
            tasks = make_tasks(workspace, round_idx, variants)
            if only:
                wanted = {str(x).strip() for x in only}
                tasks = [t for t in tasks if t["id"] in wanted or t["category"] in wanted]
            print(f"[phase2] arm={arm} round={round_idx} tasks={len(tasks)}")
            for task in tasks:
                instr = render_instruction(task)
                model_instr = instr + ("\n/no_think" if "qwen3" in str(args.model).lower() and "/no_think" not in instr else "")
                task_id = f"p2_{arm}_r{round_idx}_{task['id']}_{uuid.uuid4().hex[:6]}"
                prepare_task_workspace(workspace, task)
                _write_fault_plan(fault_file, task_id, task.get("fault_plan"))
                index_before = _read_index(error_dir)
                seen = {e.get("error_id") for e in index_before.get("errors", [])}
                t0 = time.time()
                try:
                    response = _call_creator(model_instr, task_id, f"bench_{arm}", timeout=args.task_timeout)
                except Exception as e:
                    response = {"status": "error", "error": f"{type(e).__name__}: {e}"}
                elapsed = round(time.time() - t0, 2)
                answer = str(response.get("message") or response.get("error") or "")
                judge = judge_task(task, answer, workspace)
                task_ok = bool(judge.get("ok")) and (response.get("status") == "success" or bool(task.get("allow_failure_status")))
                repairs = _selfheal_repairs(cfg, task_id)
                index_after = _read_index(error_dir)
                new_errors = [e for e in index_after.get("errors", [])
                              if e.get("error_id") not in seen and e.get("task_id") == task_id]
                if not task_ok and not new_errors and not repairs:
                    eid = _write_error_for_task(
                        error_dir, "creator", task_id, instr,
                        f"Phase2 判分失败: status={response.get('status')} answer={answer[:300]} judge={judge.get('detail')}",
                        arm,
                    )
                    new_errors = [{"error_id": eid, "task_id": task_id}]
                error_ids = [r.get("repair_id") or r.get("error_id") for r in repairs] or [e.get("error_id") for e in new_errors]
                snapshot = _archive_workspace(workspace, arm_dir / "task_artifacts" / task_id)
                try:
                    conn = _db_conn(cfg)
                    cur = conn.cursor()
                    cur.execute("SELECT tool_name FROM builtin_agent_tools WHERE agent_name='creator' AND is_available=1")
                    tools_after = [r["tool_name"] for r in cur.fetchall()]
                    cur.execute("SELECT COUNT(*) AS c FROM solar_evolution_lessons")
                    lessons = cur.fetchone()["c"]
                    cur.execute("SELECT COUNT(*) AS c FROM selfheal_cases WHERE status='success'")
                    selfheal_fixed = cur.fetchone()["c"]
                    cur.close(); conn.close()
                except Exception:
                    tools_after, lessons, selfheal_fixed = [], 0, 0
                tokens = _task_tokens(cfg, task_id)
                row = {
                    "arm": arm,
                    "round": round_idx,
                    "task_id": task_id,
                    "task": task["id"],
                    "category": task["category"],
                    "instruction": instr,
                    "status": response.get("status"),
                    "answer": answer[:1500],
                    "judge": judge,
                    "passed": task_ok,
                    "elapsed_s": elapsed,
                    "steps": None,
                    "tokens": tokens,
                    "error_ids": error_ids,
                    "repairs": [
                        {"error_id": r.get("error_id") or r.get("repair_id"),
                         "status": r.get("status"), "diagnosis": r.get("diagnosis"),
                         "actions": r.get("actions")}
                        for r in repairs
                    ],
                    "tools_after": tools_after,
                    "lessons_count": lessons,
                    "selfheal_fixed_total": selfheal_fixed,
                    "fault_plan": task.get("fault_plan") or {},
                    "artifacts": snapshot.get("files", {}),
                    "artifact_hashes": snapshot.get("hashes", {}),
                }
                results.append(row)
                print(f"[phase2] {arm} r{round_idx} {task['id']}: {'PASS' if task_ok else 'FAIL'} "
                      f"status={response.get('status')} elapsed={elapsed}s repairs={[r.get('status') for r in repairs]} tokens={tokens}")
                _append_results(arm_dir, results)
    finally:
        services.stop()
    return {"arm": arm, "results": results}


def _append_results(arm_dir: Path, results: List[Dict[str, Any]]) -> None:
    (arm_dir / "results.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in results) + "\n",
        encoding="utf-8",
    )


def summarize_phase2(all_results: List[Dict[str, Any]], rounds: int, meta: Dict[str, Any]) -> Dict[str, Any]:
    summary: Dict[str, Any] = {"meta": meta, "rounds": rounds, "arms": {}}
    for arm in sorted({r["arm"] for r in all_results}):
        rows = [r for r in all_results if r["arm"] == arm]
        cats = sorted({r["category"] for r in rows})
        arm_sum: Dict[str, Any] = {"overall": {}, "by_category": {}, "by_round": {}}
        passed = sum(1 for r in rows if r["passed"])
        arm_sum["overall"] = {
            "total": len(rows), "passed": passed,
            "success_rate": round(passed / len(rows), 4) if rows else 0.0,
            "ci95": _wilson(passed, len(rows)),
            "avg_elapsed_s": round(sum(r["elapsed_s"] for r in rows) / len(rows), 2) if rows else 0.0,
            "tokens": sum(int(r.get("tokens") or 0) for r in rows),
            "fault_tasks": sum(1 for r in rows if r.get("fault_plan")),
            "fault_passed": sum(1 for r in rows if r.get("fault_plan") and r["passed"]),
        }
        for c in cats:
            rr = [r for r in rows if r["category"] == c]
            p = sum(1 for r in rr if r["passed"])
            arm_sum["by_category"][c] = {
                "total": len(rr), "passed": p,
                "success_rate": round(p / len(rr), 4) if rr else 0.0,
                "ci95": _wilson(p, len(rr)),
            }
        for rnd in sorted({r["round"] for r in rows}):
            rr = [r for r in rows if r["round"] == rnd]
            p = sum(1 for r in rr if r["passed"])
            arm_sum["by_round"][str(rnd)] = {
                "total": len(rr), "passed": p,
                "success_rate": round(p / len(rr), 4) if rr else 0.0,
                "avg_elapsed_s": round(sum(r["elapsed_s"] for r in rr) / len(rr), 2) if rr else 0.0,
                "tokens": sum(int(r.get("tokens") or 0) for r in rr),
                "fault_passed": sum(1 for r in rr if r.get("fault_plan") and r["passed"]),
                "fault_tasks": sum(1 for r in rr if r.get("fault_plan")),
                "tasks_with_repairs": sum(1 for r in rr if r.get("repairs")),
                "fixed_repairs": sum(1 for r in rr for x in (r.get("repairs") or [])
                                     if x.get("status") in ("fixed", "success")),
                "unaided_passed": sum(1 for r in rr if r["passed"] and not r.get("repairs")),
                "unaided_success_rate": round(
                    sum(1 for r in rr if r["passed"] and not r.get("repairs")) / len(rr), 4
                ) if rr else 0.0,
            }
        # 学习曲线/任务量分析：按任务执行顺序切窗口，看随累计任务量的成功率/耗时变化
        block_size = max(1, int((meta or {}).get("window_size", 8) or 8))
        # rows 保持执行顺序；仅按 round 稳定排序，避免 task_id 字典序打乱真实做题顺序
        ordered = sorted(rows, key=lambda r: r["round"])
        windows = []
        for i in range(0, len(ordered), block_size):
            block = ordered[i:i + block_size]
            if not block:
                continue
            p = sum(1 for r in block if r["passed"])
            windows.append({
                "window": len(windows) + 1,
                "start": i + 1, "end": i + len(block),
                "total": len(block), "passed": p,
                "success_rate": round(p / len(block), 4),
                "avg_elapsed_s": round(sum(r["elapsed_s"] for r in block) / len(block), 2),
                "tokens": sum(int(r.get("tokens") or 0) for r in block),
                "unaided_passed": sum(1 for r in block if r["passed"] and not r.get("repairs")),
                "unaided_success_rate": round(
                    sum(1 for r in block if r["passed"] and not r.get("repairs")) / len(block), 4
                ),
            })
        rates = [w["success_rate"] for w in windows]
        round_rates = [v["success_rate"] for _, v in sorted(arm_sum["by_round"].items(), key=lambda x: int(x[0]))]
        arm_sum["learning_curve"] = {
            "window_size": block_size,
            "windows": windows,
            "window_first_last_delta_pp": round((rates[-1] - rates[0]) * 100, 1) if len(rates) >= 2 else 0.0,
            "window_range_pp": round((max(rates) - min(rates)) * 100, 1) if rates else 0.0,
            "round_first_last_delta_pp": round((round_rates[-1] - round_rates[0]) * 100, 1) if len(round_rates) >= 2 else 0.0,
        }
        gen_tools = sorted({t for r in rows for t in (r.get("tools_after") or [])
                            if t not in PHASE2_INITIAL_TOOL_NAMES})
        arm_sum["generated_or_new_tools"] = gen_tools
        summary["arms"][arm] = arm_sum
    # paired transfer gain vs react / baseline over same task ids
    def _task_key(task_id: str) -> str:
        m = re.search(r"_r\d+_(.+)_[0-9a-f]{6}$", str(task_id))
        return m.group(1) if m else str(task_id)

    def _by_arm_task(arm):
        return {_task_key(r["task_id"]): r["passed"] for r in all_results if r["arm"] == arm}
    ev = _by_arm_task("evolve")
    comparison = {}
    for other in ("react", "baseline"):
        oth = _by_arm_task(other)
        common = sorted(set(ev) & set(oth))
        if common:
            comparison[f"evolve_minus_{other}"] = {
                "n": len(common),
                "evolve_pass": sum(1 for k in common if ev[k]),
                "other_pass": sum(1 for k in common if oth[k]),
                "delta_pp": round(100 * sum((1 if ev[k] else 0) - (1 if oth[k] else 0) for k in common) / len(common), 1),
            }
    summary["comparison"] = comparison
    return summary


def write_report(run_dir: Path, summary: Dict[str, Any], all_results: List[Dict[str, Any]]) -> Path:
    lines = [
        "# SOLAR Phase 2 自建机制评测报告",
        "",
        f"- 生成时间: {datetime.now().isoformat()}",
        f"- 模型配置: `{summary['meta'].get('model')}` @ `{summary['meta'].get('base_url')}`",
        f"- 轮次: {summary['rounds']}；每模板 variants={summary['meta'].get('variants')}；任务模板见 `benchmarks/phase2/tasks.py`",
        "",
        "## 1. 总览（按实验臂）",
        "",
        "| 实验臂 | 通过/总数 | 成功率 | 95% CI (Wilson) | 平均耗时(s) | tokens | 故障任务通过 | 新工具/自愈 |",
        "|---|---:|---:|---|---:|---:|---:|---|",
    ]
    for arm, s in summary["arms"].items():
        o = s["overall"]
        ci = o.get("ci95")
        ci_s = f"{ci[0]*100:.1f}%~{ci[1]*100:.1f}%" if ci else "-"
        new_tools = ", ".join(s.get("generated_or_new_tools") or []) or "-"
        lines.append(f"| {arm} | {o['passed']}/{o['total']} | {o['success_rate']*100:.1f}% | {ci_s} | "
                     f"{o['avg_elapsed_s']} | {o['tokens']} | {o['fault_passed']}/{o['fault_tasks']} | {new_tools} |")
    lines += ["", "## 2. 按类别通过率", ""]
    cats = sorted({c for s in summary["arms"].values() for c in s["by_category"]})
    lines.append("| 类别 | " + " | ".join(summary["arms"].keys()) + " |")
    lines.append("|---|" + "---|" * len(summary["arms"]))
    for c in cats:
        row = []
        for arm, s in summary["arms"].items():
            x = s["by_category"].get(c)
            row.append(f"{x['passed']}/{x['total']} ({x['success_rate']*100:.1f}%)" if x else "-")
        lines.append(f"| {c} | " + " | ".join(row) + " |")
    if summary.get("comparison"):
        lines += ["", "## 3. 配对对比（同一任务）", ""]
        for k, v in summary["comparison"].items():
            lines.append(f"- {k}: evolve {v['evolve_pass']}/{v['n']} vs other {v['other_pass']}/{v['n']}，差 {v['delta_pp']:+.1f} pp")
    lines += ["", "## 4. 按轮次", ""]
    for arm, s in summary["arms"].items():
        rr = ", ".join(f"r{r}: {x['passed']}/{x['total']} ({x['success_rate']*100:.1f}%)"
                       for r, x in s["by_round"].items())
        lines.append(f"- {arm}: {rr}")
    lines += ["", "## 5. 学习曲线与任务量分析", ""]
    lines.append("按执行顺序每窗口统计（窗口大小 = " + str(summary["arms"][next(iter(summary["arms"]))].get("learning_curve", {}).get("window_size", 8) if summary["arms"] else 8) + " 题）：")
    lines.append("")
    for arm, s in summary["arms"].items():
        lc = s.get("learning_curve", {})
        rounds = s.get("by_round", {})
        round_txt = "; ".join(
            f"r{k}: {v['passed']}/{v['total']} ({v['success_rate']*100:.1f}%, 无修复通过 {v.get('unaided_passed','-')}/{v['total']}，"
            f"需修复任务 {v.get('tasks_with_repairs',0)}，{v.get('avg_elapsed_s','-')}s, {v.get('tokens','-')}tok)"
            for k, v in sorted(rounds.items(), key=lambda x: int(x[0]))
        )
        block_txt = " → ".join(f"W{w['window']}:{w['passed']}/{w['total']}({w['success_rate']*100:.1f}%)" for w in lc.get("windows", []))
        lines.append(f"- **{arm}** 轮次: {round_txt}")
        lines.append(f"  - 窗口序列: {block_txt}")
        lines.append(f"  - 首末窗口差: {lc.get('window_first_last_delta_pp', 0):+.1f} pp；轮次首末差: {lc.get('round_first_last_delta_pp', 0):+.1f} pp；窗口波动: {lc.get('window_range_pp', 0):.1f} pp")
    lines += ["", "## 6. 逐任务明细", "",
              "| 臂 | 轮 | 任务 | 类别 | 结果 | 耗时(s) | tokens | 判分说明 |",
              "|---|---:|---|---|---|---:|---:|---|"]
    for r in all_results:
        detail = json.dumps(r.get("judge", {}).get("detail"), ensure_ascii=False, default=str)[:160].replace("|", "/")
        lines.append(f"| {r['arm']} | {r['round']} | {r['task']} | {r['category']} | "
                     f"{'PASS' if r['passed'] else 'FAIL'} | {r['elapsed_s']} | {r.get('tokens')} | {detail} |")
    lines += ["", "## 7. 说明", "",
              "- 任务、初始工具、判分规则、每任务故障计划均由 `benchmarks/phase2/` 冻结版本生成；",
              "- 每任务清空 workspace 后只写入该任务 setup 文件；答案/期望值仅在 runner 进程判分，不放入 workspace；",
              "- 所有实验臂使用同一模型配置与同一组初始 7 工具（calculator/text_stats/sorted_words/text_transform/read_file/write_file/list_files）；",
              "- 故障任务 `fail_once` / `fail_always` 由同一故障计划对所有臂生效；",
              "- 本报告为自建内部 benchmark，不能冒充公开 leaderboard；公开 benchmark 结果另见外部报告。"]
    path = run_dir / "report.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--arms", default="vanilla,react,baseline,evolve")
    ap.add_argument("--rounds", type=int, default=1)
    ap.add_argument("--variants", type=int, default=2)
    ap.add_argument("--only", default="")
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--repair-wait", type=float, default=120.0)
    ap.add_argument("--task-timeout", type=float, default=240.0)
    ap.add_argument("--provider", default=os.environ.get("LLM_PROVIDER", "openai"))
    ap.add_argument("--base-url", default=os.environ.get("OPENAI_BASE_URL", "http://127.0.0.1:11434/v1"))
    ap.add_argument("--api-key", default=os.environ.get("OPENAI_API_KEY", "ollama"))
    ap.add_argument("--model", default=os.environ.get("OPENAI_MODEL", "qwen2.5:7b"))
    ap.add_argument("--temperature", type=float, default=0.0)
    ap.add_argument("--max-tokens", type=int, default=1200)
    ap.add_argument("--window-size", type=int, default=8)
    ap.add_argument("--plan-graph", action="store_true",
                    help="保留兼容参数：计划图已是默认主线")
    ap.add_argument("--legacy", action="store_true",
                    help="切回旧状态机支线（SOLAR 两臂）用于对比；不改变模型/任务/判分")
    args = ap.parse_args()
    _configure_model_env(args)
    os.environ["SOLAR_PLAN_GRAPH_ENABLED"] = "0" if args.legacy else "1"
    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    only = [x.strip() for x in args.only.split(",") if x.strip()] or None
    run_id = args.run_id or datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir = ROOT / "evolution_runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    all_results: List[Dict[str, Any]] = []
    gen_dir = ROOT / "shared" / "tools" / "generated"
    gen_backup = run_dir / ".generated_backup"
    if gen_backup.exists():
        shutil.rmtree(gen_backup, ignore_errors=True)
    if gen_dir.exists():
        shutil.copytree(gen_dir, gen_backup)
    try:
        for arm in arms:
            if arm in ("vanilla", "react"):
                r = run_light_arm_phase2(arm, args.rounds, run_dir, only, args.variants, args)
            else:
                r = run_solar_arm_phase2(arm, args.rounds, run_dir, only, args.variants, args)
            all_results.extend(r["results"])
    finally:
        if gen_backup.exists():
            try:
                if gen_dir.exists():
                    shutil.rmtree(gen_dir)
                shutil.copytree(gen_backup, gen_dir)
                shutil.rmtree(gen_backup, ignore_errors=True)
            except Exception as e:
                print(f"[phase2] restore generated tools failed: {e}")
        meta = {
            "model": args.model, "provider": args.provider, "base_url": args.base_url,
            "temperature": args.temperature, "max_tokens": args.max_tokens,
            "variants": args.variants, "arms": arms, "only": only,
            "window_size": args.window_size,
            "plan_graph": not bool(getattr(args, "legacy", False)),
            "python": sys.version, "run_id": run_id, "generated_at": datetime.now().isoformat(),
        }
        summary = summarize_phase2(all_results, args.rounds, meta)
        (run_dir / "results.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in all_results) + "\n",
            encoding="utf-8",
        )
        (run_dir / "results.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        report = write_report(run_dir, summary, all_results)
        print(f"[phase2] report: {report}")
        print(json.dumps(summary.get("arms", {}), ensure_ascii=False, indent=2)[:2500])


if __name__ == "__main__":
    main()
