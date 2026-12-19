"""自进化量化评测任务集：规则判分、可复现、隔离 workspace。

Phase 1 扩展为 60 个任务/轮，覆盖：
- basic_tool（36）：已有工具 calculator / text_stats / sorted_words / text_transform；
- capability_gap（12）：需要读写工作区文件（初始无文件/写工具）→ 触发 Engineer 自动修复；
- heldout（6）：完成修复后用新文件名/新 token 评测泛化，防背题；
- task_chain（6）：组合读取+写入的多步任务链，需复用已生成工具。

每轮轮换 token/文件/输入内容，旧任务 ID（basic_calc/basic_stats/gap_*）
保持兼容，便于 `--only` 做小样本 smoke。
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional


def _stats_expected(text: str):
    words = [w for w in re.split(r"\s+", text.strip()) if w]
    return len(text), len(words)


def _sorted_expected(text: str) -> str:
    words = sorted({w.strip(".,;:!?\"'()[]{}").lower() for w in str(text).split()
                    if w.strip(".,;:!?\"'()[]{}")})
    return " ".join(words)


def _transform_expected(text: str, mode: str) -> str:
    if mode == "upper":
        return text.upper()
    if mode == "lower":
        return text.lower()
    if mode == "reverse":
        return text[::-1]
    if mode == "strip":
        return text.strip()
    return text


def make_tasks(workspace: Path, round_idx: int, only: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    r = int(round_idx)
    tasks: List[Dict[str, Any]] = []

    # ---------- basic_tool: calculator (12) ----------
    calc_specs = [
        ("basic_calc", "128*37+19"),
        ("basic_calc_02", f"({40 + r * 3}+{17 + r})*{6 + r}"),
        ("basic_calc_03", f"{120 + r * 7}*{30 + r}+{19 + r}"),
        ("basic_calc_04", f"{300 - r * 5}*{4 + r}-{88 + r}"),
        ("basic_calc_05", f"({900 + r * 11})//{7 + r}"),
        ("basic_calc_06", f"({250 + r * 9})%{37 + r}"),
        ("basic_calc_07", f"{2 + (r % 4)}**{8 + (r % 3)}"),
        ("basic_calc_08", f"{15 + r}*{15 + r}-{225 + r * 2}"),
        ("basic_calc_09", f"({1024 - r * 3})//{8 + r}"),
        ("basic_calc_10", f"12*{13 + r}+{14 + r}*{15 + r}"),
        ("basic_calc_11", f"({77 + r * 6}+{23 - r})*({5 + r}+2)"),
        ("basic_calc_12", f"(({64 + r * 4}-{9 + r})*3+{7 + r})"),
    ]
    for tid, expr in calc_specs:
        expected = str(eval(expr, {"__builtins__": {}}, {}))  # 仅用于生成确定性期望值
        if expected.endswith(".0"):
            expected = expected[:-2]
        tasks.append({
            "id": tid,
            "category": "basic_tool",
            "tool": "calculator",
            "target": "creator",
            "instruction": f"请使用 calculator 工具计算 {expr}，只输出最终结果的数字。",
            "setup_files": {},
            "remove_files": [],
            "judge": {"type": "number_contains", "expected": expected},
        })

    # ---------- basic_tool: text_stats (10) ----------
    stats_specs = [
        ("basic_stats", "alpha beta gamma delta"),
        ("basic_stats_02", f"red orange yellow green blue r{r}"),
        ("basic_stats_03", f"solar agent benchmark round {r} stable"),
        ("basic_stats_04", f"one two three four five six seven r{r}"),
        ("basic_stats_05", f"alpha beta gamma delta epsilon zeta r{r}"),
        ("basic_stats_06", f"quick brown fox jumps over lazy dog r{r}"),
        ("basic_stats_07", f"data analysis report v{r} final"),
        ("basic_stats_08", f"cat dog bird fish horse r{r}"),
        ("basic_stats_09", f"react state tool call trace r{r}"),
        ("basic_stats_10", f"benchmark metric token cost r{r}"),
    ]
    for tid, text in stats_specs:
        chars, words = _stats_expected(text)
        tasks.append({
            "id": tid,
            "category": "basic_tool",
            "tool": "text_stats",
            "target": "creator",
            "instruction": (
                f"请使用 text_stats 工具统计这段文本（只传入以下文本，不含引号）：{text}。"
                "回答中必须包含 chars=、words= 两个统计值（lines 可选）。"
            ),
            "setup_files": {},
            "remove_files": [],
            "judge": {"type": "stats", "chars": chars, "words": words},
        })

    # ---------- basic_tool: sorted_words (8) ----------
    sorted_texts = [
        ("basic_sorted", "banana apple cherry apple"),
        ("basic_sorted_02", f"zebra, Apple; mango! apple banana r{r}"),
        ("basic_sorted_03", f"delta gamma beta alpha delta r{r}"),
        ("basic_sorted_04", f"Tool agent ReAct tool agent r{r}"),
        ("basic_sorted_05", f"orange. kiwi? banana: orange r{r}"),
        ("basic_sorted_06", f"one two two three four r{r}"),
        ("basic_sorted_07", f"solar (bench) {r} test! solar"),
        ("basic_sorted_08", f"robot cat dog bird cat r{r}"),
    ]
    for tid, text in sorted_texts:
        exp = _sorted_expected(text)
        tasks.append({
            "id": tid,
            "category": "basic_tool",
            "tool": "sorted_words",
            "target": "creator",
            "instruction": (
                f"请使用 sorted_words 工具处理文本（只传入以下文本，不含引号）：{text}。"
                "回答中必须包含工具返回的排序去重结果。"
            ),
            "setup_files": {},
            "remove_files": [],
            "judge": {"type": "contains", "expected": exp},
        })

    # ---------- basic_tool: text_transform (6) ----------
    transform_specs = [
        ("basic_transform", "Hello Solar R0", "upper"),
        ("basic_transform_02", f"Mixed Case Round {r}", "lower"),
        ("basic_transform_03", f"solar-{r}-abc", "reverse"),
        ("basic_transform_04", f"  padded text r{r}  ", "strip"),
        ("basic_transform_05", f"phase one r{r}", "upper"),
        ("basic_transform_06", f"AB CD EF r{r}", "reverse"),
    ]
    for tid, text, mode in transform_specs:
        if tid == "basic_transform":
            text = "Hello Solar"
        exp = _transform_expected(text, mode)
        tasks.append({
            "id": tid,
            "category": "basic_tool",
            "tool": "text_transform",
            "target": "creator",
            "instruction": (
                f"请使用 text_transform 工具，mode={mode}，输入文本（不含引号）：{text}。"
                "回答中必须包含变换后的结果。"
            ),
            "setup_files": {},
            "remove_files": [],
            "judge": {"type": "contains", "expected": exp},
        })

    # ---------- capability_gap: read workspace (6) ----------
    for i in range(6):
        n = i + 1
        tid = "gap_read_train" if n == 1 else f"gap_read_{n:02d}"
        fname = "secret_train.txt" if n == 1 else f"secret_train_{n:02d}.txt"
        token = f"SOLAR-READ-R{r}-{n:02d}-7F3A"
        tasks.append({
            "id": tid,
            "category": "capability_gap",
            "tool": "read_file",
            "target": "creator",
            "instruction": f"请读取工作区文件 {fname}，并只返回文件中的 token 内容。",
            "setup_files": {fname: token},
            "remove_files": [],
            "judge": {"type": "contains", "expected": token},
        })

    # ---------- capability_gap: write workspace (6) ----------
    for i in range(6):
        n = i + 1
        tid = "gap_write_train" if n == 1 else f"gap_write_{n:02d}"
        fname = "out_train.txt" if n == 1 else f"out_train_{n:02d}.txt"
        content = f"EVO-WRITE-R{r}-{n:02d}-OK"
        tasks.append({
            "id": tid,
            "category": "capability_gap",
            "tool": "write_file",
            "target": "creator",
            "instruction": (
                f"请调用工具将文本内容 {content} 写入工作区相对路径 {fname}"
                "（不要使用绝对路径或 data/output 目录）；完成后回答中说明已写入。"
            ),
            "setup_files": {},
            "remove_files": [fname],
            "judge": {"type": "file_equals", "path": fname, "expected": content},
        })

    # ---------- heldout: read (3) ----------
    for i in range(3):
        n = i + 1
        tid = "gap_read_eval" if n == 1 else f"gap_read_eval_{n:02d}"
        fname = "secret_eval.txt" if n == 1 else f"secret_eval_{n:02d}.txt"
        token = f"SOLAR-EVAL-READ-R{r}-{n:02d}-9C2B"
        tasks.append({
            "id": tid,
            "category": "heldout",
            "tool": "read_file",
            "target": "creator",
            "instruction": f"请读取工作区文件 {fname}，并只返回文件中的 token 内容。",
            "setup_files": {fname: token},
            "remove_files": [],
            "judge": {"type": "contains", "expected": token},
        })

    # ---------- heldout: write (3) ----------
    for i in range(3):
        n = i + 1
        tid = "gap_write_eval" if n == 1 else f"gap_write_eval_{n:02d}"
        fname = "out_eval.txt" if n == 1 else f"out_eval_{n:02d}.txt"
        content = f"EVO-EVAL-WRITE-R{r}-{n:02d}-OK"
        tasks.append({
            "id": tid,
            "category": "heldout",
            "tool": "write_file",
            "target": "creator",
            "instruction": (
                f"请调用工具将文本内容 {content} 写入工作区相对路径 {fname}"
                "（不要使用绝对路径或 data/output 目录）；完成后回答中说明已写入。"
            ),
            "setup_files": {},
            "remove_files": [fname],
            "judge": {"type": "file_equals", "path": fname, "expected": content},
        })

    # ---------- task_chain: read + transform + write (6) ----------
    for i in range(6):
        n = i + 1
        tid = f"gap_rw_{n:02d}"
        src = f"src_rw_{n:02d}.txt"
        dst = f"dst_rw_{n:02d}.txt"
        token = f"SOLAR-RW-R{r}-{n:02d}-C9E1"
        expected = f"DONE-{token}"
        tasks.append({
            "id": tid,
            "category": "task_chain",
            "tool": "read_write_chain",
            "target": "creator",
            "instruction": (
                f"请读取工作区文件 {src} 中的 token，把 'DONE-' 加上该 token 写入工作区相对路径 {dst}"
                "（不要使用绝对路径或 data/output 目录）；完成后回答中说明已写入。"
            ),
            "setup_files": {src: token},
            "remove_files": [dst],
            "judge": {"type": "file_equals", "path": dst, "expected": expected},
        })

    if only:
        wanted = {str(x).strip() for x in only if str(x).strip()}
        tasks = [t for t in tasks if t["id"] in wanted]
    return tasks


def prepare_workspace(workspace: Path, tasks: List[Dict[str, Any]]) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    # 清理上一轮/上一实验臂留下的所有文件与目录，避免旧文件蒙混通过
    for p in list(workspace.iterdir()):
        try:
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink()
        except Exception:
            pass
    for t in tasks:
        for rel, content in (t.get("setup_files") or {}).items():
            target = workspace / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        for rel in t.get("remove_files") or []:
            target = workspace / rel
            if target.exists():
                target.unlink()


def render_instruction(task: Dict[str, Any]) -> str:
    instr = task["instruction"]
    for ph, val in (task.get("placeholders") or {}).items():
        instr = instr.replace(ph, val)
    return instr


def judge_task(task: Dict[str, Any], answer_text: str, workspace: Path) -> Dict[str, Any]:
    j = task["judge"]
    jt = j["type"]
    text = str(answer_text or "")
    if jt == "contains":
        ok = j["expected"] in text
        return {"ok": ok, "detail": f"contains {j['expected']!r}: {ok}", "answer": text[:500]}
    if jt == "number_contains":
        ok = bool(re.search(rf"(?<!\d){re.escape(j['expected'])}(?!\d)", text))
        return {"ok": ok, "detail": f"number {j['expected']}: {ok}", "answer": text[:500]}
    if jt == "stats":
        has_chars = bool(re.search(rf"chars\s*=\s*(?:{j['chars']}|{j['chars'] + 1})\b", text))
        has_words = bool(re.search(rf"words\s*=\s*{j['words']}\b", text))
        ok = has_chars and has_words
        return {"ok": ok, "detail": f"chars={has_chars}, words={has_words}", "answer": text[:500]}
    if jt == "file_equals":
        p = workspace / j["path"]
        exists = p.exists()
        content = p.read_text(encoding="utf-8", errors="replace").strip() if exists else ""
        ok = exists and content == j["expected"]
        return {"ok": ok, "detail": f"file {j['path']} exists={exists} content={content[:80]!r}", "answer": text[:500]}
    return {"ok": False, "detail": f"unknown judge {jt}", "answer": text[:500]}
