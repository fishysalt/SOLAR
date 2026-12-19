"""Phase 1 轻量对照基线：Vanilla（无工具/无 ReAct）与普通单 Agent ReAct。

仅使用本地初始 4 个确定性工具，不写入经验、不自愈、无多 Agent 编排；
用于和 SOLAR baseline/evolve 臂在同一任务集/判分器下对照。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Tuple

from shared.tools.builtin.bench_tools import (
    BENCH_TOOLS,
    calculator,
    sorted_words,
    text_stats,
    text_transform,
)
from shared.llm_json import extract_json_dict

_TOOL_FUNCS = {
    "calculator": calculator,
    "text_stats": text_stats,
    "sorted_words": sorted_words,
    "text_transform": text_transform,
}

_TOOL_DOC = "\n".join(
    f"- {t.name}({', '.join((t.parameters or {}).get('properties', {}).keys())}): {t.description}"
    for t in BENCH_TOOLS
)


def _make_client():
    from dotenv import load_dotenv
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    for p in (root / ".env", root / "conductor" / ".env", root / "creator" / ".env",
              root / "scavenger" / ".env", root / "engineer" / ".env"):
        try:
            if p.exists():
                load_dotenv(p, override=False)
        except Exception:
            pass
    from conductor.llm_config import LLMConfig
    cfg = LLMConfig.from_env()
    if not cfg.api_key:
        raise RuntimeError("缺少 DeepSeek API key（DEEPSEEK_API_KEY）")
    from openai import OpenAI
    client = OpenAI(base_url=cfg.base_url, api_key=cfg.api_key, timeout=max(30, cfg.timeout), max_retries=1)
    return client, cfg


def _usage_of(resp) -> Dict[str, int]:
    try:
        u = resp.usage
        if u is None:
            return {"total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0}
        return {
            "prompt_tokens": int(getattr(u, "prompt_tokens", 0) or 0),
            "completion_tokens": int(getattr(u, "completion_tokens", 0) or 0),
            "total_tokens": int(getattr(u, "total_tokens", 0) or 0),
        }
    except Exception:
        return {"total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0}


def run_vanilla(instruction: str) -> Dict[str, Any]:
    """普通 LLM 直接回答：无 ReAct、无工具、无自进化。"""
    client, cfg = _make_client()
    messages = [
        {"role": "system", "content": "你是一个通用助手。请直接完成用户任务，只输出最终答案，不要解释过程。"},
        {"role": "user", "content": instruction},
    ]
    try:
        resp = client.chat.completions.create(
            model=cfg.model, messages=messages, temperature=0.0, max_tokens=800,
        )
        text = (resp.choices[0].message.content or "").strip()
        return {"status": "success", "message": text, "usage": _usage_of(resp), "steps": 0}
    except Exception as e:
        return {"status": "error", "error": f"{type(e).__name__}: {e}", "usage": {"total_tokens": 0}, "steps": 0}


def run_react(instruction: str, max_steps: int = 6) -> Dict[str, Any]:
    """普通单 Agent ReAct：只有初始 4 个本地工具，不保存经验、不自愈。"""
    client, cfg = _make_client()
    total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    system = (
        "你是一个单 Agent ReAct 助手。可用工具如下（只能使用这些工具，不能读写工作区文件）：\n"
        f"{_TOOL_DOC}\n\n"
        "每次只返回严格 JSON：\n"
        '调用工具: {"thought":"简短思考","action":"call_tool","tool":"工具名","args":{...}}\n'
        '最终回答: {"thought":"简短思考","action":"final","answer":"最终答案"}\n'
        "不要输出 JSON 以外的内容。"
    )
    messages = [{"role": "system", "content": system}, {"role": "user", "content": instruction}]
    final_answer = ""
    steps = 0
    for step in range(max_steps):
        steps += 1
        try:
            resp = client.chat.completions.create(
                model=cfg.model, messages=messages, temperature=0.0, max_tokens=1200,
            )
        except Exception as e:
            return {"status": "error", "error": f"{type(e).__name__}: {e}", "usage": total, "steps": steps}
        u = _usage_of(resp)
        for k in total:
            total[k] += int(u.get(k, 0) or 0)
        raw = (resp.choices[0].message.content or "").strip()
        obj = extract_json_dict(raw)
        if not isinstance(obj, dict):
            # 无法解析为 JSON 时，把文本当最终回答结束（避免额外重试烧 token）
            final_answer = raw
            break
        action = str(obj.get("action") or "").lower()
        if action in ("final", "answer", "finish") or ("answer" in obj and "tool" not in obj):
            final_answer = str(obj.get("answer") or obj.get("content") or raw)
            break
        tool_name = str(obj.get("tool") or obj.get("tool_name") or obj.get("name") or "").strip()
        args = obj.get("args") or obj.get("arguments") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                args = {}
        if not isinstance(args, dict):
            args = {}
        func = _TOOL_FUNCS.get(tool_name)
        if func is None:
            observation = f"❌ 工具不存在: {tool_name}"
        else:
            try:
                observation = str(func(**args))[:1500]
            except Exception as e:
                observation = f"❌ 工具执行失败: {e}"
        messages.append({"role": "assistant", "content": raw})
        messages.append({"role": "user", "content": f"工具 {tool_name} 返回：{observation}\n请继续返回 JSON。"})
        final_answer = observation
    return {"status": "success", "message": final_answer, "usage": total, "steps": steps}
