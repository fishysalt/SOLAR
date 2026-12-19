"""LLM JSON 决策解析与重试工具（全 Agent 共用，提高状态机稳定性）。

解决：
- 模型输出 markdown 代码块、前后解释文字、<think>、轻微 JSON 语法问题；
- 模型把内容放到 reasoning_content 或 tool_calls 中；
- 输出不完整/被截断/为空时自动带修复提示重试，并可用精简上下文做最后一次兜底；
- 失败时只记录脱敏后的诊断摘要，不把密钥写进日志。
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple


def redact_sensitive(text: Any) -> str:
    s = str(text or "")
    s = re.sub(r"sk-[A-Za-z0-9._\-]{10,}", "[REDACTED_KEY]", s)
    s = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]{8,}", r"\1[REDACTED]", s)
    s = re.sub(
        r"(?i)(SECRET_ID|SECRET_KEY|API_KEY|PASSWORD|ACCESS_TOKEN|TOKEN|密码)(\s*[=:]\s*)[^\s\"',;]+",
        r"\1\2[REDACTED]", s,
    )
    return s


def clip_text(text: Any, max_chars: int = 6000) -> str:
    s = str(text if text is not None else "")
    if max_chars <= 0 or len(s) <= max_chars:
        return s
    head = max_chars * 3 // 4
    tail = max(200, max_chars - head - 60)
    return s[:head] + f"\n...[已截断 {len(s) - head - tail} 字符]...\n" + s[-tail:]


def _clean_text(raw: Any) -> str:
    text = str(raw if raw is not None else "")
    if not text:
        return ""
    text = text.replace("\ufeff", "")
    # 去除 <think> 思考块（如模型把思考混入 content）
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S | re.I)
    text = re.sub(r"<thinking>.*?</thinking>", "", text, flags=re.S | re.I)
    text = text.strip()
    # 去除整体包裹的 markdown 代码块
    m = re.match(r"^```(?:json|JSON)?\s*(.*?)\s*```$", text, flags=re.S)
    if m:
        text = m.group(1).strip()
    return text


def _repair_json_text(text: str) -> str:
    s = text.strip()
    s = s.replace("\u201c", '"').replace("\u201d", '"').replace("\u2018", "'").replace("\u2019", "'")
    s = re.sub(r",\s*([}\]])", r"\1", s)  # 尾逗号
    s = re.sub(r"^\s*json\s*", "", s, flags=re.I)
    return s


def _try_load_dict(text: str) -> Optional[Dict[str, Any]]:
    if not text:
        return None
    candidates = [text]
    repaired = _repair_json_text(text)
    if repaired != text:
        candidates.append(repaired)
    for cand in candidates:
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
        # 单引号近似 JSON 的容错
        if cand.lstrip().startswith("{") and "'" in cand:
            try:
                obj = ast.literal_eval(cand)
                if isinstance(obj, dict):
                    return obj
            except Exception:
                pass
    return None


def _scan_dicts(text: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not text or "{" not in text:
        return out
    decoder = json.JSONDecoder()
    idx = 0
    n = len(text)
    while idx < n:
        start = text.find("{", idx)
        if start < 0:
            break
        try:
            obj, end = decoder.raw_decode(text, start)
            if isinstance(obj, dict):
                out.append(obj)
                idx = max(end, start + 1)
                continue
        except Exception:
            # 尝试修复后的片段
            snippet = text[start:]
            repaired = _repair_json_text(snippet)
            try:
                obj, end2 = decoder.raw_decode(repaired, 0)
                if isinstance(obj, dict):
                    out.append(obj)
                    idx = max(start + end2, start + 1)
                    continue
            except Exception:
                pass
        idx = start + 1
    return out


_DECISION_KEYS = ("state", "state_id", "action", "type", "tool_name", "agent_name", "content", "tool_plan",
                  "assessment", "actions", "code", "name")


def extract_json_dict(raw: Any) -> Optional[Dict[str, Any]]:
    if isinstance(raw, dict):
        return raw
    if raw is None:
        return None
    text = _clean_text(raw)
    if not text:
        return None
    # 1) 整体解析（含 fenced 提取）
    obj = _try_load_dict(text)
    if obj is not None:
        return obj
    # 2) 提取 fenced 代码块
    for m in re.finditer(r"```(?:json|JSON)?\s*(.*?)\s*```", text, flags=re.S):
        obj = _try_load_dict(m.group(1))
        if obj is not None:
            return obj
    # 3) 扫描文本中所有完整 JSON 对象，优先带决策/修复字段的对象
    dicts = _scan_dicts(text)
    if not dicts:
        return None
    for obj in reversed(dicts):
        if any(k in obj for k in _DECISION_KEYS):
            return obj
    return dicts[0]


def _norm_data(obj: Dict[str, Any], state: str) -> Dict[str, Any]:
    data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
    data = dict(data)
    if state == "call_tool":
        if not data.get("tool_name"):
            data["tool_name"] = (
                obj.get("tool_name") or obj.get("tool") or obj.get("name")
                or data.get("tool") or data.get("name")
            )
        if "args" not in data:
            for cand in (obj.get("args"), obj.get("arguments"), data.get("arguments")):
                if isinstance(cand, dict):
                    data["args"] = cand
                    break
            data.setdefault("args", {})
    elif state == "call_agent":
        if not data.get("agent_name"):
            data["agent_name"] = obj.get("agent_name") or obj.get("agent") or data.get("agent_name") or data.get("agent")
        if not data.get("instruction"):
            data["instruction"] = obj.get("instruction") or obj.get("task") or data.get("task")
    elif state in ("reply", "complete"):
        if "content" not in data and obj.get("content") is not None:
            data["content"] = obj.get("content")
        if "content" not in data and obj.get("message") is not None:
            data["content"] = obj.get("message")
    elif state == "fail":
        if not data.get("error"):
            data["error"] = obj.get("error") or obj.get("message")
    return data


def normalize_decision(obj: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(obj, dict):
        return None
    # 解包嵌套对象
    for wrapper in ("decision", "result", "output", "response"):
        nested = obj.get(wrapper)
        if isinstance(nested, dict) and not obj.get("state") and not obj.get("action"):
            obj = nested
            break
    state = obj.get("state") or obj.get("state_id") or obj.get("next_state")
    if state:
        state = str(state).strip()
        # 常见别名归一化
        alias = {
            "tool_call": "call_tool", "call_tools": "call_tool", "use_tool": "call_tool",
            "schedule": "call_agent", "call_subagent": "call_agent",
            "replay": "reply", "answer": "reply", "respond": "reply",
        }
        state = alias.get(state.lower(), state)
        data = _norm_data(obj, state)
        reasoning = str(obj.get("reasoning") or obj.get("reason") or "")
        return {"state": state, "reasoning": reasoning, "data": data}
    action = str(obj.get("action") or obj.get("type") or "").strip().lower()
    if action:
        if action in ("call_tool", "tool_call", "tool", "use_tool"):
            return normalize_decision({"state": "call_tool", **obj})
        if action in ("call_agent", "schedule", "call_subagent"):
            return normalize_decision({"state": "call_agent", **obj})
        if action in ("reply", "answer", "respond", "message"):
            return normalize_decision({"state": "reply", **obj})
        if action in ("fail", "error"):
            return normalize_decision({"state": "fail", **obj})
        if action in ("complete",):
            return normalize_decision({"state": "complete", **obj})
    if obj.get("tool_name") and not state:
        return normalize_decision({"state": "call_tool", **obj})
    if obj.get("agent_name") and (obj.get("instruction") or obj.get("task")):
        return normalize_decision({"state": "call_agent", **obj})
    if obj.get("content") is not None and not state:
        return normalize_decision({"state": "reply", **obj})
    return None


def _decision_from_tool_calls(tool_calls: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(tool_calls, (list, tuple)) or not tool_calls:
        return None
    first = tool_calls[0]
    try:
        fn = first.get("function") if isinstance(first, dict) else getattr(first, "function", None)
        if isinstance(fn, dict):
            name = fn.get("name")
            args_raw = fn.get("arguments")
        else:
            name = getattr(fn, "name", None)
            args_raw = getattr(fn, "arguments", None)
        if isinstance(args_raw, str):
            args = extract_json_dict(args_raw) or {}
        elif isinstance(args_raw, dict):
            args = args_raw
        else:
            args = {}
        if name:
            return {"state": "call_tool", "reasoning": "from tool_calls", "data": {"tool_name": name, "args": args}}
    except Exception:
        pass
    return None


def parse_decision_payload(
    content: Any = "",
    reasoning: Any = "",
    tool_calls: Any = None,
) -> Optional[Dict[str, Any]]:
    for raw in (content, reasoning):
        obj = extract_json_dict(raw)
        if obj is not None:
            decision = normalize_decision(obj)
            if decision is not None:
                return decision
    return _decision_from_tool_calls(tool_calls)


def is_usable_decision(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    state = str(obj.get("state") or "").strip()
    if not state:
        return False
    data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
    if state == "call_tool":
        return bool(data.get("tool_name"))
    if state == "call_agent":
        return bool(data.get("agent_name") and data.get("instruction"))
    return True


def _payload_from_result(result: Any) -> Dict[str, Any]:
    if isinstance(result, dict):
        return {
            "content": result.get("content") or "",
            "reasoning": result.get("reasoning") or result.get("reasoning_content") or "",
            "finish_reason": result.get("finish_reason") or "",
            "tool_calls": result.get("tool_calls"),
        }
    if isinstance(result, tuple) and result:
        return {"content": result[0] or "", "reasoning": "", "finish_reason": "", "tool_calls": None}
    return {"content": str(result or ""), "reasoning": "", "finish_reason": "", "tool_calls": None}


async def call_json_with_retries(
    call_fn: Callable[[str, str, int], Awaitable[Any]],
    system_prompt: str,
    user_prompt: str,
    *,
    agent_name: str = "agent",
    max_attempts: int = 3,
    max_tokens: int = 4096,
    normalize: bool = True,
    compact_prompt: Optional[Callable[[], Tuple[str, str]]] = None,
    log_fn: Optional[Callable[[str], None]] = None,
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    """调用 LLM 并确保得到合法 JSON dict；失败自动带修复提示重试 + 精简上下文兜底。"""
    max_attempts = max(1, int(max_attempts or 1))
    errors: List[str] = []
    last_raw = ""
    last_finish = ""
    last_reasoning = ""
    last_content = ""

    def _log(msg: str) -> None:
        try:
            if log_fn:
                log_fn(f"[{agent_name}] {redact_sensitive(msg)}")
        except Exception:
            pass

    for attempt in range(max_attempts):
        sys_p, usr_p = system_prompt, user_prompt
        # 推理模型（如 deepseek-v4-pro）会先消耗大量 reasoning tokens；
        # 预算过小会导致 content 为空（finish_reason=length），这里给足基础预算并在截断时翻倍重试。
        floor = int(os.getenv("SOLAR_JSON_MAX_TOKENS", "8192") or 8192)
        tokens = max(int(max_tokens), floor)
        if attempt == 0:
            pass
        elif attempt == 1:
            if last_finish == "length":
                tokens = max(tokens * 2, 16384)
            else:
                tokens = max(tokens, floor)
            hint = (
                "\n\n[系统格式纠正] 你上一次输出无法解析为严格 JSON。"
                "请只返回一个 JSON 对象，不要 markdown 代码块、不要解释文字、不要输出思考过程。"
            )
            if last_finish == "length":
                hint += " 上一次输出因长度限制被截断，请保持 JSON 简短并直接输出最终结果。"
            sys_p = system_prompt + hint
            snippet = redact_sensitive(str(last_raw or "")[:1200])
            if snippet:
                usr_p = user_prompt + (
                    "\n\n[上一次无法解析的输出片段（已脱敏，仅供参考）]\n"
                    + snippet
                    + "\n\n请重新输出完整、合法的单个 JSON 对象。"
                )
            else:
                usr_p = user_prompt + "\n\n请重新输出完整、合法的单个 JSON 对象，只输出JSON。"
        else:
            if last_finish == "length":
                tokens = max(tokens * 2, 16384)
            else:
                tokens = max(tokens, floor)
            if compact_prompt is not None:
                try:
                    sys_p, usr_p = compact_prompt()
                except Exception:
                    sys_p = system_prompt + "\n\n[仅输出JSON] 不要任何额外文字。"
                    usr_p = user_prompt + "\n\n只输出最终 JSON 对象。"
            else:
                sys_p = system_prompt + "\n\n[仅输出JSON] 必须只输出一个 JSON 对象；不要 markdown、解释或思考过程。"
                usr_p = user_prompt + "\n\n请直接输出最终 JSON 对象，不要输出思考过程。"
        try:
            raw_result = await call_fn(sys_p, usr_p, tokens)
        except Exception as e:
            msg = f"LLM 调用失败（第{attempt + 1}/{max_attempts}次）: {type(e).__name__}: {str(e)[:200]}"
            errors.append(msg)
            _log(msg)
            if attempt + 1 < max_attempts:
                await asyncio.sleep(0.5)
            continue

        payload = _payload_from_result(raw_result)
        content = payload["content"]
        reasoning = payload["reasoning"]
        finish = payload["finish_reason"]
        tool_calls = payload["tool_calls"]
        last_content, last_reasoning, last_finish = content, reasoning, finish
        last_raw = content or reasoning

        if normalize:
            obj = parse_decision_payload(content, reasoning, tool_calls)
            if obj is not None and not is_usable_decision(obj):
                obj = None
        else:
            obj = extract_json_dict(content)
            if obj is None:
                obj = extract_json_dict(reasoning)
            if obj is None:
                tc_obj = _decision_from_tool_calls(tool_calls)
                if tc_obj is not None:
                    obj = tc_obj if normalize else tc_obj.get("data")
        if isinstance(obj, dict) and obj:
            return obj, {
                "attempts": attempt + 1,
                "finish_reason": finish,
                "content_len": len(content),
                "reasoning_len": len(reasoning),
                "errors": errors,
            }

        diag = (
            f"LLM 输出 JSON 解析失败（第{attempt + 1}/{max_attempts}次, finish={finish or '?'}, "
            f"content_len={len(content)}, reasoning_len={len(reasoning)}）"
            f" 片段={redact_sensitive(str(last_raw or '')[:400])!r}"
        )
        errors.append(diag)
        _log(diag)

    return None, {
        "attempts": max_attempts,
        "finish_reason": last_finish,
        "content_len": len(last_content),
        "reasoning_len": len(last_reasoning),
        "errors": errors,
        "raw_snippet": redact_sensitive(str(last_raw or "")[:800]),
    }
