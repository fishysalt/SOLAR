"""严格的确定性错误预匹配（宁可放过，不可错杀）。

只在错误信息具有明确、单一且高置信的模式时命中；任何冲突或模糊都返回未命中，
交给 Engineer 状态机中 LLM 决策。此层只为节省 LLM 调用，不承担最终判断。
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional

from .constants import (
    ERROR_CAPABILITY,
    ERROR_CODE,
    ERROR_CONFIG,
    ERROR_TRANSIENT,
)

_TRANSIENT_PATTERNS = [
    r"请求超时",
    r"连接超时",
    r"timed?\s*out",
    r"timeout",
    r"\b429\b",
    r"too many requests",
    r"rate[_\s-]?limit",
    r"限流",
    r"connection\s+refused",
    r"connection\s+reset",
    r"无法连接",
    r"连接失败",
    r"暂时不可用",
    r"temporarily\s+unavailable",
    r"service\s+unavailable",
    r"\b502\b",
    r"\b503\b",
    r"\b504\b",
    r"bad\s+gateway",
    r"gateway\s+timeout",
]

_CONFIG_PATTERNS = [
    r"(?:缺少|缺失|未找到|不存在|未设置|未配置|无效|invalid|missing|not\s+found)[^\n]{0,18}(?:配置|config|环境变量|environment\s+variable|env\s+var|mcp\s*(?:配置|config|server))",
    r"(?:配置|config|环境变量|environment\s+variable|env\s+var)[^\n]{0,24}(?:缺失|missing|not\s+found|不存在|未设置|未配置|为空)",
    r"FileNotFoundError[^\n]{0,120}(?:config\.ya?ml|config\.json|\.env\b)",
    r"MCP[^\n]{0,30}(?:未配置|配置错误|not\s+configured|配置缺失)",
]

_TOOL_MISSING_PATTERNS = [
    r"(?:工具不存在|未知工具)[:：]?\s*[`'\"]?([A-Za-z_][A-Za-z0-9_\-]*)",
    r"unknown\s+tool[:：]?\s*[`'\"]?([A-Za-z_][A-Za-z0-9_\-]*)",
    r"tool\s+[`'\"]?([A-Za-z_][A-Za-z0-9_\-]*)['\"]?\s+not\s+found",
    r"tool_not_found[:：]?\s*[`'\"]?([A-Za-z_][A-Za-z0-9_\-]*)",
]

_FRAMEWORK_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:conductor|creator|scavenger|engineer|shared|evolution|tests)[/\\][^\s\"']+\.py",
    re.I,
)
_GENERATED_TOOL_RE = re.compile(r"shared[/\\]tools[/\\]generated[/\\]", re.I)


def _match_any(patterns, text: str) -> bool:
    return any(re.search(p, text, re.I | re.S) for p in patterns)


def extract_missing_tool(error_text: str) -> Optional[str]:
    for p in _TOOL_MISSING_PATTERNS:
        m = re.search(p, error_text, re.I)
        if m:
            return m.group(1)
    return None


def classify_error(error_text: str, context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """返回 {matched, error_type, rule, reason}。只在恰好一个高置信类型命中时 matched=True。"""
    text = str(error_text or "")
    if context:
        # 仅补充工具错误消息等，不拼接无关的历史文本以免误杀
        extra = []
        for ev in (context.get("tool_events") or [])[-3:]:
            if isinstance(ev, dict) and (ev.get("success") is False or ev.get("error")):
                extra.append(str(ev.get("error") or ""))
        if extra:
            text = text + "\n" + "\n".join(extra)
    if not text.strip():
        return {"matched": False, "error_type": None, "rule": None, "reason": "empty error"}

    candidates = {}

    if extract_missing_tool(text):
        candidates[ERROR_CAPABILITY] = "tool_missing"

    # 代码缺陷：严格要求框架栈 traceback / pytest 失败，并排除 generated 工具自身错误
    has_pytest = bool(re.search(r"(?m)^(?:FAILED|ERROR)\s+tests[/\\]test_|\bpytest\b|Ran\s+\d+\s+tests?", text))
    has_traceback = "Traceback (most recent call last)" in text
    has_framework_path = bool(_FRAMEWORK_PATH_RE.search(text))
    if (has_pytest or has_traceback) and has_framework_path and not _GENERATED_TOOL_RE.search(text):
        candidates[ERROR_CODE] = "framework_stack_or_pytest"

    if _match_any(_CONFIG_PATTERNS, text):
        candidates[ERROR_CONFIG] = "explicit_config_env_missing"

    if _match_any(_TRANSIENT_PATTERNS, text):
        candidates[ERROR_TRANSIENT] = "explicit_transient_signal"

    # 宁可放过不可错杀：候选冲突或无候选均不判定
    if len(candidates) != 1:
        return {
            "matched": False,
            "error_type": None,
            "rule": None,
            "reason": "no_match" if not candidates else f"conflict:{sorted(candidates)}",
        }
    error_type, rule = next(iter(candidates.items()))
    return {
        "matched": True,
        "error_type": error_type,
        "rule": rule,
        "reason": f"strict deterministic match: {rule}",
    }
