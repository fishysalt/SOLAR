"""Summary and Markdown report generation for the plan-graph benchmark."""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional


def _wilson(passed: int, total: int, z: float = 1.96) -> Optional[List[float]]:
    if total <= 0:
        return None
    p = passed / total
    denom = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(max(0.0, p * (1 - p) / total + z * z / (4 * total * total))) / denom
    return [round(max(0.0, center - half), 4), round(min(1.0, center + half), 4)]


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
                "ci95": _wilson(rp, len(rr)),
                "avg_elapsed_s": round(sum(r["elapsed_s"] for r in rr) / len(rr), 2) if rr else 0,
                "avg_tokens": round(sum(r["tokens"] for r in rr) / len(rr), 1) if rr else 0,
                "avg_llm_calls": round(sum(r.get("llm_calls", 0) for r in rr) / len(rr), 2) if rr else 0,
                "tokens": sum(r["tokens"] for r in rr),
                "llm_calls": sum(r.get("llm_calls", 0) for r in rr),
            }
        summary["arms"][arm] = {
            "passed": passed, "total": total,
            "success_rate": round(passed / total, 4) if total else 0,
            "ci95": _wilson(passed, total),
            "total_elapsed_s": round(sum(r["elapsed_s"] for r in rows), 2),
            "avg_elapsed_s": round(sum(r["elapsed_s"] for r in rows) / total, 2) if total else 0,
            "total_tokens": sum(r["tokens"] for r in rows),
            "avg_tokens": round(sum(r["tokens"] for r in rows) / total, 1) if total else 0,
            "total_llm_calls": sum(r.get("llm_calls", 0) for r in rows),
            "avg_llm_calls": round(sum(r.get("llm_calls", 0) for r in rows) / total, 2) if total else 0,
            "total_tool_calls": sum(r.get("tool_calls", 0) for r in rows),
            "avg_tool_calls": round(sum(r.get("tool_calls", 0) for r in rows) / total, 2) if total else 0,
            "avg_repair_count": round(sum(r.get("repair_count", 0) for r in rows) / total, 2) if total else 0,
            "tokens_per_success": round(sum(r["tokens"] for r in rows) / passed, 1) if passed else None,
            "llm_calls_per_success": round(sum(r.get("llm_calls", 0) for r in rows) / passed, 2) if passed else None,
            "elapsed_per_success": round(sum(r["elapsed_s"] for r in rows) / passed, 2) if passed else None,
            "by_category": cats, "by_round": by_round,
        }
    plan = summary["arms"].get("solar_plan")
    if plan:
        plan_rows = [r for r in all_results if r["arm"] == "solar_plan"]
        by_key = {(r["round"], r["task"]): r for r in plan_rows}
        for other in ("solar_legacy", "react", "vanilla"):
            o = summary["arms"].get(other)
            if not o:
                continue

            def _pct(a: float, b: float) -> Optional[float]:
                if not b:
                    return None
                return round((a - b) / b * 100, 1)

            other_rows = {(r["round"], r["task"]): r for r in all_results if r["arm"] == other}
            common = sorted(set(by_key) & set(other_rows))
            pp = sum(1 for k in common if by_key[k]["passed"])
            op = sum(1 for k in common if other_rows[k]["passed"])
            paired = {
                "n": len(common),
                "plan_pass": pp, "other_pass": op,
                "both_pass": sum(1 for k in common if by_key[k]["passed"] and other_rows[k]["passed"]),
                "plan_only_pass": sum(1 for k in common if by_key[k]["passed"] and not other_rows[k]["passed"]),
                "other_only_pass": sum(1 for k in common if not by_key[k]["passed"] and other_rows[k]["passed"]),
                "both_fail": sum(1 for k in common if not by_key[k]["passed"] and not other_rows[k]["passed"]),
                "delta_pp": round((pp - op) / max(1, len(common)) * 100, 1),
                "avg_tokens_plan": round(sum(by_key[k]["tokens"] for k in common) / max(1, len(common)), 1),
                "avg_tokens_other": round(sum(other_rows[k]["tokens"] for k in common) / max(1, len(common)), 1),
                "avg_elapsed_plan": round(sum(by_key[k]["elapsed_s"] for k in common) / max(1, len(common)), 2),
                "avg_elapsed_other": round(sum(other_rows[k]["elapsed_s"] for k in common) / max(1, len(common)), 2),
                "avg_llm_calls_plan": round(sum(by_key[k].get("llm_calls", 0) for k in common) / max(1, len(common)), 2),
                "avg_llm_calls_other": round(sum(other_rows[k].get("llm_calls", 0) for k in common) / max(1, len(common)), 2),
            }
            cat_comp: Dict[str, Any] = {}
            for cat in sorted({r["category"] for r in plan_rows}):
                pc = [r for r in plan_rows if r["category"] == cat]
                oc = [r for r in all_results if r["arm"] == other and r["category"] == cat]
                if not pc or not oc:
                    continue
                ps = sum(1 for r in pc if r["passed"]) / len(pc)
                os_ = sum(1 for r in oc if r["passed"]) / len(oc)
                cat_comp[cat] = {
                    "plan_success_rate": round(ps, 4), "other_success_rate": round(os_, 4),
                    "success_pp": round((ps - os_) * 100, 1),
                    "elapsed_pct": _pct(sum(r["elapsed_s"] for r in pc) / len(pc),
                                        sum(r["elapsed_s"] for r in oc) / len(oc)),
                    "tokens_pct": _pct(sum(r["tokens"] for r in pc) / len(pc),
                                       sum(r["tokens"] for r in oc) / len(oc)),
                    "llm_calls_pct": _pct(sum(r.get("llm_calls", 0) for r in pc) / len(pc),
                                          sum(r.get("llm_calls", 0) for r in oc) / len(oc)),
                }
            round_comp: Dict[str, Any] = {}
            for rnd in sorted({r["round"] for r in plan_rows}):
                pr = [r for r in plan_rows if r["round"] == rnd]
                orr = [r for r in all_results if r["arm"] == other and r["round"] == rnd]
                if not pr or not orr:
                    continue
                ps = sum(1 for r in pr if r["passed"]) / len(pr)
                os_ = sum(1 for r in orr if r["passed"]) / len(orr)
                round_comp[str(rnd)] = {
                    "plan_success_rate": round(ps, 4), "other_success_rate": round(os_, 4),
                    "success_pp": round((ps - os_) * 100, 1),
                    "elapsed_pct": _pct(sum(r["elapsed_s"] for r in pr) / len(pr),
                                        sum(r["elapsed_s"] for r in orr) / len(orr)),
                    "tokens_pct": _pct(sum(r["tokens"] for r in pr) / len(pr),
                                       sum(r["tokens"] for r in orr) / len(orr)),
                    "llm_calls_pct": _pct(sum(r.get("llm_calls", 0) for r in pr) / len(pr),
                                          sum(r.get("llm_calls", 0) for r in orr) / len(orr)),
                }
            summary["comparisons"][f"solar_plan_minus_{other}"] = {
                "success_pp": round((plan["success_rate"] - o["success_rate"]) * 100, 1),
                "elapsed_pct": _pct(plan["avg_elapsed_s"], o["avg_elapsed_s"]),
                "tokens_pct": _pct(plan["avg_tokens"], o["avg_tokens"]),
                "llm_calls_pct": _pct(plan["avg_llm_calls"], o["avg_llm_calls"]),
                "tool_calls_pct": _pct(plan["avg_tool_calls"], o["avg_tool_calls"]),
                "paired": paired, "by_category": cat_comp, "by_round": round_comp,
            }
    return summary


def write_report(run_dir: Path, summary: Dict[str, Any], all_results: List[Dict[str, Any]]) -> Path:
    lines = ["# Plan Graph Benchmark Report（复合错误 + 并行任务）", ""]
    meta = summary.get("meta", {})
    lines.append(f"- run_id: `{meta.get('run_id')}`")
    lines.append(f"- model: `{meta.get('provider')}/{meta.get('model')}` temperature={meta.get('temperature')}")
    lines.append(f"- rounds: {meta.get('rounds')}；variants: {meta.get('variants')}；arms: {meta.get('arms')}")
    lines.append("")
    lines.append("## 0. 实验设计")
    lines.append("")
    lines.append("- `vanilla`：纯 LLM，无工具、无 ReAct。")
    lines.append("- `react`：单 Agent ReAct，8 个初始工具（Phase2 7 工具 + `slow_echo`），无自愈/经验。")
    lines.append("- `solar_legacy`：SOLAR Full（自愈+经验），`SOLAR_PLAN_GRAPH_ENABLED=0`（改动前旧状态机支线）。")
    lines.append("- `solar_plan`：SOLAR Full（自愈+经验），`SOLAR_PLAN_GRAPH_ENABLED=1`（改动后计划图主线）。")
    lines.append("- `composite_error`（4 模板）：双重瞬时故障、瞬时+冲突、瞬时+非法 JSON、瞬时+缺少 `file_checksum` 能力缺口。")
    lines.append("- `parallel_task`（3 模板）：3/4 个独立 `slow_echo` 或 2 个 `slow_echo`+calculator 并行后拼接写入。")
    lines.append("- 消耗口径：tokens / LLM 调用次数 / 工具调用次数 / 平均耗时（SOLAR 从 `agent_task_metrics` 汇总，轻量臂从响应 usage 与步数记录）。")
    lines.append("")
    lines.append("## 1. 总览（含消耗）")
    lines.append("")
    lines.append("| 实验臂 | 通过/总数 | 成功率 | 95% CI (Wilson) | 总耗时(s) | 平均耗时(s) | 总 tokens | 平均 tokens | 总 LLM 调用 | 平均 LLM 调用 | 总工具调用 | 平均修复 |")
    lines.append("|---|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for arm, o in summary.get("arms", {}).items():
        lines.append(
            f"| {arm} | {o['passed']}/{o['total']} | {o['success_rate']*100:.1f}% | {o.get('ci95')} | "
            f"{o.get('total_elapsed_s')} | {o['avg_elapsed_s']} | {o['total_tokens']} | {o['avg_tokens']} | "
            f"{o['total_llm_calls']} | {o['avg_llm_calls']} | {o['total_tool_calls']} | {o['avg_repair_count']} |"
        )
    lines.append("")
    lines.append("| 实验臂 | tokens/成功 | LLM调用/成功 | 耗时/成功(s) |")
    lines.append("|---|---:|---:|---:|")
    for arm, o in summary.get("arms", {}).items():
        lines.append(f"| {arm} | {o.get('tokens_per_success')} | {o.get('llm_calls_per_success')} | {o.get('elapsed_per_success')} |")
    lines.append("")
    if summary.get("comparisons"):
        lines.append("## 2. 对比：solar_plan 相对其他臂")
        lines.append("")
        lines.append("| 对比 | 成功率差(pp) | 平均耗时变化 | 平均 tokens 变化 | 平均 LLM 调用变化 | 工具调用变化 |")
        lines.append("|---|---:|---:|---:|---:|---:|")
        for name, c in summary["comparisons"].items():
            lines.append(f"| {name} | {c.get('success_pp')} | {c.get('elapsed_pct')}% | {c.get('tokens_pct')}% | {c.get('llm_calls_pct')}% | {c.get('tool_calls_pct')}% |")
        lines.append("")
        lines.append("### 2.1 配对对比（同轮次、同任务）")
        lines.append("")
        lines.append("| 对比 | n | plan 通过 | 对方通过 | 双方都过 | 仅 plan 过 | 仅对方过 | 双方都挂 | 配对成功率差(pp) | plan avg tokens | 对方 avg tokens | plan avg 耗时 | 对方 avg 耗时 | plan avg LLM | 对方 avg LLM |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for name, c in summary["comparisons"].items():
            p = c.get("paired", {})
            lines.append(
                f"| {name} | {p.get('n')} | {p.get('plan_pass')} | {p.get('other_pass')} | "
                f"{p.get('both_pass')} | {p.get('plan_only_pass')} | {p.get('other_only_pass')} | {p.get('both_fail')} | "
                f"{p.get('delta_pp')} | {p.get('avg_tokens_plan')} | {p.get('avg_tokens_other')} | "
                f"{p.get('avg_elapsed_plan')} | {p.get('avg_elapsed_other')} | {p.get('avg_llm_calls_plan')} | {p.get('avg_llm_calls_other')} |"
            )
        lines.append("")
        lines.append("### 2.2 分类别对比（plan vs legacy / react）")
        lines.append("")
        lines.append("| 对比 | 类别 | plan 成功率 | 对方成功率 | 成功率差(pp) | 耗时变化 | tokens 变化 | LLM 调用变化 |")
        lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
        for name, c in summary["comparisons"].items():
            for cat, cc in c.get("by_category", {}).items():
                lines.append(f"| {name} | {cat} | {cc['plan_success_rate']*100:.1f}% | {cc['other_success_rate']*100:.1f}% | "
                             f"{cc['success_pp']} | {cc['elapsed_pct']}% | {cc['tokens_pct']}% | {cc['llm_calls_pct']}% |")
        lines.append("")
        lines.append("### 2.3 分轮次对比（plan vs legacy / react）")
        lines.append("")
        lines.append("| 对比 | 轮 | plan 成功率 | 对方成功率 | 成功率差(pp) | 耗时变化 | tokens 变化 | LLM 调用变化 |")
        lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
        for name, c in summary["comparisons"].items():
            for rnd, cc in c.get("by_round", {}).items():
                lines.append(f"| {name} | R{rnd} | {cc['plan_success_rate']*100:.1f}% | {cc['other_success_rate']*100:.1f}% | "
                             f"{cc['success_pp']} | {cc['elapsed_pct']}% | {cc['tokens_pct']}% | {cc['llm_calls_pct']}% |")
        lines.append("")
    lines.append("## 3. 分类别（各臂明细）")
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
    lines.append("### 分轮次（各臂学习/复用趋势）")
    lines.append("")
    lines.append("| 臂 | 轮 | 通过/总数 | 成功率 | 平均耗时(s) | 平均 tokens | 平均 LLM 调用 |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|")
    for arm, o in summary.get("arms", {}).items():
        for rnd, rr in sorted(o.get("by_round", {}).items(), key=lambda x: int(x[0])):
            lines.append(f"| {arm} | R{rnd} | {rr['passed']}/{rr['total']} | {rr['success_rate']*100:.1f}% | "
                         f"{rr['avg_elapsed_s']} | {rr['avg_tokens']} | {rr['avg_llm_calls']} |")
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
