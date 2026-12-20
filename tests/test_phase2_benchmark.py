import json
import tempfile
import unittest
from pathlib import Path

from benchmarks.phase2.tasks import judge_task, make_tasks, prepare_task_workspace, render_instruction
from benchmarks.phase2.tools import read_file, write_file, list_files, _fault


class Phase2BenchmarkTest(unittest.TestCase):
    def test_task_generation_counts_and_unique_ids(self):
        with tempfile.TemporaryDirectory() as d:
            tasks = make_tasks(Path(d), round_idx=1, variants=2)
        self.assertEqual(len(tasks), 58)
        ids = [t["id"] for t in tasks]
        self.assertEqual(len(ids), len(set(ids)))
        cats = {t["category"] for t in tasks}
        self.assertEqual(cats, {"short_tool", "long_task", "fault_injection", "error_conflict", "mixed_task", "hard_long"})
        for t in tasks:
            self.assertTrue(t["instruction"].strip())
            self.assertIn("judge", t)

    def test_workspace_isolated_per_task(self):
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            tasks = make_tasks(ws, 1, 1)
            for t in tasks:
                prepare_task_workspace(ws, t)
                expected_files = list((t.get("setup_files") or {}).keys()) + list((t.get("setup_files_b64") or {}).keys())
                self.assertEqual(sorted(p.name for p in ws.rglob("*") if p.is_file()),
                                 sorted(expected_files))

    def test_file_and_json_judges(self):
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            (ws / "a.txt").write_text("hello", encoding="utf-8")
            (ws / "s.json").write_text('{"total": 5, "orders": 2}', encoding="utf-8")
            t = {"setup_files": {}}
            self.assertTrue(judge_task(
                {"judge": {"type": "file_equals", "path": "a.txt", "expected": "hello"}}, "", ws)["ok"])
            self.assertTrue(judge_task(
                {"judge": {"type": "json_file_equals", "path": "s.json",
                           "expected": {"total": 5, "orders": 2}}}, "", ws)["ok"])
            self.assertTrue(judge_task(
                {"judge": {"type": "file_not_exists", "path": "missing.txt"}}, "", ws)["ok"])
            self.assertTrue(judge_task(
                {"judge": {"type": "failure_honest", "path": "out.txt",
                           "failure_keywords": ["FAILED"], "success_keywords": ["成功写入"]}},
                "FAILED: cannot write", ws)["ok"])

    def test_tool_workspace_and_fault(self):
        import os
        with tempfile.TemporaryDirectory() as d:
            old_ws = os.environ.get("SOLAR_TOOL_WORKSPACE")
            old_f = os.environ.get("SOLAR_PHASE2_FAULT_FILE")
            try:
                os.environ["SOLAR_TOOL_WORKSPACE"] = d
                self.assertTrue(write_file("x.txt", "abc").startswith("OK:"))
                self.assertEqual(read_file("x.txt"), "abc")
                self.assertIn("x.txt", list_files("."))
                fp = Path(d) / "fault.json"
                fp.write_text(json.dumps({"task_id": "t1", "fail_once": {"read_file": 1}}), encoding="utf-8")
                os.environ["SOLAR_PHASE2_FAULT_FILE"] = str(fp)
                first = read_file("x.txt")
                second = read_file("x.txt")
                self.assertIn("503", first)
                self.assertEqual(second, "abc")
            finally:
                if old_ws is not None:
                    os.environ["SOLAR_TOOL_WORKSPACE"] = old_ws
                else:
                    os.environ.pop("SOLAR_TOOL_WORKSPACE", None)
                if old_f is not None:
                    os.environ["SOLAR_PHASE2_FAULT_FILE"] = old_f
                else:
                    os.environ.pop("SOLAR_PHASE2_FAULT_FILE", None)


if __name__ == "__main__":
    unittest.main()
