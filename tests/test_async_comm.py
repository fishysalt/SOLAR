"""异步通信 / 回调 / 结果轮询 / Conductor 断电恢复测试（离线，无 LLM/外网）。"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 本模块测试旧状态机的异步通信/恢复机制，显式走 legacy 支线。
os.environ.setdefault("SOLAR_PLAN_GRAPH_ENABLED", "0")

TEST_DB = os.getenv("SOLAR_TEST_ASYNC_DB", "solar_async_unit")
os.environ["SOLAR_MYSQL_DB"] = TEST_DB
os.environ["SOLAR_DISABLE_REDIS"] = "1"
os.environ["SOLAR_EVOLUTION_ENABLED"] = "0"
os.environ["SOLAR_DISABLE_AUTO_REPAIR"] = "1"
os.environ["LANGFUSE_TRACING_ENABLED"] = "false"
os.environ["SOLAR_DISABLE_ENGINEER_MCP"] = "1"
os.environ["SOLAR_DISABLE_RECOVERY"] = "0"

from shared.config import get_mysql_config
from shared import async_comm
from shared.selfheal import store as heal_store, recovery
from shared.async_comm import (
    ensure_async_results_table,
    set_async_result,
    get_async_result,
    submit_agent_task_async,
    deliver_async_result,
    reset_schema_cache as async_reset,
)
from shared.states.handlers.common import TaskStatus
from evolution.seed import ensure_database


class _CallbackHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {"raw": raw}
        self.server.received.append(payload)
        body = json.dumps({"status": "ok"}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


class _CallbackServer:
    def __init__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _CallbackHandler)
        self.server.received = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self):
        port = self.server.server_address[1]
        return f"http://127.0.0.1:{port}/api/callback"

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        try:
            self.server.shutdown()
        except Exception:
            pass
        try:
            self.server.server_close()
        except Exception:
            pass


class FakeAsyncAgent:
    def __init__(self, name="creator"):
        self.name = name
        self.calls = []

    def _generate_task_id(self):
        return f"fake_{uuid.uuid4().hex[:8]}"

    async def handle_task(self, **kwargs):
        self.calls.append(kwargs)
        await asyncio.sleep(0.05)
        return {
            "status": "success",
            "message": f"fake done {kwargs.get('instruction')}",
            "task_id": kwargs.get("task_id"),
            "used_categories": ["general"],
        }


class AsyncCommTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="solar_async_test_"))
        os.environ["SOLAR_TOOL_WORKSPACE"] = str(cls.tmp / "workspace")
        (cls.tmp / "workspace").mkdir(parents=True, exist_ok=True)
        os.environ["SOLAR_ERROR_DIR"] = str(cls.tmp / "errors")
        import pymysql
        cfg = dict(get_mysql_config())
        cfg["database"] = TEST_DB
        conn = pymysql.connect(
            host=cfg["host"], port=int(cfg["port"]), user=cfg["user"],
            password=str(cfg["password"]), charset="utf8mb4", autocommit=True,
        )
        cur = conn.cursor()
        cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB}`")
        cur.close()
        conn.close()
        ensure_database(cfg)
        async_reset()
        heal_store.reset_schema_cache()
        ensure_async_results_table(cfg)
        heal_store.ensure_selfheal_tables(cfg)
        from conductor.agent import ConductorAgent
        cls.conductor = ConductorAgent()
        cls.cb = _CallbackServer().start()

    @classmethod
    def tearDownClass(cls):
        cls.cb.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        import pymysql
        cfg = dict(get_mysql_config())
        cfg["database"] = TEST_DB
        conn = pymysql.connect(
            host=cfg["host"], port=int(cfg["port"]), user=cfg["user"],
            password=str(cfg["password"]), database=TEST_DB,
            charset="utf8mb4", autocommit=True,
        )
        cur = conn.cursor()
        cur.execute("DELETE FROM agent_async_results")
        for t in ("selfheal_checkpoints", "selfheal_cases", "selfheal_attempts", "selfheal_experiences"):
            try:
                cur.execute(f"DELETE FROM `{t}`")
            except Exception:
                pass
        cur.close()
        conn.close()
        self.cb.server.received.clear()
        with self.conductor._task_lock:
            self.conductor._tasks.clear()
            self.conductor._user_tasks.clear()
        self.conductor._pending_subtasks.clear()

    def test_submit_async_returns_immediately_and_delivers_callback(self):
        agent = FakeAsyncAgent("creator")
        async def run():
            t0 = time.time()
            resp = await submit_agent_task_async(
                agent,
                instruction="异步测试",
                task_id="async_child_1",
                subtask_id="sub_1",
                callback_url=self.cb.url,
                user_id="u1",
            )
            submit_elapsed = time.time() - t0
            self.assertEqual(resp["status"], "accepted")
            self.assertLess(submit_elapsed, 0.5)
            for _ in range(50):
                row = get_async_result("creator", "async_child_1")
                if row and row.get("status") in ("success", "completed"):
                    break
                await asyncio.sleep(0.02)
            row = get_async_result("creator", "async_child_1")
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], "success")
            self.assertIn("fake done", row["result"].get("message", ""))
            # 幂等：同 task_id 再提交不会重复启动
            resp2 = await submit_agent_task_async(agent, instruction="异步测试", task_id="async_child_1")
            self.assertTrue(resp2.get("idempotent"))
            await asyncio.sleep(0.3)
        asyncio.run(run())
        self.assertEqual(len(agent.calls), 1)
        self.assertTrue(agent.calls[0].get("async_mode"))
        self.assertTrue(self.cb.server.received)
        cb = self.cb.server.received[0]
        self.assertEqual(cb["task_id"], "async_child_1")
        self.assertEqual(cb["status"], "completed")
        self.assertEqual(cb["result"], "fake done 异步测试")

    def test_conductor_wait_callback_future_and_db_poll(self):
        from conductor import http_client as hc
        from conductor.agent import Task
        fake_client = SimpleNamespace(send_task=self._fake_send_task_accepted)
        orig = hc.get_http_client
        hc.get_http_client = lambda: fake_client
        try:
            async def run():
                task = Task("parent_wait_1", "u1", "等待测试")
                child_id = "parent_wait_1_ca_test"
                pending = {"agent_name": "creator", "instruction": "测试", "child_task_id": child_id,
                           "subtask_id": child_id, "started_at": time.time()}
                waiter = asyncio.create_task(self.conductor._wait_for_subtask_result(task, pending))
                await asyncio.sleep(0.1)
                await self.conductor.handle_callback(
                    task_id=child_id, subtask_id=child_id, status="completed",
                    result="callback result", error=None, output_files=["out.txt"],
                )
                res = await asyncio.wait_for(waiter, timeout=3)
                self.assertEqual(res["status"], "success")
                self.assertEqual(res["message"], "callback result")
                self.assertEqual(res["output_files"], ["out.txt"])

                # 回调丢失：结果表轮询兜底
                child_id2 = "parent_wait_1_ca_db"
                pending2 = {"agent_name": "creator", "instruction": "测试2", "child_task_id": child_id2,
                            "subtask_id": child_id2, "started_at": time.time()}
                waiter2 = asyncio.create_task(self.conductor._wait_for_subtask_result(task, pending2))
                await asyncio.sleep(0.1)
                set_async_result("creator", child_id2, "success",
                                 result={"status": "success", "message": "db result", "task_id": child_id2})
                res2 = await asyncio.wait_for(waiter2, timeout=3)
                self.assertEqual(res2["status"], "success")
                self.assertEqual(res2["message"], "db result")
            asyncio.run(run())
        finally:
            hc.get_http_client = orig

    async def _fake_send_task_accepted(self, agent_name, instruction, **kwargs):
        return {"status": "accepted", "task_id": kwargs.get("task_id"), "accepted": True}

    def test_conductor_wait_timeout(self):
        from conductor import http_client as hc
        from conductor.agent import Task
        fake_client = SimpleNamespace(send_task=self._fake_send_task_accepted)
        orig = hc.get_http_client
        hc.get_http_client = lambda: fake_client
        os.environ["SOLAR_CALL_AGENT_WAIT_TIMEOUT"] = "0.4"
        try:
            async def run():
                task = Task("parent_timeout_1", "u1", "超时测试")
                pending = {"agent_name": "creator", "instruction": "等不到",
                           "child_task_id": "child_timeout_1", "subtask_id": "child_timeout_1",
                           "started_at": time.time()}
                t0 = time.time()
                res = await self.conductor._wait_for_subtask_result(task, pending)
                elapsed = time.time() - t0
                self.assertEqual(res["status"], "failed")
                self.assertTrue(res.get("timeout"))
                self.assertGreaterEqual(elapsed, 0.35)
                self.assertLess(elapsed, 2.0)
            asyncio.run(run())
        finally:
            os.environ.pop("SOLAR_CALL_AGENT_WAIT_TIMEOUT", None)
            hc.get_http_client = orig

    def test_conductor_resume_pending_call_continues_loop(self):
        """模拟 Conductor 断电：检查点里有 pending_call + 结果表中已有最终结果；
        重启后自动领取结果、更新记忆并继续状态循环（由 reply 状态收尾）。"""
        from conductor.agent import Task
        task_id = "parent_resume_1"
        child_id = f"{task_id}_ca_0001"
        pending = {"agent_name": "creator", "instruction": "子任务指令",
                   "child_task_id": child_id, "subtask_id": child_id, "started_at": time.time()}
        # 子 Agent 已在断电前/后完成并写入共享结果表
        set_async_result("creator", child_id, "success",
                         result={"status": "success", "message": "子任务完成结果", "task_id": child_id,
                                 "used_categories": ["general"]})
        task = Task(task_id, "u_resume", "父任务")
        task.status = TaskStatus.RUNNING
        task.state_path = ["call_agent"]
        task.iteration_count = 1
        task.isolated_memory = [
            {"role": "system", "content": "permanent"},
            {"role": "assistant", "content": "[决策] 调用 creator: 子任务指令"},
        ]
        task.pending_call = pending
        recovery.save_task_checkpoint("conductor", task, extra={"pending_call": pending})
        # 清理内存，模拟重启
        with self.conductor._task_lock:
            self.conductor._tasks.pop(task_id, None)
            self.conductor._user_tasks.pop("u_resume", None)

        # 替换状态决策，避免真实 LLM；reply 状态处理器仍走真实共享状态机
        orig_decide = self.conductor._decide_next_state
        async def _decide(task_obj):
            return {"state": "reply", "reasoning": "result received", "data": {"content": "最终回复用户"}}
        self.conductor._decide_next_state = _decide
        try:
            async def run():
                n = await self.conductor.resume_interrupted_tasks()
                self.assertGreaterEqual(n, 1)
                for _ in range(50):
                    t = self.conductor._tasks.get(task_id)
                    if t and t.status == TaskStatus.AWAITING_CONFIRMATION:
                        break
                    await asyncio.sleep(0.05)
                t = self.conductor._tasks.get(task_id)
                self.assertIsNotNone(t)
                self.assertEqual(t.status, TaskStatus.AWAITING_CONFIRMATION)
                self.assertEqual(t.final_result, "最终回复用户")
                self.assertTrue(any("子任务完成结果" in str(m.get("content", "")) for m in t.isolated_memory))
                self.assertFalse(getattr(t, "pending_call", None))
                self.assertIn("call_agent", t.state_path)
                self.assertIn("reply", t.state_path)
                self.assertIn("调用 creator", t.isolated_memory[1]["content"])
            asyncio.run(run())
        finally:
            self.conductor._decide_next_state = orig_decide

    def test_engineer_resume_delivers_async_result_and_callback(self):
        """子 Agent 断电恢复：_resume_one 完成后必须更新异步结果表并发送回调。"""
        from engineer.agent import EngineerAgent
        # 使用真实 EngineerAgent 的方法绑定到一个轻量 stub，验证恢复投递链路（不调用 LLM）
        stub = SimpleNamespace(name="engineer", _pending_subtasks={})
        task = SimpleNamespace(
            task_id="resume_child_1", user_id="u1", instruction="恢复测试",
            async_mode=True, callback_url=self.cb.url, subtask_id="resume_child_1",
            isolated_memory=[], state_path=[], iteration_count=0, level=1,
            attempt_no=1, tool_events=[],
            status=TaskStatus.RUNNING, final_result=None, error=None,
            heal_context=None, skip_heal=False,
            created_at=__import__("datetime").datetime.now(), completed_at=None,
        )
        result_obj = {"status": "success", "message": "恢复完成", "task_id": "resume_child_1"}
        async def _fake_exec(tid):
            return result_obj
        stub._get_task = lambda tid: task
        stub._execute_task = _fake_exec
        # 其他供 finalize_subagent_result/recovery 使用的接口
        stub._tasks = {"resume_child_1": task}
        stub._update_task_status = lambda tid, st: setattr(task, "status", st)
        stub._record_task_error = lambda *a, **k: None
        stub.memory = SimpleNamespace(add_short_term=lambda *a, **k: None)
        stub.tools = None
        stub.emit = lambda *a, **k: None

        async def run():
            set_async_result("engineer", "resume_child_1", "running")
            await EngineerAgent._resume_one(stub, "resume_child_1")
            await asyncio.sleep(0.2)
            row = get_async_result("engineer", "resume_child_1")
            self.assertEqual(row["status"], "success")
            self.assertEqual(row["result"]["message"], "恢复完成")
        asyncio.run(run())
        self.assertTrue(self.cb.server.received)
        cb = self.cb.server.received[0]
        self.assertEqual(cb["task_id"], "resume_child_1")
        self.assertEqual(cb["status"], "completed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
