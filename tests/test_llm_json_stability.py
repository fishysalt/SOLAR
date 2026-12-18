"""LLM JSON 决策解析/重试稳定性测试（覆盖所有 Agent 的决策解析）。"""

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["SOLAR_DISABLE_REDIS"] = "1"
os.environ["SOLAR_JUDGE_AUTO_RESTART"] = "0"
os.environ["LANGFUSE_TRACING_ENABLED"] = "false"
os.environ["SOLAR_DISABLE_MCP_BROKER"] = "1"

from shared.llm_json import (
    extract_json_dict, normalize_decision, parse_decision_payload,
    call_json_with_retries, redact_sensitive,
)


class LLMJsonStabilityTest(unittest.TestCase):
    def test_extract_variants(self):
        self.assertEqual(extract_json_dict('```json\n{"state":"reply","data":{"content":"hi"}}\n```')["state"], "reply")
        self.assertEqual(extract_json_dict('好的，结果如下：\n{"state":"call_tool","data":{"tool_name":"t"}}\n祝顺利')["state"], "call_tool")
        self.assertEqual(extract_json_dict('<think>先想一下</think>{"state":"reply","data":{"content":"ok"}}')["state"], "reply")
        self.assertEqual(extract_json_dict('{"state":"reply","data":{"content":"ok",},}')["state"], "reply")
        self.assertEqual(extract_json_dict("{'state': 'reply', 'data': {'content': 'single'}}")["state"], "reply")
        multi = '示例 {"state":"reply","data":{"content":"旧"}}\n最终 {"state":"call_tool","data":{"tool_name":"t","args":{}}}'
        self.assertEqual(extract_json_dict(multi)["state"], "call_tool")
        self.assertIsNone(extract_json_dict("完全没有 JSON"))

    def test_normalize_and_payload_fallbacks(self):
        self.assertEqual(normalize_decision({"action": "call_tool", "tool_name": "x", "args": {"a": 1}})["state"], "call_tool")
        self.assertEqual(normalize_decision({"tool_name": "x"})["data"]["tool_name"], "x")
        self.assertEqual(normalize_decision({"agent_name": "scavenger", "instruction": "搜"})["state"], "call_agent")
        self.assertEqual(normalize_decision({"content": "完成"})["data"]["content"], "完成")
        self.assertEqual(normalize_decision({"state_id": "reply", "data": {"content": "ok"}})["state"], "reply")
        # content 失败 → reasoning_content 中的 JSON 兜底
        dec = parse_decision_payload("这里不是JSON", '{"state":"reply","data":{"content":"from reasoning"}}')
        self.assertEqual(dec["data"]["content"], "from reasoning")
        # tool_calls 兜底
        tc = [SimpleNamespace(function=SimpleNamespace(name="my_tool", arguments='{"q":1}'))]
        dec2 = parse_decision_payload("", "", tc)
        self.assertEqual(dec2["state"], "call_tool")
        self.assertEqual(dec2["data"]["tool_name"], "my_tool")
        self.assertEqual(dec2["data"]["args"], {"q": 1})
        self.assertEqual(normalize_decision({"state": "call_tool", "tool": "t", "arguments": {"a": 1}})["data"]["tool_name"], "t")

    def test_incomplete_tool_decision_triggers_retry(self):
        calls = []

        async def call_fn(sys_p, usr_p, tokens):
            calls.append(tokens)
            if len(calls) == 1:
                return {"content": '{"state":"call_tool","reasoning":"忘了写工具","data":{}}', "reasoning": "", "finish_reason": "stop", "tool_calls": None}
            return {"content": '{"state":"call_tool","data":{"tool_name":"real_tool","args":{"x":1}}}', "reasoning": "", "finish_reason": "stop", "tool_calls": None}

        obj, meta = asyncio.run(call_json_with_retries(call_fn, "s", "u", agent_name="engineer", max_attempts=3))
        self.assertEqual(obj["data"]["tool_name"], "real_tool")
        self.assertEqual(meta["attempts"], 2)
        self.assertEqual(len(calls), 2)

    def test_retry_repairs_markdown_and_prose(self):
        calls = []
        answers = [
            {"content": "我先分析一下……\n```json\n{\"state\":\"reply\",\"data\":{\"content\":\"ok\"}}\n```",
             "reasoning": "", "finish_reason": "stop", "tool_calls": None},
        ]

        async def call_fn(sys_p, usr_p, tokens):
            calls.append((sys_p, usr_p, tokens))
            return answers[len(calls) - 1]

        obj, meta = asyncio.run(call_json_with_retries(call_fn, "sys", "user", agent_name="test"))
        self.assertEqual(obj["state"], "reply")
        self.assertEqual(meta["attempts"], 1)
        self.assertEqual(len(calls), 1)

    def test_retry_after_truly_invalid_output_then_compact_fallback(self):
        calls = []

        async def call_fn(sys_p, usr_p, tokens):
            calls.append((sys_p, usr_p, tokens))
            if len(calls) == 1:
                return {"content": "不是 JSON sk-secret123456789012345", "reasoning": "", "finish_reason": "length", "tool_calls": None}
            if len(calls) == 2:
                return {"content": "{'bad': ", "reasoning": "still bad", "finish_reason": "stop", "tool_calls": None}
            # 第三次由 compact_prompt 兜底
            return {"content": '{"state":"call_tool","data":{"tool_name":"t","args":{"x":1}}}', "reasoning": "", "finish_reason": "stop", "tool_calls": None}

        def compact():
            return "compact-system", "compact-user"

        logs = []
        obj, meta = asyncio.run(call_json_with_retries(
            call_fn, "sys", "user", agent_name="engineer",
            max_attempts=3, max_tokens=2048, compact_prompt=compact,
            log_fn=logs.append,
        ))
        self.assertEqual(obj["state"], "call_tool")
        self.assertEqual(meta["attempts"], 3)
        self.assertEqual(len(calls), 3)
        self.assertGreaterEqual(calls[1][2], 4096)
        self.assertEqual(calls[2][0], "compact-system")
        self.assertEqual(calls[2][1], "compact-user")
        # 第一次修复提示包含截断提示，且日志/元数据不泄漏密钥
        self.assertIn("截断", calls[1][0])
        self.assertNotIn("sk-secret123456789012345", "\n".join(logs))

        async def api_error_then_ok(sys_p, usr_p, tokens):
            if len(calls) < 4:
                calls.append((sys_p, usr_p, tokens))
                raise RuntimeError("temporary 503")
            return {"content": '{"state":"reply","data":{"content":"ok"}}', "reasoning": "", "finish_reason": "stop", "tool_calls": None}
        calls.clear()
        obj2, meta2 = asyncio.run(call_json_with_retries(api_error_then_ok, "s", "u", agent_name="t", max_attempts=2))
        self.assertIsNone(obj2)
        self.assertEqual(meta2["attempts"], 2)

    def test_engineer_decision_retries_integration(self):
        from engineer.agent import EngineerAgent
        eng = EngineerAgent.__new__(EngineerAgent)
        eng.name = "engineer"
        eng.model = "fake"
        eng._current_heal_task = None
        eng.tools = SimpleNamespace(list_tools=lambda: ["t"], get_tools_summary=lambda: "- t: 测试工具")
        eng.states = SimpleNamespace(get_agent_state_list=lambda *a: [
            SimpleNamespace(state_id="call_tool", description="调用工具"),
            SimpleNamespace(state_id="fail", description="失败"),
        ])
        responses = [
            {"content": "我先思考一下，不输出JSON", "reasoning": "", "finish_reason": "stop", "tool_calls": None},
            {"content": '{"state":"call_tool","data":{"tool_name":"t","args":{"a":1}}}', "reasoning": "", "finish_reason": "stop", "tool_calls": None},
        ]

        async def fake_payload(sys_p, usr_p, max_tokens=4096, task=None):
            return responses.pop(0)

        eng._call_llm_payload = fake_payload
        task = SimpleNamespace(isolated_memory=[{"role": "user", "content": "做点事"}], heal_context=None, level=1, _forced_state=None)
        with patch("shared.evolution.guards.collect_prompt_guard_hint", return_value=""):
            dec = asyncio.run(eng._decide_next_state(task))
        self.assertEqual(dec["state"], "call_tool")
        self.assertEqual(dec["data"]["tool_name"], "t")
        self.assertEqual(responses, [])

    def test_creator_scavenger_conductor_decision_parse_helpers(self):
        from creator.agent import CreatorAgent
        from scavenger.agent import ScavengerAgent
        # _parse_json 仍返回原始业务 JSON，不被 normalize 误伤
        for cls in (CreatorAgent, ScavengerAgent):
            obj = cls.__new__(cls)
            self.assertEqual(obj._parse_json('{"task_summary": {"summary": "x"}}')["task_summary"]["summary"], "x")
            self.assertEqual(obj._parse_json('前言 {"state":"reply","data":{"content":"ok"}} 后语')["state"], "reply")

        from conductor.agent import ConductorAgent
        cond = ConductorAgent.__new__(ConductorAgent)
        cond.name = "conductor"
        cond.model = "fake"
        cond.tools = SimpleNamespace(get_tools_summary=lambda: "- t: 工具")
        cond.states = SimpleNamespace(get_agent_state_list=lambda *a: [
            SimpleNamespace(state_id="call_agent", description="调用子 Agent"),
            SimpleNamespace(state_id="reply", description="回复"),
        ])
        cond.registry = SimpleNamespace(get_subagent_prompt_summary=lambda: "- creator / scavenger / engineer")
        responses = [
            {"content": "不是JSON", "reasoning": "", "finish_reason": "stop", "tool_calls": None},
            {"content": '{"state":"call_agent","data":{"agent_name":"scavenger","instruction":"搜索"}}',
             "reasoning": "", "finish_reason": "stop", "tool_calls": None},
        ]

        async def fake_payload(sys_p, usr_p, task=None, max_tokens=4096):
            return responses.pop(0)
        cond._call_llm_payload_async = fake_payload
        task = SimpleNamespace(isolated_memory=[{"role": "user", "content": "搜一下"}], level=1)
        with patch("shared.evolution.guards.collect_prompt_guard_hint", return_value=""):
            dec = asyncio.run(cond._decide_next_state(task))
        self.assertEqual(dec["state"], "call_agent")
        self.assertEqual(dec["data"]["agent_name"], "scavenger")

    def test_creator_and_scavenger_decision_retry(self):
        from creator.agent import CreatorAgent
        from scavenger.agent import ScavengerAgent
        for cls in (CreatorAgent, ScavengerAgent):
            with self.subTest(cls=cls.__name__):
                agent = cls.__new__(cls)
                agent.name = cls.__name__.replace("Agent", "").lower()
                agent.model = "fake-model"
                agent.temperature = 0.3
                agent.tools = SimpleNamespace(get_tools_summary=lambda *a: "- t: 测试工具")
                agent.states = SimpleNamespace(
                    refresh_agent_states=lambda *a: 0,
                    get_agent_state_list=lambda *a: [
                        SimpleNamespace(state_id="call_tool", description="调用工具"),
                        SimpleNamespace(state_id="reply", description="回复"),
                    ],
                )
                calls = []

                def fake_create(model=None, messages=None, temperature=0.3, max_tokens=0):
                    calls.append(max_tokens)
                    if len(calls) == 1:
                        content = "这次输出不是 JSON"
                    else:
                        content = '{"state":"reply","data":{"content":"完成"}}'
                    msg = SimpleNamespace(content=content, reasoning_content="", tool_calls=None)
                    return SimpleNamespace(
                        choices=[SimpleNamespace(message=msg, finish_reason="stop")],
                        usage=None,
                    )

                agent.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))
                task = SimpleNamespace(isolated_memory=[{"role": "user", "content": "做事"}], level=1)
                with patch("shared.evolution.guards.collect_prompt_guard_hint", return_value=""):
                    dec = asyncio.run(agent._decide_next_state(task))
                self.assertEqual(dec["state"], "reply")
                self.assertEqual(dec["data"]["content"], "完成")
                self.assertEqual(len(calls), 2)
                self.assertGreaterEqual(calls[1], 4096)

    def test_judge_llm_json_retries(self):
        from shared.judge import states as judge_states
        calls = []

        async def fake_call(system_prompt, user_prompt, max_tokens=1800):
            calls.append(max_tokens)
            if len(calls) == 1:
                return "输出格式错误"
            return '{"assessment":"ok","findings":[],"inspected_targets":["scores"],"need_change":false}'

        agent = SimpleNamespace(call_llm_text=fake_call)
        res = asyncio.run(judge_states._llm_json(agent, "sys", "user"))
        self.assertEqual(res["assessment"], "ok")
        self.assertEqual(len(calls), 2)
        self.assertGreaterEqual(calls[1], 3000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
