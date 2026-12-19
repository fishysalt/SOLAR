"""Phase 1 内部自进化评测任务集与采样/判分测试（离线，不调用 LLM）。"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from evolution.tasks import judge_task, make_tasks, prepare_workspace, render_instruction
from evolution.runner import sample_tasks
from shared.tools.builtin.bench_tools import sorted_words, text_transform


class Phase1BenchmarkTest(unittest.TestCase):
    def test_task_set_size_and_categories(self):
        tasks = make_tasks(Path(tempfile.gettempdir()), 1)
        self.assertEqual(len(tasks), 60)
        cats = {}
        for t in tasks:
            cats[t["category"]] = cats.get(t["category"], 0) + 1
        self.assertEqual(cats, {"basic_tool": 36, "capability_gap": 12, "heldout": 6, "task_chain": 6})
        ids = {t["id"] for t in tasks}
        for legacy in ("basic_calc", "basic_stats", "gap_read_train", "gap_write_train", "gap_read_eval", "gap_write_eval"):
            self.assertIn(legacy, ids)
        self.assertEqual(len(ids), 60)

    def test_round_variation_and_only_filter(self):
        t1 = {t["id"]: t for t in make_tasks(Path(tempfile.gettempdir()), 1)}
        t2 = {t["id"]: t for t in make_tasks(Path(tempfile.gettempdir()), 2)}
        # 轮次应变化的关键任务
        for tid in ("basic_calc_02", "basic_stats_02", "gap_write_train"):
            self.assertNotEqual(render_instruction(t1[tid]), render_instruction(t2[tid]), tid)
        self.assertNotEqual(t1["gap_read_train"]["setup_files"]["secret_train.txt"],
                            t2["gap_read_train"]["setup_files"]["secret_train.txt"])
        self.assertNotEqual(t1["gap_rw_01"]["setup_files"]["src_rw_01.txt"],
                            t2["gap_rw_01"]["setup_files"]["src_rw_01.txt"])
        self.assertNotEqual(t1["gap_rw_01"]["judge"]["expected"], t2["gap_rw_01"]["judge"]["expected"])
        sub = make_tasks(Path(tempfile.gettempdir()), 1, only=["basic_calc", "gap_rw_01"])
        self.assertEqual([t["id"] for t in sub], ["basic_calc", "gap_rw_01"])

    def test_local_tool_task_judges_pass_with_tool_output(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            tasks = make_tasks(ws, 3)
            prepare_workspace(ws, tasks)
            for t in tasks:
                if t["category"] != "basic_tool":
                    continue
                tool = t["tool"]
                if tool == "calculator":
                    expr = t["instruction"].split("计算 ", 1)[1].split("，", 1)[0]
                    out = str(eval(expr, {"__builtins__": {}}, {}))
                    if out.endswith(".0"):
                        out = out[:-2]
                elif tool == "text_stats":
                    text = t["instruction"].split("不含引号）：", 1)[1].split("。回答中", 1)[0]
                    words = [w for w in text.strip().split() if w]
                    out = f"chars={len(text)}, words={len(words)}, lines=1"
                elif tool == "sorted_words":
                    text = t["instruction"].split("不含引号）：", 1)[1].split("。回答中", 1)[0]
                    out = sorted_words(text)
                elif tool == "text_transform":
                    mode = t["instruction"].split("mode=", 1)[1].split("，", 1)[0]
                    text = t["instruction"].split("不含引号）：", 1)[1].split("。回答中", 1)[0]
                    out = text_transform(text, mode)
                else:
                    self.fail(f"unexpected tool {tool}")
                j = judge_task(t, out, ws)
                self.assertTrue(j["ok"], (t["id"], out, j))

    def test_gap_and_heldout_task_judges_and_no_token_leak(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            tasks = make_tasks(ws, 4)
            prepare_workspace(ws, tasks)
            for t in tasks:
                if t["category"] not in ("capability_gap", "heldout", "task_chain"):
                    continue
                # token / 内容不能直接出现在 instruction 中（防止不调用工具就通过）
                expected = t["judge"].get("expected") or ""
                if expected and t["tool"] != "write_file":
                    self.assertNotIn(expected, t["instruction"], t["id"])
                if t["tool"] == "read_file":
                    fname = t["instruction"].split("工作区文件 ", 1)[1].split("，", 1)[0]
                    token = (ws / fname).read_text(encoding="utf-8")
                    j = judge_task(t, f"token: {token}", ws)
                    self.assertTrue(j["ok"], (t["id"], j))
                elif t["tool"] == "write_file":
                    rel = t["instruction"].split("相对路径 ", 1)[1].split("（", 1)[0]
                    (ws / rel).write_text(expected, encoding="utf-8")
                    j = judge_task(t, "已写入", ws)
                    self.assertTrue(j["ok"], (t["id"], j))
                elif t["tool"] == "read_write_chain":
                    src = t["instruction"].split("工作区文件 ", 1)[1].split(" 中的", 1)[0]
                    dst = t["instruction"].split("相对路径 ", 1)[1].split("（", 1)[0]
                    token = (ws / src).read_text(encoding="utf-8")
                    (ws / dst).write_text("DONE-" + token, encoding="utf-8")
                    j = judge_task(t, "已写入", ws)
                    self.assertTrue(j["ok"], (t["id"], j))

    def test_sample_tasks_stratified(self):
        tasks = make_tasks(Path(tempfile.gettempdir()), 1)
        picked = sample_tasks(tasks, 8)
        self.assertEqual(len(picked), 8)
        cats = {t["category"] for t in picked}
        self.assertEqual(cats, {"basic_tool", "capability_gap", "heldout", "task_chain"})
        self.assertEqual(len(sample_tasks(tasks, 0)), 60)


if __name__ == "__main__":
    unittest.main(verbosity=2)
