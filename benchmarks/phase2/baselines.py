"""Phase 2 对照臂：Vanilla（无工具）与标准单 Agent ReAct（原生 tool calling）。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

from benchmarks.phase2.tools import PHASE2_TOOLS, PHASE2_TOOL_FUNCS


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
        return {
            "prompt_tokens": int(getattr(u, "prompt_tokens", 0) or 0),
            "completion_tokens": int(getattr(u, "completion_tokens", 0) or 0),
            "total_tokens": int(getattr(u, "total_tokens", 0) or 0),
        }
    except Exception:
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def _tool_schemas() -> list:
    return [
        {"type": "function", "function": {
            "name": t.name,
            "description": t.description,
            "parameters": t.parameters,
        }}
        for t in PHASE2_TOOLS
    ]


def run_vanilla(instruction: str) -> Dict[str, Any]:
    """无工具、无 ReAct，直接回答；文件类任务无法实际读写。"""
    client, cfg = _make_client()
    instr = instruction + ("\n/no_think" if "qwen3" in str(cfg.model).lower() and "/no_think" not in instruction else "")
    messages = [
        {"role": "system", "content": "你是一个通用助手。请直接完成用户任务，只输出最终答案。若无法实际读写文件，请如实说明。"},
        {"role": "user", "content": instr},
    ]
    try:
        resp = client.chat.completions.create(
            model=cfg.model, messages=messages, temperature=0.0, max_tokens=600)
        text = (resp.choices[0].message.content or "").strip()
        return {"status": "success", "message": text, "usage": _usage_of(resp), "steps": 0}
    except Exception as e:
        return {"status": "error", "error": f"{type(e).__name__}: {e}",
                "usage": {"total_tokens": 0}, "steps": 0}


def run_react(instruction: str, max_steps: int = 18) -> Dict[str, Any]:
    """标准单 Agent ReAct：与 SOLAR 相同的初始工具集，原生 function calling，不保存经验、不自愈。"""
    client, cfg = _make_client()
    instr = instruction + ("\n/no_think" if "qwen3" in str(cfg.model).lower() and "/no_think" not in instruction else "")
    total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    system = (
        "你是一个 ReAct 工具调用助手。你必须通过提供的工具完成工作区文件读写和计算任务。"
        "只能使用已提供的工具，不能伪造文件结果；如果工具返回错误，可以根据错误决定重试或如实报告。"
        "完成文件写入等操作后，请给出最终回答（包含任务要求的确认词/结果）。"
    )
    messages: list = [{"role": "system", "content": system}, {"role": "user", "content": instr}]
    schemas = _tool_schemas()
    final_text = ""
    steps = 0
    last_obs = ""
    for step in range(max_steps):
        steps += 1
        try:
            resp = client.chat.completions.create(
                model=cfg.model, messages=messages, tools=schemas, tool_choice="auto",
                temperature=0.0, max_tokens=700)
        except Exception as e:
            return {"status": "error", "error": f"{type(e).__name__}: {e}",
                    "usage": total, "steps": steps, "message": final_text or last_obs}
        u = _usage_of(resp)
        for k in total:
            total[k] += int(u.get(k, 0) or 0)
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
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except Exception:
                    args = {}
                if not isinstance(args, dict):
                    args = {}
                func = PHASE2_TOOL_FUNCS.get(name)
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
    return {"status": "success", "message": final_text, "usage": total, "steps": steps}
