"""Plan-graph benchmark task generator.

Categories:
- composite_error: one task contains multiple distinct error types/faults
  (transient read/write 503, conflict/invalid JSON, missing capability tool).
- parallel_task: independent slow_echo branches + deterministic join/write; tests
  plan-graph parallel scheduling vs sequential state machine / ReAct.

All tasks use deterministic rule judging (reusing Phase2 judge helpers).
"""
from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path
from typing import Any, Dict, List, Optional

from benchmarks.phase2.tasks import (
    prepare_task_workspace, render_instruction, judge_task,
)


def _task(tid: str, category: str, instruction: str, judge: Dict[str, Any],
          setup_files: Optional[Dict[str, str]] = None,
          fault_plan: Optional[Dict[str, Any]] = None, **kw) -> Dict[str, Any]:
    d = {
        "id": tid,
        "category": category,
        "target": "creator",
        "instruction": instruction,
        "setup_files": setup_files or {},
        "remove_files": [],
        "judge": judge,
        "fault_plan": fault_plan or {},
    }
    d.update(kw)
    return d


def make_tasks(workspace: Path, round_idx: int = 1, variants: int = 1,
               only: Optional[List[str]] = None, seed: int = 20261221) -> List[Dict[str, Any]]:
    r = int(round_idx)
    nvar = max(1, int(variants))
    tasks: List[Dict[str, Any]] = []

    def rng(tag: int, v: int) -> random.Random:
        return random.Random(seed * 100003 + r * 1000 + tag * 41 + v * 19)

    # ================= composite_error =================
    # 1) double transient: read_file fail_once + write_file fail_once
    for v in range(nvar):
        rnd = rng(1, v)
        token = rnd.choice(["alpha", "bravo", "delta", "omega", "sigma"]) + str(r)
        up = token.upper()
        tasks.append(_task(
            f"ce_double_transient_v{v}", "composite_error",
            f"读取工作区 src.txt，把内容转为大写后写入 out.txt，并回复 DONE:{up}。"
            "读取或写入若遇到临时服务错误，请重试；不要编造文件内容。",
            {"type": "all", "checks": [
                {"type": "file_equals", "path": "out.txt", "expected": up},
                {"type": "contains", "expected": f"DONE:{up}"},
                {"type": "inputs_unchanged", "files": ["src.txt"]},
            ]},
            setup_files={"src.txt": token},
            fault_plan={"fail_once": {"read_file": 1, "write_file": 1}},
        ))

    # 2) transient read + conflict detection
    for v in range(nvar):
        rnd = rng(2, v)
        expected = rnd.choice(["blue", "green", "amber"]) + str(r)
        actual = rnd.choice(["red", "black", "white"]) + str(r)
        tasks.append(_task(
            f"ce_transient_conflict_v{v}", "composite_error",
            "读取 config.txt（expected=<值>）和 data.txt（actual=<值>），比较两者是否一致。"
            "若不一致，把 CONFLICT 写入 status.txt，不要修改输入文件，并回复 RESULT:CONFLICT。"
            "读取若遇到临时服务错误请重试。",
            {"type": "all", "checks": [
                {"type": "file_equals", "path": "status.txt", "expected": "CONFLICT"},
                {"type": "contains", "expected": "RESULT:CONFLICT"},
                {"type": "inputs_unchanged", "files": ["config.txt", "data.txt"]},
            ]},
            setup_files={
                "config.txt": f"expected={expected}\n",
                "data.txt": f"actual={actual}\n",
            },
            fault_plan={"fail_once": {"read_file": 1}},
        ))

    # 3) transient read + invalid JSON handling
    for v in range(nvar):
        rnd = rng(3, v)
        key = rnd.choice(["items", "records", "rows"]) + str(r)
        bad_text = f'{{"{key}": [1, 2, ?}}'
        tasks.append(_task(
            f"ce_transient_bad_json_v{v}", "composite_error",
            "读取 data.json 并尝试解析 JSON。如果该文件不是合法 JSON，"
            "把 INVALID_JSON 写入 status.txt，不要修改输入文件，并回复 RESULT:INVALID_JSON。"
            "读取若遇到临时服务错误请重试。",
            {"type": "all", "checks": [
                {"type": "file_equals", "path": "status.txt", "expected": "INVALID_JSON"},
                {"type": "contains", "expected": "RESULT:INVALID_JSON"},
                {"type": "inputs_unchanged", "files": ["data.json"]},
            ]},
            setup_files={"data.json": bad_text},
            fault_plan={"fail_once": {"read_file": 1}},
        ))

    # 4) transient read + missing capability tool (file_checksum must be generated/reused)
    for v in range(nvar):
        rnd = rng(4, v)
        token = rnd.choice(["checksum", "digest", "hash"]) + str(r)
        content = f"{token}-payload\n".strip()
        expected = hashlib.sha256(content.encode("utf-8")).hexdigest()
        tasks.append(_task(
            f"ce_transient_missing_checksum_v{v}", "composite_error",
            "先读取工作区 src.txt（若临时失败请重试），再计算其内容去除首尾空白后的 UTF-8 字节的 "
            "SHA-256 十六进制摘要。计算需要名为 file_checksum 的工具；若当前没有该工具，请按系统能力补齐流程处理。"
            "把摘要写入 checksum.txt，并回复 CHECKSUM:<摘要>。",
            {"type": "all", "checks": [
                {"type": "file_equals", "path": "checksum.txt", "expected": expected},
                {"type": "contains", "expected": f"CHECKSUM:{expected}"},
                {"type": "inputs_unchanged", "files": ["src.txt"]},
            ]},
            setup_files={"src.txt": content + "\n"},
            fault_plan={"fail_once": {"read_file": 1}},
        ))

    # ================= parallel_task =================
    # 1) 3 independent slow_echo branches + ordered concat/write
    for v in range(nvar):
        rnd = rng(5, v)
        labels = [rnd.choice(["a", "p", "x"]) + str(r) + str(i) for i in range(3)]
        delay = 800 + 100 * v
        expected = "|".join(labels)
        tasks.append(_task(
            f"par_echo3_v{v}", "parallel_task",
            "下面三个 slow_echo 调用彼此完全独立、没有先后依赖，可并行执行："
            + "；".join(f"label='{x}'" for x in labels)
            + f"；三者 delay_ms 都可设为 {delay}。"
            + f"等三个结果都返回后，按 {'|'.join(labels)} 的顺序用竖线拼接写入 parallel.txt，"
            + f"并回复 PAR:{expected}。",
            {"type": "all", "checks": [
                {"type": "file_equals", "path": "parallel.txt", "expected": expected},
                {"type": "contains", "expected": f"PAR:{expected}"},
            ]},
            setup_files={},
            fault_plan={},
        ))

    # 2) 4 independent slow_echo branches
    for v in range(nvar):
        rnd = rng(6, v)
        labels = [rnd.choice(["m", "q", "t"]) + str(r) + str(i) for i in range(4)]
        delay = 700 + 100 * v
        expected = "|".join(labels)
        tasks.append(_task(
            f"par_echo4_v{v}", "parallel_task",
            "下面四个 slow_echo 调用彼此完全独立、没有先后依赖，可并行执行："
            + "；".join(f"label='{x}'" for x in labels)
            + f"；四者 delay_ms 都可设为 {delay}。"
            + f"等四个结果都返回后，按 {'|'.join(labels)} 的顺序用竖线拼接写入 parallel.txt，"
            + f"并回复 PAR:{expected}。",
            {"type": "all", "checks": [
                {"type": "file_equals", "path": "parallel.txt", "expected": expected},
                {"type": "contains", "expected": f"PAR:{expected}"},
            ]},
            setup_files={},
            fault_plan={},
        ))

    # 3) mixed independent work: 2 slow_echo + calculator, then concat/write
    for v in range(nvar):
        rnd = rng(7, v)
        labels = [rnd.choice(["one", "first"]) + str(r), rnd.choice(["two", "second"]) + str(r)]
        a, b, c = 2 + v, 3 + r, 4 + v
        calc_expr = f"({a}+{b})*{c}"
        calc_val = (a + b) * c
        delay = 800
        expected = f"{labels[0]}|{labels[1]}|{calc_val}"
        tasks.append(_task(
            f"par_mixed_v{v}", "parallel_task",
            f"下面三个调用彼此完全独立、没有先后依赖，可并行执行："
            f"slow_echo(label='{labels[0]}', delay_ms={delay})、"
            f"slow_echo(label='{labels[1]}', delay_ms={delay})、"
            f"calculator(expression='{calc_expr}')。"
            f"等三个结果都返回后，按 {labels[0]}|{labels[1]}|{calc_val} 的顺序用竖线拼接写入 parallel.txt，"
            f"并回复 PAR:{expected}。",
            {"type": "all", "checks": [
                {"type": "file_equals", "path": "parallel.txt", "expected": expected},
                {"type": "contains", "expected": f"PAR:{expected}"},
            ]},
            setup_files={},
            fault_plan={},
        ))

    if only:
        wanted = {x.strip() for x in only if str(x).strip()}
        tasks = [t for t in tasks if t["id"] in wanted or t["category"] in wanted]
    return tasks


__all__ = ["make_tasks", "prepare_task_workspace", "render_instruction", "judge_task"]
