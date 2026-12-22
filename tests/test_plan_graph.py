"""Unit tests for the two-level plan graph runtime and agent integration."""

import asyncio
import json
import os
import sys
import threading
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Plan graph unit tests must not touch MySQL or call live Engineer.
os.environ.setdefault("SOLAR_PLAN_GRAPH_PERSIST", "0")
os.environ.setdefault("SOLAR_PLAN_REPAIR_ENABLED", "0")

from shared.plan_graph.models import (
    PlanGraph, PlanNode, ResultEnvelope, PlanValidationError,
    NODE_STATUS_PENDING, NODE_STATUS_SUCCESS, NODE_STATUS_FAILED,
)
from shared.plan_graph.locks import FifoResourceManager
from shared.plan_graph.runtime import PlanRuntime
from shared.plan_graph.executors import (
    execute_rule_node, make_tool_executor, make_subagent_executor,
)
from shared.plan_graph.repair import (
    compute_repair_scope, validate_and_apply_patch, plan_repair_context,
)
from shared.plan_graph import integration as pg_integration


class PlanGraphModelTest(unittest.TestCase):
    def test_mainline_default_and_legacy_switch(self):
        from shared.plan_graph import prompting
        with patch.dict(os.environ, {}, clear=False):
            env = dict(os.environ)
            try:
                os.environ.pop("SOLAR_PLAN_GRAPH_ENABLED", None)
                os.environ.pop("SOLAR_LEGACY_STATE_MACHINE", None)
                os.environ.pop("SOLAR_PLAN_GRAPH_AGENTS", None)
                self.assertTrue(prompting.plan_graph_enabled("creator"))
                os.environ["SOLAR_LEGACY_STATE_MACHINE"] = "1"
                self.assertFalse(prompting.plan_graph_enabled("creator"))
            finally:
                os.environ.clear()
                os.environ.update(env)

    def test_validation_rejects_cycle_and_missing_dep(self):
        with self.assertRaises(PlanValidationError):
            PlanGraph.from_dict({
                "nodes": [
                    {"id": "a", "type": "rule", "operation": "collect", "depends_on": ["b"]},
                    {"id": "b", "type": "rule", "operation": "collect", "depends_on": ["a"]},
                ],
                "final_node": "b",
            })
        with self.assertRaises(PlanValidationError):
            PlanGraph.from_dict({
                "nodes": [
                    {"id": "a", "type": "rule", "operation": "collect", "depends_on": ["missing"]},
                ],
                "final_node": "a",
            })

    def test_dag_validation_and_alias_normalization(self):
        plan = PlanGraph.from_dict({
            "description": "img2video",
            "nodes": [
                {"id": "img", "type": "tool", "tool_name": "image_gen",
                 "args": {"prompt": "cat"}, "deps": []},
                {"id": "vid", "type": "tool", "tool": "video_gen",
                 "args": {"image": {"$ref": "img"}}, "depends_on": ["img"]},
                {"id": "fin", "type": "rule", "operation": "final", "depends_on": ["vid"]},
            ],
            "final_node": "fin",
        })
        self.assertEqual(plan.node_map()["img"].tool, "image_gen")
        self.assertEqual(plan.node_map()["vid"].depends_on, ["img"])


class PlanRuntimeTest(unittest.TestCase):
    def _run(self, coro):
        return asyncio.run(coro)

    def test_parallel_join_forwards_failed_branch_status(self):
        plan = PlanGraph.from_dict({
            "nodes": [
                {"id": "a", "type": "tool", "tool": "t", "args": {"v": 1}, "depends_on": []},
                {"id": "b", "type": "tool", "tool": "t", "args": {"v": 2}, "depends_on": []},
                {"id": "j", "type": "merge", "operation": "collect",
                 "depends_on": ["a", "b"], "run_on_failure": True},
                {"id": "f", "type": "rule", "operation": "final", "depends_on": ["j"]},
            ],
            "final_node": "f",
        })
        order = []

        async def tool(node, deps, ctx):
            order.append(("start", node.id))
            await asyncio.sleep(0.12 if node.id == "a" else 0.03)
            order.append(("end", node.id))
            if node.id == "b":
                return ResultEnvelope.failure(node.id, "B failed", error_type="tool_error")
            return ResultEnvelope.success(node.id, {"value": 1})

        events = []
        rt = PlanRuntime(
            plan,
            {"tool": tool, "merge": execute_rule_node, "rule": execute_rule_node},
            on_event=lambda e, n, p: events.append((e, n)),
        )
        env = self._run(rt.run())
        self.assertEqual(env.status, NODE_STATUS_SUCCESS)
        self.assertEqual(rt.status["a"], NODE_STATUS_SUCCESS)
        self.assertEqual(rt.status["b"], NODE_STATUS_FAILED)
        self.assertEqual(rt.status["j"], NODE_STATUS_SUCCESS)
        self.assertEqual(env.output["statuses"]["b"], NODE_STATUS_FAILED)
        # join only after both branches reached terminal status
        self.assertLess(order.index(("end", "b")), order.index(("start", "a")) + 100)
        self.assertIn(("node_completed", "j"), events)

    def test_fifo_resource_waiting_is_not_failure(self):
        plan = PlanGraph.from_dict({
            "nodes": [
                {"id": "first", "type": "tool", "tool": "t", "resources": ["workspace_file:x"], "depends_on": []},
                {"id": "second", "type": "tool", "tool": "t", "resources": ["workspace_file:x"], "depends_on": []},
                {"id": "late", "type": "tool", "tool": "t", "resources": ["workspace_file:x"], "depends_on": []},
                {"id": "f", "type": "rule", "operation": "final", "depends_on": ["first", "second", "late"]},
            ],
            "final_node": "f",
        })
        order = []
        waits = []

        async def tool(node, deps, ctx):
            order.append((node.id, "enter"))
            await asyncio.sleep(0.06 if node.id != "late" else 0.01)
            order.append((node.id, "leave"))
            return ResultEnvelope.success(node.id, node.id)

        rt = PlanRuntime(plan, {"tool": tool, "rule": execute_rule_node}, max_concurrency=4,
                         on_event=lambda e, n, p: waits.append((e, n, p)))
        env = self._run(rt.run())
        self.assertEqual(env.status, NODE_STATUS_SUCCESS)
        # No failure caused by waiting; all three ran, serialized in order.
        self.assertEqual([x[0] for x in order if x[1] == "enter"], ["first", "second", "late"])
        # Each node enters only after previous leaves.
        self.assertEqual(order[0], ("first", "enter"))
        self.assertEqual(order[1], ("first", "leave"))
        self.assertEqual(order[2], ("second", "enter"))
        self.assertEqual(order[4], ("late", "enter"))
        self.assertTrue(any(e == "node_waiting" for e, _, _ in waits))
        self.assertFalse(any(e == "node_failed" for e, _, _ in waits))

    def test_repair_patches_only_failed_branch_and_reruns(self):
        plan = PlanGraph.from_dict({
            "nodes": [
                {"id": "a", "type": "tool", "tool": "ok", "depends_on": []},
                {"id": "b", "type": "tool", "tool": "bad", "depends_on": ["a"], "on_failure": "repair"},
                {"id": "c", "type": "tool", "tool": "ok", "depends_on": []},
                {"id": "j", "type": "merge", "operation": "collect", "depends_on": ["b", "c"], "run_on_failure": True},
                {"id": "f", "type": "rule", "operation": "final", "depends_on": ["j"]},
            ],
            "final_node": "f",
        })
        calls = []

        async def tool(node, deps, ctx):
            calls.append(node.id)
            if node.id == "b" and getattr(ctx.runtime, "repair_count", 0) == 0:
                return ResultEnvelope.failure(node.id, "bad plan args", error_type="plan_error")
            return ResultEnvelope.success(node.id, f"out:{node.id}")

        repair_calls = []

        async def repair(rt, node, env, attempt):
            repair_calls.append((node.id, env.error_type, rt.plan.version))
            # Replace the failed node while keeping final/merge untouched.
            return {"nodes": [{
                "id": "b", "type": "tool", "tool": "ok", "depends_on": ["a"],
                "on_failure": "fail",
            }]}

        rt = PlanRuntime(plan, {"tool": tool, "merge": execute_rule_node, "rule": execute_rule_node},
                         repair_handler=repair)
        env = self._run(rt.run())
        self.assertEqual(env.status, NODE_STATUS_SUCCESS)
        self.assertEqual(rt.plan.version, 2)
        self.assertEqual(rt.repair_count, 1)
        self.assertEqual(repair_calls, [("b", "plan_error", 1)])
        self.assertEqual(rt.status["b"], NODE_STATUS_SUCCESS)
        self.assertEqual(rt.results["b"].output, "out:b")
        self.assertEqual(rt.plan.final_node, "f")
        # final node contract unchanged
        self.assertEqual(rt.plan.node_map()["f"].operation, "final")

    def test_engineer_patch_cannot_touch_other_branch_or_final(self):
        plan = PlanGraph.from_dict({
            "nodes": [
                {"id": "a", "type": "tool", "tool": "x", "depends_on": []},
                {"id": "b", "type": "tool", "tool": "x", "depends_on": []},
                {"id": "j", "type": "merge", "operation": "collect", "depends_on": ["a", "b"]},
                {"id": "f", "type": "rule", "operation": "final", "depends_on": ["j"]},
            ],
            "final_node": "f",
        })
        self.assertEqual(compute_repair_scope(plan, "a"), {"a"})
        bad1, err1 = validate_and_apply_patch(plan, "a", {
            "nodes": [{"id": "b", "type": "tool", "tool": "y", "depends_on": []}]
        })
        self.assertIsNone(bad1)
        self.assertIn("outside", err1)
        bad2, err2 = validate_and_apply_patch(plan, "a", {
            "final_node": "a", "nodes": [{"id": "a", "type": "tool", "tool": "y", "depends_on": []}]
        })
        self.assertIsNone(bad2)
        self.assertIn("final_node", err2)
        good, err = validate_and_apply_patch(plan, "a", {
            "nodes": [{"id": "a", "type": "tool", "tool": "y", "depends_on": []}]
        })
        self.assertIsNotNone(good, err)
        self.assertEqual(good.version, 2)
        self.assertEqual(good.final_node, "f")

    def test_tool_executor_ref_resolution_and_tool_events(self):
        class FakeTools:
            def get_tool(self, name):
                return SimpleNamespace(name=name) if name == "echo" else None

            async def execute(self, name, **kwargs):
                return json.dumps({"echo": kwargs.get("text")}, ensure_ascii=False), 0.01

        class FakeTask:
            task_id = "t1"
            root_task_id = "t1"
            parent_task_id = ""
            user_id = "u"
            instruction = "echo"
            isolated_memory = []
            tool_events = []
            state_path = []
            iteration_count = 0

        agent = SimpleNamespace(name="creator", tools=FakeTools())
        task = FakeTask()
        plan = PlanGraph.from_dict({
            "nodes": [
                {"id": "n1", "type": "tool", "tool": "echo", "args": {"text": "hello"}, "depends_on": []},
                {"id": "n2", "type": "tool", "tool": "echo", "args": {"text": {"$ref": "n1", "path": "echo"}},
                 "depends_on": ["n1"]},
                {"id": "f", "type": "rule", "operation": "final", "depends_on": ["n2"]},
            ],
            "final_node": "f",
        })
        rt = PlanRuntime(plan, {
            "tool": make_tool_executor(agent, task),
            "rule": execute_rule_node,
        })
        env = self.run_rt(rt)
        self.assertEqual(env.status, "success")
        self.assertEqual(env.output, '{"echo": "hello"}')
        self.assertEqual(len(task.tool_events), 2)
        self.assertTrue(all(e["success"] for e in task.tool_events))
        self.assertEqual(task.tool_events[1]["args"]["text"], "hello")

    def test_compare_text_does_not_extract_digits_as_numbers(self):
        plan = PlanGraph.from_dict({
            "nodes": [
                {"id": "c", "type": "rule", "operation": "compare",
                 "args": {"a": "green1", "b": "red1"}, "depends_on": []},
                {"id": "f", "type": "rule", "operation": "final", "depends_on": ["c"]},
            ],
            "final_node": "f",
        })
        rt = PlanRuntime(plan, {"rule": execute_rule_node})
        env = self.run_rt(rt)
        self.assertEqual(env.status, "success")
        self.assertFalse(env.output["equal"])
        self.assertEqual(env.output["a"], "green1")

    def run_rt(self, rt):
        return asyncio.run(rt.run())

    def test_subagent_executor_ids_and_join(self):
        plan = PlanGraph.from_dict({
            "nodes": [
                {"id": "n1", "type": "subagent", "agent": "creator", "instruction": "make img", "depends_on": []},
                {"id": "n2", "type": "subagent", "agent": "creator", "instruction": "make video", "depends_on": ["n1"]},
                {"id": "f", "type": "rule", "operation": "final", "depends_on": ["n2"]},
            ],
            "final_node": "f",
        })
        calls = []

        class FakeConductor:
            name = "conductor"
            _task_lock = threading.Lock()
            _pending_subtasks = {}

            async def _wait_for_subtask_result(self, task, pending):
                calls.append((pending["agent_name"], pending["instruction"], pending["child_task_id"]))
                await asyncio.sleep(0.01)
                if pending["child_task_id"].endswith("n1"):
                    return {"status": "success", "message": "img.png", "output_files": ["img.png"]}
                return {"status": "success", "message": "video.mp4", "output_files": ["video.mp4"]}

            def _apply_call_agent_result(self, task, pending, result):
                task.tool_events.append({"tool": "call_agent:" + pending["agent_name"], "success": True})

        class FakeTask:
            task_id = "root-1"
            root_task_id = "root-1"
            parent_task_id = ""
            isolated_memory = []
            tool_events = []

        cond = FakeConductor()
        task = FakeTask()
        rt = PlanRuntime(plan, {"subagent": make_subagent_executor(cond, task), "rule": execute_rule_node},
                         task_id="root-1", root_task_id="root-1", agent_name="conductor")
        env = self.run_rt(rt)
        self.assertEqual(env.status, "success")
        self.assertEqual(calls[0][2], "root-1-n1")
        self.assertEqual(calls[1][2], "root-1-n2")
        # Upstream output should be appended to downstream subagent instruction
        self.assertIn("img.png", calls[1][1])
        self.assertEqual(len(task.tool_events), 2)


class PlanIntegrationTest(unittest.TestCase):
    def setUp(self):
        # Prevent unit tests from touching the selfheal checkpoint DB/schema cache.
        self._patch_ckpt = patch("shared.selfheal.recovery.save_task_checkpoint", return_value=True)
        self._patch_finish = patch("shared.selfheal.recovery.finish_task_checkpoint", return_value=None)
        self._patch_ckpt.start()
        self._patch_finish.start()

    def tearDown(self):
        self._patch_finish.stop()
        self._patch_ckpt.stop()

    def test_local_plan_integration_with_fake_planner_and_tools(self):
        class FakeTools:
            def get_tool(self, name):
                return SimpleNamespace(name=name) if name == "adder" else None

            async def execute(self, name, **kwargs):
                return str(int(kwargs.get("a", 0)) + int(kwargs.get("b", 0))), 0.01

        class FakeAgent:
            name = "creator"
            tools = FakeTools()

            def __init__(self):
                self.finalized = []

            async def _finalize_task(self, task, success, message=None, error=None):
                self.finalized.append((success, message, error))
                if success:
                    task.final_result = message
                    task.status = "completed"
                    return {"status": "success", "message": message, "task_id": task.task_id}
                task.error = error
                task.status = "failed"
                return {"status": "failed", "error": error, "task_id": task.task_id}

        class FakeTask:
            task_id = "root-sub-1"
            root_task_id = "root"
            parent_task_id = "root"
            user_id = "u"
            instruction = "add"
            isolated_memory = []
            tool_events = []
            state_path = []
            iteration_count = 0

        plan = PlanGraph.from_dict({
            "nodes": [
                {"id": "n1", "type": "tool", "tool": "adder", "args": {"a": 2, "b": 3}, "depends_on": []},
                {"id": "f", "type": "rule", "operation": "final", "depends_on": ["n1"]},
            ],
            "final_node": "f",
        })

        async def fake_gen(agent, task):
            return plan

        async def _run():
            with patch.dict(os.environ, {"SOLAR_PLAN_GRAPH_ENABLED": "1",
                                         "SOLAR_PLAN_GRAPH_PERSIST": "0",
                                         "SOLAR_PLAN_REPAIR_ENABLED": "0"}), \
                 patch.object(pg_integration, "generate_local_plan", side_effect=fake_gen), \
                 patch.object(pg_integration.plan_templates, "save_successful_plan", return_value=None):
                agent = FakeAgent()
                task = FakeTask()
                res = await pg_integration.maybe_execute_local_plan(agent, task)
                return res, agent, task

        res, agent, task = asyncio.run(_run())
        self.assertEqual(res["status"], "success")
        self.assertEqual(task.final_result, "5")
        self.assertEqual(agent.finalized[0][0], True)
        self.assertEqual(task.plan_version, 1)
        self.assertIn("n1", task.plan_state["nodes"])

    def test_conductor_plan_integration_parallel_merge(self):
        class FakeConductor:
            name = "conductor"
            _task_lock = threading.Lock()
            _pending_subtasks = {}

            def __init__(self):
                self.calls = []
                self.finalized = []

            async def _wait_for_subtask_result(self, task, pending):
                self.calls.append((pending["agent_name"], pending["child_task_id"], pending["instruction"]))
                await asyncio.sleep(0.02 if pending["child_task_id"].endswith("n1") else 0.01)
                return {"status": "success", "message": f"res:{pending['child_task_id']}"}

            def _apply_call_agent_result(self, task, pending, result):
                task.tool_events.append({"tool": "call_agent:" + pending["agent_name"], "success": True})

            async def _finalize_task(self, task, success, message=None, error=None):
                self.finalized.append((success, message, error))
                return {"status": "success" if success else "failed",
                        "message": message or "", "error": error or "", "task_id": task.task_id}

        class FakeTask:
            task_id = "root-c1"
            root_task_id = "root-c1"
            parent_task_id = ""
            user_id = "u"
            instruction = "two parallel tasks then merge"
            isolated_memory = []
            tool_events = []
            state_path = []
            iteration_count = 0

        plan = PlanGraph.from_dict({
            "nodes": [
                {"id": "n1", "type": "subagent", "agent": "creator", "instruction": "A", "depends_on": []},
                {"id": "n2", "type": "subagent", "agent": "scavenger", "instruction": "B", "depends_on": []},
                {"id": "j", "type": "merge", "operation": "collect", "depends_on": ["n1", "n2"]},
                {"id": "f", "type": "rule", "operation": "final", "depends_on": ["j"]},
            ],
            "final_node": "f",
        })

        async def fake_gen(agent, task):
            return plan

        async def _run():
            with patch.dict(os.environ, {"SOLAR_PLAN_GRAPH_ENABLED": "1",
                                         "SOLAR_PLAN_GRAPH_PERSIST": "0",
                                         "SOLAR_PLAN_REPAIR_ENABLED": "0"}), \
                 patch.object(pg_integration, "generate_conductor_plan", side_effect=fake_gen), \
                 patch.object(pg_integration.plan_templates, "save_successful_plan", return_value=None):
                cond = FakeConductor()
                task = FakeTask()
                res = await pg_integration.maybe_execute_conductor_plan(cond, task)
                return res, cond, task

        res, cond, task = asyncio.run(_run())
        self.assertEqual(res["status"], "success")
        self.assertEqual(len(cond.calls), 2)
        ids = sorted(c[1] for c in cond.calls)
        self.assertEqual(ids, ["root-c1-n1", "root-c1-n2"])
        self.assertIn("root-c1-n1", res["message"])
        self.assertIn("root-c1-n2", res["message"])
        self.assertEqual(len(task.tool_events), 2)
        self.assertEqual(cond.finalized[0][0], True)

    def test_disabled_returns_none_for_fallback(self):
        class FakeAgent:
            name = "creator"

        class FakeTask:
            task_id = "t"
            root_task_id = "t"
            parent_task_id = ""
            instruction = "x"
            isolated_memory = []
            tool_events = []
            state_path = []
            iteration_count = 0

        async def _run():
            with patch.dict(os.environ, {"SOLAR_PLAN_GRAPH_ENABLED": "0"}):
                return await pg_integration.maybe_execute_local_plan(FakeAgent(), FakeTask())

        self.assertIsNone(asyncio.run(_run()))

    def test_engineer_plan_repair_mode_returns_bounded_patch(self):
        from engineer.agent import EngineerAgent

        plan = PlanGraph.from_dict({
            "nodes": [
                {"id": "a", "type": "tool", "tool": "x", "depends_on": []},
                {"id": "b", "type": "tool", "tool": "x", "depends_on": []},
                {"id": "j", "type": "merge", "operation": "collect", "depends_on": ["a", "b"]},
                {"id": "f", "type": "rule", "operation": "final", "depends_on": ["j"]},
            ],
            "final_node": "f",
        })
        ctx = plan_repair_context(plan, "a", "bad tool args")
        eng = EngineerAgent.__new__(EngineerAgent)
        eng.name = "engineer"
        calls = []

        async def fake_llm(system_prompt, user_prompt):
            calls.append((system_prompt, user_prompt))
            return {"action": "patch", "description": "replace a",
                    "nodes": [{"id": "a", "type": "tool", "tool": "y", "depends_on": []}]}

        eng._heal_llm_json = fake_llm
        res = asyncio.run(eng._repair_plan_graph({
            "mode": "plan_repair", "task_id": "t1", "plan_context": ctx,
        }))
        self.assertEqual(res["status"], "success")
        patch = res["plan_patch"]
        self.assertEqual(patch["final_node"], "f")
        self.assertEqual(patch["nodes"][0]["id"], "a")
        self.assertEqual(len(calls), 1)
        # Runtime patch validation must accept this patch and reject touching b.
        new_plan, err = validate_and_apply_patch(plan, "a", patch)
        self.assertIsNotNone(new_plan, err)
        bad, err2 = validate_and_apply_patch(plan, "a", {
            "nodes": [{"id": "b", "type": "tool", "tool": "y", "depends_on": []}]
        })
        self.assertIsNone(bad)

    def test_engineer_plan_repair_routes_from_handle_heal(self):
        from engineer.agent import EngineerAgent
        eng = EngineerAgent.__new__(EngineerAgent)
        eng.name = "engineer"
        seen = []

        async def fake_repair(payload):
            seen.append(payload.get("mode"))
            return {"status": "success", "plan_patch": {"nodes": []}}

        eng._repair_plan_graph = fake_repair
        res = asyncio.run(eng.handle_heal({"mode": "plan_repair", "plan_context": {}}))
        self.assertEqual(res["status"], "success")
        self.assertEqual(seen, ["plan_repair"])

    def test_planner_guards_agents_and_tools(self):
        from shared.plan_graph import prompting

        class FakeTools:
            def get_agent_tools(self, name):
                return []

            def list_tools(self, name):
                return ["adder"]

            def get_tool(self, name):
                return SimpleNamespace(name=name)

            def get_tools_summary(self, name):
                return "- adder"

        agent = SimpleNamespace(name="creator", tools=FakeTools(), client=None, model=None)
        task = SimpleNamespace(task_id="t", root_task_id="t", parent_task_id="", instruction="add")

        async def fake_planner(agent_, task_, sys_p, usr_p):
            return {
                "nodes": [
                    {"id": "n1", "type": "subagent", "agent": "creator", "instruction": "x"},
                    {"id": "f", "type": "rule", "operation": "final", "depends_on": ["n1"]},
                ],
                "final_node": "f",
            }

        async def _run():
            with patch.dict(os.environ, {"SOLAR_PLAN_GRAPH_ENABLED": "1"}), \
                 patch.object(prompting, "_call_planner_json", side_effect=fake_planner):
                return await prompting.generate_local_plan(agent, task)

        self.assertIsNone(asyncio.run(_run()))

    def test_planner_json_path_accepts_plan_schema_not_decision_schema(self):
        from shared.plan_graph import prompting

        class Resp:
            class Choice:
                def __init__(self):
                    self.message = SimpleNamespace(
                        content='{"nodes":['
                                '{"id":"n1","type":"rule","operation":"text","args":{"text":"ok"},"depends_on":[]},'
                                '{"id":"f","type":"rule","operation":"final","depends_on":["n1"]}'
                                '],"final_node":"f"}',
                        tool_calls=None, reasoning_content="")
                    self.finish_reason = "stop"
                usage = None
            def __init__(self):
                self.choices = [self.Choice()]

        class FakeClient:
            class Chat:
                class Completions:
                    def create(self, **kwargs):
                        return Resp()
                completions = Completions()
            chat = Chat()

        class FakeTools:
            def get_agent_tools(self, name):
                return []
            def list_tools(self, name):
                return []
            def get_tools_summary(self, name):
                return ""

        agent = SimpleNamespace(name="creator", client=FakeClient(), model="fake", tools=FakeTools())
        task = SimpleNamespace(task_id="t", root_task_id="t", parent_task_id="",
                               instruction="do", isolated_memory=[], input_files=[])

        async def _run():
            with patch.dict(os.environ, {"SOLAR_PLAN_GRAPH_ENABLED": "1"}), \
                 patch.object(prompting, "templates_text", return_value=""):
                return await prompting.generate_local_plan(agent, task)

        plan = asyncio.run(_run())
        self.assertIsNotNone(plan)
        self.assertEqual(plan.final_node, "f")
        self.assertEqual(plan.nodes[0].operation, "text")

    def test_creator_execute_task_hook_uses_plan_and_falls_back(self):
        from creator.agent import CreatorAgent
        from shared.states.handlers.common import TaskStatus

        agent = CreatorAgent.__new__(CreatorAgent)
        agent.name = "creator"
        agent._get_task = lambda tid: task
        agent._update_task_status = lambda tid, st: setattr(task, "status", st)
        agent._emit_process = lambda *a, **k: None
        agent._state_hook_called = []
        task = SimpleNamespace(task_id="t1", status=TaskStatus.CREATED, iteration_count=0,
                               max_iterations=30, isolated_memory=[], user_id="u", instruction="x")

        async def fake_plan(agent_, task_):
            agent._state_hook_called.append(True)
            return {"status": "success", "message": "planned", "task_id": "t1"}

        async def _run():
            with patch("shared.plan_graph.integration.maybe_execute_local_plan", side_effect=fake_plan):
                return await agent._execute_task("t1")

        res = asyncio.run(_run())
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["message"], "planned")
        self.assertTrue(agent._state_hook_called)
        self.assertIsNone(getattr(task, "_plan_graph_attempted", None))

    def test_conductor_execute_task_hook_returns_plan_result(self):
        from conductor.agent import ConductorAgent
        from shared.states.handlers.common import TaskStatus

        cond = ConductorAgent.__new__(ConductorAgent)
        cond.name = "conductor"
        task = SimpleNamespace(task_id="root1", status=TaskStatus.CREATED, iteration_count=0,
                               max_iterations=20, isolated_memory=[], user_id="u",
                               instruction="x", state_path=[], awaiting_since=None)
        cond._get_task = lambda tid: task
        cond._update_task_status = lambda tid, st: setattr(task, "status", st)
        cond._cancel_auto_complete = lambda tid: None
        cond._emit_process = lambda *a, **k: None
        cond._log_activity = lambda *a, **k: None
        cond._pending_subtasks = {}
        # _wait_for_subtask_result may not be needed; no pending call on task

        async def fake_plan(conductor_, task_):
            return {"status": "success", "message": "root planned", "task_id": "root1"}

        async def _run():
            with patch("shared.plan_graph.integration.maybe_execute_conductor_plan", side_effect=fake_plan):
                return await cond._execute_task("root1")

        res = asyncio.run(_run())
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["message"], "root planned")


if __name__ == "__main__":
    unittest.main(verbosity=2)
