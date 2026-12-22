"""Light baselines for the plan-graph benchmark (Vanilla + standard ReAct)."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict

from benchmarks.plan_graph_eval.tools import EVAL_TOOLS, EVAL_TOOL_FUNCS


def _make_client():
    from dotenv import load_dotenv
    root = Path(__file__).resolve().parent.parent.parent
    for p in (root / ".env", root / "conductor" / ".env"):
        if p.exists():
            try:
                load_dotenv(p, override=False)
            except Exception:
                pass
    from conductor.llm_config import LLMConfig
    cfg = LLMConfig.from_env()
    from openai import OpenAI
    client = OpenAI(base_url=cfg.base_url, api_key=cfg.api_key or "ollama",
                    timeout=max(60, cfg.timeout), max_retries=1)
    return client, cfg


def _usage_of(resp) -> Dict[str, int]:
    try:
        u = resp.usage
        total = int(getattr(u, "total_tokens", 0) or 0)
        if not total:
            total = int(getattr(u, "prompt_tokens", 0) or 0) + int(getattr(u, "completion_tokens", 0) or 0)
        return {"total_tokens": total}
    except Exception:
        return {"total_tokens": 0}


def _schemas() -> list:
    return [t.to_schema() for t in EVAL_TOOLS]


def run_vanilla(instruction: str) -> Dict[str, Any]:
    client, cfg = _make_client()
    instr = instruction + ("\n/no_think" if "qwen3" in str(cfg.model).lower() and "/no_think" not in instruction else "")
    messages = [
        {"role": "system", "content": "你是一个通用助手。操作类任务若无法实际读写文件，请如实说明。"},
        {"role": "user", "content": instr},
    ]
    try:
        resp = client.chat.completions.create(model=cfg.model, messages=messages,
                                              temperature=0.0, max_tokens=800)
        text = (resp.choices[0].message.content or "").strip()
        return {"status": "success", "message": text, "usage": _usage_of(resp),
                "steps": 1, "llm_calls": 1, "tool_calls": 0}
    except Exception as e:
        return {"status": "error", "error": f"{type(e).__name__}: {e}",
                "usage": {"total_tokens": 0}, "steps": 0, "llm_calls": 0, "tool_calls": 0}


def run_react(instruction: str, max_steps: int = 20) -> Dict[str, Any]:
    client, cfg = _make_client()
    instr = instruction + ("\n/no_think" if "qwen3" in str(cfg.model).lower() and "/no_think" not in instruction else "")
    system = (
        "你是一个 ReAct 工具调用助手。必须通过提供的工具完成工作区文件读写、计算和延迟任务；"
        "只能使用提供的工具，不能伪造文件结果；工具返回错误时可重试或如实报告。"
        "完成任务后给出最终回答，包含任务要求的确认词/结果。"
    )
    messages = [{"role": "system", "content": system}, {"role": "user", "content": instr}]
    schemas = _schemas()
    total_tokens = 0
    steps = 0
    llm_calls = 0
    tool_calls_count = 0
    final_text = ""
    last_obs = ""
    for _ in range(max_steps):
        steps += 1
        try:
            resp = client.chat.completions.create(
                model=cfg.model, messages=messages, tools=schemas, tool_choice="auto",
                temperature=0.0, max_tokens=900,
            )
        except Exception as e:
            return {"status": "error", "error": f"{type(e).__name__}: {e}",
                    "usage": {"total_tokens": total_tokens}, "steps": steps,
                    "llm_calls": llm_calls, "tool_calls": tool_calls_count,
                    "message": final_text or last_obs}
        llm_calls += 1
        total_tokens += int(_usage_of(resp).get("total_tokens", 0) or 0)
        msg = resp.choices[0].message
        content = (msg.content or "").strip()
        tool_calls = getattr(msg, "tool_calls", None) or []
        if tool_calls:
            assistant_msg: Dict[str, Any] = {"role": "assistant", "content": content or None, "tool_calls": []}
            for tc in tool_calls:
                fn = tc.function
                assistant_msg["tool_calls"].append({
                    "id": tc.id, "type": "function",
                    "function": {"name": fn.name, "arguments": fn.arguments or "{}"},
                })
            messages.append(assistant_msg)
            for tc in tool_calls:
                name = tc.function.name
                tool_calls_count += 1
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except Exception:
                    args = {}
                if not isinstance(args, dict):
                    args = {}
                func = EVAL_TOOL_FUNCS.get(name)
                if func is None:
                    obs = f"ERROR: tool not available: {name}"
                else:
                    try:
                        obs = str(func(**args))[:1800]
                    except Exception as e:
                        obs = f"ERROR: tool execution failed: {e}"
                last_obs = obs
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": obs})
            continue
        final_text = content or last_obs
        break
    return {"status": "success", "message": final_text,
            "usage": {"total_tokens": total_tokens}, "steps": steps,
            "llm_calls": llm_calls, "tool_calls": tool_calls_count}
