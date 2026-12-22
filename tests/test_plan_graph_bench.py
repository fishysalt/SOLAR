"""Offline tests for the plan-graph benchmark tasks/tools/judging."""

import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.plan_graph_eval.tasks import (
    make_tasks, prepare_task_workspace, judge_task, render_instruction,
)
from benchmarks.plan_graph_eval.tools import slow_echo, EVAL_TOOL_FUNCS
from benchmarks.plan_graph_eval import reporting


class PlanGraphBenchTasksTest(unittest.TestCase):
    def test_task_set_counts_and_categories(self):
        with tempfile.TemporaryDirectory() as td:
            tasks = make_tasks(Path(td), round_idx=1, variants=1)
            self.assertEqual(len(tasks), 7)
            ids = [t["id"] for t in tasks]
            self.assertEqual(len(ids), len(set(ids)))
            cats = {t["category"] for t in tasks}
            self.assertEqual(cats, {"composite_error", "parallel_task"})
            comp = [t for t in tasks if t["category"] == "composite_error"]
            par = [t for t in tasks if t["category"] == "parallel_task"]
            self.assertEqual(len(comp), 4)
            self.assertEqual(len(par), 3)
            # all composite tasks contain at least one injected fault
            for t in comp:
                self.assertTrue(t.get("fault_plan"), t["id"])

    def test_conflict_and_parallel_judging(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            tasks = make_tasks(ws, 1, 1)
            conflict = next(t for t in tasks if t["id"] == "ce_transient_conflict_v0")
            prepare_task_workspace(ws, conflict)
            (ws / "status.txt").write_text("CONFLICT", encoding="utf-8")
            res = judge_task(conflict, "RESULT:CONFLICT", ws)
            self.assertTrue(res["ok"], res)
            # modifying input must fail
            (ws / "data.txt").write_text("changed", encoding="utf-8")
            res2 = judge_task(conflict, "RESULT:CONFLICT", ws)
            self.assertFalse(res2["ok"])

            par = next(t for t in tasks if t["id"] == "par_echo3_v0")
            prepare_task_workspace(ws, par)
            labels = re.findall(r"label='([^']+)'", par["instruction"])
            self.assertEqual(len(labels), 3)
            expected = "|".join(labels)
            (ws / "parallel.txt").write_text(expected, encoding="utf-8")
            res3 = judge_task(par, f"PAR:{expected}", ws)
            self.assertTrue(res3["ok"], res3)
            self.assertFalse(judge_task(par, "PAR:wrong", ws)["ok"])

    def test_fault_injection_shared_across_arms(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            tasks = make_tasks(ws, 1, 1)
            task = next(t for t in tasks if t["id"] == "ce_double_transient_v0")
            prepare_task_workspace(ws, task)
            fault_file = ws / "fault.json"
            fault_file.write_text(json.dumps({"task_id": "t_fault", **task["fault_plan"]}), encoding="utf-8")
            old_ws, old_ff = os.environ.get("SOLAR_TOOL_WORKSPACE"), os.environ.get("SOLAR_PHASE2_FAULT_FILE")
            os.environ["SOLAR_TOOL_WORKSPACE"] = str(ws)
            os.environ["SOLAR_PHASE2_FAULT_FILE"] = str(fault_file)
            try:
                # reset counter by using fresh task_id
                r1 = EVAL_TOOL_FUNCS["read_file"]("src.txt")
                r2 = EVAL_TOOL_FUNCS["read_file"]("src.txt")
                self.assertIn("Error: injected transient", r1)
                self.assertNotIn("Error:", r2)
            finally:
                if old_ws is None:
                    os.environ.pop("SOLAR_TOOL_WORKSPACE", None)
                else:
                    os.environ["SOLAR_TOOL_WORKSPACE"] = old_ws
                if old_ff is None:
                    os.environ.pop("SOLAR_PHASE2_FAULT_FILE", None)
                else:
                    os.environ["SOLAR_PHASE2_FAULT_FILE"] = old_ff

    def test_slow_echo_deterministic(self):
        self.assertEqual(slow_echo("alpha", 0), "alpha")
        self.assertEqual(slow_echo("beta", 1), "beta")

    def test_summary_paired_comparison_and_report(self):
        rows = [
            {"arm": "solar_plan", "round": 1, "task": "t1", "category": "c", "passed": True,
             "elapsed_s": 2.0, "tokens": 100, "llm_calls": 1, "tool_calls": 1, "repair_count": 0},
            {"arm": "solar_plan", "round": 1, "task": "t2", "category": "c", "passed": False,
             "elapsed_s": 4.0, "tokens": 200, "llm_calls": 2, "tool_calls": 2, "repair_count": 0},
            {"arm": "solar_legacy", "round": 1, "task": "t1", "category": "c", "passed": True,
             "elapsed_s": 5.0, "tokens": 400, "llm_calls": 4, "tool_calls": 3, "repair_count": 0},
            {"arm": "solar_legacy", "round": 1, "task": "t2", "category": "c", "passed": True,
             "elapsed_s": 7.0, "tokens": 600, "llm_calls": 6, "tool_calls": 4, "repair_count": 0},
        ]
        summary = reporting.summarize(rows, 1, {"run_id": "unit", "provider": "x", "model": "y",
                                                "temperature": 0, "rounds": 1, "variants": 1,
                                                "arms": ["solar_plan", "solar_legacy"]})
        cmp = summary["comparisons"]["solar_plan_minus_solar_legacy"]
        self.assertEqual(cmp["paired"]["n"], 2)
        self.assertEqual(cmp["paired"]["plan_only_pass"], 0)
        self.assertEqual(cmp["paired"]["other_only_pass"], 1)
        self.assertEqual(cmp["paired"]["delta_pp"], -50.0)
        self.assertEqual(cmp["tokens_pct"], -70.0)
        with tempfile.TemporaryDirectory() as td:
            p = reporting.write_report(Path(td), summary, rows)
            text = Path(p).read_text(encoding="utf-8")
            self.assertIn("配对对比", text)
            self.assertIn("solar_plan_minus_solar_legacy", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
