"""前端 RAG 热门条目/多模态、Langfuse 停用、Wan26 等待估计与 Judge 自动优化测试。"""

import asyncio
import json
import os
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TEST_DB = os.getenv("SOLAR_TEST_FRONTEND_DB", "solar_frontend_wait_unit")
os.environ["SOLAR_MYSQL_DB"] = TEST_DB
os.environ["SOLAR_DISABLE_REDIS"] = "1"
os.environ["SOLAR_DISABLE_MCP_BROKER"] = "1"
os.environ["SOLAR_JUDGE_AUTO_RESTART"] = "0"
os.environ["LANGFUSE_TRACING_ENABLED"] = "false"

import pymysql
from shared.config import get_mysql_config
from evolution.seed import ensure_database
from shared.experience import store as exp_store
from shared.experience.hot import get_hot_experiences
from shared.evolution import wait_estimates
from shared.ui_media import extract_media, render_media_html
from shared.media_api import safe_media_path


def _base_cfg():
    return dict(get_mysql_config())


def _cfg():
    c = _base_cfg()
    c["database"] = TEST_DB
    return c


def _conn():
    c = _cfg()
    return pymysql.connect(
        host=c["host"], port=int(c["port"]), user=c["user"], password=str(c["password"]),
        database=TEST_DB, charset="utf8mb4", autocommit=True,
        cursorclass=pymysql.cursors.DictCursor,
    )


class FrontendWaitFeaturesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        c = _base_cfg()
        conn = pymysql.connect(host=c["host"], port=int(c["port"]), user=c["user"],
                               password=str(c["password"]), charset="utf8mb4", autocommit=True)
        cur = conn.cursor()
        cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB}`")
        cur.close()
        conn.close()
        ensure_database(_cfg())
        from shared.judge import store as judge_store
        judge_store.reset_schema_cache()
        judge_store.ensure_judge_tables(_cfg())
        from shared.selfheal import store as heal_store
        heal_store.reset_schema_cache()
        heal_store.ensure_selfheal_tables(_cfg())
        wait_estimates.ensure_tables(_cfg())
        for agent in ("creator", "scavenger", "engineer", "conductor"):
            exp_store.ensure_agent_experience_schema(agent, _cfg())

    def setUp(self):
        conn = _conn()
        cur = conn.cursor()
        for table in ("agent_tool_timings", "rag_experiences_creator", "rag_experiences_scavenger",
                      "rag_experience_usage_creator", "rag_experience_usage_scavenger",
                      "judge_optimizations", "judge_snapshots"):
            try:
                cur.execute(f"DELETE FROM `{table}`")
            except Exception:
                pass
        # 恢复 creator wait 基础描述
        cur.execute(
            "UPDATE agent_states SET description='等待长时间工具完成' WHERE agent_name='creator' AND state_id='wait'"
        )
        cur.close()
        conn.close()

    def test_hot_rag_entries_scores_and_sorting(self):
        conn = _conn()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO rag_experiences_creator (segment_id, category, instruction, events_json, success, hint_text, created_at) "
            "VALUES (%s,%s,%s,%s,1,%s,NOW())",
            ("seg_ok", "image_generate", "生成动漫图片成功后保留经验", json.dumps([{"tool": "modelstudio_wanx26_image_generation"}]), "生成图片的提示词经验"),
        )
        ok_id = cur.lastrowid
        cur.execute(
            "INSERT INTO rag_experiences_creator (segment_id, category, instruction, events_json, success, created_at) "
            "VALUES (%s,%s,%s,%s,0,NOW())",
            ("seg_fail", "video_generate", "视频生成失败经验", json.dumps([{"tool": "modelstudio_image_to_video_wan26_submit_task"}])),
        )
        bad_id = cur.lastrowid
        cur.execute(
            "INSERT INTO rag_experience_usage_creator (experience_id, segment_id, outcome, weight, finished_at) VALUES (%s,%s,1,1,NOW())",
            (ok_id, "u1"),
        )
        cur.execute(
            "INSERT INTO rag_experience_usage_creator (experience_id, segment_id, outcome, weight, finished_at) VALUES (%s,%s,0,1,NOW())",
            (bad_id, "u2"),
        )
        cur.close()
        conn.close()
        entries = get_hot_experiences(limit=10, mysql_config=_cfg())
        self.assertTrue(entries)
        self.assertEqual(entries[0]["agent"], "creator")
        self.assertEqual(entries[0]["id"], ok_id)
        self.assertGreater(entries[0]["score"], entries[1]["score"])
        self.assertIn("score", entries[0])
        self.assertIn("生成图片", entries[0]["preview"])
        self.assertIn("modelstudio_wanx26_image_generation", entries[0]["tools"])
        self.assertGreater(entries[0]["usage_count"], 0)

    def test_multimodal_extract_local_and_remote(self):
        sample = (
            "生成完成：\n"
            "![图](https://example.com/a.png?Expires=1&Signature=abc)\n"
            "视频：https://example.com/v.mp4?token=xyz\n"
        )
        items = extract_media(sample, api_base="http://localhost:7860")
        kinds = [i["kind"] for i in items]
        self.assertIn("image", kinds)
        self.assertIn("video", kinds)
        html = render_media_html(sample, api_base="http://localhost:7860")
        self.assertIn("<img", html)
        self.assertIn("<video", html)
        self.assertIn("&amp;Signature=abc", html)
        # 去重
        dup = "https://example.com/a.png https://example.com/a.png"
        self.assertEqual(len(extract_media(dup)), 1)
        # 本地文件与安全路径限制
        out_dir = ROOT / "creator" / "data" / "output"
        out_dir.mkdir(parents=True, exist_ok=True)
        f = out_dir / "_test_media_preview.png"
        try:
            f.write_bytes(b"\x89PNG\r\n\x1a\n")
            rel = "creator/data/output/_test_media_preview.png"
            self.assertIsNotNone(safe_media_path(rel))
            self.assertIsNone(safe_media_path("README.md"))
            self.assertIsNone(safe_media_path("../.env"))
            local_items = extract_media(str(f), api_base="http://localhost:7860")
            self.assertTrue(any(i["kind"] == "image" and "/api/media?path=" in i["src"] for i in local_items))
        finally:
            try:
                f.unlink()
            except Exception:
                pass

    def test_wait_estimates_and_observe_tool_event(self):
        est0 = wait_estimates.get_estimate("creator", limit=8, mysql_config=_cfg())
        self.assertTrue(est0["fallback"])
        self.assertEqual(est0["recommended_wait_s"], 60)
        for ms in (120000, 180000, 240000, 300000):
            wait_estimates.record_total("creator", "task_x", ms, mysql_config=_cfg())
        est = wait_estimates.get_estimate("creator", limit=8, mysql_config=_cfg())
        self.assertFalse(est["fallback"])
        self.assertEqual(est["sample_count"], 4)
        self.assertGreaterEqual(est["recommended_wait_s"], 120)
        self.assertLessEqual(est["recommended_wait_s"], 300)
        desc = wait_estimates.build_wait_description(est)
        self.assertIn(f"wait_time={est['recommended_wait_s']}", desc)
        self.assertIn("modelstudio_wan_video_fetch_result", desc)
        self.assertIn("禁止连续多次只选 wait", desc)

        task = SimpleNamespace(task_id="task_observe", isolated_memory=[])
        wait_estimates.observe_tool_event(task, "creator", "modelstudio_image_to_video_wan26_submit_task", {}, '{"task_id":"v1"}', True, 0.1)
        self.assertIsNotNone(getattr(task, "_wan_video_submit_at", None))
        conn = _conn()
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) c FROM agent_tool_timings WHERE task_id='task_observe'")
        self.assertEqual(cur.fetchone()["c"], 0)
        wait_estimates.observe_tool_event(task, "creator", "modelstudio_wan_video_fetch_result", {}, '{"task_status":"RUNNING"}', True, 1.0)
        cur.execute("SELECT COUNT(*) c FROM agent_tool_timings WHERE task_id='task_observe'")
        self.assertEqual(cur.fetchone()["c"], 0)
        wait_estimates.observe_tool_event(task, "creator", "modelstudio_wan_video_fetch_result", {}, '{"task_status":"SUCCEEDED","video_url":"https://example/v.mp4"}', True, 1.0)
        cur.execute("SELECT tool_name, duration_ms FROM agent_tool_timings WHERE task_id='task_observe'")
        row = cur.fetchone()
        self.assertEqual(row["tool_name"], "wan26_video_total")
        self.assertGreater(row["duration_ms"], 0)
        cur.close()
        conn.close()

    def test_judge_auto_wait_optimization_and_rollback(self):
        from shared.judge import capabilities
        for ms in (180000, 240000):
            wait_estimates.record_total("creator", "task_j", ms, mysql_config=_cfg())
        res = wait_estimates.refresh_creator_wait_state(1, mysql_config=_cfg())
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(res.get("changed"))
        conn = _conn()
        cur = conn.cursor()
        cur.execute("SELECT description FROM agent_states WHERE agent_name='creator' AND state_id='wait'")
        desc = cur.fetchone()["description"]
        self.assertIn("Wan26 视频生成等待指导", desc)
        self.assertIn("modelstudio_wan_video_fetch_result", desc)
        cur.execute("SELECT COUNT(*) c FROM judge_snapshots")
        self.assertGreater(cur.fetchone()["c"], 0)
        cur.close()
        conn.close()
        # 重复巡检 description 不变时不重复写入
        res2 = wait_estimates.refresh_creator_wait_state(2, mysql_config=_cfg())
        self.assertTrue(res2.get("ok"))
        self.assertFalse(res2.get("changed"))
        # 回滚恢复旧描述
        rb = capabilities.rollback_optimization(int(res["optimization_id"]), mysql_config=_cfg())
        self.assertTrue(rb.get("ok"), rb)
        conn = _conn()
        cur = conn.cursor()
        cur.execute("SELECT description FROM agent_states WHERE agent_name='creator' AND state_id='wait'")
        self.assertEqual(cur.fetchone()["description"], "等待长时间工具完成")
        cur.close()
        conn.close()

    def test_wait_handler_uses_dynamic_estimate_and_nudges_fetch(self):
        from shared.states.handlers.wait import handle_wait
        wait_estimates.record_total("creator", "task_w", 120000, mysql_config=_cfg())
        sleeps = []

        async def fake_sleep(sec):
            sleeps.append(sec)

        agent = SimpleNamespace(
            name="creator",
            tools=SimpleNamespace(get_wait_time=lambda name: 3.0),
            _emit_process=lambda *a, **k: None,
            _update_task_status=lambda *a, **k: None,
        )
        task = SimpleNamespace(task_id="task_w", isolated_memory=[])
        with patch("shared.states.handlers.wait.asyncio.sleep", side_effect=fake_sleep):
            asyncio.run(handle_wait(agent, task, {"tool_name": "modelstudio_wan_video_fetch_result"}))
        self.assertEqual(sleeps, [120.0])
        self.assertTrue(task.isolated_memory)
        self.assertIn("modelstudio_wan_video_fetch_result", task.isolated_memory[-1]["content"])
        # 即使 LLM 乱填 wait_time=10，也不能低于系统估计 120s
        task2 = SimpleNamespace(task_id="task_w", isolated_memory=[])
        sleeps.clear()
        with patch("shared.states.handlers.wait.asyncio.sleep", side_effect=fake_sleep):
            asyncio.run(handle_wait(agent, task2, {"tool_name": "modelstudio_wan_video_fetch_result", "wait_time": 10}))
        self.assertEqual(sleeps, [120.0])

    def test_wait_handler_auto_fetches_pending_wan26_video(self):
        from shared.states.handlers.wait import handle_wait
        wait_estimates.record_total("creator", "task_w2", 120000, mysql_config=_cfg())
        tool = SimpleNamespace(name="modelstudio_wan_video_fetch_result")

        class FakeTools:
            def __init__(self):
                self.tools = [SimpleNamespace(name="modelstudio_image_to_video_wan26_submit_task"), tool]
                self.calls = []

            def get_agent_tools(self, agent_name):
                return self.tools

            def get_tool(self, name):
                return next((t for t in self.tools if t.name == name), None)

            def get_wait_time(self, name):
                return 0.2

            async def execute(self, name, **kwargs):
                self.calls.append((name, kwargs))
                return json.dumps({"task_status": "SUCCEEDED", "video_url": "https://example/video.mp4"}), 0.3

        tools = FakeTools()
        agent = SimpleNamespace(
            name="creator", tools=tools,
            _emit_process=lambda *a, **k: None,
            _update_task_status=lambda *a, **k: None,
        )
        task = SimpleNamespace(task_id="task_w2", isolated_memory=[])
        wait_estimates.observe_tool_event(
            task, "creator", "modelstudio_image_to_video_wan26_submit_task", {},
            '{"task_id":"vid-123","task_status":"PENDING"}', True, 0.1,
        )
        self.assertIsNotNone(getattr(task, "_pending_async_job", None))
        sleeps = []

        async def fake_sleep(sec):
            sleeps.append(sec)

        with patch("shared.states.handlers.wait.asyncio.sleep", side_effect=fake_sleep):
            asyncio.run(handle_wait(agent, task, {"tool_name": "modelstudio_wan_video_fetch_result"}))
        self.assertEqual(sleeps, [120.0])
        self.assertEqual(tools.calls, [("modelstudio_wan_video_fetch_result", {"task_id": "vid-123"})])
        self.assertIsNone(getattr(task, "_pending_async_job", None))
        self.assertTrue(any(m.get("role") == "tool" and "SUCCEEDED" in str(m.get("content")) for m in task.isolated_memory))
        self.assertIn("任务已完成", task.isolated_memory[-1]["content"])
        self.assertIn("不要再次 wait", task.isolated_memory[-1]["content"])

    def test_wait_handler_auto_fetches_pending_generic_async_tool(self):
        from shared.states.handlers.wait import handle_wait
        wait_estimates.record_async_total("creator", "task_g0", 90000, "demo_fetch_result", mysql_config=_cfg())
        fetch_tool = SimpleNamespace(name="demo_fetch_result")

        class FakeTools:
            def __init__(self):
                self.tools = [SimpleNamespace(name="demo_submit_task"), fetch_tool]
                self.calls = []

            def get_agent_tools(self, agent_name):
                return self.tools

            def get_tool(self, name):
                return next((t for t in self.tools if t.name == name), None)

            def get_wait_time(self, name):
                return 0.3

            async def execute(self, name, **kwargs):
                self.calls.append((name, kwargs))
                return json.dumps({"task_status": "SUCCEEDED", "result_url": "https://example/out.mp4"}), 0.2

        tools = FakeTools()
        agent = SimpleNamespace(
            name="creator", tools=tools,
            _emit_process=lambda *a, **k: None,
            _update_task_status=lambda *a, **k: None,
        )
        task = SimpleNamespace(task_id="task_g", isolated_memory=[])
        wait_estimates.observe_tool_event(
            task, "creator", "demo_submit_task", {},
            '{"task_id":"gen-456","status":"PENDING"}', True, 0.1,
        )
        self.assertEqual((getattr(task, "_pending_async_job", {}) or {}).get("task_id"), "gen-456")
        sleeps = []

        async def fake_sleep(sec):
            sleeps.append(sec)

        with patch("shared.states.handlers.wait.asyncio.sleep", side_effect=fake_sleep):
            asyncio.run(handle_wait(agent, task, {"tool_name": "demo_fetch_result"}))
        self.assertEqual(sleeps, [90.0])
        self.assertEqual(tools.calls, [("demo_fetch_result", {"task_id": "gen-456"})])
        self.assertIsNone(getattr(task, "_pending_async_job", None))
        conn = _conn()
        cur = conn.cursor()
        cur.execute("SELECT tool_name FROM agent_tool_timings WHERE task_id='task_g'")
        keys = [r["tool_name"] for r in cur.fetchall()]
        cur.close()
        conn.close()
        self.assertIn("async_total:demo_fetch_result", keys)

    def test_judge_wait_description_covers_generic_async_tool(self):
        wait_estimates.record_total("creator", "task_j2", 150000, mysql_config=_cfg())
        wait_estimates.record_async_total("creator", "task_j2", 90000, "demo_fetch_result", mysql_config=_cfg())
        ests = wait_estimates.list_async_estimates("creator", limit=8, mysql_config=_cfg())
        keys = [e.get("tool_key") for e in ests]
        self.assertIn("wan26_video_total", keys)
        self.assertIn("async_total:demo_fetch_result", keys)
        res = wait_estimates.refresh_creator_wait_state(21, mysql_config=_cfg())
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(res.get("changed"))
        conn = _conn()
        cur = conn.cursor()
        cur.execute("SELECT description FROM agent_states WHERE agent_name='creator' AND state_id='wait'")
        desc = cur.fetchone()["description"]
        cur.close()
        conn.close()
        self.assertIn("Wan26 视频生成等待指导", desc)
        self.assertIn("modelstudio_wan_video_fetch_result", desc)
        self.assertIn("demo_fetch_result", desc)
        self.assertIn("自动调用 fetch/query", desc)

    def test_langfuse_reporting_disabled(self):
        from shared.tools import tracing
        self.assertFalse(tracing.LANGFUSE_REPORTING_ENABLED)
        tracing.trace_startup_check("creator")

        async def run_ctx():
            async with tracing.trace_tool_call("t", {"a": 1}) as span:
                span.update(output="x", status_message="ok")
                return True
        self.assertTrue(asyncio.run(run_ctx()))
        from shared.tools.mcp.client import MCPClient
        client = MCPClient("dummy", "echo")
        client._send_request = lambda method, payload: {"content": [{"type": "text", "text": "ok-result"}]}
        self.assertEqual(client.call_tool("t", {"x": 1}), "ok-result")

    def test_conductor_prompt_lists_all_subagents(self):
        text = (ROOT / "conductor" / "memory" / "permanent.yaml").read_text(encoding="utf-8")
        for name in ("creator", "scavenger", "engineer", "judge"):
            self.assertIn(name, text)
        from conductor.agent_registry import AgentRegistry
        reg = AgentRegistry()
        summary = reg.get_subagent_prompt_summary()
        for name in ("creator", "scavenger", "engineer", "judge"):
            self.assertIn(name, summary)

    def test_builtin_media_route_registered(self):
        from shared.media_api import register_media_route
        from fastapi import FastAPI
        app = FastAPI()
        register_media_route(app)
        paths = [getattr(r, "path", "") for r in app.routes]
        self.assertIn("/api/media", paths)


if __name__ == "__main__":
    unittest.main(verbosity=2)
