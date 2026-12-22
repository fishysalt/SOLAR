"""Build arXiv paper figures and LaTeX tables from the full benchmark results."""
from __future__ import annotations

import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
PAPER = ROOT / "paper"
TABLES = PAPER / "tables"
FIGS = PAPER / "figures"
RESULTS = ROOT / "evolution_runs" / "pg_full_r3v4_final" / "results.json"


def load_summary():
    return json.loads(RESULTS.read_text(encoding="utf-8"))


def pct(x):
    return f"{x * 100:.1f}\\%"


def write_tables(s):
    TABLES.mkdir(parents=True, exist_ok=True)
    arms = ["solar_plan", "solar_legacy", "react", "vanilla"]
    labels = {
        "solar_plan": "SOLAR-MA (Plan Graph)",
        "solar_legacy": "SOLAR-MA (Legacy SM)",
        "react": "ReAct",
        "vanilla": "Vanilla LLM",
    }
    # Overall table
    lines = [
        r"\begin{tabular}{lrrrrrrr}",
        r"\toprule",
        r"Method & Pass & Success & Avg.\ Time (s) & Avg.\ Tokens & Avg.\ LLM Calls & Avg.\ Tool Calls & Tokens / success \\",
        r"\midrule",
    ]
    for arm in arms:
        o = s["arms"][arm]
        ps = "—" if o["tokens_per_success"] is None else f"{o['tokens_per_success']:.1f}"
        lines.append(
            f"{labels[arm]} & {o['passed']}/{o['total']} & {pct(o['success_rate'])} & "
            f"{o['avg_elapsed_s']:.2f} & {o['avg_tokens']:.1f} & {o['avg_llm_calls']:.2f} & "
            f"{o['avg_tool_calls']:.2f} & {ps} \\\\"
        )
    lines += [r"\bottomrule", r"\end{tabular}", ""]
    (TABLES / "overall.tex").write_text("\n".join(lines), encoding="utf-8")

    # Paired comparison table
    c = s["comparisons"]
    rows = [
        ("SOLAR-MA (Plan) vs Legacy SM", "solar_plan_minus_solar_legacy"),
        ("SOLAR-MA (Plan) vs ReAct", "solar_plan_minus_react"),
        ("SOLAR-MA (Plan) vs Vanilla", "solar_plan_minus_vanilla"),
    ]
    lines = [
        r"\begin{tabular}{lrrrrrr}",
        r"\toprule",
        r"Comparison & $\Delta$Success (pp) & $\Delta$Time & $\Delta$Tokens & $\Delta$LLM Calls & Plan-only / Other-only & Both Fail \\",
        r"\midrule",
    ]
    for name, key in rows:
        v = c[key]
        p = v["paired"]
        def fmt(x):
            return "—" if x is None else f"{x:+.1f}\\%"
        lines.append(
            f"{name} & {v['success_pp']:+.1f} & {fmt(v['elapsed_pct'])} & {fmt(v['tokens_pct'])} & "
            f"{fmt(v['llm_calls_pct'])} & {p['plan_only_pass']} / {p['other_only_pass']} & {p['both_fail']} \\\\"
        )
    lines += [r"\bottomrule", r"\end{tabular}", ""]
    (TABLES / "paired.tex").write_text("\n".join(lines), encoding="utf-8")

    # Category table
    lines = [
        r"\begin{tabular}{llrrrr}",
        r"\toprule",
        r"Category & Method & Success & Avg.\ Time (s) & Avg.\ Tokens & Avg.\ LLM Calls \\",
        r"\midrule",
    ]
    for cat, cat_label in [("composite_error", "Composite Error"), ("parallel_task", "Parallel Task")]:
        for arm in ["solar_plan", "solar_legacy", "react", "vanilla"]:
            o = s["arms"][arm]["by_category"][cat]
            lines.append(
                f"{cat_label} & {labels[arm]} & {pct(o['success_rate'])} & {o['avg_elapsed_s']:.2f} & "
                f"{o['avg_tokens']:.1f} & {o['avg_llm_calls']:.2f} \\\\"
            )
        if cat == "composite_error":
            lines.append(r"\midrule")
    lines += [r"\bottomrule", r"\end{tabular}", ""]
    (TABLES / "category.tex").write_text("\n".join(lines), encoding="utf-8")

    # Round table (plan vs legacy)
    lines = [
        r"\begin{tabular}{lrrrrrr}",
        r"\toprule",
        r"Round & \multicolumn{2}{c}{SOLAR-MA (Plan)} & \multicolumn{2}{c}{SOLAR-MA (Legacy SM)} & \multicolumn{2}{c}{ReAct} \\",
        r"\cmidrule(lr){2-3}\cmidrule(lr){4-5}\cmidrule(lr){6-7}",
        r" & Success & Avg.\ Time (s) & Success & Avg.\ Time (s) & Success & Avg.\ Time (s) \\",
        r"\midrule",
    ]
    for rnd in ["1", "2", "3"]:
        cells = [f"R{rnd}"]
        for arm in ["solar_plan", "solar_legacy", "react"]:
            r = s["arms"][arm]["by_round"][rnd]
            cells += [pct(r["success_rate"]), f"{r['avg_elapsed_s']:.2f}"]
        lines.append(" & ".join(cells) + r" \\")
    lines += [r"\bottomrule", r"\end{tabular}", ""]
    (TABLES / "rounds.tex").write_text("\n".join(lines), encoding="utf-8")


def draw_box(ax, xy, w, h, text, facecolor, edgecolor="#2c3e50", fontsize=8.2, textcolor="#1b2631"):
    from matplotlib.patches import FancyBboxPatch
    x, y = xy
    box = FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.012,rounding_size=0.025",
                         linewidth=1.1, edgecolor=edgecolor, facecolor=facecolor)
    ax.add_patch(box)
    ax.text(x + w / 2, y + h / 2, text, ha="center", va="center",
            fontsize=fontsize, color=textcolor, wrap=True)


def draw_arrow(ax, start, end, color="#34495e", style="-|>", lw=1.2, rad=0.0, ls="-"):
    from matplotlib.patches import FancyArrowPatch
    arrow = FancyArrowPatch(start, end, arrowstyle=style, mutation_scale=11,
                            linewidth=lw, color=color, connectionstyle=f"arc3,rad={rad}", linestyle=ls)
    ax.add_patch(arrow)


def build_architecture():
    FIGS.mkdir(parents=True, exist_ok=True)
    fig, ax = plt.subplots(figsize=(9.2, 5.1))
    ax.set_xlim(0, 1); ax.set_ylim(0, 1); ax.axis("off")
    fig.patch.set_facecolor("white")
    blue = "#dbeafe"; green = "#dcfce7"; amber = "#fef3c7"; purple = "#ede9fe"; gray = "#f3f4f6"; pink = "#fce7f3"

    draw_box(ax, (0.03, 0.78), 0.20, 0.14, "User / Benchmark Task\n(instruction + workspace)", gray)
    draw_box(ax, (0.30, 0.76), 0.40, 0.18,
             "Conductor: Global Plan Graph\nsubagent / llm / rule / merge nodes\nDAG validation, merge barriers, final node", blue, fontsize=8.4)
    draw_box(ax, (0.76, 0.60), 0.21, 0.34,
             "Engineer\nplan-repair mode\nbranch-scoped patch\nfinal/merge immutable\nverified tool synthesis\n(only on failure / gap)", amber, fontsize=8.0)

    draw_box(ax, (0.03, 0.43), 0.21, 0.20, "Local Plan Graph\nCreator", green)
    draw_box(ax, (0.27, 0.43), 0.21, 0.20, "Local Plan Graph\nScavenger", green)
    draw_box(ax, (0.51, 0.43), 0.21, 0.20, "Local Plan Graph\nAnalyst / Engineer", green)
    draw_box(ax, (0.76, 0.37), 0.21, 0.16, "Legacy State Machine\n(fallback / A-B branch)", gray, fontsize=8.0, edgecolor="#7f8c8d")

    draw_box(ax, (0.03, 0.19), 0.94, 0.13,
             "Deterministic Plan Runtime\nnode states (pending/ready/running/waiting/success/failed/skipped/cancelled)  |  dependency barriers  |  \n"
             "parallel branches  |  FIFO resource locks (waiting is not failure)  |  retries  |  checkpoints  |  MySQL / in-memory store", purple, fontsize=8.1)

    draw_box(ax, (0.03, 0.02), 0.30, 0.12,
             "Tools & MCP\nbuilt-in + verified generated tools", pink, fontsize=8.1)
    draw_box(ax, (0.36, 0.02), 0.34, 0.12,
             "Experience & Memory\nuseful hints, lessons, guards, success plan templates\n(external graph memory backend)", pink, fontsize=8.0)
    draw_box(ax, (0.73, 0.02), 0.24, 0.12,
             "Result Envelope &\nTask Metrics\nstatus, output, error, cost", pink, fontsize=8.1)

    # arrows
    draw_arrow(ax, (0.23, 0.85), (0.30, 0.85))
    draw_arrow(ax, (0.70, 0.85), (0.76, 0.80))
    draw_arrow(ax, (0.50, 0.76), (0.50, 0.63))
    draw_arrow(ax, (0.30, 0.72), (0.14, 0.63), rad=-0.08)
    draw_arrow(ax, (0.50, 0.72), (0.38, 0.63))
    draw_arrow(ax, (0.65, 0.72), (0.62, 0.63), rad=0.06)
    draw_arrow(ax, (0.86, 0.60), (0.86, 0.53))
    draw_arrow(ax, (0.86, 0.37), (0.86, 0.32), color="#7f8c8d", ls="--")
    draw_arrow(ax, (0.50, 0.43), (0.50, 0.32))
    draw_arrow(ax, (0.14, 0.43), (0.14, 0.32))
    draw_arrow(ax, (0.15, 0.19), (0.15, 0.14))
    draw_arrow(ax, (0.53, 0.19), (0.53, 0.14))
    draw_arrow(ax, (0.85, 0.19), (0.85, 0.14))
    draw_arrow(ax, (0.90, 0.75), (0.90, 0.94), color="#b45309", style="-|>", ls="--", lw=1.0)
    ax.text(0.91, 0.955, "bounded repair / fallback", fontsize=7.2, color="#b45309", ha="left", va="bottom")
    fig.tight_layout(pad=0.2)
    fig.savefig(FIGS / "architecture.png", dpi=220, bbox_inches="tight")
    plt.close(fig)


def build_results_figure(s):
    FIGS.mkdir(parents=True, exist_ok=True)
    arms = ["solar_plan", "solar_legacy", "react", "vanilla"]
    labels = ["SOLAR-MA\n(Plan)", "SOLAR-MA\n(Legacy)", "ReAct", "Vanilla"]
    colors = ["#2563eb", "#60a5fa", "#f59e0b", "#9ca3af"]
    fig, axes = plt.subplots(1, 4, figsize=(11.2, 3.0))
    data = [
        ("Success Rate (%)", [s["arms"][a]["success_rate"] * 100 for a in arms], "{:.0f}"),
        ("Avg. Tokens / Task", [s["arms"][a]["avg_tokens"] for a in arms], "{:.0f}"),
        ("Avg. LLM Calls / Task", [s["arms"][a]["avg_llm_calls"] for a in arms], "{:.1f}"),
        ("Avg. Time (s)", [s["arms"][a]["avg_elapsed_s"] for a in arms], "{:.1f}"),
    ]
    for ax, (title, vals, fmt) in zip(axes, data):
        bars = ax.bar(labels, vals, color=colors, edgecolor="#1f2937", linewidth=0.5)
        ax.set_title(title, fontsize=9.2, pad=7)
        ax.tick_params(axis="x", labelsize=6.8, rotation=0)
        ax.tick_params(axis="y", labelsize=7)
        ax.grid(axis="y", alpha=0.25, linewidth=0.5)
        ax.set_axisbelow(True)
        maxv = max(vals) if vals else 1
        for b, v in zip(bars, vals):
            ax.text(b.get_x() + b.get_width() / 2, v + maxv * 0.02, fmt.format(v),
                    ha="center", va="bottom", fontsize=7.2)
        ax.set_ylim(0, maxv * 1.18 if maxv > 0 else 1)
        for spine in ("top", "right"):
            ax.spines[spine].set_visible(False)
    fig.tight_layout(pad=0.5)
    fig.savefig(FIGS / "results_overview.png", dpi=220, bbox_inches="tight")
    plt.close(fig)


def build_round_figure(s):
    FIGS.mkdir(parents=True, exist_ok=True)
    rounds = ["1", "2", "3"]
    fig, axes = plt.subplots(1, 2, figsize=(7.6, 2.8))
    for ax, metric, ylabel in [(axes[0], "avg_elapsed_s", "Avg. Time (s)"),
                               (axes[1], "avg_tokens", "Avg. Tokens / Task")]:
        for arm, label, color, marker in [
            ("solar_plan", "SOLAR-MA (Plan)", "#2563eb", "o"),
            ("solar_legacy", "SOLAR-MA (Legacy)", "#60a5fa", "s"),
            ("react", "ReAct", "#f59e0b", "^"),
        ]:
            vals = [s["arms"][arm]["by_round"][r][metric] for r in rounds]
            ax.plot(rounds, vals, marker=marker, label=label, color=color, linewidth=1.8, markersize=5)
        ax.set_xlabel("Round")
        ax.set_ylabel(ylabel)
        ax.grid(alpha=0.25, linewidth=0.5)
        ax.legend(fontsize=6.8, frameon=False)
        for spine in ("top", "right"):
            ax.spines[spine].set_visible(False)
    fig.tight_layout(pad=0.4)
    fig.savefig(FIGS / "rounds.png", dpi=220, bbox_inches="tight")
    plt.close(fig)


def main():
    s = load_summary()
    write_tables(s)
    build_architecture()
    build_results_figure(s)
    build_round_figure(s)
    print("Built paper tables and figures.")


if __name__ == "__main__":
    main()
