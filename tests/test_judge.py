"""Judge 评估者线离线测试（评分模型单独真实测试由 LIVE_LINGDT 开关控制）。"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TEST_DB = os.getenv("SOLAR_TEST_JUDGE_DB", "solar_judge_unit")
os.environ["SOLAR_MYSQL_DB"] = TEST_DB
os.environ["SOLAR_DISABLE_REDIS"] = "1"
os.environ["SOLAR_EVOLUTION_ENABLED"] = "0"
os.environ["SOLAR_DISABLE_AUTO_REPAIR"] = "1"
os.environ["SOLAR_DISABLE_ENGINEER_MCP"] = "1"
os.environ["LANGFUSE_TRACING_ENABLED"] = "false"
os.environ["SOLAR_DISABLE_JUDGE_SCORING"] = "1"
os.environ["SOLAR_JUDGE_AUTO_RESTART"] = "0"
os.environ["SOLAR_SELFHEAL_LIVE_CODE_PATCH"] = "0"
os.environ["JUDGE_POLL_INTERVAL"] = "0.1"

from shared.config import get_mysql_config
from shared.judge import store, lingdt, triggers, scoring, inspection, capabilities, metrics
from shared.judge.style import enforce_de_style
from evolution.seed import ensure_database
from shared.experience import (
    ensure_agent_experience_schema, record_experience, reset_schema_cache as exp_reset,
)


def _cfg():
    c = dict(get_mysql_config())
    c["database"] = TEST_DB
    return c


def _query(sql, params=None):
    import pymysql
    cfg = _cfg()
    conn = pymysql.connect(
        host=cfg["host"], port=int(cfg["port"]), user=cfg["user"],
        password=str(cfg["password"]), database=TEST_DB,
        charset="utf8mb4", autocommit=True, cursorclass=pymysql.cursors.DictCursor,
    )
    try:
        cur = conn.cursor()
        cur.execute(sql, params or ())
        rows = cur.fetchall()
        cur.close()
        return rows
    finally:
        conn.close()


class FakeResp:
    def __init__(self, status_code=200, body=None, text=None):
        self.status_code = status_code
        self._body = body
        self.text = text if text is not None else json.dumps(body or {}, ensure_ascii=False)
        self.ok = 200 <= status_code < 300

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class JudgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="solar_judge_test_"))
        os.environ["SOLAR_TOOL_WORKSPACE"] = str(cls.tmp / "workspace")
        (cls.tmp / "workspace").mkdir(parents=True, exist_ok=True)
        os.environ["SOLAR_ERROR_DIR"] = str(cls.tmp / "errors")
        import pymysql
        cfg = _cfg()
        conn = pymysql.connect(
            host=cfg["host"], port=int(cfg["port"]), user=cfg["user"],
            password=str(cfg["password"]), charset="utf8mb4", autocommit=True,
        )
        cur = conn.cursor()
        cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB}`")
        cur.close()
        conn.close()
        ensure_database(cfg)
        store.reset_schema_cache()
        store.ensure_judge_tables(cfg)
        exp_reset()
        from shared.activity import ensure_activity_table, reset_schema_cache as act_reset
        act_reset(); ensure_activity_table(cfg)
        from shared.selfheal import store as heal_store
        heal_store.reset_schema_cache(); heal_store.ensure_selfheal_tables(cfg)
        from shared.selfheal.verify import code_gate
        from judge.agent import JudgeAgent
        cls.judge = JudgeAgent()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        for t in ("task_scoring_records", "agent_task_scores", "agent_task_metrics",
                  "agent_health_state", "judge_triggers", "judge_evaluations",
                  "judge_optimizations", "judge_snapshots", "judge_counted_conductor_tasks"):
            _query(f"DELETE FROM `{t}`")
        _query("UPDATE judge_system_state SET conductor_task_count=0, last_auto_batch_no=0 WHERE id=1")
        _query("DELETE FROM conductor_activity_log")
        _query("DELETE FROM system_flags")
        try:
            ensure_agent_experience_schema("creator")
            _query("DELETE FROM rag_experiences_creator")
        except Exception:
            pass
        os.environ["JUDGE_SCORE_THRESHOLD"] = "60"
        os.environ["JUDGE_SCORE_WINDOW"] = "3"
        os.environ["JUDGE_LOW_WINDOW_STREAK"] = "3"
        os.environ["JUDGE_AGENT_COOLDOWN_SECONDS"] = "0"
        os.environ["CONDUCTOR_API_URL"] = "http://127.0.0.1:1"

    def _insert_score(self, agent, task_id, score):
        rid = store.insert_scoring_record({
            "task_id": task_id, "agent_name": agent, "score": score,
            "status": "success", "model": "unit", "request_id": task_id,
        })
        sid = store.insert_score(agent, task_id, "", score, rid)
        return rid, sid

    # ---------- LingDT 请求/校验/失败 0 分 ----------
    def test_lingdt_questions_and_failure_zero_score(self):
        q_creator = lingdt.build_questions("creator")
        q_conductor = lingdt.build_questions("conductor")
        self.assertNotEqual(q_creator["quality"]["criteria"], q_conductor["quality"]["criteria"])
        self.assertEqual(q_creator["quality"]["type"], "score")
        self.assertEqual(len(q_creator["quality"]["criteria"]), 5)
        import shared.judge.lingdt as L
        orig = L.requests.post
        calls = []
        def fake_post(url, headers=None, json=None, timeout=None):
            calls.append((url, headers, json))
            model = json["model"]
            return FakeResp(200, {
                "model": model, "errorCode": 0,
                "answers": {
                    "quality": {"type": "score", "score": 3.0, "confidence": 0.9},
                    "issues": {"type": "multi-choice", "choices": ["format_error"], "confidence": 0.8},
                },
                "usage": {"input_tokens": 120, "output_tokens": 0},
            })
        L.requests.post = fake_post
        try:
            r = lingdt.call_lingdt_score("creator", {
                "task_id": "lt_ok", "instruction": "生成图片", "result": "完成",
                "status": "success", "tool_events": [],
            })
        finally:
            L.requests.post = orig
        self.assertEqual(r["status"], "success")
        self.assertAlmostEqual(r["score"], 75.0)
        self.assertEqual(r["issues"], ["format_error"])
        self.assertEqual(r["input_tokens"], 120)
        self.assertEqual(r["request_id"], calls[0][1]["X-Request-Id"])
        self.assertTrue(calls[0][0].endswith("/systemone"))
        self.assertTrue(calls[0][1]["Authorization"].startswith("Bearer "))
        self.assertEqual(calls[0][2]["model"], lingdt.get_lingdt_config()["model"])

        # 模型异常 -> 分数 0 + 错误记录
        L.requests.post = lambda *a, **k: FakeResp(200, {"errorCode": 1, "errorDesc": "invalid_request:questions_empty"})
        try:
            r2 = lingdt.call_lingdt_score("creator", {"task_id": "lt_err", "instruction": "x", "result": "", "status": "failed"})
        finally:
            L.requests.post = orig
        self.assertEqual(r2["status"], "error")
        self.assertEqual(r2["score"], 0.0)
        self.assertIn("errorCode=1", r2["error"])

        # 通过 monkeypatch 掉真实网络，验证落库与评分错误记录
        orig_call = lingdt.call_lingdt_score
        lingdt.call_lingdt_score = lambda agent, info: {
            "agent_name": agent, "task_id": info["task_id"], "parent_task_id": "",
            "score": 0.0, "status": "error", "model": "unit", "request_id": "r",
            "request_json": "{}", "response_json": "", "error": "HTTP 500", "input_tokens": 0, "output_tokens": 0, "latency_ms": 1,
        }
        try:
            res = asyncio.run(scoring.score_and_record_task_async("creator", {
                "task_id": "lt_db_err", "instruction": "x", "result": "", "status": "failed",
                "tool_events": [], "input_tokens": 10, "output_tokens": 5, "duration_ms": 100,
            }, check_trigger=False))
        finally:
            lingdt.call_lingdt_score = orig_call
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["score"], 0.0)
        rows = _query("SELECT status, score, error FROM task_scoring_records WHERE task_id='lt_db_err'")
        self.assertEqual(rows[0]["status"], "error")
        self.assertEqual(float(rows[0]["score"]), 0.0)
        self.assertIn("500", rows[0]["error"])

    # ---------- 触发一：连续 3 个低分滑窗（123/234/345 -> 在任务5触发），评估后从 6 重新计数 ----------
    def test_agent_unhealthy_consecutive_windows_and_reset(self):
        trigger_ids = []
        for i in range(1, 6):
            _, sid = self._insert_score("creator", f"tk_{i}", 30.0)
            tid = triggers.on_agent_score_recorded("creator", sid)
            if tid:
                trigger_ids.append((i, tid))
        self.assertEqual(len(trigger_ids), 1, trigger_ids)
        self.assertEqual(trigger_ids[0][0], 5)
        h = store.get_health_state("creator")
        self.assertEqual(int(h["low_window_streak"]), 3)
        trigger = store.claim_next_trigger()
        self.assertIsNotNone(trigger)
        self.assertEqual(trigger["trigger_type"], "agent_unhealthy")
        payload = trigger["payload"]
        self.assertEqual(payload["baseline_score_id"], trigger["payload"]["window_scores"][0]["id"])
        # 模拟评估结束：重置 baseline，从任务6开始重新计数
        triggers.finish_agent_eval_health(trigger, eval_no=1)
        store.finish_trigger(int(trigger["id"]), "done", 1)
        h2 = store.get_health_state("creator")
        self.assertEqual(int(h2["low_window_streak"]), 0)
        self.assertEqual(int(h2["baseline_score_id"]), payload["baseline_score_id"])
        new_triggers = []
        for i in range(6, 11):
            _, sid = self._insert_score("creator", f"tk_{i}", 30.0)
            tid = triggers.on_agent_score_recorded("creator", sid)
            if tid:
                new_triggers.append((i, tid))
        self.assertEqual([x[0] for x in new_triggers], [10], new_triggers)

    def test_agent_cooldown_prevents_repeat(self):
        os.environ["JUDGE_AGENT_COOLDOWN_SECONDS"] = "300"
        for i in range(1, 6):
            _, sid = self._insert_score("creator", f"cool_{i}", 10.0)
            triggers.on_agent_score_recorded("creator", sid)
        trigger = store.claim_next_trigger()
        triggers.finish_agent_eval_health(trigger, eval_no=1)
        # 冷却期内再出现 3 个低分滑窗也不触发
        for i in range(6, 11):
            _, sid = self._insert_score("creator", f"cool_{i}", 10.0)
            self.assertIsNone(triggers.on_agent_score_recorded("creator", sid))
        os.environ["JUDGE_AGENT_COOLDOWN_SECONDS"] = "0"

    # ---------- 触发二：每 20 个 Conductor 主任务（独立于 Judge 任务体系） ----------
    def test_auto_inspection_every_20_conductor_tasks(self):
        for i in range(1, 20):
            self.assertIsNone(now := triggers.register_conductor_task_done(f"conductor_task_{i}"))
        batch = triggers.register_conductor_task_done("conductor_task_20")
        self.assertEqual(batch, 1)
        # 重复登记同一个 task 不重复递增
        self.assertIsNone(triggers.register_conductor_task_done("conductor_task_20"))
        st = store.get_system_state()
        self.assertEqual(int(st["conductor_task_count"]), 20)
        for i in range(21, 40):
            self.assertIsNone(triggers.register_conductor_task_done(f"conductor_task_{i}"))
        self.assertEqual(triggers.register_conductor_task_done("conductor_task_40"), 2)
        trigs = _query("SELECT * FROM judge_triggers ORDER BY id")
        self.assertEqual(len(trigs), 2)
        p1 = json.loads(trigs[0]["payload_json"])
        p2 = json.loads(trigs[1]["payload_json"])
        self.assertEqual(p1["batch_no"], 1)
        self.assertEqual(len(p1["window_task_ids"]), 20)
        self.assertEqual(p2["batch_no"], 2)
        self.assertEqual(p2["window_task_ids"][0], "conductor_task_21")
        self.assertEqual(p2["window_task_ids"][-1], "conductor_task_40")

    # ---------- 评估流程 / RAG 压缩 / 记录 / 风格 ----------
    def test_rag_compress_gate_rollback_and_judge_eval(self):
        ensure_agent_experience_schema("creator")
        # 构造冗长但包含工具名/错误信息的经验
        long_events = [
            {"tool": "generate_video", "args": {"prompt": "一只猫在跑" * 40}, "result": "ok " * 100,
             "success": True, "error": ""},
            {"tool": "fetch_result", "args": {"id": "abc" * 40}, "result": "result " * 100,
             "success": True, "error": ""},
        ]
        exp_id = record_experience(
            "creator", "seg_press_1", "video_generate",
            "生成一只猫跑来跑去的视频" + "，要求画面流畅" * 30,
            long_events, True, error="", elapsed=2.0,
        )
        old_row = _query("SELECT * FROM rag_experiences_creator WHERE id=%s", (exp_id,))[0]
        new_events = [
            {"tool": "generate_video", "args": {"prompt": "猫跑步视频"}, "result": "ok", "success": True, "error": ""},
            {"tool": "fetch_result", "args": {"id": "abc"}, "result": "result", "success": True, "error": ""},
        ]
        action = {
            "action": "rag_compress", "agent": "creator",
            "entries": [{
                "id": exp_id,
                "instruction": "生成猫跑步视频（关键要求：画面流畅）",
                "events": new_events,
            }],
            "preserved_facts": ["画面流畅"],
            "reason": "经验过长重复",
        }
        res = capabilities.apply_judge_action(action, eval_no=1)
        self.assertTrue(res["ok"], res)
        new_row = _query("SELECT * FROM rag_experiences_creator WHERE id=%s", (exp_id,))[0]
        self.assertLess(len(new_row["instruction"]) + len(new_row["events_json"]),
                        len(old_row["instruction"]) + len(old_row["events_json"]))
        # 连续压缩冷却/拒绝
        res2 = capabilities.apply_judge_action(action, eval_no=2)
        self.assertFalse(res2["ok"])
        # 回滚
        rb = capabilities.rollback_optimization(res["optimization_id"])
        self.assertTrue(rb["ok"], rb)
        restored = _query("SELECT * FROM rag_experiences_creator WHERE id=%s", (exp_id,))[0]
        self.assertEqual(restored["instruction"], old_row["instruction"])
        self.assertEqual(restored["events_json"], old_row["events_json"])
        # 丢失工具信息必须被闸门拒绝
        bad_action = dict(action)
        bad_action["entries"] = [{
            "id": exp_id,
            "instruction": "压缩",
            "events": [{"tool": "generate_video", "args": {}, "result": "ok", "success": True, "error": ""}],
        }]
        bad_action["preserved_facts"] = ["画面流畅"]
        bad = capabilities.apply_judge_action(bad_action, eval_no=3)
        self.assertFalse(bad["ok"])
        self.assertIn("丢失工具信息", bad["error"])

        # 完整 Judge 状态机（假 LLM）验证第 n 次记录/风格/优化历史
        # 先制造一个 agent_unhealthy 触发
        for i in range(1, 6):
            _, sid = self._insert_score("creator", f"j_{i}", 20.0)
            triggers.on_agent_score_recorded("creator", sid)
        trigger = store.claim_next_trigger()
        self.assertIsNotNone(trigger)
        exp_id2 = record_experience("creator", "seg_press_2", "video_generate",
                                    "超长指令" * 50,
                                    [{"tool": "generate_video", "args": {"x": "y" * 500}, "result": "z" * 500,
                                      "success": True, "error": ""}], True)
        orig_llm = self.judge.call_llm_text
        calls = []
        async def fake_llm(system_prompt, user_prompt, max_tokens=1800):
            calls.append(system_prompt)
            if "actions" in system_prompt:
                return json.dumps({
                    "findings": ["Creator RAG 记录冗长"],
                    "report_summary": "Creator 近期评分偏低，发现经验记录冗长，已尝试压缩。",
                    "actions": [{
                        "action": "rag_compress", "agent": "creator",
                        "entries": [{
                            "id": exp_id2, "instruction": "压缩后的视频生成经验",
                            "events": [{"tool": "generate_video", "args": {"x": "y"}, "result": "z", "success": True, "error": ""}],
                        }],
                        "preserved_facts": ["视频生成"],
                        "reason": "重复冗长",
                    }],
                }, ensure_ascii=False)
            return json.dumps({
                "assessment": "Creator 连续低分且经验可能冗长",
                "findings": ["Creator 连续低分", "RAG 可能冗长"],
                "inspected_targets": ["scores", "engineer_errors", "memory"],
                "need_change": True,
            }, ensure_ascii=False)
        self.judge.call_llm_text = fake_llm
        try:
            out = asyncio.run(self.judge.run_evaluation(trigger))
        finally:
            self.judge.call_llm_text = orig_llm
        self.assertEqual(out["status"], "success", out)
        ev_no = out["eval_no"]
        self.assertGreaterEqual(ev_no, 1)
        ev = _query("SELECT * FROM judge_evaluations WHERE id=%s", (ev_no,))[0]
        self.assertEqual(ev["status"], "completed")
        self.assertIn("的说", ev["report_text"])
        self.assertTrue(ev["report_text"].rstrip().endswith("的说。"))
        self.assertEqual(ev["report_text"].count("。") <= ev["report_text"].count("的说。"), True)
        new2 = _query("SELECT instruction FROM rag_experiences_creator WHERE id=%s", (exp_id2,))[0]
        self.assertEqual(new2["instruction"], "压缩后的视频生成经验")
        opts = store.list_optimizations(limit=10, mysql_config=None)
        self.assertTrue(any(o["action_type"] == "rag_compress" and o["eval_no"] == ev_no for o in opts))
        self.assertEqual(_query("SELECT status FROM judge_triggers WHERE id=%s", (trigger["id"],))[0]["status"], "done")
        h = store.get_health_state("creator")
        self.assertEqual(int(h["low_window_streak"]), 0)
        self.assertEqual(calls and len(calls), 2)

    def test_style_speaker_suffix(self):
        self.assertEqual(enforce_de_style("评估已完成。发现一个问题！"), "评估已完成的说。发现一个问题的说！")
        self.assertEqual(enforce_de_style("已经有口癖的说。"), "已经有口癖的说。")
        self.assertEqual(enforce_de_style("没有标点"), "没有标点的说。")

    def test_judge_restart_marker_consumed_once(self):
        store.mark_judge_pending_restart("patch_a", ["shared/example.py"])
        m1 = store.claim_judge_restart_marker()
        self.assertIsNotNone(m1)
        self.assertEqual(m1["patch_id"], "patch_a")
        # 同一标记不会二次触发重启
        self.assertIsNone(store.claim_judge_restart_marker())
        # 同一 patch 重新写入也不触发循环
        store.mark_judge_pending_restart("patch_a", ["shared/example.py"])
        self.assertIsNone(store.claim_judge_restart_marker())
        # 新 patch 才可再次触发一次
        store.mark_judge_pending_restart("patch_b", ["judge/agent.py"])
        m2 = store.claim_judge_restart_marker()
        self.assertEqual(m2["patch_id"], "patch_b")
        self.assertIsNone(store.claim_judge_restart_marker())

    # ---------- 信息流与 Conductor 汇报 API ----------
    def test_activity_window_and_judge_report_endpoint(self):
        from shared.activity import log_activity, get_recent_activities
        for i in range(1, 106):
            log_activity("unit", f"msg-{i}")
        acts = get_recent_activities(100)
        self.assertEqual(len(acts), 100)
        self.assertEqual(acts[-1]["message"], "msg-105")
        self.assertEqual(acts[0]["message"], "msg-6")
        from shared.judge import store as js
        ev_no = js.create_evaluation_placeholder({"trigger_type": "agent_unhealthy", "trigger_target": "creator", "id": 1})
        js.update_evaluation(ev_no, status="completed", report_text=enforce_de_style("第1次评估完成。"))
        # 通过 FastAPI TestClient 调 Conductor API 需要导入 conductor.api；这里直接调用处理函数避免额外单例副作用
        import conductor.api as capi
        resp = asyncio.run(capi.judge_report({
            "eval_no": ev_no, "trigger_reason": "某 Agent 近期评分不健康（creator）",
            "report_text": "第1次评估完成的说。",
        }))
        self.assertEqual(resp["status"], "ok")
        acts2 = get_recent_activities(100)
        self.assertTrue(any("Judge 汇报" in a["message"] for a in acts2))

    # ---------- 评分模型真实调用（按需开启：RUN_LIVE_LINGDT=1） ----------
    @unittest.skipUnless(os.getenv("RUN_LIVE_LINGDT") == "1", "真实 LingDT 测试需设置 RUN_LIVE_LINGDT=1")
    def test_live_lingdt_scoring(self):
        results = {}
        for agent in ("conductor", "creator", "scavenger", "engineer"):
            r = lingdt.call_lingdt_score(agent, {
                "task_id": f"live_score_{agent}",
                "instruction": f"执行一个简单的 {agent} 测试任务并返回明确结果",
                "result": "已完成测试并返回结果",
                "status": "success",
                "tool_events": [],
                "duration_ms": 1000,
                "iteration_count": 1,
            })
            results[agent] = r
            self.assertEqual(r["status"], "success", r)
            self.assertGreaterEqual(float(r["score"]), 0.0)
            self.assertLessEqual(float(r["score"]), 100.0)
            self.assertTrue(r["response_json"])
        self.assertTrue(all(v["request_id"].startswith("score-") for v in results.values()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
