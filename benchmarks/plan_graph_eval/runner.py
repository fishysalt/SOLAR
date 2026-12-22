"""Plan-graph benchmark runner: composite-error + parallel tasks.

Arms:
- vanilla        : pure LLM, no tools
- react          : single-agent ReAct with the same 8 tools
- solar_legacy   : SOLAR Full + Engineer self-heal, old state machine (plan graph OFF)
- solar_plan     : SOLAR Full + Engineer self-heal, plan graph mainline (plan graph ON)

For SOLAR arms consumption is collected from agent_task_metrics:
tokens, llm_calls, tool_calls, repair_count, state_calls, elapsed.

Run:
  python -m benchmarks.plan_graph_eval.runner --arms vanilla,react,solar_legacy,solar_plan \
    --rounds 1 --variants 1 --provider deepseek --model deepseek-chat \
    --base-url https://api.deepseek.com --run-id pg_pilot
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.phase2.runner import (
    _configure_model_env, _write_fault_plan, _archive_workspace,
)
from benchmarks.plan_graph_eval.tasks import (
    make_tasks, prepare_task_workspace, render_instruction, judge_task,
)
from benchmarks.plan_graph_eval.tools import install_eval_tools
from benchmarks.plan_graph_eval.baselines import run_vanilla, run_react
from evolution.runner import (
    ServiceManager, _assert_no_paid_tools, _call_creator, _db_conn, _reset_db,
)


def _wilson(passed: int, total: int, z: float = 1.96) -> Optional[List[float]]:
    if total <= 0:
        return None
    p = passed / total
    denom = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(max(0.0, p * (1 - p) / total + z * z / (4 * total * total))) / denom
    return [round(max(0.0, center - half), 4), round(min(1.0, center + half), 4)]


def _task_consumption(cfg: Dict[str, Any], task_id: str) -> Dict[str, int]:
    out = {"tokens": 0, "llm_calls": 0, "tool_calls": 0, "repair_count": 0, "state_calls": 0}
    try:
        conn = _db_conn(cfg)
        try:
            cur = conn.cursor()
            cur.execute(
                """SELECT COALESCE(SUM(total_tokens),0) AS tokens,
                          COALESCE(SUM(llm_calls),0) AS llm_calls,
                          COALESCE(SUM(tool_calls),0) AS tool_calls,
                          COALESCE(SUM(repair_count),0) AS repair_count,
                          COALESCE(SUM(state_calls),0) AS state_calls
                   FROM agent_task_metrics
                   WHERE task_id=%s OR parent_task_id=%s""",
                (task_id, task_id),
            )
            row = cur.fetchone() or {}
            cur.close()
            for k in out:
                out[k] = int(row.get(k) or 0)
            return out
        finally:
            conn.close()
    except Exception:
        return out


def _plan_runs_count(cfg: Dict[str, Any], task_id: str) -> int:
    try:
        conn = _db_conn(cfg)
        try:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) AS c FROM agent_plan_runs WHERE root_task_id=%s", (task_id,))
            row = cur.fetchone() or {}
            cur.close()
            return int(row.get("c") or 0)
        finally:
            conn.close()
    except Exception:
        return 0


def _append_jsonl(path: Path, row: Dict[str, Any]) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")


def _run_light_arm(arm: str, args, only: Optional[List[str]], run_dir: Path) -> Dict[str, Any]:
    arm_dir = run_dir / arm
    workspace = arm_dir / "workspace"
    fault_file = arm_dir / "fault_plan.json"
    arm_dir.mkdir(parents=True, exist_ok=True)
    os.environ["SOLAR_TOOL_WORKSPACE"] = str(workspace)
    os.environ["SOLAR_PHASE2_FAULT_FILE"] = str(fault_file)
    results: List[Dict[str, Any]] = []
    for round_idx in range(1, args.rounds + 1):
        tasks = make_tasks(workspace, round_idx, args.variants, only=only)
        for task in tasks:
            instr = render_instruction(task)
            task_id = f"pg_{arm}_r{round_idx}_{task['id']}_{uuid.uuid4().hex[:6]}"
            prepare_task_workspace(workspace, task)
            _write_fault_plan(fault_file, task_id, task.get("fault_plan"))
            t0 = time.time()
            try:
                resp = run_vanilla(instr) if arm == "vanilla" else run_react(instr)
            except Exception as e:
                resp = {"status": "error", "error": f"{type(e).__name__}: {e}",
                        "usage": {"total_tokens": 0}, "steps": 0, "llm_calls": 0}
            elapsed = round(time.time() - t0, 2)
            answer = str(resp.get("message") or resp.get("error") or "")
            judge = judge_task(task, answer, workspace)
            passed = bool(judge.get("ok")) and resp.get("status") == "success"
            snapshot = _archive_workspace(workspace, arm_dir / "task_artifacts" / task_id)
            tokens = int((resp.get("usage") or {}).get("total_tokens", 0) or 0)
            row = {
                "arm": arm, "round": round_idx, "task_id": task_id,
                "task": task["id"], "category": task["category"],
                "instruction": instr, "status": resp.get("status"),
                "answer": answer[:1500], "judge": judge, "passed": passed,
                "elapsed_s": elapsed, "steps": resp.get("steps"),
                "tokens": tokens, "llm_calls": int(resp.get("llm_calls", resp.get("steps", 0)) or 0),
                "tool_calls": int(resp.get("tool_calls", 0) or 0),
                "repair_count": 0, "state_calls": 0,
                "fault_plan": task.get("fault_plan") or {},
                "artifacts": snapshot.get("files", {}),
                "artifact_hashes": snapshot.get("hashes", {}),
            }
            results.append(row)
            _append_jsonl(arm_dir / "results.jsonl", row)
            print(f"[pg_eval] {arm} r{round_idx} {task['id']}: {'PASS' if passed else 'FAIL'} "
                  f"elapsed={elapsed}s tokens={tokens} llm_calls={row['llm_calls']}")
    return {"arm": arm, "results": results}


def _run_solar_arm(arm: str, args, only: Optional[List[str]], run_dir: Path) -> Dict[str, Any]:
    db_name = f"solar_pg_{arm}"
    arm_dir = run_dir / arm
    workspace = arm_dir / "workspace"
    error_dir = arm_dir / "errors"
    log_dir = arm_dir / "logs"
    fault_file = arm_dir / "fault_plan.json"
    if arm_dir.exists():
        shutil.rmtree(arm_dir, ignore_errors=True)
    arm_dir.mkdir(parents=True, exist_ok=True)
    cfg = _reset_db(db_name)
    install_eval_tools(cfg)
    gen_dir = ROOT / "shared" / "tools" / "generated"
    if gen_dir.exists():
        for p in gen_dir.glob("*.py"):
            if p.stem != "__init__":
                try:
                    p.unlink()
                except Exception:
                    pass
    plan_enabled = "1" if arm == "solar_plan" else "0"
    env = os.environ.copy()
    env.update({
        "SOLAR_MYSQL_DB": db_name,
        "SOLAR_ERROR_DIR": str(error_dir),
        "SOLAR_TOOL_WORKSPACE": str(workspace),
        "SOLAR_PHASE2_FAULT_FILE": str(fault_file),
        "SOLAR_EVOLUTION_ENABLED": "1",
        "SOLAR_DISABLE_AUTO_REPAIR": "0",
        "SOLAR_DISABLE_SELFHEAL": "0",
        "SOLAR_PLAN_GRAPH_ENABLED": plan_enabled,
        "SOLAR_PLAN_GRAPH_PERSIST": "1",
        "SOLAR_PLAN_REPAIR_ENABLED": "1",
        "SOLAR_DISABLE_MCP_BROKER": "1",
        "SOLAR_DISABLE_ENGINEER_MCP": "1",
        "SOLAR_DISABLE_JUDGE_SCORING": "1",
        "SOLAR_DISABLE_JUDGE_WORKER": "1",
        "SOLAR_JUDGE_AUTO_RESTART": "0",
        "SOLAR_SELFHEAL_LIVE_CODE_PATCH": "0",
        "SOLAR_AWAITING_CONFIRMATION_TIMEOUT": "0",
        "SOLAR_DISABLE_REDIS": "1",
        "LANGFUSE_TRACING_ENABLED": "false",
        "LANGFUSE_ENABLED": "false",
        "PYTHONUNBUFFERED": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
    })
    services = ServiceManager(env, log_dir)
    results: List[Dict[str, Any]] = []
    try:
        services.start()
        _assert_no_paid_tools(cfg)
        for round_idx in range(1, args.rounds + 1):
            tasks = make_tasks(workspace, round_idx, args.variants, only=only)
            for task in tasks:
                instr = render_instruction(task)
                task_id = f"pg_{arm}_r{round_idx}_{task['id']}_{uuid.uuid4().hex[:6]}"
                prepare_task_workspace(workspace, task)
                _write_fault_plan(fault_file, task_id, task.get("fault_plan"))
                t0 = time.time()
                try:
                    response = _call_creator(instr, task_id, f"bench_{arm}", timeout=args.task_timeout)
                except Exception as e:
                    response = {"status": "error", "error": f"{type(e).__name__}: {e}"}
                elapsed = round(time.time() - t0, 2)
                answer = str(response.get("message") or response.get("error") or "")
                judge = judge_task(task, answer, workspace)
                passed = bool(judge.get("ok")) and response.get("status") == "success"
                snapshot = _archive_workspace(workspace, arm_dir / "task_artifacts" / task_id)
                consumption = _task_consumption(cfg, task_id)
                row = {
                    "arm": arm, "round": round_idx, "task_id": task_id,
                    "task": task["id"], "category": task["category"],
                    "instruction": instr, "status": response.get("status"),
                    "answer": answer[:1500], "judge": judge, "passed": passed,
                    "elapsed_s": elapsed, "steps": None,
                    "tokens": consumption["tokens"],
                    "llm_calls": consumption["llm_calls"],
                    "tool_calls": consumption["tool_calls"],
                    "repair_count": consumption["repair_count"],
                    "state_calls": consumption["state_calls"],
                    "plan_runs": _plan_runs_count(cfg, task_id),
                    "fault_plan": task.get("fault_plan") or {},
                    "artifacts": snapshot.get("files", {}),
                    "artifact_hashes": snapshot.get("hashes", {}),
                }
                results.append(row)
                _append_jsonl(arm_dir / "results.jsonl", row)
                print(f"[pg_eval] {arm} r{round_idx} {task['id']}: {'PASS' if passed else 'FAIL'} "
                      f"elapsed={elapsed}s tokens={row['tokens']} llm_calls={row['llm_calls']} "
                      f"tool_calls={row['tool_calls']} repairs={row['repair_count']}")
    finally:
        services.stop()
    return {"arm": arm, "results": results}


def summarize(all_results: List[Dict[str, Any]], rounds: int, meta: Dict[str, Any]) -> Dict[str, Any]:
    summary: Dict[str, Any] = {"meta": meta, "rounds": rounds, "arms": {}, "comparisons": {}}
    for arm in sorted({r["arm"] for r in all_results}):
        rows = [r for r in all_results if r["arm"] == arm]
        passed = sum(1 for r in rows if r["passed"])
        total = len(rows)
        cats: Dict[str, Any] = {}
        for cat in sorted({r["category"] for r in rows}):
            cr = [r for r in rows if r["category"] == cat]
            c_pass = sum(1 for r in cr if r["passed"])
            cats[cat] = {
                "passed": c_pass, "total": len(cr),
                "success_rate": round(c_pass / len(cr), 4) if cr else 0,
                "ci95": _wilson(c_pass, len(cr)),
                "avg_elapsed_s": round(sum(r["elapsed_s"] for r in cr) / len(cr), 2) if cr else 0,
                "avg_tokens": round(sum(r["tokens"] for r in cr) / len(cr), 1) if cr else 0,
                "avg_llm_calls": round(sum(r.get("llm_calls", 0) for r in cr) / len(cr), 2) if cr else 0,
                "avg_tool_calls": round(sum(r.get("tool_calls", 0) for r in cr) / len(cr), 2) if cr else 0,
                "avg_repair_count": round(sum(r.get("repair_count", 0) for r in cr) / len(cr), 2) if cr else 0,
            }
        by_round: Dict[str, Any] = {}
        for rnd in sorted({r["round"] for r in rows}):
            rr = [r for r in rows if r["round"] == rnd]
            rp = sum(1 for r in rr if r["passed"])
            by_round[str(rnd)] = {
                "passed": rp, "total": len(rr),
                "success_rate": round(rp / len(rr), 4) if rr else 0,
                "avg_elapsed_s": round(sum(r["elapsed_s"] for r in rr) / len(rr), 2) if rr else 0,
                "tokens": sum(r["tokens"] for r in rr),
                "llm_calls": sum(r.get("llm_calls", 0) for r in rr),
            }
        summary["arms"][arm] = {
            "passed": passed, "total": total,
            "success_rate": round(passed / total, 4) if total else 0,
            "ci95": _wilson(passed, total),
            "avg_elapsed_s": round(sum(r["elapsed_s"] for r in rows) / total, 2) if total else 0,
            "total_tokens": sum(r["tokens"] for r in rows),
            "avg_tokens": round(sum(r["tokens"] for r in rows) / total, 1) if total else 0,
            "total_llm_calls": sum(r.get("llm_calls", 0) for r in rows),
            "avg_llm_calls": round(sum(r.get("llm_calls", 0) for r in rows) / total, 2) if total else 0,
            "avg_tool_calls": round(sum(r.get("tool_calls", 0) for r in rows) / total, 2) if total else 0,
            "avg_repair_count": round(sum(r.get("repair_count", 0) for r in rows) / total, 2) if total else 0,
            "tokens_per_success": round(sum(r["tokens"] for r in rows) / passed, 1) if passed else None,
            "llm_calls_per_success": round(sum(r.get("llm_calls", 0) for r in rows) / passed, 2) if passed else None,
            "elapsed_per_success": round(sum(r["elapsed_s"] for r in rows) / passed, 2) if passed else None,
            "by_category": cats, "by_round": by_round,
        }
    # Plan-vs-legacy / plan-vs-baselines comparisons
    plan = summary["arms"].get("solar_plan")
    if plan:
        for other in ("solar_legacy", "react", "vanilla"):
            o = summary["arms"].get(other)
            if not o:
                continue
            def _pct(a, b):
                if not b:
                    return None
                return round((a - b) / b * 100, 1)
            summary["comparisons"][f"solar_plan_minus_{other}"] = {
                "success_pp": round((plan["success_rate"] - o["success_rate"]) * 100, 1),
                "elapsed_pct": _pct(plan["avg_elapsed_s"], o["avg_elapsed_s"]),
                "tokens_pct": _pct(plan["avg_tokens"], o["avg_tokens"]),
                "llm_calls_pct": _pct(plan["avg_llm_calls"], o["avg_llm_calls"]),
            }
    return summary


def write_report(run_dir: Path, summary: Dict[str, Any], all_results: List[Dict[str, Any]]) -> Path:
    lines = ["# Plan Graph Benchmark Report（复合错误 + 并行任务）", ""]
    meta = summary.get("meta", {})
    lines.append(f"- run_id: `{meta.get('run_id')}`")
    lines.append(f"- model: `{meta.get('provider')}/{meta.get('model')}` temperature={meta.get('temperature')}")
    lines.append(f"- rounds: {meta.get('rounds')}；variants: {meta.get('variants')}")
    lines.append("")
    lines.append("## 1. 总览（含消耗）")
    lines.append("")
    lines.append("| 实验臂 | 通过/总数 | 成功率 | 95% CI (Wilson) | 平均耗时(s) | 平均 tokens | 平均 LLM 调用 | 平均工具调用 | 平均修复 | tokens/成功 | LLM调用/成功 |")
    lines.append("|---|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|")
    for arm, o in summary.get("arms", {}).items():
        lines.append(
            f"| {arm} | {o['passed']}/{o['total']} | {o['success_rate']*100:.1f}% | "
            f"{o.get('ci95')} | {o['avg_elapsed_s']} | {o['avg_tokens']} | {o['avg_llm_calls']} | "
            f"{o['avg_tool_calls']} | {o['avg_repair_count']} | {o.get('tokens_per_success')} | "
            f"{o.get('llm_calls_per_success')} |"
        )
    lines.append("")
    if summary.get("comparisons"):
        lines.append("## 2. 对比（solar_plan 相对其他臂）")
        lines.append("")
        lines.append("| 对比 | 成功率差(pp) | 耗时变化 | tokens 变化 | LLM 调用变化 |")
        lines.append("|---|---:|---:|---:|---:|")
        for name, c in summary["comparisons"].items():
            lines.append(f"| {name} | {c.get('success_pp')} | {c.get('elapsed_pct')}% | {c.get('tokens_pct')}% | {c.get('llm_calls_pct')}% |")
        lines.append("")
    lines.append("## 3. 分类别")
    lines.append("")
    for arm, o in summary.get("arms", {}).items():
        lines.append(f"### {arm}")
        lines.append("")
        lines.append("| 类别 | 通过/总数 | 成功率 | 平均耗时(s) | 平均 tokens | 平均 LLM 调用 | 平均工具调用 | 平均修复 |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|")
        for cat, c in o.get("by_category", {}).items():
            lines.append(f"| {cat} | {c['passed']}/{c['total']} | {c['success_rate']*100:.1f}% | "
                         f"{c['avg_elapsed_s']} | {c['avg_tokens']} | {c['avg_llm_calls']} | "
                         f"{c['avg_tool_calls']} | {c['avg_repair_count']} |")
        lines.append("")
    lines.append("## 4. 逐题结果")
    lines.append("")
    lines.append("| 臂 | 轮 | 任务 | 类别 | 结果 | 耗时(s) | tokens | LLM调用 | 工具调用 | 修复 | 判分说明 |")
    lines.append("|---|---:|---|---|---|---:|---:|---:|---:|---:|---|")
    for r in all_results:
        detail = json.dumps(r.get("judge", {}).get("detail"), ensure_ascii=False, default=str)[:160].replace("|", "/")
        lines.append(f"| {r['arm']} | {r['round']} | {r['task']} | {r['category']} | "
                     f"{'PASS' if r['passed'] else 'FAIL'} | {r['elapsed_s']} | {r['tokens']} | "
                     f"{r.get('llm_calls',0)} | {r.get('tool_calls',0)} | {r.get('repair_count',0)} | {detail} |")
    report_path = run_dir / "report.md"
    report_path.write_text("\n".join(lines), encoding="utf-8")
    return report_path


from benchmarks.plan_graph_eval.reporting import summarize, write_report  # enhanced report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--arms", default="vanilla,react,solar_legacy,solar_plan")
    ap.add_argument("--rounds", type=int, default=1)
    ap.add_argument("--variants", type=int, default=1)
    ap.add_argument("--only", default="")
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--provider", default=os.environ.get("LLM_PROVIDER", "deepseek"))
    ap.add_argument("--base-url", default=os.environ.get("OPENAI_BASE_URL", "https://api.deepseek.com"))
    ap.add_argument("--api-key", default=os.environ.get("OPENAI_API_KEY", ""))
    ap.add_argument("--model", default=os.environ.get("OPENAI_MODEL", "deepseek-chat"))
    ap.add_argument("--temperature", type=float, default=0.0)
    ap.add_argument("--max-tokens", type=int, default=1200)
    ap.add_argument("--task-timeout", type=float, default=300.0)
    args = ap.parse_args()
    _configure_model_env(args)
    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    only = [x.strip() for x in args.only.split(",") if x.strip()] or None
    run_id = args.run_id or datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir = ROOT / "evolution_runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    gen_dir = ROOT / "shared" / "tools" / "generated"
    gen_backup = run_dir / ".generated_backup"
    if gen_backup.exists():
        shutil.rmtree(gen_backup, ignore_errors=True)
    if gen_dir.exists():
        shutil.copytree(gen_dir, gen_backup)
    all_results: List[Dict[str, Any]] = []
    try:
        for arm in arms:
            if arm in ("vanilla", "react"):
                r = _run_light_arm(arm, args, only, run_dir)
            elif arm in ("solar_legacy", "solar_plan"):
                r = _run_solar_arm(arm, args, only, run_dir)
            else:
                raise SystemExit(f"unknown arm: {arm}")
            all_results.extend(r["results"])
    finally:
        if gen_backup.exists():
            try:
                if gen_dir.exists():
                    shutil.rmtree(gen_dir)
                shutil.copytree(gen_backup, gen_dir)
                shutil.rmtree(gen_backup, ignore_errors=True)
            except Exception as e:
                print(f"[pg_eval] restore generated tools failed: {e}")
        meta = {
            "provider": args.provider, "model": args.model, "base_url": args.base_url,
            "temperature": args.temperature, "rounds": args.rounds, "variants": args.variants,
            "arms": arms, "only": only, "run_id": run_id,
            "generated_at": datetime.now().isoformat(),
        }
        summary = summarize(all_results, args.rounds, meta)
        (run_dir / "results.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in all_results) + "\n",
            encoding="utf-8",
        )
        (run_dir / "results.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        report = write_report(run_dir, summary, all_results)
        print(f"[pg_eval] report: {report}")
        print(json.dumps(summary.get("arms", {}), ensure_ascii=False, indent=2)[:3500])


if __name__ == "__main__":
    main()
