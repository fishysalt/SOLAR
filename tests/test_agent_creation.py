"""第三功能子 Agent（Analyst）、Engineer 创建同级子 Agent、Judge 自动审查测试。"""

import asyncio
import json
import os
import shutil
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("SOLAR_PLAN_GRAPH_ENABLED", "0")

TEST_DB = os.getenv("SOLAR_TEST_AGENT_CREATE_DB", "solar_agent_create_unit")
os.environ["SOLAR_MYSQL_DB"] = TEST_DB
os.environ["SOLAR_DISABLE_REDIS"] = "1"
os.environ["SOLAR_JUDGE_AUTO_RESTART"] = "0"
os.environ["SOLAR_DISABLE_JUDGE_SCORING"] = "1"
os.environ["SOLAR_DISABLE_ENGINEER_MCP"] = "1"
os.environ["SOLAR_DISABLE_MCP_BROKER"] = "1"
os.environ["LANGFUSE_TRACING_ENABLED"] = "false"
os.environ["CONDUCTOR_API_URL"] = "http://127.0.0.1:1"

import pymysql
from shared.config import get_mysql_config
from evolution.seed import ensure_database


def _cfg():
    c = dict(get_mysql_config())
    c["database"] = TEST_DB
    return c


def _query(sql, params=None):
    c = _cfg()
    conn = pymysql.connect(host=c["host"], port=int(c["port"]), user=c["user"],
                           password=str(c["password"]), database=TEST_DB,
                           charset="utf8mb4", autocommit=True, cursorclass=pymysql.cursors.DictCursor)
    try:
        cur = conn.cursor()
        cur.execute(sql, params or ())
        rows = cur.fetchall()
        cur.close()
        return rows
    finally:
        conn.close()


class AgentCreationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        c = dict(get_mysql_config())
        c["database"] = None
        conn = pymysql.connect(host=c["host"], port=int(c["port"]), user=c["user"],
                               password=str(c["password"]), charset="utf8mb4", autocommit=True)
        cur = conn.cursor()
        cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB}`")
        cur.close()
        conn.close()
        ensure_database(_cfg())
        ensure_agent_seed_db()
        from shared.judge import store as judge_store
        judge_store.reset_schema_cache()
        judge_store.ensure_judge_tables(_cfg())
        from shared.selfheal import store as heal_store
        heal_store.reset_schema_cache()
        heal_store.ensure_selfheal_tables(_cfg())
        from shared.activity import ensure_activity_table, reset_schema_cache as act_reset
        act_reset()
        ensure_activity_table(_cfg())
        from shared.agent_catalog import ensure_catalog_table
        ensure_catalog_table(_cfg())
        try:
            shutil.rmtree(ROOT / "unit_peer", ignore_errors=True)
        except Exception:
            pass

    @classmethod
    def tearDownClass(cls):
        try:
            shutil.rmtree(ROOT / "unit_peer", ignore_errors=True)
        except Exception:
            pass

    def setUp(self):
        for t in ("judge_triggers", "judge_evaluations", "judge_optimizations", "judge_snapshots"):
            try:
                _query(f"DELETE FROM `{t}`")
            except Exception:
                pass

    def test_analyst_is_registered_functional_agent(self):
        from shared.agent_catalog import get_agent_spec, functional_agent_names
        from shared.experience.taxonomy import is_valid_agent
        spec = get_agent_spec("analyst", _cfg())
        self.assertIsNotNone(spec)
        self.assertEqual(spec["api_port"], 7864)
        self.assertEqual(spec["ui_port"], 7964)
        self.assertIn("analyst", functional_agent_names(_cfg()))
        self.assertTrue(is_valid_agent("analyst"))
        self.assertTrue((ROOT / "analyst" / "agent.py").exists())
        perm = (ROOT / "analyst" / "memory" / "permanent.yaml").read_text(encoding="utf-8")
        self.assertIn("Analyst", perm)
        self.assertIn("数据分析", perm)
        self.assertNotIn("scavenger", (ROOT / "analyst" / "agent.py").read_text(encoding="utf-8").lower())

    def test_engineer_can_create_peer_agent_and_trigger_judge_review(self):
        from engineer.tools.builtin.agent_factory import create_subagent, list_subagents
        from shared.agent_catalog import get_agent_spec
        from shared.judge.store import list_pending_triggers_for_target
        from shared.judge import inspection
        from shared.judge.triggers import request_agent_review
        with patch("shared.tools.mcp.broker.get_broker"):
            res = json.loads(create_subagent(
                name="unit_peer",
                display_name="🧪 Unit Peer",
                description="单元测试动态同级子 Agent：数据整理与文本分析",
                persona="你是 Unit Peer，一个测试用数据分析子 Agent，负责文本统计、数据整理和清晰结论输出，需要外部能力时向 Engineer 反馈。",
                capabilities="data_analysis,text_processing",
                start=False,
            ))
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res["name"], "unit_peer")
        name = "unit_peer"
        self.assertTrue((ROOT / name / "agent.py").exists())
        agent_src = (ROOT / name / "agent.py").read_text(encoding="utf-8")
        self.assertNotIn("scavenger", agent_src.lower())
        self.assertIn("Unit Peer", agent_src)
        self.assertIn("UnitPeerAgent", agent_src)
        spec = get_agent_spec(name, _cfg())
        self.assertIsNotNone(spec)
        self.assertEqual(spec["created_by"], "engineer")
        # DB 状态/RAG/基础工具
        states = _query("SELECT state_id FROM agent_states WHERE agent_name=%s", (name,))
        self.assertEqual({r["state_id"] for r in states}, {"call_tool", "wait", "reply", "fail"})
        rows = _query("SELECT tool_name FROM builtin_agent_tools WHERE agent_name=%s", (name,))
        self.assertIn("calculator", {r["tool_name"] for r in rows})
        tables = _query("SHOW TABLES LIKE %s", (f"rag_experiences_{name}",))
        self.assertEqual(len(tables), 1)
        # Engineer list 工具包含
        listed = json.loads(list_subagents())
        self.assertIn(name, {a["name"] for a in listed["agents"]})
        # Engineer 为新 Agent 挂载本地 MCP 工具，并验证工具能加载与执行
        from engineer.tools.builtin.agent_factory import attach_local_mcp
        att = json.loads(attach_local_mcp(name))
        self.assertTrue(att.get("ok"), att)
        self.assertIn("analyze_table_csv", att.get("tools", []))
        self.assertIn("calculate_expression", att.get("tools", []))
        mcp_rows = _query("SELECT tool_name FROM mcp_agent_tools WHERE agent_name=%s AND server_name=%s",
                          (name, "LOCAL_AnalystDataMCP"))
        self.assertGreaterEqual(len(mcp_rows), 5)
        from shared.tools.registry import ToolRegistry
        tr = ToolRegistry()
        tr.init_mysql(_cfg())
        tr.load_tools_for_agent(name)
        names = tr.list_tools(name)
        self.assertIn("analyze_table_csv", names)
        self.assertIn("calculate_expression", names)
        res_expr = asyncio.run(tr.execute("calculate_expression", expression="(12+3)*4/2"))
        self.assertEqual(str(res_expr[0]), "30")
        res_csv = asyncio.run(tr.execute("analyze_table_csv", csv_text="name,score\na,10\nb,20\n"))
        self.assertIn('"row_count": 2', str(res_csv[0]))
        self.assertIn('"mean": 15.0', str(res_csv[0]))
        # Judge 审查 trigger 已入队，context 包含新 Agent 信息
        triggers = list_pending_triggers_for_target("agent_created", name, mysql_config=_cfg())
        self.assertEqual(len(triggers), 1)
        ctx = inspection.collect_eval_context(triggers[0], mysql_config=_cfg())
        self.assertEqual((ctx.get("created_agent") or {}).get("spec", {}).get("name"), name)
        # 可重复请求审查（新 trigger_key）
        with patch("time.time", return_value=1234567890):
            tid = request_agent_review(name, "需要复核", mysql_config=_cfg())
        self.assertTrue(tid)
        # 回滚清理文件/DB
        from shared.agent_scaffold import rollback_agent
        rb = rollback_agent(name, remove_files=True, mysql_config=_cfg())
        self.assertTrue(rb.get("ok"))
        self.assertFalse((ROOT / name).exists())
        self.assertIsNone(get_agent_spec(name, _cfg()))

    def test_invalid_dynamic_agent_specs_rejected(self):
        from shared.agent_scaffold import validate_spec
        with self.assertRaises(ValueError):
            validate_spec({"name": "creator", "description": "x", "persona": "这是一段足够长的测试人设描述用于校验参数"}, allow_builtin=False)
        with self.assertRaises(ValueError):
            validate_spec({"name": "BadName", "description": "x", "persona": "这是一段足够长的测试人设描述用于校验参数"}, allow_builtin=False)
        with self.assertRaises(ValueError):
            validate_spec({"name": "ok_name", "description": "x", "persona": "太短"}, allow_builtin=False)
        with self.assertRaises(ValueError):
            validate_spec({"name": "ok_name", "description": "x", "persona": "这是一段足够长的测试人设描述用于校验参数", "api_port": 7860, "ui_port": 7960}, allow_builtin=False)

    def test_judge_reviews_and_optimizes_created_agent(self):
        from engineer.tools.builtin.agent_factory import create_subagent
        from shared.agent_catalog import get_agent_spec
        from shared.judge import store
        from judge.agent import JudgeAgent
        name = "unit_peer"
        if not get_agent_spec(name, _cfg()):
            with patch("shared.tools.mcp.broker.get_broker"):
                res = json.loads(create_subagent(
                    name=name, display_name="🧪 Unit Peer", description="测试动态子 Agent",
                    persona="你是 Unit Peer，一个测试用数据分析子 Agent，负责文本统计、数据整理和清晰结论输出。",
                    capabilities="data_analysis", start=False,
                ))
            self.assertTrue(res.get("ok"), res)
        trigger = store.claim_next_trigger(mysql_config=_cfg())
        self.assertIsNotNone(trigger, "应先有 agent_created 待审查 trigger")
        self.assertEqual(trigger["trigger_type"], "agent_created")
        judge = JudgeAgent()
        orig = judge.call_llm_text
        calls = []

        async def fake_llm(system_prompt, user_prompt, max_tokens=1800):
            calls.append(system_prompt)
            if "是否需要优化" in system_prompt or "actions" in system_prompt:
                return json.dumps({
                    "findings": ["新子 Agent 状态描述可补充数据任务说明"],
                    "report_summary": "已完成新子 Agent 审查并优化 call_tool 状态描述。",
                    "actions": [{
                        "action": "state_meta_patch", "agent_name": name, "state_id": "call_tool",
                        "description": "调用工具执行操作，data 包含 tool_name 和 args；数据分析任务优先使用计算/文本统计/文件工具。",
                    }],
                }, ensure_ascii=False)
            return json.dumps({
                "assessment": "新创建的数据分析子 Agent，检查状态与工具",
                "findings": ["状态描述较基础"],
                "inspected_targets": ["states", "tools", "mcp", "memory"],
                "need_change": True,
            }, ensure_ascii=False)

        judge.call_llm_text = fake_llm
        try:
            out = asyncio.run(judge.run_evaluation(trigger))
        finally:
            judge.call_llm_text = orig
        self.assertEqual(out["status"], "success", out)
        ev_no = out["eval_no"]
        ev = _query("SELECT * FROM judge_evaluations WHERE id=%s", (ev_no,))
        self.assertTrue(ev)
        self.assertEqual(ev[0]["status"], "completed")
        self.assertIn("的说", ev[0]["report_text"])
        desc = _query("SELECT description FROM agent_states WHERE agent_name=%s AND state_id='call_tool'", (name,))[0]["description"]
        self.assertIn("计算/文本统计/文件工具", desc)
        opts = store.list_optimizations(limit=10, mysql_config=_cfg())
        self.assertTrue(any(o["action_type"] == "state_meta_patch" and o["target_key"] == f"state_meta:{name}:call_tool" for o in opts))
        tr = _query("SELECT status FROM judge_triggers WHERE id=%s", (trigger["id"],))
        self.assertEqual(tr[0]["status"], "done")


def ensure_agent_seed_db():
    from shared.agent_catalog import get_agent_spec, ensure_catalog_table
    from shared.agent_scaffold import _seed_agent_db
    ensure_catalog_table(_cfg())
    spec = get_agent_spec("analyst", _cfg())
    if spec:
        _seed_agent_db(spec, _cfg())


if __name__ == "__main__":
    unittest.main(verbosity=2)
