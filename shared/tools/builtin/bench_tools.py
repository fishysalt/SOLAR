"""确定性内置工具：用于自进化量化评测与日常基础能力。"""

from __future__ import annotations

import ast
import operator
import re

from ..models import ToolInfo, ToolType


_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def _eval_node(node):
    if isinstance(node, ast.Expression):
        return _eval_node(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        return _BIN_OPS[type(node.op)](_eval_node(node.left), _eval_node(node.right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _UNARY_OPS[type(node.op)](_eval_node(node.operand))
    raise ValueError("unsupported expression")


def calculator(expression: str) -> str:
    """安全计算四则运算、乘方与括号表达式。"""
    try:
        tree = ast.parse(str(expression).strip(), mode="eval")
        value = _eval_node(tree)
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return str(value)
    except Exception as e:
        return f"计算失败: {e}"


def text_stats(text: str) -> str:
    """返回字符数、词数、行数，纯确定性。"""
    s = str(text)
    words = [w for w in re.split(r"\s+", s.strip()) if w]
    return f"chars={len(s)}, words={len(words)}, lines={len(s.splitlines()) or 1}"


def sorted_words(text: str) -> str:
    """把文本按空白切词、去重并按字典序排序，用空格连接。"""
    words = sorted({w.strip(".,;:!?\"'()[]{}").lower() for w in str(text).split() if w.strip(".,;:!?\"'()[]{}")})
    return " ".join(words)


def text_transform(text: str, mode: str) -> str:
    """确定性文本变换：upper / lower / reverse / strip。"""
    s = str(text)
    if mode == "upper":
        return s.upper()
    if mode == "lower":
        return s.lower()
    if mode == "reverse":
        return s[::-1]
    if mode == "strip":
        return s.strip()
    return f"不支持的 mode: {mode}"


CALCULATOR_TOOL = ToolInfo(
    name="calculator",
    description="安全计算数学表达式，返回结果字符串。参数 expression 为算式。",
    parameters={
        "type": "object",
        "properties": {"expression": {"type": "string", "description": "数学表达式，如 12*(3+4)"}},
        "required": ["expression"],
    },
    tool_type=ToolType.BUILTIN,
    estimated_wait_time=0.02,
    func=calculator,
    is_async=False,
)

TEXT_STATS_TOOL = ToolInfo(
    name="text_stats",
    description="统计文本的字符数、词数、行数。参数 text 为待统计文本。",
    parameters={
        "type": "object",
        "properties": {"text": {"type": "string", "description": "待统计文本"}},
        "required": ["text"],
    },
    tool_type=ToolType.BUILTIN,
    estimated_wait_time=0.02,
    func=text_stats,
    is_async=False,
)

SORTED_WORDS_TOOL = ToolInfo(
    name="sorted_words",
    description="把文本切词、去重并按字典序排序返回。参数 text 为输入文本。",
    parameters={
        "type": "object",
        "properties": {"text": {"type": "string", "description": "输入文本"}},
        "required": ["text"],
    },
    tool_type=ToolType.BUILTIN,
    estimated_wait_time=0.02,
    func=sorted_words,
    is_async=False,
)

TEXT_TRANSFORM_TOOL = ToolInfo(
    name="text_transform",
    description="文本变换工具，mode 可选 upper/lower/reverse/strip。",
    parameters={
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "输入文本"},
            "mode": {"type": "string", "description": "变换模式: upper/lower/reverse/strip"},
        },
        "required": ["text", "mode"],
    },
    tool_type=ToolType.BUILTIN,
    estimated_wait_time=0.02,
    func=text_transform,
    is_async=False,
)

BENCH_TOOLS = [
    CALCULATOR_TOOL,
    TEXT_STATS_TOOL,
    SORTED_WORDS_TOOL,
    TEXT_TRANSFORM_TOOL,
]

DEFAULT_AGENT_TOOL_NAMES = {
    "creator": ["calculator", "text_stats", "sorted_words", "text_transform"],
    "scavenger": ["calculator", "text_stats", "sorted_words", "text_transform"],
    "analyst": ["calculator", "text_stats", "sorted_words", "text_transform"],
}
