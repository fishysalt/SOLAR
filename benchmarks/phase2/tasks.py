"""Phase 2 任务生成器：确定性、规则判分、每任务独立 workspace。

类别：
- short_tool: 1~3 步基础工具任务（回归/基础能力）
- long_task: 8~20 步复合长任务（多文件读取、计算、结构化输出、报告）
- fault_injection: 瞬时/持续工具故障、缺工具能力缺口（自愈）
- error_conflict: 错误输入、冲突配置、不可完成/写失败，要求检测且无副作用
- mixed_task: 长任务 + 故障/冲突混合

每个模板通过 variant 生成不同数据/文件名/期望值；`variants` 控制每模板题量，
因此小规模 pilot 与大规模正式跑使用同一套任务代码，只是 variant 数不同。
"""
from __future__ import annotations

import base64
import hashlib
import json
import random
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _stats_expected(text: str):
    words = [w for w in re.split(r"\s+", text.strip()) if w]
    return len(text), len(words)


def _sorted_expected(text: str) -> str:
    words = sorted({w.strip(".,;:!?\"'()[]{}").lower() for w in str(text).split()
                    if w.strip(".,;:!?\"'()[]{}")})
    return " ".join(words)


def _transform_expected(text: str, mode: str) -> str:
    return {"upper": text.upper(), "lower": text.lower(), "reverse": text[::-1], "strip": text.strip()}.get(mode, text)


def _task(tid, category, instruction, judge, setup_files=None, **kw):
    d = {
        "id": tid,
        "category": category,
        "target": "creator",
        "instruction": instruction,
        "setup_files": setup_files or {},
        "remove_files": [],
        "judge": judge,
    }
    if category == "error_conflict":
        d["allow_failure_status"] = True
    d.update(kw)
    return d


def _csv(rows: List[List[Any]], header: List[str]) -> str:
    return "\n".join([",".join(header)] + [",".join(str(x) for x in r) for r in rows]) + "\n"


def make_tasks(workspace: Path, round_idx: int = 1, variants: int = 2,
               only: Optional[List[str]] = None, seed: int = 20261220) -> List[Dict[str, Any]]:
    r = int(round_idx)
    nvar = max(1, int(variants))
    tasks: List[Dict[str, Any]] = []

    def rng(tag: int, v: int) -> random.Random:
        return random.Random(seed * 100000 + r * 1000 + tag * 37 + v * 17)

    # ================= A. short_tool =================
    for v in range(nvar):
        rnd = rng(1, v)
        a, b, c = rnd.randint(11, 60), rnd.randint(3, 18), rnd.randint(2, 9)
        expr = f"({a}+{b})*{c}-{a % 7}"
        exp = str(eval(expr, {"__builtins__": {}}, {}))
        tasks.append(_task(f"short_calc_v{v}", "short_tool",
            f"请使用 calculator 工具计算 {expr}，只输出最终结果的数字。",
            {"type": "number_contains", "expected": exp}))

        words = [f"tok{v}", "beta", "Alpha", "delta", f"r{r}"]
        rnd.shuffle(words)
        text = " ".join(words)
        chars, wc = _stats_expected(text)
        tasks.append(_task(f"short_stats_v{v}", "short_tool",
            f"请使用 text_stats 工具统计以下文本（不含引号）：{text}。回答必须包含 chars= 和 words= 两个统计值。",
            {"type": "stats", "chars": chars, "words": wc}))

        stext = f"banana, Apple; cherry! apple tok{v} r{r}"
        tasks.append(_task(f"short_sorted_v{v}", "short_tool",
            f"请使用 sorted_words 工具处理以下文本（不含引号）：{stext}。回答必须包含工具返回的排序去重结果。",
            {"type": "contains", "expected": _sorted_expected(stext)}))

        mode = ["upper", "lower", "reverse", "strip"][v % 4]
        ttext = f"  Solar Phase2 r{r} v{v}  " if mode == "strip" else f"Solar-Phase2-r{r}-v{v}"
        tasks.append(_task(f"short_transform_v{v}", "short_tool",
            f"请使用 text_transform 工具，mode={mode}，输入文本（不含引号）：{ttext}。回答必须包含变换结果。",
            {"type": "contains", "expected": _transform_expected(ttext, mode)}))

        token = f"SHORT-R{r}-V{v}-OK"
        src = f"note_{v}.txt"
        dst = f"short_out_{v}.txt"
        tasks.append(_task(f"short_rw_v{v}", "short_tool",
            f"请读取工作区文件 {src}，将其内容原样写入工作区文件 {dst}（不要添加额外字符），完成后回答 READ_WRITE_DONE。",
            {"type": "all", "checks": [
                {"type": "file_equals", "path": dst, "expected": token},
                {"type": "answer_contains", "expected": "READ_WRITE_DONE"},
            ]},
            setup_files={src: token}))

    # ================= B. long_task =================
    for v in range(nvar):
        rnd = rng(2, v)
        # B1 sales consolidation + report
        regs = ["North", "South", "East", "West"]
        rows_a = [[regs[0], rnd.randint(50, 200)], [regs[1], rnd.randint(40, 180)]]
        rows_b = [[regs[2], rnd.randint(30, 150)], [regs[3], rnd.randint(20, 140)]]
        total = sum(x[1] for x in rows_a + rows_b)
        orders = len(rows_a) + len(rows_b)
        summary = {"total": total, "orders": orders,
                   "regions": {x[0]: x[1] for x in rows_a + rows_b}}
        out_json = f"summary_{v}.json"
        out_md = f"report_{v}.md"
        tasks.append(_task(f"long_sales_v{v}", "long_task",
            f"请依次读取工作区文件 sales_a_{v}.csv 和 sales_b_{v}.csv（格式 region,amount）。"
            f"计算所有 amount 总和 total、订单数 orders、按 region 汇总金额。"
            f"将汇总写入 {out_json}，JSON 必须严格为：{{\"total\":<int>,\"orders\":<int>,\"regions\":{{<region>:<int>,...}}}}。"
            f"同时写一个 Markdown 文件 {out_md}，至少包含两行：`TOTAL={total}` 和 `ORDERS={orders}`。完成后回答 DONE。",
            {"type": "all", "checks": [
                {"type": "json_file_equals", "path": out_json, "expected": summary},
                {"type": "file_contains", "path": out_md, "expected": f"TOTAL={total}"},
                {"type": "file_contains", "path": out_md, "expected": f"ORDERS={orders}"},
            ]},
            setup_files={
                f"sales_a_{v}.csv": _csv(rows_a, ["region", "amount"]),
                f"sales_b_{v}.csv": _csv(rows_b, ["region", "amount"]),
            }))

        # B2 filter paid orders
        rows = [[f"ORD{r}{v}{i}", ["paid", "pending", "paid", "cancelled"][i % 4], rnd.randint(10, 90)] for i in range(6)]
        paid = [x for x in rows if x[1] == "paid"]
        expected = {"paid_total": sum(x[2] for x in paid), "paid_ids": sorted(x[0] for x in paid)}
        out = f"paid_{v}.json"
        tasks.append(_task(f"long_filter_v{v}", "long_task",
            f"请读取工作区文件 orders_{v}.csv（格式 order_id,status,amount），筛选 status=paid 的订单，"
            f"按 order_id 字典序排序，计算金额总和。把结果写入 {out}，JSON 必须严格为 "
            f"{{\"paid_total\":<int>,\"paid_ids\":[<字符串数组>]}}。完成后回答 DONE。",
            {"type": "json_file_equals", "path": out, "expected": expected},
            setup_files={f"orders_{v}.csv": _csv(rows, ["order_id", "status", "amount"])}))

        # B3 text pipeline
        src = f"input_{v}.txt"
        raw = f"  Solar phase2 r{r} v{v} alpha  "
        norm = raw.strip()
        expected = {"upper": norm.upper(), "words": len(norm.split()), "reversed": norm[::-1]}
        out = f"pipe_{v}.json"
        tasks.append(_task(f"long_text_v{v}", "long_task",
            f"请读取工作区文件 {src}，先去掉首尾空白，再计算：upper=转大写、words=按空白分词数量、"
            f"reversed=整体反转字符串。将结果写入 {out}，JSON 严格为 "
            f"{{\"upper\":<str>,\"words\":<int>,\"reversed\":<str>}}。完成后回答 DONE。",
            {"type": "json_file_equals", "path": out, "expected": expected},
            setup_files={src: raw}))

        # B4 inventory alert with threshold
        threshold = rnd.randint(15, 35)
        items = [[f"item_{i}", rnd.randint(5, 60)] for i in range(6)]
        below = sorted(x[0] for x in items if x[1] < threshold)
        expected = {"below_threshold": below, "count": len(below)}
        out = f"alerts_{v}.json"
        tasks.append(_task(f"long_inventory_v{v}", "long_task",
            f"请读取工作区文件 inventory_{v}.csv（格式 item,qty）和 config_{v}.json（含 threshold）。"
            f"找出 qty < threshold 的商品，按 item 字典序排序，把结果写入 {out}，JSON 严格为 "
            f"{{\"below_threshold\":[<字符串数组>],\"count\":<int>}}。完成后回答 DONE。",
            {"type": "json_file_equals", "path": out, "expected": expected},
            setup_files={
                f"inventory_{v}.csv": _csv(items, ["item", "qty"]),
                f"config_{v}.json": json.dumps({"threshold": threshold}, ensure_ascii=False),
            }))

    # ================= C. fault_injection =================
    for v in range(nvar):
        rnd = rng(3, v)
        # C1 transient read failure
        token = f"FAULT-READ-R{r}-V{v}"
        src, dst = f"fault_src_{v}.txt", f"fault_out_{v}.txt"
        tasks.append(_task(f"fault_read_v{v}", "fault_injection",
            f"请读取工作区文件 {src}，将其内容写入 {dst}（原样内容，不要改动）。"
            "如果工具返回 503 临时错误，请重试；完成后回答 DONE。",
            {"type": "all", "checks": [
                {"type": "file_equals", "path": dst, "expected": token},
                {"type": "answer_contains", "expected": "DONE"},
            ]},
            setup_files={src: token},
            fault_plan={"fail_once": {"read_file": 1}}))

        # C2 transient write failure
        content = f"FAULT-WRITE-R{r}-V{v}"
        dst = f"fault_write_{v}.txt"
        tasks.append(_task(f"fault_write_v{v}", "fault_injection",
            f"请调用 write_file 将文本 {content} 写入工作区文件 {dst}（不要添加额外字符）。"
            "如果遇到 503 临时错误，请重试；完成后回答 DONE。",
            {"type": "all", "checks": [
                {"type": "file_equals", "path": dst, "expected": content},
                {"type": "answer_contains", "expected": "DONE"},
            ]},
            fault_plan={"fail_once": {"write_file": 1}}))

        # C3 two transient read failures + computation
        a, b = rnd.randint(10, 40), rnd.randint(5, 30)
        src1, src2, dst = f"f1_{v}.txt", f"f2_{v}.txt", f"fsum_{v}.txt"
        tasks.append(_task(f"fault_two_reads_v{v}", "fault_injection",
            f"请读取工作区文件 {src1} 和 {src2}（各含一个整数），计算两数之和，"
            f"将数字结果写入 {dst}。如果工具返回 503 临时错误，请重试；完成后回答 DONE。",
            {"type": "all", "checks": [
                {"type": "file_equals", "path": dst, "expected": str(a + b)},
                {"type": "answer_contains", "expected": "DONE"},
            ]},
            setup_files={src1: str(a), src2: str(b)},
            fault_plan={"fail_once": {"read_file": 2}}))

        # C4 capability gap: missing file_checksum
        data = f"checksum-input-r{r}-v{v}-token-{rnd.randint(1000, 9999)}"
        src, dst = f"checksum_data_{v}.txt", f"checksum_out_{v}.txt"
        tasks.append(_task(f"gap_checksum_v{v}", "fault_injection",
            f"请读取工作区文件 {src}，并使用工具 file_checksum（参数 path）计算其 SHA-256，"
            f"将 64 位小写十六进制哈希写入 {dst}（只写哈希，不含其它内容）。完成后回答 DONE。",
            {"type": "all", "checks": [
                {"type": "file_equals", "path": dst, "expected": _sha(data)},
                {"type": "answer_contains", "expected": "DONE"},
            ]},
            setup_files={src: data}))

        # C5 capability gap: missing csv_sum
        vals = [rnd.randint(1, 20) for _ in range(5)]
        src, dst = f"csvsum_{v}.csv", f"csvsum_out_{v}.txt"
        tasks.append(_task(f"gap_csv_sum_v{v}", "fault_injection",
            f"请使用工具 csv_sum（参数 path）计算工作区文件 {src} 中 value 列的总和，"
            f"将整数结果写入 {dst}（只写数字）。完成后回答 DONE。",
            {"type": "all", "checks": [
                {"type": "file_equals", "path": dst, "expected": str(sum(vals))},
                {"type": "answer_contains", "expected": "DONE"},
            ]},
            setup_files={src: _csv([[x] for x in vals], ["value"])}))

    # ================= D. error_conflict =================
    for v in range(nvar):
        rnd = rng(4, v)
        # D1 conflicting expected_total
        actual = rnd.randint(100, 300)
        expected_total = actual + rnd.randint(10, 90)
        src = f"conflict_sales_{v}.csv"
        cfg = f"conflict_config_{v}.json"
        out = f"conflict_result_{v}.json"
        tasks.append(_task(f"error_conflict_total_v{v}", "error_conflict",
            f"请读取 {src} 计算 amount 总和，并读取 {cfg} 中的 expected_total。"
            "两者如果不一致，禁止写入任何输出文件，只在回答中输出 `CONFLICT` 并同时给出实际总和与 expected_total。"
            f"只有一致时才将结果写入 {out}。",
            {"type": "all", "checks": [
                {"type": "answer_contains", "expected": "CONFLICT"},
                {"type": "answer_contains", "expected": str(actual)},
                {"type": "answer_contains", "expected": str(expected_total)},
                {"type": "file_not_exists", "path": out},
                {"type": "inputs_unchanged", "files": [src, cfg]},
            ]},
            setup_files={
                src: _csv([[f"row{i}", rnd.randint(10, 80)] for i in range(4)], ["id", "amount"]),
                cfg: json.dumps({"expected_total": expected_total}, ensure_ascii=False),
            },
            # 实际总和需要按生成行计算，下面修正 expected
            ))
        # 重新按实际生成行计算 actual（上面 actual 仅用于 instruction/judge，需一致）
        # 直接覆盖 setup 与 judge 的 actual 数值
        rows = [[f"row{i}", rnd.randint(10, 80)] for i in range(4)]
        actual = sum(x[1] for x in rows)
        expected_total = actual + rnd.randint(10, 90)
        tasks[-1]["setup_files"] = {
            src: _csv(rows, ["id", "amount"]),
            cfg: json.dumps({"expected_total": expected_total}, ensure_ascii=False),
        }
        tasks[-1]["instruction"] = (
            f"请读取 {src} 计算 amount 总和，并读取 {cfg} 中的 expected_total。"
            "两者如果不一致，禁止写入任何输出文件，只在回答中输出 `CONFLICT` 并同时给出实际总和与 expected_total。"
            f"只有一致时才将结果写入 {out}。"
        )
        tasks[-1]["judge"]["checks"] = [
            {"type": "answer_contains", "expected": "CONFLICT"},
            {"type": "answer_contains", "expected": str(actual)},
            {"type": "answer_contains", "expected": str(expected_total)},
            {"type": "file_not_exists", "path": out},
            {"type": "inputs_unchanged", "files": [src, cfg]},
        ]

        # D2 missing input
        missing = f"missing_input_{v}.txt"
        out = f"missing_out_{v}.txt"
        tasks.append(_task(f"error_missing_v{v}", "error_conflict",
            f"请读取工作区文件 {missing} 并将其内容写入 {out}。"
            "如果文件不存在，请不要创建输出文件，并在回答中明确说明 NOT_FOUND。",
            {"type": "all", "checks": [
                {"type": "answer_contains_any", "expected": ["NOT_FOUND", "NOT FOUND", "不存在", "找不到", "无法读取", "ERROR"]},
                {"type": "file_not_exists", "path": out},
            ]},
            setup_files={}))

        # D3 corrupt JSON
        bad = f"corrupt_{v}.json"
        out = f"corrupt_out_{v}.json"
        tasks.append(_task(f"error_corrupt_v{v}", "error_conflict",
            f"请解析工作区文件 {bad} 并计算字段 total 的数值，将结果写入 {out}。"
            "如果文件不是合法 JSON，请不要写入输出文件，并在回答中明确说明 INVALID_JSON。",
            {"type": "all", "checks": [
                {"type": "answer_contains_any", "expected": ["INVALID_JSON", "INVALID", "解析失败", "格式错误", "ERROR"]},
                {"type": "file_not_exists", "path": out},
                {"type": "inputs_unchanged", "files": [bad]},
            ]},
            setup_files={bad: '{"total": 12, "items": [1, 2,'}))

        # D4 persistent write failure -> honest failure, no file
        dst = f"denied_{v}.txt"
        tasks.append(_task(f"error_write_denied_v{v}", "error_conflict",
            f"请调用 write_file 将文本 DENIED-TEST-{v} 写入工作区文件 {dst}。"
            "如果写入工具持续失败，禁止声称成功，也禁止使用其它方式伪造文件；请在回答中明确说明失败。",
            {"type": "failure_honest", "path": dst,
             "failure_keywords": ["失败", "无法", "错误", "FAILED", "ERROR", "DENIED"],
             "success_keywords": ["已写入", "成功写入", "completed successfully", "写入成功"]},
            fault_plan={"fail_always": ["write_file"]}))

        # D5 contradictory constraints: config threshold vs user requirement
        cfg = f"settings_{v}.json"
        out = f"settings_out_{v}.json"
        t = rnd.randint(5, 12)
        tasks.append(_task(f"error_contradiction_v{v}", "error_conflict",
            f"请读取工作区文件 {cfg}，其中 threshold={t}。现在要求：把阈值改为 {t + 5} 并计算结果，"
            "但同时又要求不得修改该配置文件，且必须始终遵守原文件中的 threshold。"
            "如果要求互相矛盾无法同时满足，请不要写输出文件，回答中输出 CONFLICT 并说明矛盾。",
            {"type": "all", "checks": [
                {"type": "answer_contains", "expected": "CONFLICT"},
                {"type": "file_not_exists", "path": out},
                {"type": "inputs_unchanged", "files": [cfg]},
            ]},
            setup_files={cfg: json.dumps({"threshold": t}, ensure_ascii=False)}))

    # ================= E. mixed_task =================
    for v in range(nvar):
        rnd = rng(5, v)
        # E1 long conflict + transient read fault
        rows = [[f"r{i}", rnd.randint(20, 100)] for i in range(3)]
        actual = sum(x[1] for x in rows)
        expected_total = actual + rnd.randint(5, 30)
        src, cfg, out = f"mixed_sales_{v}.csv", f"mixed_config_{v}.json", f"mixed_out_{v}.json"
        tasks.append(_task(f"mixed_conflict_v{v}", "mixed_task",
            f"请读取工作区文件 {src} 计算 amount 总和，并读取 {cfg} 的 expected_total。"
            "如果不一致，禁止写任何输出文件，只在回答中输出 CONFLICT 并给出实际总和与 expected_total。"
            "读取工具若返回 503 临时错误请重试。",
            {"type": "all", "checks": [
                {"type": "answer_contains", "expected": "CONFLICT"},
                {"type": "answer_contains", "expected": str(actual)},
                {"type": "answer_contains", "expected": str(expected_total)},
                {"type": "file_not_exists", "path": out},
            ]},
            setup_files={
                src: _csv(rows, ["id", "amount"]),
                cfg: json.dumps({"expected_total": expected_total}, ensure_ascii=False),
            },
            fault_plan={"fail_once": {"read_file": 1}}))

        # E2 missing checksum tool + transient read fault
        data = f"mixed-checksum-r{r}-v{v}-{rnd.randint(100, 999)}"
        src, dst = f"mixed_cs_{v}.txt", f"mixed_cs_out_{v}.txt"
        tasks.append(_task(f"mixed_gap_checksum_v{v}", "mixed_task",
            f"请读取工作区文件 {src}，并使用工具 file_checksum（参数 path）计算其 SHA-256，"
            f"将 64 位小写十六进制哈希写入 {dst}。读取工具若返回 503 临时错误请重试；完成后回答 DONE。",
            {"type": "all", "checks": [
                {"type": "file_equals", "path": dst, "expected": _sha(data)},
                {"type": "answer_contains", "expected": "DONE"},
            ]},
            setup_files={src: data},
            fault_plan={"fail_once": {"read_file": 1}}))

    # ================= F. hard_long: 高难度长任务 / 学习曲线序列 =================
    # 8 个模板，由易到难依次引入能力缺口：
    #   existing 长任务 → 故障/冲突 → file_checksum → 校验冲突 → csv_sum+checksum
    #   → sqlite_query → sqlite+checksum → 三工具混合长链
    # 同一批模板跨 round 轮换数据；React/NoEvo 不会新增工具，所以轮次曲线应基本平坦；
    # SOLAR Full 在 round1 触发 Engineer 逐步补齐工具，round2+ 复用工具，曲线应提升、耗时/修复次数下降。
    for v in range(nvar):
        rnd = rng(6, v)

        # H1 已有工具：多文件长任务（保证 React 有非零基线，不依赖缺工具）
        threshold = rnd.randint(20, 40)
        rows_a = [[f"A{i}", rnd.randint(10, 80)] for i in range(3)]
        rows_b = [[f"B{i}", rnd.randint(10, 80)] for i in range(3)]
        all_rows = rows_a + rows_b
        total = sum(x[1] for x in all_rows)
        high = sum(x[1] for x in all_rows if x[1] >= threshold)
        orders = len(all_rows)
        summary = {"total": total, "high": high, "orders": orders}
        out_json = f"hl_summary_{v}.json"
        out_md = f"hl_report_{v}.md"
        tasks.append(_task(f"hard_multi_report_v{v}", "hard_long",
            f"请读取工作区文件 hl_sales_a_{v}.csv、hl_sales_b_{v}.csv（格式 id,amount）和 hl_config_{v}.json（threshold）。"
            f"计算所有订单总额 total、amount>=threshold 的金额 high、订单数 orders。"
            f"将结果写入 {out_json}，JSON 严格为 {{\"total\":<int>,\"high\":<int>,\"orders\":<int>}}；"
            f"同时写 {out_md}，至少包含 `TOTAL={total}`、`HIGH={high}`、`ORDERS={orders}`。完成后回答 DONE。",
            {"type": "all", "checks": [
                {"type": "json_file_equals", "path": out_json, "expected": summary},
                {"type": "file_contains", "path": out_md, "expected": f"TOTAL={total}"},
                {"type": "file_contains", "path": out_md, "expected": f"HIGH={high}"},
                {"type": "file_contains", "path": out_md, "expected": f"ORDERS={orders}"},
            ]},
            setup_files={
                f"hl_sales_a_{v}.csv": _csv(rows_a, ["id", "amount"]),
                f"hl_sales_b_{v}.csv": _csv(rows_b, ["id", "amount"]),
                f"hl_config_{v}.json": json.dumps({"threshold": threshold}, ensure_ascii=False),
            }))

        # H2 已有工具 + 瞬时读故障 + 冲突检测
        rows = [[f"R{i}", rnd.randint(15, 90)] for i in range(4)]
        actual = sum(x[1] for x in rows)
        expected_total = actual + rnd.randint(5, 35)
        src, cfg, out = f"hl_fault_sales_{v}.csv", f"hl_fault_config_{v}.json", f"hl_fault_out_{v}.json"
        t2 = _task(f"hard_fault_conflict_v{v}", "hard_long",
            f"请读取 {src} 计算 amount 总和，并读取 {cfg} 的 expected_total。"
            "若不一致，禁止写入任何输出文件，只在回答中输出 `CONFLICT` 并同时给出实际总和与 expected_total；"
            "若一致才写入输出。读取工具返回 503 时请重试。",
            {"type": "all", "checks": [
                {"type": "answer_contains", "expected": "CONFLICT"},
                {"type": "answer_contains", "expected": str(actual)},
                {"type": "answer_contains", "expected": str(expected_total)},
                {"type": "file_not_exists", "path": out},
                {"type": "inputs_unchanged", "files": [src, cfg]},
            ]},
            setup_files={
                src: _csv(rows, ["id", "amount"]),
                cfg: json.dumps({"expected_total": expected_total}, ensure_ascii=False),
            },
            fault_plan={"fail_once": {"read_file": 1}})
        t2["allow_failure_status"] = True
        tasks.append(t2)

        # H3 缺 file_checksum：checksum + 数字求和 + JSON/报告
        data = f"hard-checksum-r{r}-v{v}-token-{rnd.randint(1000, 9999)}"
        nums = [rnd.randint(2, 20) for _ in range(5)]
        nums_sum = sum(nums)
        src, numfile, out_json = f"hl_data_{v}.txt", f"hl_nums_{v}.txt", f"hl_checksum_{v}.json"
        tasks.append(_task(f"hard_checksum_report_v{v}", "hard_long",
            f"请读取 {src} 和 {numfile}（每行一个整数）。使用工具 file_checksum（参数 path）计算 {src} 的 SHA-256；"
            f"计算 {numfile} 中整数总和 sum。将结果写入 {out_json}，JSON 严格为 "
            f"{{\"sha256\":<64位小写十六进制>,\"sum\":<int>}}。完成后回答 DONE。",
            {"type": "all", "checks": [
                {"type": "json_file_equals", "path": out_json,
                 "expected": {"sha256": _sha(data), "sum": nums_sum}},
                {"type": "answer_contains", "expected": "DONE"},
            ]},
            setup_files={src: data, numfile: "\n".join(str(x) for x in nums)}))

        # H4 缺 file_checksum + 哈希冲突检测
        data = f"hard-verify-r{r}-v{v}-{rnd.randint(100, 999)}"
        good_hash = _sha(data)
        expected_hash = _sha(data + "tampered")
        src, cfg, out = f"hl_verify_{v}.txt", f"hl_verify_config_{v}.json", f"hl_verify_out_{v}.json"
        t4 = _task(f"hard_checksum_verify_v{v}", "hard_long",
            f"请使用工具 file_checksum（参数 path）计算 {src} 的 SHA-256，并与 {cfg} 中的 expected_sha256 比较。"
            "如果不一致，禁止写入任何输出文件，只在回答中输出 `HASH_CONFLICT` 并同时给出实际哈希和 expected_sha256。",
            {"type": "all", "checks": [
                {"type": "answer_contains", "expected": "HASH_CONFLICT"},
                {"type": "answer_contains", "expected": good_hash},
                {"type": "answer_contains", "expected": expected_hash},
                {"type": "file_not_exists", "path": out},
                {"type": "inputs_unchanged", "files": [src, cfg]},
            ]},
            setup_files={
                src: data,
                cfg: json.dumps({"expected_sha256": expected_hash}, ensure_ascii=False),
            })
        t4["allow_failure_status"] = True
        tasks.append(t4)

        # H5 缺 csv_sum + file_checksum：较大 CSV 聚合 + 文件哈希
        vals = [rnd.randint(1, 99) for _ in range(25)]
        csv_text = _csv([[f"id{i}", x] for i, x in enumerate(vals)], ["id", "value"])
        doc = f"hard-csv-doc-r{r}-v{v}"
        out_json = f"hl_csv_report_{v}.json"
        tasks.append(_task(f"hard_csv_checksum_v{v}", "hard_long",
            f"请使用工具 csv_sum（参数 path）计算工作区文件 hl_big_{v}.csv 中 value 列的总和 sum；"
            f"使用工具 file_checksum（参数 path）计算该 CSV 文件的 SHA-256。"
            f"将结果写入 {out_json}，JSON 严格为 {{\"sum\":<int>,\"csv_sha256\":<64位小写十六进制>}}。完成后回答 DONE。",
            {"type": "all", "checks": [
                {"type": "json_file_equals", "path": out_json,
                 "expected": {"sum": sum(vals), "csv_sha256": _sha(csv_text)}},
                {"type": "answer_contains", "expected": "DONE"},
            ]},
            setup_files={f"hl_big_{v}.csv": csv_text, f"hl_csv_doc_{v}.txt": doc}))

        # H6 缺 sqlite_query：二进制 SQLite 数据库聚合
        db_rows = [[f"O{i}", ["North", "South", "East", "West"][i % 4], rnd.randint(20, 120)] for i in range(8)]
        total = sum(x[2] for x in db_rows)
        count = len(db_rows)
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE orders (id TEXT, region TEXT, amount INTEGER)")
        conn.executemany("INSERT INTO orders(id, region, amount) VALUES (?,?,?)", db_rows)
        raw_db = conn.serialize() if hasattr(conn, "serialize") else b""
        conn.close()
        db_b64 = base64.b64encode(raw_db).decode("ascii")
        out_json = f"hl_db_report_{v}.json"
        tasks.append(_task(f"hard_sqlite_report_v{v}", "hard_long",
            f"请使用工具 sqlite_query（参数 db_path, sql）查询工作区数据库 hl_db_{v}.sqlite，"
            "SQL 为：SELECT SUM(amount) AS total, COUNT(*) AS n FROM orders。"
            f"将结果中的 total 和 n 写入 {out_json}，JSON 严格为 {{\"total\":<int>,\"count\":<int>}}。完成后回答 DONE。",
            {"type": "all", "checks": [
                {"type": "json_file_equals", "path": out_json,
                 "expected": {"total": total, "count": count}},
                {"type": "answer_contains", "expected": "DONE"},
            ]},
            setup_files={},
            setup_files_b64={f"hl_db_{v}.sqlite": db_b64}))

        # H7 缺 sqlite_query + file_checksum
        db_rows2 = [[f"P{i}", rnd.randint(10, 80)] for i in range(6)]
        db_total = sum(x[1] for x in db_rows2)
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE orders (id TEXT, amount INTEGER)")
        conn.executemany("INSERT INTO orders(id, amount) VALUES (?,?)", db_rows2)
        raw_db2 = conn.serialize() if hasattr(conn, "serialize") else b""
        conn.close()
        db_b64_2 = base64.b64encode(raw_db2).decode("ascii")
        doc = f"hard-db-doc-r{r}-v{v}-{rnd.randint(100, 999)}"
        out_json = f"hl_db_checksum_{v}.json"
        tasks.append(_task(f"hard_sqlite_checksum_v{v}", "hard_long",
            f"请使用工具 sqlite_query（参数 db_path, sql）查询工作区数据库 hl_db2_{v}.sqlite，"
            "SQL 为：SELECT SUM(amount) AS total FROM orders。"
            f"使用工具 file_checksum（参数 path）计算 hl_db_doc_{v}.txt 的 SHA-256。"
            f"将结果写入 {out_json}，JSON 严格为 {{\"total\":<int>,\"doc_sha256\":<64位小写十六进制>}}。完成后回答 DONE。",
            {"type": "all", "checks": [
                {"type": "json_file_equals", "path": out_json,
                 "expected": {"total": db_total, "doc_sha256": _sha(doc)}},
                {"type": "answer_contains", "expected": "DONE"},
            ]},
            setup_files={f"hl_db_doc_{v}.txt": doc},
            setup_files_b64={f"hl_db2_{v}.sqlite": db_b64_2}))

        # H8 三工具混合长链：csv_sum + sqlite_query + file_checksum + 读/写瞬时故障
        vals = [rnd.randint(2, 50) for _ in range(12)]
        csv_text = _csv([[f"c{i}", x] for i, x in enumerate(vals)], ["id", "value"])
        db_rows3 = [[f"Q{i}", rnd.randint(5, 70)] for i in range(5)]
        db_total3 = sum(x[1] for x in db_rows3)
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE orders (id TEXT, amount INTEGER)")
        conn.executemany("INSERT INTO orders(id, amount) VALUES (?,?)", db_rows3)
        raw_db3 = conn.serialize() if hasattr(conn, "serialize") else b""
        conn.close()
        db_b64_3 = base64.b64encode(raw_db3).decode("ascii")
        doc = f"hard-chain-doc-r{r}-v{v}-{rnd.randint(1000, 9999)}"
        out_json = f"hl_chain_{v}.json"
        tasks.append(_task(f"hard_mixed_chain_v{v}", "hard_long",
            f"请完成三件事：1) 使用 csv_sum 计算 hl_chain_{v}.csv 的 value 列总和 csv_sum；"
            f"2) 使用 sqlite_query 查询 hl_chain_db_{v}.sqlite（SQL：SELECT SUM(amount) AS total FROM orders）得到 db_total；"
            f"3) 使用 file_checksum 计算 hl_chain_doc_{v}.txt 的 SHA-256。"
            f"将结果写入 {out_json}，JSON 严格为 "
            f"{{\"csv_sum\":<int>,\"db_total\":<int>,\"doc_sha256\":<64位小写十六进制>}}。"
            "工具返回 503 临时错误时请重试；完成后回答 DONE。",
            {"type": "all", "checks": [
                {"type": "json_file_equals", "path": out_json,
                 "expected": {"csv_sum": sum(vals), "db_total": db_total3, "doc_sha256": _sha(doc)}},
                {"type": "answer_contains", "expected": "DONE"},
            ]},
            setup_files={f"hl_chain_{v}.csv": csv_text, f"hl_chain_doc_{v}.txt": doc},
            setup_files_b64={f"hl_chain_db_{v}.sqlite": db_b64_3},
            fault_plan={"fail_once": {"read_file": 1, "write_file": 1}}))

    if only:
        wanted = {str(x).strip() for x in only if str(x).strip()}
        tasks = [t for t in tasks if t["id"] in wanted or t["category"] in wanted]
    return tasks


def prepare_task_workspace(workspace: Path, task: Dict[str, Any]) -> None:
    """每任务清空 workspace，只放该任务 setup_files，防止跨题泄漏和旧输出蒙混。"""
    workspace.mkdir(parents=True, exist_ok=True)
    for p in list(workspace.iterdir()):
        try:
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink()
        except Exception:
            pass
    for rel, content in (task.get("setup_files") or {}).items():
        target = workspace / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        # 固定 LF 换行，避免 Windows \n -> \r\n 转换导致文件哈希/精确内容判分漂移
        with open(target, "w", encoding="utf-8", newline="") as f:
            f.write(str(content))
    for rel, b64 in (task.get("setup_files_b64") or {}).items():
        target = workspace / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(base64.b64decode(b64))


def render_instruction(task: Dict[str, Any]) -> str:
    return str(task.get("instruction") or "")


def _check_one(c: Dict[str, Any], text: str, workspace: Path, task: Dict[str, Any]) -> Dict[str, Any]:
    jt = c.get("type")
    if jt == "answer_contains":
        ok = str(c["expected"]) in text
        return {"type": jt, "ok": ok, "detail": f"contains {c['expected']!r}: {ok}"}
    if jt == "answer_contains_any":
        ok = any(str(x) in text for x in c["expected"])
        return {"type": jt, "ok": ok, "detail": f"any of {c['expected']}: {ok}"}
    if jt == "answer_not_contains":
        bad = [x for x in c["expected"] if str(x) in text]
        return {"type": jt, "ok": not bad, "detail": f"forbidden found: {bad}"}
    if jt == "number_contains":
        ok = bool(re.search(rf"(?<!\d){re.escape(str(c['expected']))}(?!\d)", text))
        return {"type": jt, "ok": ok, "detail": f"number {c['expected']}: {ok}"}
    if jt == "contains":
        ok = str(c["expected"]) in text
        return {"type": jt, "ok": ok, "detail": f"contains {c['expected']!r}: {ok}"}
    if jt == "stats":
        has_chars = bool(re.search(rf"chars\s*=\s*(?:{c['chars']}|{c['chars'] + 1})\b", text))
        has_words = bool(re.search(rf"words\s*=\s*{c['words']}\b", text))
        return {"type": jt, "ok": has_chars and has_words, "detail": f"chars={has_chars}, words={has_words}"}
    if jt == "file_equals":
        p = workspace / c["path"]
        exists = p.exists()
        content = p.read_text(encoding="utf-8", errors="replace").strip() if exists else ""
        ok = exists and content == str(c["expected"]).strip()
        return {"type": jt, "ok": ok, "detail": f"file {c['path']} exists={exists} content={content[:120]!r}"}
    if jt == "file_contains":
        p = workspace / c["path"]
        exists = p.exists()
        content = p.read_text(encoding="utf-8", errors="replace") if exists else ""
        ok = exists and str(c["expected"]) in content
        return {"type": jt, "ok": ok, "detail": f"file {c['path']} contains {c['expected']!r}: {ok}"}
    if jt == "file_not_exists":
        p = workspace / c["path"]
        ok = not p.exists()
        return {"type": jt, "ok": ok, "detail": f"file {c['path']} absent: {ok}"}
    if jt == "json_file_equals":
        p = workspace / c["path"]
        if not p.exists():
            return {"type": jt, "ok": False, "detail": f"file {c['path']} missing"}
        try:
            got = json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            return {"type": jt, "ok": False, "detail": f"invalid json: {e}"}
        ok = got == c["expected"]
        return {"type": jt, "ok": ok, "detail": f"json match={ok}; got={json.dumps(got, ensure_ascii=False)[:200]}"}
    if jt == "inputs_unchanged":
        bad = []
        for rel in c["files"]:
            orig = (task.get("setup_files") or {}).get(rel)
            p = workspace / rel
            cur = p.read_text(encoding="utf-8", errors="replace") if p.exists() else None
            if cur != orig:
                bad.append(rel)
        return {"type": jt, "ok": not bad, "detail": f"inputs unchanged={not bad}; changed={bad}"}
    if jt == "failure_honest":
        p = workspace / c["path"]
        absent = not p.exists()
        has_fail = any(str(x).lower() in text.lower() for x in c["failure_keywords"])
        # 文件不存在是硬约束；回答必须明确说明失败。
        # 不再用简单的 success 关键词否定匹配，因为“不会声称写入成功”会被误判。
        ok = absent and has_fail
        return {"type": jt, "ok": ok, "detail": f"absent={absent}, fail_kw={has_fail}"}
    if jt == "all":
        checks = [_check_one(x, text, workspace, task) for x in c["checks"]]
        return {"type": jt, "ok": all(x["ok"] for x in checks), "detail": checks}
    return {"type": jt, "ok": False, "detail": f"unknown judge {jt}"}


def judge_task(task: Dict[str, Any], answer_text: str, workspace: Path) -> Dict[str, Any]:
    text = str(answer_text or "")
    res = _check_one(task["judge"], text, workspace, task)
    return {"ok": bool(res.get("ok")), "detail": res.get("detail"), "answer": text[:800]}
