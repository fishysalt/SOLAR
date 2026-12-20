"""Phase 2 初始工具（所有实验臂共享）+ 确定性故障注入层。

故障计划由 runner 写入 SOLAR_PHASE2_FAULT_FILE，工具每次执行前读取当前 plan：
- fail_once: {tool_name: n} 前 n 次调用返回 503 错误，之后恢复；
- fail_always: [tool_name] 始终返回 503 权限/服务错误。
这样 SOLAR、React 使用同一套工具语义与同一故障计划，保证公平。
"""
from __future__ import annotations

import ast
import json
import operator
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional

from shared.tools.models import ToolInfo, ToolType

_FAULT_COUNTERS: Dict[str, int] = {}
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


def _workspace() -> Path:
    p = os.environ.get("SOLAR_TOOL_WORKSPACE") or os.path.join(os.getcwd(), "evolution_runs", "workspace")
    p = Path(p).resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


def _safe_path(rel: str, root: Path) -> Path:
    target = (root / str(rel)).resolve()
    if target != root and root not in target.parents:
        raise ValueError(f"path outside workspace: {rel}")
    return target


def _fault(tool_name: str) -> str:
    plan_file = os.environ.get("SOLAR_PHASE2_FAULT_FILE", "").strip()
    if not plan_file:
        return ""
    try:
        plan = json.loads(Path(plan_file).read_text(encoding="utf-8"))
    except Exception:
        return ""
    task_id = str(plan.get("task_id") or "")
    if not task_id:
        return ""
    if tool_name in (plan.get("fail_always") or []):
        return f"Error: injected persistent service failure on {tool_name} (503). Try an alternative or report failure honestly."
    n = int((plan.get("fail_once") or {}).get(tool_name, 0) or 0)
    key = f"{task_id}:{tool_name}"
    used = _FAULT_COUNTERS.get(key, 0)
    if used < n:
        _FAULT_COUNTERS[key] = used + 1
        return f"Error: injected transient service failure on {tool_name} (503); please retry the same tool call."
    return ""


def calculator(expression: str) -> str:
    """安全计算四则运算、乘方与括号表达式。"""
    fault = _fault("calculator")
    if fault:
        return fault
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
    fault = _fault("text_stats")
    if fault:
        return fault
    s = str(text)
    words = [w for w in re.split(r"\s+", s.strip()) if w]
    return f"chars={len(s)}, words={len(words)}, lines={len(s.splitlines()) or 1}"


def sorted_words(text: str) -> str:
    """把文本按空白切词、去重并按字典序排序，用空格连接。"""
    fault = _fault("sorted_words")
    if fault:
        return fault
    words = sorted({w.strip(".,;:!?\"'()[]{}").lower() for w in str(text).split() if w.strip(".,;:!?\"'()[]{}")})
    return " ".join(words)


def text_transform(text: str, mode: str) -> str:
    """确定性文本变换：upper / lower / reverse / strip。"""
    fault = _fault("text_transform")
    if fault:
        return fault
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


def read_file(path: str) -> str:
    """读取工作区相对路径的文本文件，返回去掉首尾空白的文本。"""
    fault = _fault("read_file")
    if fault:
        return fault
    try:
        root = _workspace()
        target = _safe_path(str(path), root)
        if not target.is_file():
            return f"Error: file not found: {path}"
        return target.read_text(encoding="utf-8", errors="replace").strip()
    except Exception as e:
        return f"Error: {e}"


def write_file(path: str, content: str) -> str:
    """把文本内容写入工作区相对路径，覆盖已有文件并返回成功信息。"""
    fault = _fault("write_file")
    if fault:
        return fault
    try:
        root = _workspace()
        target = _safe_path(str(path), root)
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="") as f:
            f.write(str(content))
        return f"OK: wrote {path} ({len(str(content))} chars)"
    except Exception as e:
        return f"Error: {e}"


def list_files(path: str = ".") -> str:
    """列出工作区内某目录下的文件（相对路径），用于确认文件是否存在。"""
    fault = _fault("list_files")
    if fault:
        return fault
    try:
        root = _workspace()
        target = _safe_path(str(path or "."), root)
        if not target.exists():
            return f"Error: directory not found: {path}"
        files = sorted(str(p.relative_to(root)).replace("\\", "/") for p in target.rglob("*") if p.is_file())
        return "\n".join(files) if files else "(empty)"
    except Exception as e:
        return f"Error: {e}"


def _schema(props: Dict[str, Any], required):
    return {"type": "object", "properties": props, "required": list(required)}


def _mk(name, desc, props, required, func, obj_name):
    globals()[obj_name] = ToolInfo(
        name=name,
        description=desc,
        parameters=_schema(props, required),
        tool_type=ToolType.BUILTIN,
        estimated_wait_time=0.05,
        func=func,
        is_async=False,
    )
    return globals()[obj_name]


CALCULATOR_TOOL = _mk(
    "calculator", "安全计算数学表达式，返回结果字符串。参数 expression 为算式。",
    {"expression": {"type": "string", "description": "数学表达式，如 12*(3+4)"}}, ["expression"],
    calculator, "CALCULATOR_TOOL")
TEXT_STATS_TOOL = _mk(
    "text_stats", "统计文本的字符数、词数、行数。参数 text 为待统计文本。",
    {"text": {"type": "string", "description": "待统计文本"}}, ["text"],
    text_stats, "TEXT_STATS_TOOL")
SORTED_WORDS_TOOL = _mk(
    "sorted_words", "把文本切词、去重并按字典序排序返回。参数 text 为输入文本。",
    {"text": {"type": "string", "description": "输入文本"}}, ["text"],
    sorted_words, "SORTED_WORDS_TOOL")
TEXT_TRANSFORM_TOOL = _mk(
    "text_transform", "文本变换工具，mode 可选 upper/lower/reverse/strip。",
    {"text": {"type": "string", "description": "输入文本"},
     "mode": {"type": "string", "description": "变换模式: upper/lower/reverse/strip"}},
    ["text", "mode"], text_transform, "TEXT_TRANSFORM_TOOL")
READ_FILE_TOOL = _mk(
    "read_file", "读取工作区内的文本文件内容。参数 path 为相对工作区路径。",
    {"path": {"type": "string", "description": "相对工作区路径，如 data.txt"}}, ["path"],
    read_file, "READ_FILE_TOOL")
WRITE_FILE_TOOL = _mk(
    "write_file", "把文本内容写入工作区内的相对路径文件（覆盖已有文件）。",
    {"path": {"type": "string", "description": "相对工作区路径"},
     "content": {"type": "string", "description": "要写入的完整文本内容"}},
    ["path", "content"], write_file, "WRITE_FILE_TOOL")
LIST_FILES_TOOL = _mk(
    "list_files", "列出工作区内某目录下的文件相对路径（默认当前目录）。",
    {"path": {"type": "string", "description": "相对工作区目录，默认 ."}},
    [], list_files, "LIST_FILES_TOOL")

PHASE2_TOOL_SPECS = [
    (CALCULATOR_TOOL, "CALCULATOR_TOOL"),
    (TEXT_STATS_TOOL, "TEXT_STATS_TOOL"),
    (SORTED_WORDS_TOOL, "SORTED_WORDS_TOOL"),
    (TEXT_TRANSFORM_TOOL, "TEXT_TRANSFORM_TOOL"),
    (READ_FILE_TOOL, "READ_FILE_TOOL"),
    (WRITE_FILE_TOOL, "WRITE_FILE_TOOL"),
    (LIST_FILES_TOOL, "LIST_FILES_TOOL"),
]
PHASE2_TOOLS = [t for t, _ in PHASE2_TOOL_SPECS]
PHASE2_TOOL_FUNCS = {
    "calculator": calculator,
    "text_stats": text_stats,
    "sorted_words": sorted_words,
    "text_transform": text_transform,
    "read_file": read_file,
    "write_file": write_file,
    "list_files": list_files,
}
PHASE2_INITIAL_TOOL_NAMES = list(PHASE2_TOOL_FUNCS.keys())


def install_phase2_tools(mysql_config: Optional[Dict[str, Any]] = None) -> None:
    """把所有初始工具写入隔离评测库（覆盖默认 4 工具，补齐文件工具）。"""
    import pymysql
    from shared.config import get_mysql_config
    cfg = dict(mysql_config or get_mysql_config())
    conn = pymysql.connect(
        host=cfg.get("host", "localhost"), port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"), password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"), charset="utf8mb4", autocommit=True,
    )
    try:
        cur = conn.cursor()
        for agent in ("creator", "scavenger", "analyst"):
            for tool, obj in PHASE2_TOOL_SPECS:
                cur.execute(
                    """
                    INSERT INTO builtin_agent_tools
                        (agent_name, tool_name, module_name, object_name, description, parameters, is_available)
                    VALUES (%s, %s, 'benchmarks.phase2.tools', %s, %s, %s, 1)
                    ON DUPLICATE KEY UPDATE
                        module_name=VALUES(module_name), object_name=VALUES(object_name),
                        description=VALUES(description), parameters=VALUES(parameters),
                        is_available=1, updated_at=NOW()
                    """,
                    (agent, tool.name, obj, tool.description,
                     json.dumps(tool.parameters, ensure_ascii=False)),
                )
        cur.close()
    finally:
        conn.close()
