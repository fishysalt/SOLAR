"""Conductor 主任务确认结束：按钮确认 + 等待超时自动结束。"""

import asyncio
import os
import sys
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["SOLAR_DISABLE_REDIS"] = "1"
os.environ["SOLAR_JUDGE_AUTO_RESTART"] = "0"
os.environ["LANGFUSE_TRACING_ENABLED"] = "false"

from conductor.agent import ConductorAgent, Task
from shared.states.handlers.common import TaskStatus


def _make_conductor():
    c = ConductorAgent.__new__(ConductorAgent)
    c.name = "conductor"
    c._tasks = {}
    c._user_tasks = {}
    c._task_lock = threading.Lock()
    c._auto_complete_timers = {}
    c._pending_subtasks = {}
    c._log_activity = lambda *a, **k: None
    c._emit_process = lambda *a, **k: None
    c.completed_calls = []

    async def fake_complete(task, data):
        c.completed_calls.append((task.task_id, data.get("by")))
        task.status = TaskStatus.COMPLETED
        task.completed_at = datetime.now()
        return {"status": "success", "message": task.final_result or "任务已完成"}

    c._handle_complete = fake_complete
    return c


def _add_awaiting_task(c, task_id="task_await", timeout_env="300"):
    t = Task(task_id, "u", "instruction")
    t.status = TaskStatus.AWAITING_CONFIRMATION
    t.final_result = "已完成结果"
    t.awaiting_since = datetime.now()
    c._tasks[task_id] = t
    c._user_tasks.setdefault("u", []).append(task_id)
    return t


class ConductorCompletionTest(unittest.TestCase):
    def test_confirm_button_completes_task_and_marks_state(self):
        c = _make_conductor()
        t = _add_awaiting_task(c)
        res = asyncio.run(c.confirm_task("task_await"))
        self.assertEqual(res["status"], "ok", res)
        self.assertEqual(t.status, TaskStatus.COMPLETED)
        self.assertEqual(c.completed_calls, [("task_await", "user_button")])
        self.assertIn("complete", t.state_path)
        self.assertIsNone(t.awaiting_since)
        # 重复确认幂等
        res2 = asyncio.run(c.confirm_task("task_await"))
        self.assertEqual(res2["status"], "ok")
        self.assertTrue(res2.get("already_completed"))
        self.assertEqual(len(c.completed_calls), 1)

    def test_confirm_non_awaiting_returns_warning(self):
        c = _make_conductor()
        t = Task("t_run", "u", "instruction")
        t.status = TaskStatus.RUNNING
        c._tasks["t_run"] = t
        res = asyncio.run(c.confirm_task("t_run"))
        self.assertEqual(res["status"], "warning")
        self.assertEqual(t.status, TaskStatus.RUNNING)
        self.assertEqual(c.completed_calls, [])

    def test_auto_complete_timeout(self):
        c = _make_conductor()
        t = _add_awaiting_task(c, "t_auto")

        async def run():
            with patch.dict(os.environ, {"SOLAR_AWAITING_CONFIRMATION_TIMEOUT": "0.15"}):
                c._schedule_auto_complete("t_auto")
                await asyncio.sleep(0.45)

        asyncio.run(run())
        self.assertEqual(t.status, TaskStatus.COMPLETED)
        self.assertEqual(c.completed_calls, [("t_auto", "timeout")])
        self.assertIsNone(t.awaiting_since)

    def test_timeout_disabled_by_zero_env(self):
        c = _make_conductor()
        t = _add_awaiting_task(c, "t_noauto")

        async def run():
            with patch.dict(os.environ, {"SOLAR_AWAITING_CONFIRMATION_TIMEOUT": "0"}):
                c._schedule_auto_complete("t_noauto")
                await asyncio.sleep(0.2)

        asyncio.run(run())
        self.assertEqual(t.status, TaskStatus.AWAITING_CONFIRMATION)
        self.assertEqual(c.completed_calls, [])
        self.assertNotIn("t_noauto", c._auto_complete_timers)

    def test_task_to_dict_contains_timeout_and_awaiting_since(self):
        with patch.dict(os.environ, {"SOLAR_AWAITING_CONFIRMATION_TIMEOUT": "300"}):
            t = Task("t_d", "u", "instruction")
            t.status = TaskStatus.AWAITING_CONFIRMATION
            t.awaiting_since = datetime.now()
            d = t.to_dict()
        self.assertEqual(d["status"], "awaiting_confirmation")
        self.assertEqual(d["awaiting_timeout_s"], 300.0)
        self.assertTrue(d["awaiting_since"])

    def test_handle_conductor_reply_sets_awaiting_since(self):
        from shared.states.handlers.conductor_reply import handle_conductor_reply
        c = _make_conductor()
        t = Task("t_r", "u", "instruction")
        t.status = TaskStatus.RUNNING
        c._tasks["t_r"] = t
        c._update_task_status = lambda task_id, status: setattr(c._tasks[task_id], "status", status)
        asyncio.run(handle_conductor_reply(c, t, {"content": "结果"}))
        self.assertEqual(t.status, TaskStatus.AWAITING_CONFIRMATION)
        self.assertIsNotNone(t.awaiting_since)
        self.assertEqual(t.final_result, "结果")


if __name__ == "__main__":
    unittest.main(verbosity=2)
