"""错误自愈线离线测试（独立 MySQL 库，不依赖真实 LLM/HTTP/外部 MCP）。"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TEST_DB = os.getenv("SOLAR_TEST_HEAL_DB", "solar_heal_unit")
os.environ["SOLAR_MYSQL_DB"] = TEST_DB
os.environ["SOLAR_DISABLE_REDIS"] = "1"
os.environ["SOLAR_DISABLE_AUTO_REPAIR"] = "1"
os.environ["SOLAR_EVOLUTION_ENABLED"] = "1"
os.environ["SOLAR_SELFHEAL_LIVE_CODE_PATCH"] = "0"
os.environ["SOLAR_SELFHEAL_AUTO_RESTART"] = "0"
os.environ["SOLAR_HEAL_TRANSIENT_WAIT"] = "0"
os.environ["SOLAR_DISABLE_ENGINEER_MCP"] = "1"
os.environ["SOLAR_DISABLE_ALEMBIC"] = "1"
os.environ["SOLAR_DISABLE_MCP_BROKER"] = "1"

from shared.config import get_mysql_config
from shared.selfheal import classifier, store, recovery, transport
from shared.selfheal.constants import (
    ERROR_CAPABILITY, ERROR_CODE, ERROR_CONFIG, ERROR_TRANSIENT, ERROR_USAGE,
)
from shared.selfheal.verify import code_gate, tool_gate
from shared.selfheal.verify.schema_gate import rollback_tool_meta
from shared.selfheal.service import intercept_subagent_failure, finalize_subagent_result
from shared.states.handlers.common import TaskStatus
from evolution.seed import ensure_database


def _cfg():
    c = dict(get_mysql_config())
    c["database"] = TEST_DB
    return c


class FakeTransport:
    def __init__(self, retry_results=None, engineer_result=None):
        self.retry_results = list(retry_results or [])
        self.engineer_result = engineer_result
        self.retry_calls = []
        self.engineer_payloads = []

    async def retry_subagent(self, agent_name, payload):
        self.retry_calls.append((agent_name, dict(payload)))
        if self.retry_results:
            return self.retry_results.pop(0)
        return {"status": "success", "message": "retry success"}

    async def call_engineer(self, payload):
        self.engineer_payloads.append(dict(payload))
        if callable(self.engineer_result):
            return self.engineer_result(payload)
        return self.engineer_result or {"status": "failed", "error": "engineer disabled in fake"}


class SelfHealTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="solar_heal_test_"))
        cls.workspace = cls.tmp / "workspace"
        cls.workspace.mkdir(parents=True, exist_ok=True)
        cls.error_dir = cls.tmp / "errors"
        os.environ["SOLAR_TOOL_WORKSPACE"] = str(cls.workspace)
        os.environ["SOLAR_ERROR_DIR"] = str(cls.error_dir)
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
        store.ensure_selfheal_tables(cfg)
        from shared.experience import reset_schema_cache as exp_reset
        exp_reset()
        from engineer.agent import EngineerAgent
        cls.engineer = EngineerAgent()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)
        gen = ROOT / "shared" / "tools" / "generated"
        for p in gen.glob("unit_heal_*.py"):
            try:
                p.unlink()
            except Exception:
                pass

    def setUp(self):
        transport.set_transport(FakeTransport())
        try:
            store.ensure_selfheal_tables()
            import pymysql
            cfg = _cfg()
            conn = pymysql.connect(
                host=cfg["host"], port=int(cfg["port"]), user=cfg["user"],
                password=str(cfg["password"]), database=TEST_DB, charset="utf8mb4", autocommit=True,
            )
            cur = conn.cursor()
            for t in ("selfheal_cases", "selfheal_attempts", "selfheal_experiences",
                      "selfheal_checkpoints", "selfheal_tool_versions", "selfheal_code_patches"):
                cur.execute(f"DELETE FROM `{t}`")
            cur.close()
            conn.close()
        except Exception:
            pass

    def tearDown(self):
        transport.set_transport(None)

    def _payload(self, *, error, source="creator", instruction="生成图片", task_id=None, context=None):
        return {
            "repair_id": f"repair_{uuid.uuid4().hex[:10]}",
            "task_id": task_id or f"task_{uuid.uuid4().hex[:8]}",
            "source_agent": source,
            "instruction": instruction,
            "attempt_no": 1,
            "max_attempts": 3,
            "error": error,
            "context": context or {"source_agent": source, "instruction": instruction, "tool_events": [], "reference_experience": []},
            "error_history": [],
        }

    # ---------- 严格确定性预匹配 ----------
    def test_strict_classifier(self):
        self.assertEqual(classifier.classify_error("请求超时")["error_type"], ERROR_TRANSIENT)
        self.assertEqual(classifier.classify_error("HTTP 429 Too Many Requests")["error_type"], ERROR_TRANSIENT)
        self.assertEqual(classifier.classify_error("❌ 工具不存在: unit_x")["error_type"], ERROR_CAPABILITY)
        self.assertEqual(classifier.classify_error("缺少配置文件: missing.yaml")["error_type"], ERROR_CONFIG)
        self.assertEqual(classifier.classify_error("环境变量 MY_KEY 未设置")["error_type"], ERROR_CONFIG)
        tb = 'Traceback (most recent call last):\n  File "shared/text_match.py", line 1, in <module>\nValueError: x'
        self.assertEqual(classifier.classify_error(tb)["error_type"], ERROR_CODE)
        # 用法错误/未知状态不预匹配
        self.assertFalse(classifier.classify_error("参数 x 类型错误")["matched"])
        self.assertFalse(classifier.classify_error("未知状态: foo")["matched"])
        # 冲突信号 -> 放过，交 LLM
        self.assertFalse(classifier.classify_error("工具不存在: foo 请求超时")["matched"])
        self.assertFalse(classifier.classify_error("缺少配置文件 x.yaml 连接超时")["matched"])

    # ---------- 瞬时错误：等待重试成功；第 3 次失败直接彻底失败（0 LLM） ----------
    def test_transient_retry_success_no_llm(self):
        ft = FakeTransport(retry_results=[{"status": "success", "message": "已重试成功", "task_id": "t_trans_ok",
                                           "used_categories": ["image_generate"]}])
        transport.set_transport(ft)
        orig = self.engineer._call_llm_text
        async def _boom(*a, **k):
            raise AssertionError("transient deterministic path must not call LLM")
        self.engineer._call_llm_text = _boom
        try:
            p = self._payload(error="请求超时", task_id="t_trans_ok")
            res = asyncio.run(self.engineer.handle_heal(p))
        finally:
            self.engineer._call_llm_text = orig
        self.assertEqual(res["status"], "success", res)
        self.assertEqual(res["task_id"], "t_trans_ok")
        self.assertEqual(len(ft.retry_calls), 1)
        agent_name, retry_payload = ft.retry_calls[0]
        self.assertEqual(agent_name, "creator")
        self.assertEqual(retry_payload["task_id"], "t_trans_ok")
        self.assertEqual(retry_payload["attempt_no"], 2)
        self.assertTrue(retry_payload["skip_heal"])
        case = store.get_case(p["repair_id"])
        self.assertEqual(case["status"], "success")
        exps = store.list_heal_experiences(task_id="t_trans_ok")
        self.assertEqual(len(exps), 1)
        self.assertEqual(exps[0]["source_agent"], "creator")
        self.assertEqual(exps[0]["error_type"], ERROR_TRANSIENT)
        self.assertEqual(exps[0]["outcome"], "success")

    def test_transient_third_failure_terminal_no_llm_no_return_to_engineer_llm(self):
        ft = FakeTransport(retry_results=[
            {"status": "failed", "error": "请求超时", "task_id": "t_trans_fail"},
            {"status": "failed", "error": "请求超时", "task_id": "t_trans_fail"},
        ])
        transport.set_transport(ft)
        orig = self.engineer._call_llm_text
        async def _boom(*a, **k):
            raise AssertionError("last failure must not return to Engineer LLM")
        self.engineer._call_llm_text = _boom
        try:
            p = self._payload(error="请求超时", task_id="t_trans_fail")
            res = asyncio.run(self.engineer.handle_heal(p))
        finally:
            self.engineer._call_llm_text = orig
        self.assertEqual(res["status"], "failed")
        self.assertTrue(res.get("terminal_failed"))
        self.assertEqual(res["task_id"], "t_trans_fail")
        self.assertEqual(res["attempts_used"], 3)
        self.assertEqual(len(ft.retry_calls), 2)  # attempt 2 + attempt 3
        self.assertEqual(store.get_case(p["repair_id"])["status"], "terminal_failed")
        exp = store.list_heal_experiences(task_id="t_trans_fail")[0]
        self.assertEqual(exp["error_type"], ERROR_TRANSIENT)
        self.assertEqual(exp["outcome"], "terminal_failed")

    # ---------- 配置错误 ----------
    def test_config_missing_terminal_direct(self):
        ft = FakeTransport(retry_results=[{"status": "success"}])
        transport.set_transport(ft)
        orig = self.engineer._call_llm_text
        async def _boom(*a, **k):
            raise AssertionError("config missing path must not call LLM")
        self.engineer._call_llm_text = _boom
        try:
            p = self._payload(error="缺少配置文件: missing_selfheal_probe.yaml", task_id="t_cfg_miss")
            res = asyncio.run(self.engineer.handle_heal(p))
        finally:
            self.engineer._call_llm_text = orig
        self.assertEqual(res["status"], "failed")
        self.assertTrue(res.get("terminal_failed"))
        self.assertEqual(res.get("error_type"), ERROR_CONFIG)
        self.assertIn("missing_selfheal_probe.yaml", res["error"])
        self.assertEqual(len(ft.retry_calls), 0)
        self.assertEqual(store.list_heal_experiences(task_id="t_cfg_miss")[0]["outcome"], "terminal_failed")

    def test_config_found_retries(self):
        os.environ["HEAL_TEST_CONFIG_VAR"] = "present"
        ft = FakeTransport(retry_results=[{"status": "success", "message": "ok"}])
        transport.set_transport(ft)
        try:
            p = self._payload(error="环境变量 HEAL_TEST_CONFIG_VAR 未设置", task_id="t_cfg_ok")
            res = asyncio.run(self.engineer.handle_heal(p))
        finally:
            os.environ.pop("HEAL_TEST_CONFIG_VAR", None)
        self.assertEqual(res["status"], "success", res)
        self.assertEqual(len(ft.retry_calls), 1)

    # ---------- 能力缺口：本地工具生成 + 验证闸门 ----------
    def test_capability_local_tool_gate_and_retry(self):
        ft = FakeTransport(retry_results=[{"status": "success", "message": "工具已生成并完成"}])
        transport.set_transport(ft)
        orig_llm = self.engineer._heal_llm_json
        async def _plan(system_prompt, user_prompt):
            return {
                "name": "unit_heal_echo",
                "description": "unit heal echo tool",
                "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
                "code": "def run(**kwargs):\n    return 'heal:' + str(kwargs.get('text', ''))\n",
                "test_args": {"text": "hi"},
            }
        self.engineer._heal_llm_json = _plan
        ctx = {
            "source_agent": "creator",
            "instruction": "调用 unit_heal_echo 处理文本",
            "tool_events": [{
                "tool": "unit_heal_echo", "args": {"text": "hi"}, "result": "",
                "success": False, "error": "❌ 工具不存在: unit_heal_echo", "categories": ["general"],
            }],
            "reference_experience": [],
        }
        try:
            p = self._payload(error="❌ 工具不存在: unit_heal_echo", instruction="调用 unit_heal_echo 处理文本",
                              task_id="t_cap_ok", context=ctx)
            res = asyncio.run(self.engineer.handle_heal(p))
            self.assertEqual(res["status"], "success", res)
            self.assertEqual(len(ft.retry_calls), 1)
            self.assertEqual(ft.retry_calls[0][1]["task_id"], "t_cap_ok")
            self.assertTrue(res.get("attempts_used", 2) >= 2)
            # 工具应已注册到 creator 且能冒烟/重放
            rows = tool_gate.find_existing_tool("unit_heal_echo")
            self.assertTrue(any(r.get("agent_name") == "creator" for r in rows))
            exp = store.list_heal_experiences(task_id="t_cap_ok")[0]
            self.assertEqual(exp["error_type"], ERROR_CAPABILITY)
            self.assertEqual(exp["outcome"], "success")
        finally:
            self.engineer._heal_llm_json = orig_llm
            try:
                from shared.tools.factory import rollback_generated_tool
                rollback_generated_tool("unit_heal_echo", ["creator"])
            except Exception:
                pass

    # ---------- 用法错误：结合上下文修正任务/工具元数据后重试 ----------
    def test_usage_error_replan_and_tool_meta_patch(self):
        ft = FakeTransport(retry_results=[{"status": "success", "message": "用法修正后成功"}])
        transport.set_transport(ft)
        orig_llm = self.engineer._call_llm_text
        calls = []
        async def _llm(system_prompt, user_prompt, max_tokens=2000, task=None):
            calls.append((system_prompt, user_prompt))
            return json.dumps({
                "state": "heal_usage",
                "reasoning": "参数用法错误，需修正指令与描述",
                "data": {
                    "revised_instruction": "使用 calculator 计算 1+1（只传 expression 字符串）",
                    "tool_patch": {"tool_name": "calculator", "description": "修正后的计算器描述"},
                },
            }, ensure_ascii=False)
        self.engineer._call_llm_text = _llm
        ctx = {
            "source_agent": "creator",
            "instruction": "计算 1+1",
            "tool_events": [{"tool": "calculator", "args": {"expression": "1+1"}, "result": "2", "success": True, "categories": ["general"]}],
            "reference_experience": [],
        }
        try:
            p = self._payload(error="参数 expression 类型用法错误（参数错）", instruction="计算 1+1",
                              task_id="t_usage_ok", context=ctx)
            res = asyncio.run(self.engineer.handle_heal(p))
        finally:
            self.engineer._call_llm_text = orig_llm
        self.assertEqual(res["status"], "success", res)
        self.assertEqual(len(calls), 1)  # 只做了 LLM triage/决策，usage plan 已在 data 中
        self.assertEqual(len(ft.retry_calls), 1)
        payload = ft.retry_calls[0][1]
        self.assertEqual(payload["task_id"], "t_usage_ok")
        self.assertIn("calculator", payload["instruction"])
        exp = store.list_heal_experiences(task_id="t_usage_ok")[0]
        self.assertEqual(exp["error_type"], ERROR_USAGE)
        # 回滚工具元数据版本
        import pymysql
        cfg = _cfg()
        conn = pymysql.connect(host=cfg["host"], port=int(cfg["port"]), user=cfg["user"],
                               password=str(cfg["password"]), database=TEST_DB, charset="utf8mb4",
                               cursorclass=pymysql.cursors.DictCursor, autocommit=True)
        try:
            cur = conn.cursor(); cur.execute("SELECT id FROM selfheal_tool_versions ORDER BY id DESC LIMIT 1")
            row = cur.fetchone(); cur.close()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        rb = rollback_tool_meta(row["id"])
        self.assertTrue(rb["ok"], rb)

    # ---------- 代码缺陷：验证闸门 / 沙箱 / 备份回滚 ----------
    def test_code_gate_validation_and_apply_rollback(self):
        # 路径白名单
        bad = code_gate.verify_code_patch([{"path": "creator/config.yaml", "content": "x"}], run_tests=False)
        self.assertFalse(bad["ok"])
        # 语法失败
        bad2 = code_gate.verify_code_patch([{"path": "tests/_selfheal_bad.py", "content": "def broken(:\n"}], run_tests=False)
        self.assertFalse(bad2["ok"])
        # 沙箱测试通过（不触碰主工作区）
        probe = "tests/_selfheal_gate_probe.py"
        good = code_gate.verify_code_patch(
            [{"path": probe, "content": "VALUE = 42\n"}],
            test_command=[sys.executable, "-c",
                          "import pathlib, sys; sys.exit(0 if pathlib.Path('tests/_selfheal_gate_probe.py').read_text(encoding='utf-8').strip()=='VALUE = 42' else 1)"],
            timeout=30,
        )
        self.assertTrue(good["ok"], good)
        self.assertFalse((ROOT / probe).exists())

        # 真实应用 + 备份 + 回滚
        live_probe = "tests/_selfheal_apply_probe.txt"
        pid = f"patch_test_{uuid.uuid4().hex[:8]}"
        try:
            applied = code_gate.apply_verified_patch(
                [{"path": live_probe, "content": "hotfix-probe"}], pid,
                verification={"ok": True}, status="applied",
            )
            self.assertTrue(applied["ok"], applied)
            self.assertTrue((ROOT / live_probe).exists())
            self.assertTrue(store.get_code_patch(pid))
            rb = code_gate.rollback_code_patch(pid)
            self.assertTrue(rb["ok"], rb)
            self.assertFalse((ROOT / live_probe).exists())
        finally:
            try:
                if (ROOT / live_probe).exists():
                    (ROOT / live_probe).unlink()
            except Exception:
                pass

    def test_code_defect_verified_pending_when_live_disabled(self):
        ft = FakeTransport(retry_results=[{"status": "success"}])
        transport.set_transport(ft)
        os.environ["SOLAR_SELFHEAL_LIVE_CODE_PATCH"] = "0"
        orig = self.engineer._call_llm_text
        async def _boom(*a, **k):
            raise AssertionError("code_defect deterministic path must not call LLM when code_edits provided")
        self.engineer._call_llm_text = _boom
        ctx = {
            "source_agent": "creator",
            "instruction": "修复框架bug",
            "code_edits": [{"path": "tests/_selfheal_probe_tmp.py", "content": "OK = 1\n"}],
            "test_command": [sys.executable, "-c", "import sys; sys.exit(0)"],
            "run_tests": True,
            "tool_events": [],
            "reference_experience": [],
        }
        tb = 'Traceback (most recent call last):\n  File "shared/text_match.py", line 1, in <module>\nValueError: x'
        try:
            p = self._payload(error=tb, task_id="t_code_1", context=ctx, instruction="修复框架bug")
            res = asyncio.run(self.engineer.handle_heal(p))
        finally:
            self.engineer._call_llm_text = orig
        self.assertEqual(res["status"], "failed")
        self.assertTrue(res.get("terminal_failed"))
        self.assertIn("通过验证", res["error"])
        self.assertFalse((ROOT / "tests/_selfheal_probe_tmp.py").exists())
        patches = store.list_code_patches(limit=5)
        self.assertTrue(any(x["status"] == "verified_pending_human" for x in patches))

    # ---------- 失败网关：子 Agent 失败 -> Engineer；错误经验落对应子 Agent RAG ----------
    def test_gateway_success_and_engineer_failure_chain(self):
        fake_agent = SimpleNamespace(name="creator")
        task = SimpleNamespace(
            task_id="t_gateway_1", user_id="u1", instruction="生成猫图",
            state_path=["call_tool"], iteration_count=1, attempt_no=1,
            tool_events=[{"tool": "x", "args": {}, "result": "", "success": False, "error": "请求超时", "categories": ["general"]}],
            isolated_memory=[{"role": "system", "content": "permanent"}, {"role": "user", "content": "生成猫图"}],
            error="请求超时", skip_heal=False,
        )
        ft_ok = FakeTransport(engineer_result={"status": "success", "message": "已修复", "task_id": "t_gateway_1"})
        transport.set_transport(ft_ok)
        r = asyncio.run(intercept_subagent_failure(fake_agent, task, {"status": "failed", "error": "请求超时"}))
        self.assertEqual(r["status"], "success")
        self.assertTrue(r.get("repaired"))
        self.assertEqual(len(ft_ok.engineer_payloads), 1)
        self.assertEqual(ft_ok.engineer_payloads[0]["task_id"], "t_gateway_1")
        cases = store.get_case(ft_ok.engineer_payloads[0]["repair_id"])
        self.assertEqual(cases["status"], "success")

        # Engineer 彻底失败 -> 带完整错因链返回
        ft_fail = FakeTransport(engineer_result={
            "status": "failed", "error": "第三次仍失败", "task_id": "t_gateway_2",
            "terminal_failed": True,
            "error_chain": [{"attempt_no": 1, "error": "a"}, {"attempt_no": 2, "error": "b"}, {"attempt_no": 3, "error": "c"}],
        })
        transport.set_transport(ft_fail)
        task2 = SimpleNamespace(**{**task.__dict__, "task_id": "t_gateway_2", "tool_events": []})
        r2 = asyncio.run(intercept_subagent_failure(
            fake_agent, task2, {"status": "failed", "error": "请求超时"},
            transport=ft_fail,
        ))
        self.assertEqual(r2["status"], "failed")
        self.assertTrue(r2.get("terminal_failed"))
        self.assertIn("完整错因链", r2["error"])
        self.assertIn("第3次", r2["error"] + json.dumps(r2.get("error_chain"), ensure_ascii=False))

    def test_finalize_records_subagent_error_experience_before_heal(self):
        fake_agent = SimpleNamespace(name="creator")
        task = SimpleNamespace(
            task_id="t_err_exp", user_id="u1", instruction="生成视频",
            state_path=["call_tool"], iteration_count=1, attempt_no=1,
            tool_events=[{"tool": "generate_video", "args": {"d": 15}, "result": "",
                          "success": False, "error": "请求超时", "elapsed": 1.0,
                          "categories": ["video_generate"]}],
            isolated_memory=[{"role": "system", "content": "permanent"}, {"role": "user", "content": "生成视频"}],
            error="请求超时", skip_heal=False, created_at=datetime.now(), completed_at=datetime.now(),
        )
        ft = FakeTransport(engineer_result={"status": "success", "message": "ok", "task_id": "t_err_exp"})
        transport.set_transport(ft)
        r = asyncio.run(finalize_subagent_result(fake_agent, task, {"status": "failed", "error": "请求超时"}))
        self.assertEqual(r["status"], "success")
        import pymysql
        cfg = _cfg()
        conn = pymysql.connect(host=cfg["host"], port=int(cfg["port"]), user=cfg["user"],
                               password=str(cfg["password"]), database=TEST_DB, charset="utf8mb4",
                               cursorclass=pymysql.cursors.DictCursor, autocommit=True)
        try:
            cur = conn.cursor()
            cur.execute("SELECT category, is_error FROM rag_experiences_creator WHERE segment_id=%s", ("t_err_exp",))
            rows = cur.fetchall(); cur.close()
        finally:
            conn.close()
        self.assertTrue(rows)
        self.assertEqual(rows[0]["category"], "video_generate")
        self.assertEqual(int(rows[0]["is_error"]), 1)

    # ---------- 断电恢复检查点 ----------
    def test_checkpoint_save_list_finish_and_engineer_resume(self):
        task = SimpleNamespace(
            task_id="cp_task_1", user_id="u1", instruction="继续任务", status=TaskStatus.RUNNING,
            isolated_memory=[{"role": "user", "content": "上一步输出结果"}],
            state_path=["call_tool"], iteration_count=2, level=1, attempt_no=1,
            subtask_id="", callback_url="", final_result=None, error=None,
        )
        self.assertTrue(recovery.save_task_checkpoint("creator", task))
        rows = recovery.list_resumable("creator")
        self.assertTrue(any(r["task_id"] == "cp_task_1" for r in rows))
        recovery.finish_task_checkpoint("creator", task, "completed")
        self.assertFalse(any(r["task_id"] == "cp_task_1" for r in recovery.list_resumable("creator")))

        # Engineer 恢复：重建 Task 并从最后输出继续（离线 mock _execute_task 验证恢复现场）
        cp_task = SimpleNamespace(
            task_id="cp_heal_1", user_id="u1", instruction="修复任务", status=TaskStatus.RUNNING,
            isolated_memory=[{"role": "system", "content": "perm"}, {"role": "user", "content": "从最后输出继续"}],
            state_path=["heal_transient"], iteration_count=1, level=1, attempt_no=2,
            subtask_id="", callback_url="", final_result=None, error=None,
            heal_context={"source_agent": "creator", "task_id": "cp_heal_1", "heal": True},
        )
        recovery.save_task_checkpoint("engineer", cp_task)
        captured = {}
        orig_exec = self.engineer._execute_task
        async def _fake_exec(task_id):
            t = self.engineer._get_task(task_id)
            captured["task"] = t
            return {"status": "success", "message": "resumed", "task_id": task_id}
        self.engineer._execute_task = _fake_exec
        try:
            n = asyncio.run(self._resume_engineer())
        finally:
            self.engineer._execute_task = orig_exec
        self.assertGreaterEqual(n, 1)
        self.assertIn("task", captured)
        self.assertEqual(captured["task"].isolated_memory[-1]["content"], "从最后输出继续")
        self.assertEqual(captured["task"].attempt_no, 2)
        self.assertEqual((captured["task"].heal_context or {}).get("heal"), True)
        recovery.finish_task_checkpoint("engineer", captured["task"], "completed")

    async def _resume_engineer(self):
        n = await self.engineer.resume_interrupted_tasks()
        await asyncio.sleep(0.05)
        return n


if __name__ == "__main__":
    unittest.main(verbosity=2)
