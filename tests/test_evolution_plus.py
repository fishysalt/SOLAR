"""进化增强线离线测试：任务链、全量指标/状态统计、统一防线、RAG 生命周期、Engineer RAG replan。"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TEST_DB = os.getenv("SOLAR_TEST_EVO_DB", "solar_evolution_plus_unit")
os.environ["SOLAR_MYSQL_DB"] = TEST_DB
os.environ["SOLAR_DISABLE_REDIS"] = "1"
os.environ["SOLAR_EVOLUTION_ENABLED"] = "0"
os.environ["SOLAR_DISABLE_AUTO_REPAIR"] = "1"
os.environ["SOLAR_DISABLE_ENGINEER_MCP"] = "1"
os.environ["LANGFUSE_TRACING_ENABLED"] = "false"
os.environ["SOLAR_DISABLE_JUDGE_SCORING"] = "1"
os.environ["SOLAR_SELFHEAL_LIVE_CODE_PATCH"] = "0"
os.environ["CONDUCTOR_API_URL"] = "http://127.0.0.1:1"
os.environ["JUDGE_POLL_INTERVAL"] = "0.1"
os.environ["JUDGE_AGENT_COOLDOWN_SECONDS"] = "0"

from shared.config import get_mysql_config
from shared.experience import (
    ensure_agent_experience_schema, record_experience, reset_schema_cache as exp_reset,
    append_experience_context, finalize_injection_outcomes, retrieve_experience_context,
    retrieve_experience_context as exp_retrieve,
)
from shared.experience import store as exp_store
from shared.evolution import task_chains, state_stats, guards, rag_lifecycle
from shared.judge import store as judge_store, metrics
from shared.judge.style import enforce_de_style
from shared.selfheal import store as heal_store, service as heal_service, states as heal_states, transport as heal_transport
from shared.selfheal.constants import ERROR_TRANSIENT, ERROR_USAGE
from evolution.seed import ensure_database


def _cfg():
    c = dict(get_mysql_config())
    c["database"] = TEST_DB
    return c


def _query(sql, params=None, fetch=True):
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
        rows = cur.fetchall() if fetch else cur.rowcount
        cur.close()
        return rows
    finally:
        conn.close()


class EvolutionPlusTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="solar_evo_test_"))
        os.environ["SOLAR_TOOL_WORKSPACE"] = str(cls.tmp / "workspace")
        (cls.tmp / "workspace").mkdir(parents=True, exist_ok=True)
        os.environ["SOLAR_ERROR_DIR"] = str(cls.tmp / "errors")
        import pymysql
        cfg = _cfg()
        conn = pymysql.connect(host=cfg["host"], port=int(cfg["port"]), user=cfg["user"],
                               password=str(cfg["password"]), charset="utf8mb4", autocommit=True)
        cur = conn.cursor()
        cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB}`")
        cur.close(); conn.close()
        ensure_database(cfg)
        exp_reset(); task_chains.reset_schema_cache(); state_stats.reset_schema_cache()
        guards.reset_schema_cache(); judge_store.reset_schema_cache()
        heal_store.reset_schema_cache(); heal_store.ensure_selfheal_tables(cfg)
        judge_store.ensure_judge_tables(cfg)
        task_chains.ensure_task_chain_tables(cfg)
        state_stats.ensure_state_stats_table(cfg)
        guards.ensure_guard_tables(cfg)
        for a in ("conductor", "creator", "scavenger", "engineer"):
            ensure_agent_experience_schema(a, cfg)
        from shared.activity import ensure_activity_table, reset_schema_cache as act_reset
        act_reset(); ensure_activity_table(cfg)
        from shared.selfheal.verify.schema_gate import apply_tool_meta_patch as _x  # noqa
        from judge.agent import JudgeAgent
        cls.judge = JudgeAgent()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        for t in ("agent_task_chains", "agent_task_chain_usage", "agent_state_stats",
                  "evolution_guards", "evolution_guard_usage", "evolution_guard_task_hits",
                  "selfheal_cases", "selfheal_attempts", "selfheal_experiences", "selfheal_checkpoints",
                  "agent_task_metrics", "agent_task_scores", "task_scoring_records",
                  "judge_evaluations", "judge_optimizations", "judge_snapshots", "judge_triggers",
                  "judge_counted_conductor_tasks"):
            _query(f"DELETE FROM `{t}`")
        _query("UPDATE judge_system_state SET conductor_task_count=0, last_auto_batch_no=0 WHERE id=1")
        _query("DELETE FROM system_flags")
        for a in ("conductor", "creator", "scavenger", "engineer"):
            for tbl in (f"rag_experiences_{a}", f"rag_experiences_{a}_cold", f"rag_experience_usage_{a}"):
                try:
                    _query(f"DELETE FROM `{tbl}`")
                except Exception:
                    pass
            try:
                _query(f"UPDATE `rag_categories_{a}` SET retrieval_limit=3")
            except Exception:
                pass
        for k, v in {
            "RAG_MERGE_SIMILARITY": "0.80", "RAG_HINT_VALUE_THRESHOLD": "0.60",
            "RAG_SUPER_HIGH_THRESHOLD": "0.80", "RAG_COLD_THRESHOLD": "0.30",
            "RAG_ZERO_ABSORB_PENALTY": "0.12", "RAG_LOW_ABSORB_PENALTY": "0.02",
            "RAG_MAX_QUOTA": "8", "RAG_DEFAULT_QUOTA": "3",
            "GUARD_FAIL_PENALTY": "0.20", "GUARD_SUCCESS_DELTA": "0.02",
            "GUARD_MIN_CANDIDATE_SCORE": "0.55", "GUARD_MIN_OCCURRENCES": "2",
            "GUARD_MIN_SUCCESS_RATE": "0.7", "GUARD_RECENCY_DAYS": "30",
        }.items():
            os.environ[k] = v

    def _add_usage_outcomes(self, agent, exp_id, outcomes, weight=1.0, source="normal", task_prefix="u"):
        for i, o in enumerate(outcomes):
            _query(
                f"INSERT INTO `rag_experience_usage_{agent}` "
                f"(experience_id, segment_id, outcome, weight, source, finished_at) VALUES (%s,%s,%s,%s,%s,NOW())",
                (exp_id, f"{task_prefix}_{exp_id}_{i}", o, weight, source),
            )

    # ---------- 1. 任务链构建与多类别优先检索 ----------
    def test_task_chain_build_priority_and_fallback(self):
        # 类别与经验准备
        exp_store.register_tool_category("creator", "img_tool", category="image_generate", keywords=["图片"])
        exp_store.register_tool_category("creator", "vid_tool", category="video_generate", keywords=["视频"])
        exp_store.register_tool_category("creator", "aud_tool", category="audio_generate", keywords=["音频"])
        ensure_agent_experience_schema("conductor")
        record_experience("conductor", "seg_img", "image_generate", "生成图片经验要点", [
            {"tool": "call_agent:creator", "result": "ok", "success": True, "categories": ["image_generate"]}
        ], True)
        record_experience("conductor", "seg_vid", "video_generate", "生成视频经验要点", [
            {"tool": "call_agent:creator", "result": "ok", "success": True, "categories": ["video_generate"]}
        ], True)
        record_experience("conductor", "seg_aud", "audio_generate", "生成音频经验要点", [
            {"tool": "call_agent:creator", "result": "ok", "success": True, "categories": ["audio_generate"]}
        ], True)
        task = SimpleNamespace(
            task_id="chain_parent_1", instruction="先生成图片再生成视频", tool_events=[
                {"tool": "call_agent:creator", "args": {"instruction": "生成一张猫的图片"},
                 "result": "图片已生成", "success": True, "elapsed": 1.2, "categories": ["image_generate"]},
                {"tool": "call_agent:creator", "args": {"instruction": "把图片做成视频"},
                 "result": "视频已生成", "success": True, "elapsed": 2.0, "categories": ["video_generate"]},
            ],
            created_at=datetime.now(), completed_at=datetime.now(), user_id="u1",
        )
        cid = task_chains.build_task_chain(task, True)
        self.assertIsNotNone(cid)
        chain = task_chains.get_chain("chain_parent_1")
        self.assertEqual(chain["categories"], ["image_generate", "video_generate"])
        self.assertEqual(len(chain["steps"]), 2)
        self.assertEqual(int(chain["success"]), 1)
        self.assertLessEqual(len(chain["summary"]), 1000)

        # 多类别新任务优先注入任务链，不注入分类 RAG 列表
        t2 = SimpleNamespace(task_id="chain_consumer_1", instruction="帮我生成图片然后生成视频",
                             isolated_memory=[{"role": "system", "content": "sys"}, {"role": "user", "content": "生成图片然后生成视频"}])
        ids = append_experience_context(SimpleNamespace(name="conductor"), t2)
        self.assertEqual(ids, [])
        self.assertEqual(getattr(t2, "injected_task_chain_ids", []), [cid])
        content = "\n".join(m["content"] for m in t2.isolated_memory if m.get("role") == "system")
        self.assertIn("历史任务链参考", content)
        self.assertNotIn("历史经验参考", content)
        usage = _query("SELECT * FROM agent_task_chain_usage WHERE consumer_task_id='chain_consumer_1'")
        self.assertEqual(len(usage), 1)
        self.assertEqual(task_chains.finalize_task_chain_usage("conductor", "chain_consumer_1", True), 1)
        self.assertEqual(int(_query("SELECT outcome FROM agent_task_chain_usage WHERE consumer_task_id='chain_consumer_1'")[0]["outcome"]), 1)

        # 找不到同类别序列任务链时回退到分类 RAG
        t3 = SimpleNamespace(task_id="chain_consumer_2", instruction="生成图片并生成音频",
                             isolated_memory=[{"role": "system", "content": "sys"}, {"role": "user", "content": "生成图片并生成音频"}])
        ids3 = append_experience_context(SimpleNamespace(name="conductor"), t3)
        content3 = "\n".join(m["content"] for m in t3.isolated_memory if m.get("role") == "system")
        self.assertIn("历史经验参考", content3)
        self.assertNotIn("历史任务链参考", content3)
        self.assertTrue(ids3)

    # ---------- 2. 按 task_id 指标 + 状态/修复统计 ----------
    def test_metrics_and_state_stats(self):
        fake_resp = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=120, completion_tokens=30))
        task = SimpleNamespace(task_id="metric_task_1", parent_task_id="p1", created_at=datetime.now(),
                               completed_at=None, iteration_count=2, tool_events=[{"success": True}, {"success": False, "error": "e"}],
                               error=None)
        metrics.accumulate_usage(task, fake_resp, agent_name="creator", model="unit-llm")
        metrics.accumulate_usage(task, fake_resp, agent_name="creator", model="unit-llm")
        metrics.record_state_task_metric(task, "call_tool")
        metrics.record_repair_attempt(task, 1)
        final = metrics.finalize_task_metrics(task, "creator", {"status": "success"})
        self.assertEqual(final["input_tokens"], 240)
        self.assertEqual(final["output_tokens"], 60)
        self.assertEqual(final["total_tokens"], 300)
        self.assertEqual(final["llm_calls"], 2)
        self.assertEqual(final["tool_calls"], 2)
        self.assertEqual(final["error_count"], 1)
        self.assertEqual(final["repair_count"], 1)
        self.assertIn("unit-llm", final["model"])
        row = metrics.get_task_metrics("creator", "metric_task_1")
        self.assertEqual(int(row["total_tokens"]), 300)
        self.assertEqual(int(row["llm_calls"]), 2)
        self.assertEqual(row["status"], "success")
        # 全状态选择次数与历史/近期成功率
        for _ in range(3):
            state_stats.record_state_selected("creator", "call_tool")
            state_stats.record_state_outcome("creator", "call_tool", True)
        state_stats.record_state_selected("creator", "call_tool")
        state_stats.record_state_outcome("creator", "call_tool", False)
        state_stats.record_engineer_repair_mode("rag_replan", True)
        state_stats.record_engineer_repair_mode("rag_replan", False)
        stats = {r["state_id"]: r for r in state_stats.get_state_stats("creator")}
        self.assertEqual(stats["call_tool"]["selected_count"], 4)
        self.assertEqual(stats["call_tool"]["success_count"], 3)
        self.assertAlmostEqual(stats["call_tool"]["historical_success_rate"], 0.75, places=3)
        self.assertAlmostEqual(stats["call_tool"]["recent_success_rate"], 0.75, places=3)
        rep = {r["state_id"]: r for r in state_stats.get_repair_stats()}
        self.assertIn("repair:rag_replan", rep)
        self.assertEqual(rep["repair:rag_replan"]["selected_count"], 2)
        self.assertEqual(rep["repair:rag_replan"]["success_count"], 1)
        # Judge LLM 调用自动采集 token（真实 call_llm_text 路径，不依赖网络）
        class _FakeCompletions:
            def create(self, **kwargs):
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
                    usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7),
                )
        fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
        orig_client = self.judge.client
        orig_task = self.judge._current_task
        self.judge.client = fake_client
        jt = SimpleNamespace(eval_no=999, started_at=datetime.now(), iteration_count=1)
        self.judge._current_task = jt
        try:
            txt = asyncio.run(self.judge.call_llm_text("sys", "user"))
        finally:
            self.judge.client = orig_client
            self.judge._current_task = orig_task
        self.assertEqual(txt, "ok")
        self.assertEqual(jt.llm_usage["input_tokens"], 11)
        self.assertEqual(jt.llm_usage["output_tokens"], 7)
        jrow = metrics.get_task_metrics("judge", "judge_eval_999")
        self.assertEqual(int(jrow["total_tokens"]), 18)

    # ---------- 3. 统一防线：候选、分数、槽位、单次拦截与应用 ----------
    def test_guards_candidate_scoring_slots_and_runtime(self):
        # 造自愈成功案件（同一失败模式 2 次）+ 一次失败用于计算分数
        ctx = {
            "source_agent": "creator", "task_id": "gt_1", "instruction": "用 BaiduWebSearch 搜索资料",
            "state_path": ["call_tool"], "task_error": "BaiduWebSearch 请求超时 timeout",
            "context": {"state_path": ["call_tool"], "tool_events": [
                {"tool": "BaiduWebSearch", "args": {"q": "x"}, "success": False, "error": "timeout", "categories": ["web_search"]}
            ]},
        }
        for i in range(1, 3):
            _query(
                "INSERT INTO selfheal_cases (repair_id, task_id, source_agent, error_type, status, original_instruction, context_json) "
                "VALUES (%s,%s,'creator','transient','success',%s,%s)",
                (f"rep_g{i}", f"gt_{i}", "用 BaiduWebSearch 搜索资料", json.dumps(ctx, ensure_ascii=False)),
            )
            _query(
                "INSERT INTO selfheal_attempts (repair_id, task_id, source_agent, attempt_no, error_type, action_type, result_status) "
                "VALUES (%s,%s,'creator',2,'transient','transient_wait_retry','success')",
                (f"rep_g{i}", f"gt_{i}"),
            )
        props = guards.prepare_guard_review(eval_no=1)
        scopes = {(p["scope_type"], p["agent_name"], p["state_id"]) for p in props}
        self.assertIn(("engineer_intake", "engineer", "intake"), scopes)
        self.assertIn(("agent_state", "creator", "call_tool"), scopes)
        # 应用 agent_state 提案 → 该 Agent+状态活跃数 1
        p_state = [p for p in props if p["scope_type"] == "agent_state"][0]
        res = guards.apply_judge_guard_decision({"candidate_id": p_state["candidate_id"], "decision": "replace"}, eval_no=1)
        self.assertTrue(res["ok"], res)
        self.assertEqual(_query(
            "SELECT COUNT(*) c FROM evolution_guards WHERE scope_type='agent_state' AND agent_name='creator' AND state_id='call_tool' AND status='active'"
        )[0]["c"], 1)
        # 以更高分候选替换同一槽位：仍只保留 1 条活跃，旧任转 standby
        old_active_id = res["candidate_id"]
        cv = _query("SELECT * FROM evolution_guards WHERE id=%s", (old_active_id,))[0]
        _query("UPDATE evolution_guards SET score=0.9 WHERE id=%s", (old_active_id,))
        cand2_id = guards._insert_or_update_candidate(
            __import__("pymysql").connect(
                host=_cfg()["host"], port=int(_cfg()["port"]), user=_cfg()["user"],
                password=str(_cfg()["password"]), database=TEST_DB, charset="utf8mb4", autocommit=True,
                cursorclass=__import__("pymysql").cursors.DictCursor,
            ),
            "agent_state", "creator", "call_tool", "sig_state_2",
            {"source_agent": "creator", "tool_name": "BaiduWebSearch"},
            "prompt_hint", {"hint": "新提示：搜索超时先退避重试"}, 0.8, 5, 0, 2,
        )
        # 候选 0.8 < 现任 0.9，Judge 不提案
        props_low = guards.prepare_guard_review(eval_no=2)
        self.assertFalse(any(p["candidate_id"] == cand2_id for p in props_low))
        # 让现任落后（0.2）后，非当勤候选超过现任才出现提案
        _query("UPDATE evolution_guards SET score=0.2 WHERE id=%s", (old_active_id,))
        props_hi = guards.prepare_guard_review(eval_no=3)
        self.assertTrue(any(p["candidate_id"] == cand2_id for p in props_hi))
        # 应用替换后旧任 standby，槽位仍 1 条活跃
        res2 = guards.apply_judge_guard_decision(
            {"candidate_id": cand2_id, "incumbent_id": old_active_id, "decision": "replace"}, eval_no=3,
        )
        self.assertTrue(res2["ok"], res2)
        self.assertEqual(_query(
            "SELECT COUNT(*) c FROM evolution_guards WHERE scope_type='agent_state' AND agent_name='creator' AND state_id='call_tool' AND status='active'"
        )[0]["c"], 1)
        self.assertEqual(_query("SELECT status FROM evolution_guards WHERE id=%s", (old_active_id,))[0]["status"], "standby")

        # Engineer 槽位最多 3 条活跃
        conn = __import__("pymysql").connect(
            host=_cfg()["host"], port=int(_cfg()["port"]), user=_cfg()["user"],
            password=str(_cfg()["password"]), database=TEST_DB, charset="utf8mb4", autocommit=True,
            cursorclass=__import__("pymysql").cursors.DictCursor,
        )
        ids = []
        for i in range(4):
            rid = guards._insert_or_update_candidate(
                conn, "engineer_intake", "engineer", "intake", f"eng_sig_{i}",
                {"source_agent": "creator", "error_type": "transient"},
                "engineer_auto_state", {"forced_state": "heal_transient"}, 0.6 + i * 0.02, 3, 0, 1,
            )
            ids.append(rid)
            r = guards.apply_judge_guard_decision({"candidate_id": rid, "decision": "replace"}, eval_no=10 + i)
            self.assertTrue(r["ok"], r)
        active_eng = _query("SELECT COUNT(*) c FROM evolution_guards WHERE scope_type='engineer_intake' AND status='active'")[0]["c"]
        self.assertEqual(int(active_eng), 3)

        # 运行期提示防线 + 单任务只拦截一次 + 战绩更新（成功小加分/失败重扣分）
        rule = _query("SELECT * FROM evolution_guards WHERE status='active' AND scope_type='agent_state' AND agent_name='creator'")[0]
        # 让条件匹配当前活跃规则（若为 tool_name 或 source_agent+keywords）
        rule_action = json.loads(rule["action_json"])
        task = SimpleNamespace(
            task_id="guard_runtime_1", instruction="请用 BaiduWebSearch 搜索最新资料",
            error="", tool_events=[{"tool": "BaiduWebSearch", "success": False, "error": "timeout"}],
            state_path=["call_tool"], isolated_memory=[],
        )
        hint = guards.collect_prompt_guard_hint("creator", task)
        self.assertIn("前置防线", hint)
        self.assertEqual(guards.collect_prompt_guard_hint("creator", task), "")
        # 同一个 task 即使换一个新 task 对象也被阻止再次拦截
        task_same_id = SimpleNamespace(task_id="guard_runtime_1", instruction="用 BaiduWebSearch 搜索",
                                       error="", tool_events=[], state_path=[])
        self.assertEqual(guards.collect_prompt_guard_hint("creator", task_same_id), "")
        before_score = float(_query("SELECT score FROM evolution_guards WHERE id=%s", (rule["id"],))[0]["score"])
        self.assertEqual(guards.record_task_outcome("creator", "guard_runtime_1", True), 1)
        after_success = float(_query("SELECT score FROM evolution_guards WHERE id=%s", (rule["id"],))[0]["score"])
        self.assertAlmostEqual(after_success - before_score, 0.02, places=4)
        usage = _query("SELECT * FROM evolution_guard_usage WHERE task_id='guard_runtime_1'")[0]
        self.assertEqual(int(usage["outcome"]), 1)
        # 失败重扣：另建任务命中并失败
        task2 = SimpleNamespace(task_id="guard_runtime_2", instruction="用 BaiduWebSearch 搜索最新资料",
                                error="", tool_events=[{"tool": "BaiduWebSearch", "success": False, "error": "timeout"}],
                                state_path=["call_tool"], isolated_memory=[])
        # 确保命中某条 active
        hint2 = guards.collect_prompt_guard_hint("creator", task2)
        self.assertIn("前置防线", hint2)
        cur_rule_id = int(guards._active_rules("agent_state", agent_name="creator")[0]["id"])
        before_fail = float(_query("SELECT score FROM evolution_guards WHERE id=%s", (cur_rule_id,))[0]["score"])
        guards.record_task_outcome("creator", "guard_runtime_2", False)
        after_fail = float(_query("SELECT score FROM evolution_guards WHERE id=%s", (cur_rule_id,))[0]["score"])
        self.assertLess(after_fail, before_fail - 0.1)

        # Engineer 入口拦截：命中后自动状态，任务被标记拦截且不能二次命中
        eng_rule = _query("SELECT * FROM evolution_guards WHERE scope_type='engineer_intake' AND status='active' ORDER BY score DESC LIMIT 1")[0]
        e_task = SimpleNamespace(task_id="eng_guard_1", state_path=[], isolated_memory=[])
        ctx2 = {
            "task_id": "eng_guard_1", "source_agent": "creator", "instruction": "搜索资料",
            "current_error": "请求超时 timeout", "context": {"tool_events": [{"tool": "BaiduWebSearch", "success": False, "error": "timeout"}]},
        }
        rule2 = guards.check_engineer_intake_guard(e_task, ctx2, {"matched": True, "error_type": "transient"})
        self.assertIsNotNone(rule2)
        self.assertTrue(guards.is_task_guard_blocked("eng_guard_1"))
        self.assertIsNone(guards.check_engineer_intake_guard(e_task, ctx2, {"matched": True, "error_type": "transient"}))

    # ---------- 4. RAG 合并/吸收权重/usage_hint/冷处理/配额/回滚 ----------
    def test_rag_lifecycle_merge_absorption_hint_cold_quota_rollback(self):
        # 三条高度相似经验
        base_events = [{"tool": "generate_video", "args": {"prompt": "一只猫在草地上奔跑"}, "result": "视频链接 A", "success": True, "error": ""}]
        ids = []
        for i in range(3):
            eid = record_experience(
                "creator", f"seg_merge_{i}", "video_generate",
                "生成一只猫在草地上奔跑的视频，画面流畅自然", base_events, True,
            )
            self._add_usage_outcomes("creator", eid, [1] * 10, task_prefix="merge")
            ids.append(eid)
        # 一条完全不同工具的零吸收经验（高使用战绩以验证零吸收也负增长）
        other_id = record_experience(
            "creator", "seg_other", "video_generate",
            "使用另一个工具裁剪视频并导出为指定分辨率", [
                {"tool": "video_crop", "args": {"ratio": "16:9"}, "result": "裁剪完成", "success": True, "error": ""}
            ], True,
        )
        self._add_usage_outcomes("creator", other_id, [1] * 10, task_prefix="other")
        os.environ["RAG_SUPER_HIGH_THRESHOLD"] = "0.65"
        os.environ["RAG_HINT_VALUE_THRESHOLD"] = "0.60"
        res = rag_lifecycle.maintain_rag_category("creator", "video_generate", eval_no=1)
        self.assertTrue(res["ok"], res)
        ver = res["verification"]
        self.assertEqual(len(ver["merged_clusters"]), 1)
        self.assertEqual(len(ver["merged_clusters"][0]["absorbed"]), 2)
        rep_id = ver["merged_clusters"][0]["rep"]
        # 只剩 2 条活跃；2 条被合并归档
        active = _query("SELECT * FROM rag_experiences_creator WHERE category='video_generate'")
        self.assertEqual(len(active), 2)
        rep = _query("SELECT * FROM rag_experiences_creator WHERE id=%s", (rep_id,))[0]
        other = _query("SELECT * FROM rag_experiences_creator WHERE id=%s", (other_id,))[0]
        self.assertIsNotNone(rep["fused_help_rate"])
        self.assertEqual(int(rep["absorbed_count"]), 2)
        # 吸收多者获得转移分，零吸收者显著负增长（即使近期 10/10 成功）
        self.assertGreater(float(rep["absorption_credit"]), 0.0)
        self.assertLess(float(other["absorption_credit"]), -0.05)
        self.assertLess(float(other["absorption_credit"]), 0.0)
        self.assertEqual(int(rep["is_hint"]), 1)
        self.assertTrue(rep["hint_text"])
        cold = _query("SELECT * FROM rag_experiences_creator_cold WHERE cold_reason='merged'")
        self.assertEqual(len(cold), 2)
        # 配额由超高分数条目数量决定（只看价值）
        quota = rag_lifecycle.get_category_quota("creator", "video_generate")
        self.assertEqual(quota, min(8, max(1, ver["super_high_count"])))
        # 回滚恢复
        opt_id = res["optimization_id"]
        self.assertIsNotNone(opt_id)
        rb = rag_lifecycle.rollback_rag_maintenance(opt_id)
        self.assertTrue(rb["ok"], rb)
        restored = _query("SELECT id FROM rag_experiences_creator WHERE category='video_generate' ORDER BY id")
        self.assertEqual([int(r["id"]) for r in restored], sorted(ids + [other_id]))
        self.assertEqual(
            _query("SELECT COUNT(*) c FROM rag_experiences_creator_cold WHERE cold_reason='merged'")[0]["c"], 0
        )
        self.assertEqual(rag_lifecycle.get_category_quota("creator", "video_generate"), 3)

        # 多轮零吸收持续负增长 → 低于冷处理阈值时移入冷存
        os.environ["RAG_COLD_THRESHOLD"] = "0.45"
        os.environ["RAG_ZERO_ABSORB_PENALTY"] = "0.15"
        os.environ["RAG_SUPER_HIGH_THRESHOLD"] = "0.99"
        credits = []
        for rnd in range(4):
            r = rag_lifecycle.maintain_rag_category("creator", "video_generate", eval_no=10 + rnd)
            self.assertTrue(r["ok"], r)
            row = _query("SELECT absorption_credit FROM rag_experiences_creator WHERE id=%s", (ids[0],))
            if row:
                credits.append(float(row[0]["absorption_credit"]))
        # 依然存在则逐轮下降；若已冷处理则热表中无记录
        self.assertTrue(all(credits[i + 1] < credits[i] for i in range(len(credits) - 1)))
        cold_low = _query("SELECT * FROM rag_experiences_creator_cold WHERE cold_reason='low_value'")
        self.assertGreaterEqual(len(cold_low), 1)
        # 冷处理条目不再被检索
        text, rid = exp_retrieve("creator", "生成猫在草地上奔跑的视频", "consume_cold", per_category=5)
        active_ids = {int(r["id"]) for r in _query("SELECT id FROM rag_experiences_creator WHERE category='video_generate'")}
        self.assertTrue(set(rid).issubset(active_ids))

        # usage_hint 只看价值不看数量：单条高价值经验（无合并）也应成为 hint
        solo_id = record_experience("creator", "seg_solo", "audio_generate", "生成一段轻柔的背景音乐", [
            {"tool": "text_to_audio", "args": {"prompt": "轻柔"}, "result": "音频", "success": True, "error": ""}
        ], True)
        self._add_usage_outcomes("creator", solo_id, [1] * 10, task_prefix="solo")
        os.environ["RAG_HINT_VALUE_THRESHOLD"] = "0.60"
        os.environ["RAG_SUPER_HIGH_THRESHOLD"] = "0.65"
        os.environ["RAG_COLD_THRESHOLD"] = "0.30"
        os.environ["RAG_ZERO_ABSORB_PENALTY"] = "0.12"
        r2 = rag_lifecycle.maintain_rag_category("creator", "audio_generate", eval_no=50)
        self.assertTrue(r2["ok"], r2)
        solo = _query("SELECT * FROM rag_experiences_creator WHERE id=%s", (solo_id,))
        self.assertTrue(solo)
        if solo:
            self.assertGreaterEqual(float(solo[0]["absorption_credit"]), -0.12)
            self.assertEqual(rag_lifecycle.get_category_quota("creator", "audio_generate"),
                             min(8, max(1, r2["verification"]["super_high_count"])))

    # ---------- 5. Engineer RAG replan：不改经验内容，权重加权 ----------
    def test_rag_quota_controls_retrieved_count(self):
        eids = []
        for i in range(3):
            eid = record_experience(
                "creator", f"seg_quota_{i}", "video_generate", f"生成视频的经验 {i} 画面流畅",
                [{"tool": f"video_tool_{i}", "args": {"i": i}, "result": "ok", "success": True, "error": ""}], True,
            )
            self._add_usage_outcomes("creator", eid, [1] * 10, task_prefix="quota")
            eids.append(eid)
        rag_lifecycle.set_category_quota("creator", "video_generate", 1)
        self.assertEqual(rag_lifecycle.get_category_quota("creator", "video_generate"), 1)
        text1, ids1 = exp_retrieve("creator", "生成视频", "quota_consume_1")
        self.assertEqual(len(ids1), 1, ids1)
        self.assertEqual(len(text1.splitlines()) <= 4, True)
        rag_lifecycle.set_category_quota("creator", "video_generate", 2)
        text2, ids2 = exp_retrieve("creator", "生成视频", "quota_consume_2")
        self.assertEqual(len(ids2), 2, ids2)
        self.assertIn(ids1[0], ids2)
        # 显式 per_category 也不能突破类别配额上限
        _, ids3 = exp_retrieve("creator", "生成视频", "quota_consume_3", per_category=5)
        self.assertEqual(len(ids3), 2)

    # ---------- 5. Engineer RAG replan：不改经验内容，权重加权 ----------
    def test_engineer_rag_replan_weighted_usage_and_override(self):
        eid = record_experience("creator", "seg_rep", "video_generate", "生成猫视频的适配经验", [
            {"tool": "generate_video", "args": {"prompt": "猫"}, "result": "ok", "success": True, "error": ""}
        ], True)
        eid2 = record_experience("creator", "seg_rep2", "video_generate", "另一个不相关经验", [
            {"tool": "generate_video", "args": {"prompt": "狗"}, "result": "ok", "success": True, "error": ""}
        ], True)
        # 直接测试 handle_heal_usage 路径：data 中提供 rag_replan
        from shared.selfheal.states import handle_heal_usage
        captured = []
        class FT:
            async def retry_subagent(self, agent_name, payload):
                captured.append((agent_name, payload))
                return {"status": "success", "message": "重规划后成功"}
        orig_t = heal_transport.get_transport()
        heal_transport.set_transport(FT())
        try:
            eng = SimpleNamespace(name="engineer", _update_task_status=lambda *a, **k: None)
            # 使用真实 Engineer 实例的 task 兼容字段
            from engineer.agent import EngineerAgent
            # 直接用真实 engineer 实例（避免初始化时 MCP，测试环境已禁用）
            if not hasattr(self.__class__, "_engineer"):
                self.__class__._engineer = EngineerAgent()
            eng = self.__class__._engineer
            task = SimpleNamespace(task_id="replan_task_1", instruction="生成猫视频", attempt_no=1,
                                   state_path=[], completed_at=None, error=None, final_result=None,
                                   heal_context={"task_id": "replan_task_1", "source_agent": "creator",
                                                 "instruction": "生成猫视频", "error_type": ERROR_USAGE,
                                                 "repair_id": "rep_plan_1", "error_history": [], "context": {}},
                                   _update_attempt=lambda *a, **k: None)
            task.heal_context["attempt_no"] = 1
            old_inst = _query("SELECT instruction, events_json FROM rag_experiences_creator WHERE id=%s", (eid,))[0]
            res = asyncio.run(handle_heal_usage(eng, task, {
                "revised_instruction": "重新生成猫视频（使用更相关经验）",
                "rag_replan": {"selected_experience_ids": [eid], "guidance": "优先参考与当前任务最相关的经验"},
            }))
            self.assertEqual(res["status"], "success", res)
            self.assertEqual(len(captured), 1)
            payload = captured[0][1]
            self.assertIn("rag_replan", payload)
            self.assertEqual(payload["rag_replan"]["experience_ids"], [eid])
            self.assertIn("历史经验参考（Engineer 重规划辅助）", payload["rag_replan"]["text"])
            self.assertIn("生成猫视频的适配经验", payload["rag_replan"]["text"])
            # 经验内容完全没变
            now_row = _query("SELECT instruction, events_json FROM rag_experiences_creator WHERE id=%s", (eid,))[0]
            self.assertEqual(now_row["instruction"], old_inst["instruction"])
            self.assertEqual(now_row["events_json"], old_inst["events_json"])
            # usage 记录来源 engineer_replan 且权重更大
            usage = _query("SELECT * FROM rag_experience_usage_creator WHERE segment_id='replan_task_1'")
            self.assertEqual(len(usage), 1)
            self.assertEqual(usage[0]["source"], "engineer_replan")
            self.assertAlmostEqual(float(usage[0]["weight"]), 2.0, places=3)
            # 成功回填后权重 2 会带来更高提升；失败扣分也更大
            finalize_injection_outcomes("creator", "replan_task_1", True)
            rows = exp_store.load_usage_rows(
                __import__("pymysql").connect(
                    host=_cfg()["host"], port=int(_cfg()["port"]), user=_cfg()["user"],
                    password=str(_cfg()["password"]), database=TEST_DB, charset="utf8mb4",
                    cursorclass=__import__("pymysql").cursors.DictCursor,
                ),
                "rag_experience_usage_creator", [eid],
            )
            help_score, succ_w, total_w = exp_store._help_score_from_usage(
                _query("SELECT * FROM rag_experiences_creator WHERE id=%s", (eid,))[0], rows.get(eid, []),
            )
            self.assertAlmostEqual(total_w, 2.0, places=3)
            self.assertAlmostEqual(succ_w, 2.0, places=3)
            self.assertGreater(help_score, 0.5)
            # 目标 Agent append_experience_context 使用 override，不重复 normal 注入
            t = SimpleNamespace(task_id="replan_task_1", instruction="生成猫视频",
                                isolated_memory=[{"role": "system", "content": "sys"}, {"role": "user", "content": "生成猫视频"}],
                                rag_replan=payload["rag_replan"])
            append_experience_context(SimpleNamespace(name="creator"), t)
            sys_msgs = [m["content"] for m in t.isolated_memory if m.get("role") == "system"]
            self.assertTrue(any("Engineer 重规划辅助" in s for s in sys_msgs))
            self.assertFalse(any("历史经验参考（按能力类别" in s for s in sys_msgs))
            self.assertEqual(getattr(t, "injected_experience_ids"), [eid])
        finally:
            heal_transport.set_transport(orig_t)

    # ---------- 6. Judge 自动巡检触发防线评审 + RAG 治理 ----------
    def test_judge_auto_inspection_guard_review_and_rag_maintenance(self):
        # 准备高相似 RAG 与自愈案例
        ids = []
        for i in range(2):
            eid = record_experience("creator", f"seg_j_{i}", "video_generate",
                                    "生成猫在草地奔跑的视频，画面流畅", [
                                        {"tool": "generate_video", "args": {"prompt": "猫"}, "result": "ok", "success": True, "error": ""}
                                    ], True)
            self._add_usage_outcomes("creator", eid, [1] * 10, task_prefix="jg")
            ids.append(eid)
        ctx = {
            "source_agent": "creator", "task_id": "jg_case_1", "instruction": "用 BaiduWebSearch 搜索资料",
            "state_path": ["call_tool"], "task_error": "BaiduWebSearch 请求超时 timeout",
            "context": {"state_path": ["call_tool"], "tool_events": [
                {"tool": "BaiduWebSearch", "args": {}, "success": False, "error": "timeout", "categories": ["web_search"]}
            ]},
        }
        for i in range(1, 3):
            _query(
                "INSERT INTO selfheal_cases (repair_id, task_id, source_agent, error_type, status, original_instruction, context_json) "
                "VALUES (%s,%s,'creator','transient','success',%s,%s)",
                (f"rep_jg{i}", f"jg_case_{i}", "用 BaiduWebSearch 搜索资料", json.dumps(ctx, ensure_ascii=False)),
            )
            _query(
                "INSERT INTO selfheal_attempts (repair_id, task_id, source_agent, attempt_no, error_type, action_type, result_status) "
                "VALUES (%s,%s,'creator',2,'transient','transient_wait_retry','success')",
                (f"rep_jg{i}", f"jg_case_{i}"),
            )
        trigger = {"id": 0, "trigger_type": "auto_inspection", "trigger_target": "",
                   "payload": {"batch_no": 1, "window_task_ids": ["t1", "t2"]}}
        orig_llm = self.judge.call_llm_text
        calls = []
        async def fake_llm(system_prompt, user_prompt, max_tokens=1800):
            calls.append((system_prompt, user_prompt))
            if "actions" in system_prompt or "可选动作" in system_prompt:
                proposals = []
                try:
                    obj = json.loads(user_prompt)
                    proposals = obj.get("guard_proposals") or []
                except Exception:
                    pass
                actions = []
                if proposals:
                    p = proposals[0]
                    actions.append({
                        "action": "guard_replace",
                        "proposal_id": p.get("proposal_id"),
                        "candidate_id": p.get("candidate_id"),
                        "incumbent_id": p.get("incumbent_id"),
                        "decision": "replace",
                        "reason": "历史重复成功模式，候选分数更高",
                    })
                return json.dumps({
                    "findings": ["近期有重复瞬时失败模式", "存在可合并的 RAG 经验"],
                    "report_summary": "完成巡检并处理规则与 RAG 治理。",
                    "actions": actions,
                }, ensure_ascii=False)
            return json.dumps({
                "assessment": "巡检发现重复失败与 RAG 冗余",
                "findings": ["重复失败模式", "RAG 冗余"],
                "inspected_targets": ["scores", "efficiency", "engineer_errors", "memory"],
                "need_change": True,
            }, ensure_ascii=False)
        self.judge.call_llm_text = fake_llm
        try:
            out = asyncio.run(self.judge.run_evaluation(trigger))
        finally:
            self.judge.call_llm_text = orig_llm
        self.assertEqual(out["status"], "success", out)
        ev = _query("SELECT * FROM judge_evaluations WHERE id=%s", (out["eval_no"],))[0]
        self.assertEqual(ev["status"], "completed")
        self.assertIn("的说", ev["report_text"])
        self.assertIn("rag_maintenance", ev["optimization_summary"])
        # RAG 自动治理已执行：2 条相似经验合并为 1 条，并产生 rag_maintenance 优化记录
        active = _query("SELECT * FROM rag_experiences_creator WHERE category='video_generate'")
        self.assertEqual(len(active), 1)
        self.assertTrue(_query("SELECT id FROM judge_optimizations WHERE action_type='rag_maintenance'"))
        # 防线提案经 Judge 推理后替换/激活
        active_guards = _query("SELECT * FROM evolution_guards WHERE status='active'")
        self.assertGreaterEqual(len(active_guards), 1)
        self.assertTrue(_query("SELECT id FROM judge_optimizations WHERE action_type='guard_replace'"))
        # Judge LLM 指标已按 task_id 落库
        jm = _query("SELECT * FROM agent_task_metrics WHERE agent_name='judge' AND task_id=%s", (f"judge_eval_{out['eval_no']}",))
        self.assertTrue(jm)
        # 状态统计已记录 judge 状态
        jst = state_stats.get_state_stats("judge")
        self.assertTrue(any(r["state_id"] == "judge_collect" and r["selected_count"] >= 1 for r in jst))


if __name__ == "__main__":
    unittest.main(verbosity=2)
