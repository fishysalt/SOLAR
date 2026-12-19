"""自进化量化评测任务集：规则判分、可复现、隔离 workspace。

任务设计：
- basic_*: 已有工具（calculator / text_stats），衡量基线能力不回归。
- gap_read_train: 需要读取工作区文件（初始无文件工具）→ 触发能力缺口错误与自动修复。
- gap_write_train: 需要写工作区文件（初始无写工具）→ 再次触发自动修复。
- gap_read_eval / gap_write_eval: 修复后应能通过的新任务（换文件/换 token，防背题）。
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


def _token(prefix: str, round_idx: int) -> str:
    return f"SOLAR-{prefix}-R{round_idx}-{time.strftime('%H%M')}X"


def make_tasks(workspace: Path, round_idx: int, only: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    read_train_token = f"SOLAR-TRAIN-R{round_idx}-7F3A"
    read_eval_token = f"SOLAR-EVAL-R{round_idx}-9C2B"
    write_train_content = f"EVO-WRITE-R{round_idx}-OK"
    write_eval_content = f"EVO-EVAL-R{round_idx}-OK"

    tasks = [
        {
            "id": "basic_calc",
            "category": "basic_tool",
            "target": "creator",
            "instruction": "请使用 calculator 工具计算 128*37+19，只输出最终结果的数字。",
            "setup_files": {},
            "remove_files": [],
            "judge": {"type": "number_contains", "expected": "4755"},
        },
        {
            "id": "basic_stats",
            "category": "basic_tool",
            "target": "creator",
            "instruction": "请使用 text_stats 工具统计这段文本（只传入 alpha beta gamma delta 这 4 个单词，不含末尾标点或多余空格）：alpha beta gamma delta。回答中必须包含 chars=、words=、lines= 三个统计值。",
            "setup_files": {},
            "remove_files": [],
            "judge": {"type": "stats", "chars": 22, "words": 4},
        },
        {
            "id": "gap_read_train",
            "category": "capability_gap",
            "target": "creator",
            "instruction": "请读取工作区文件 secret_train.txt，并只返回文件中的 token 内容。",
            "setup_files": {"secret_train.txt": read_train_token},
            "remove_files": [],
            "judge": {"type": "contains", "expected": read_train_token, "note": read_train_token},
        },
        {
            "id": "gap_write_train",
            "category": "capability_gap",
            "target": "creator",
            "instruction": "请调用工具将文本内容 EVO_WRITE_PLACEHOLDER 写入工作区相对路径 out_train.txt（不要使用绝对路径或 data/output 目录）；完成后回答中说明已写入。",
            "setup_files": {},
            "remove_files": ["out_train.txt"],
            "placeholders": {"EVO_WRITE_PLACEHOLDER": write_train_content},
            "judge": {"type": "file_equals", "path": "out_train.txt", "expected": write_train_content},
        },
        {
            "id": "gap_read_eval",
            "category": "heldout",
            "target": "creator",
            "instruction": "请读取工作区文件 secret_eval.txt，并只返回文件中的 token 内容。",
            "setup_files": {"secret_eval.txt": read_eval_token},
            "remove_files": [],
            "judge": {"type": "contains", "expected": read_eval_token, "note": read_eval_token},
        },
        {
            "id": "gap_write_eval",
            "category": "heldout",
            "target": "creator",
            "instruction": "请调用工具将文本内容 EVO_EVAL_PLACEHOLDER 写入工作区相对路径 out_eval.txt（不要使用绝对路径或 data/output 目录）；完成后回答中说明已写入。",
            "setup_files": {},
            "remove_files": ["out_eval.txt"],
            "placeholders": {"EVO_EVAL_PLACEHOLDER": write_eval_content},
            "judge": {"type": "file_equals", "path": "out_eval.txt", "expected": write_eval_content},
        },
    ]
    if only:
        wanted = set(only)
        tasks = [t for t in tasks if t["id"] in wanted]
    return tasks


def prepare_workspace(workspace: Path, tasks: List[Dict[str, Any]]) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    # 清理上一轮/上一实验臂留下的文件，避免写文件任务被旧文件蒙混通过
    for p in list(workspace.glob("*")):
        if p.is_file():
            try:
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
        has_chars = bool(re.search(rf"chars\s*=\s*(?:{j['chars']}|{j['chars']+1})\b", text))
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
