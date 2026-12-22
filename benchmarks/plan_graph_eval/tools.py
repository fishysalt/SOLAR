"""Tools shared by all plan-graph benchmark arms.

Reuses the Phase2 deterministic tool set and fault injection, and adds a
slow deterministic tool (`slow_echo`) so parallel scheduling can be measured
without external APIs.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, Optional

from benchmarks.phase2.tools import (
    PHASE2_TOOL_SPECS, PHASE2_TOOLS, PHASE2_TOOL_FUNCS,
    calculator, text_stats, sorted_words, text_transform,
    read_file, write_file, list_files,
)
from shared.tools.models import ToolInfo, ToolType


def slow_echo(label: str, delay_ms: int = 400) -> str:
    """Deterministic slow operation for measuring parallel vs sequential execution."""
    try:
        delay = max(0, min(5000, int(delay_ms or 0))) / 1000.0
    except Exception:
        delay = 0.4
    if delay:
        time.sleep(delay)
    return str(label)


SLOW_ECHO_TOOL = ToolInfo(
    name="slow_echo",
    description="延迟指定毫秒后原样返回 label；用于独立慢任务/并行调度测试（无外部副作用）。",
    parameters={
        "type": "object",
        "properties": {
            "label": {"type": "string", "description": "原样返回的标签"},
            "delay_ms": {"type": "integer", "description": "延迟毫秒数，默认 400"},
        },
        "required": ["label"],
    },
    tool_type=ToolType.BUILTIN,
    estimated_wait_time=0.4,
    func=slow_echo,
    is_async=False,
)

EVAL_TOOL_SPECS = list(PHASE2_TOOL_SPECS) + [(SLOW_ECHO_TOOL, "SLOW_ECHO_TOOL")]
EVAL_TOOLS = [t for t, _ in EVAL_TOOL_SPECS]
EVAL_TOOL_FUNCS = dict(PHASE2_TOOL_FUNCS)
EVAL_TOOL_FUNCS["slow_echo"] = slow_echo
EVAL_INITIAL_TOOL_NAMES = list(EVAL_TOOL_FUNCS.keys())


def install_eval_tools(mysql_config: Optional[Dict[str, Any]] = None) -> None:
    """Install benchmark tools into isolated DB for creator/scavenger/analyst."""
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
            for tool in EVAL_TOOLS:
                module = ("benchmarks.phase2.tools"
                          if tool.name != "slow_echo" else "benchmarks.plan_graph_eval.tools")
                obj_name = {
                    "calculator": "CALCULATOR_TOOL", "text_stats": "TEXT_STATS_TOOL",
                    "sorted_words": "SORTED_WORDS_TOOL", "text_transform": "TEXT_TRANSFORM_TOOL",
                    "read_file": "READ_FILE_TOOL", "write_file": "WRITE_FILE_TOOL",
                    "list_files": "LIST_FILES_TOOL", "slow_echo": "SLOW_ECHO_TOOL",
                }[tool.name]
                cur.execute(
                    """INSERT INTO builtin_agent_tools
                       (agent_name, tool_name, module_name, object_name, description, parameters, is_available)
                       VALUES (%s,%s,%s,%s,%s,%s,1)
                       ON DUPLICATE KEY UPDATE module_name=VALUES(module_name),
                       object_name=VALUES(object_name), description=VALUES(description),
                       parameters=VALUES(parameters), is_available=1, updated_at=NOW()""",
                    (agent, tool.name, module, obj_name, tool.description,
                     json.dumps(tool.parameters, ensure_ascii=False)),
                )
        cur.close()
    finally:
        conn.close()
