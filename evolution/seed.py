"""初始化数据库（状态表 + 工具表 + 默认工具）与实验环境隔离。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import pymysql

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shared.config import get_mysql_config


STATE_DEFS = [
    # (agent, state_id, description, module, handler, permission_level, is_final, order)
    ("conductor", "call_tool", "调用本地工具执行操作，data 包含 tool_name 和 args", "shared.states.handlers.call_tool", "handle_call_tool", 1, 0, 1),
    ("conductor", "call_agent", "调用子 Agent 执行任务，data 包含 agent_name 和 instruction", "shared.states.handlers.call_agent", "handle_call_agent", 1, 0, 1),
    ("conductor", "wait", "等待长时间工具完成，data 可包含 tool_name 和 wait_time", "shared.states.handlers.wait", "handle_wait", 1, 0, 2),
    ("conductor", "reply", "回复用户并等待确认，data 包含 content", "shared.states.handlers.conductor_reply", "handle_conductor_reply", 1, 0, 3),
    ("conductor", "fail", "任务失败，data 包含 error", "shared.states.handlers.fail", "handle_fail", 1, 1, 4),
    ("conductor", "complete", "任务完成并保存记忆与经验（需用户确认后）", "shared.states.handlers.complete", "handle_complete", 2, 1, 5),
    ("creator", "call_tool", "调用工具执行操作，data 包含 tool_name 和 args", "shared.states.handlers.call_tool", "handle_call_tool", 1, 0, 1),
    ("creator", "wait", "等待长时间工具完成", "shared.states.handlers.wait", "handle_wait", 1, 0, 2),
    ("creator", "reply", "任务完成，返回最终结果，data 包含 content", "shared.states.handlers.reply", "handle_reply", 1, 1, 3),
    ("creator", "fail", "任务失败，data 包含 error", "shared.states.handlers.fail", "handle_fail", 1, 1, 4),
    ("scavenger", "call_tool", "调用工具执行操作，data 包含 tool_name 和 args", "shared.states.handlers.call_tool", "handle_call_tool", 1, 0, 1),
    ("scavenger", "wait", "等待长时间工具完成", "shared.states.handlers.wait", "handle_wait", 1, 0, 2),
    ("scavenger", "reply", "任务完成，返回最终结果，data 包含 content", "shared.states.handlers.reply", "handle_reply", 1, 1, 3),
    ("scavenger", "fail", "任务失败，data 包含 error", "shared.states.handlers.fail", "handle_fail", 1, 1, 4),
    ("engineer", "call_tool", "调用工具执行操作", "shared.states.handlers.call_tool", "handle_call_tool", 1, 0, 1),
    ("engineer", "wait", "等待长时间工具完成", "shared.states.handlers.wait", "handle_wait", 1, 0, 2),
    ("engineer", "reply", "任务完成并返回结果", "shared.states.handlers.reply", "handle_reply", 1, 1, 3),
    ("engineer", "fail", "任务失败", "shared.states.handlers.fail", "handle_fail", 1, 1, 4),
]


def _connect(cfg: Dict[str, Any], database: Optional[str] = None):
    return pymysql.connect(
        host=cfg.get("host", "localhost"),
        port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"),
        password=str(cfg.get("password", "")),
        database=database if database is not None else cfg.get("database", "solar_ma"),
        charset="utf8mb4",
        autocommit=True,
    )


def ensure_database(mysql_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """创建目标数据库并初始化状态/工具表与默认数据。返回配置。"""
    cfg = dict(mysql_config or get_mysql_config())
    db = cfg.get("database", "solar_ma")
    conn = pymysql.connect(
        host=cfg.get("host", "localhost"),
        port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"),
        password=str(cfg.get("password", "")),
        charset="utf8mb4",
        autocommit=True,
    )
    try:
        cur = conn.cursor()
        cur.execute(f"CREATE DATABASE IF NOT EXISTS `{db}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        cur.close()
    finally:
        conn.close()

    from shared.states.registry import StateRegistry
    from shared.tools.registry import ToolRegistry

    # 复用现有注册器的建表逻辑
    state_reg = StateRegistry()
    state_reg.init_mysql(cfg)
    tool_reg = ToolRegistry()
    tool_reg.init_mysql(cfg)

    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS rag_experience_types (
                id BIGINT NOT NULL AUTO_INCREMENT,
                table_name VARCHAR(100) NOT NULL,
                agent_name VARCHAR(50) NOT NULL,
                category VARCHAR(100) NOT NULL,
                description TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (id),
                UNIQUE KEY table_name (table_name),
                KEY idx_agent_name (agent_name),
                KEY idx_category (category)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
        """)
        for row in STATE_DEFS:
            agent, state_id, desc, mod, handler, level, is_final, order = row
            cur.execute(
                """
                INSERT INTO agent_states
                    (agent_name, state_id, description, handler_module, handler_name,
                     estimated_duration, permission_level, execution_count, is_final, is_available, `order`)
                VALUES (%s, %s, %s, %s, %s, 1.0, %s, 0, %s, 1, %s)
                ON DUPLICATE KEY UPDATE
                    description=VALUES(description), handler_module=VALUES(handler_module),
                    handler_name=VALUES(handler_name), permission_level=VALUES(permission_level),
                    is_final=VALUES(is_final), is_available=1, `order`=VALUES(`order`), updated_at=NOW()
                """,
                (agent, state_id, desc, mod, handler, level, is_final, order),
            )

        # 默认确定性工具（自进化评测的初始能力集）
        from shared.tools.builtin.bench_tools import BENCH_TOOLS, DEFAULT_AGENT_TOOL_NAMES

        by_name = {t.name: t for t in BENCH_TOOLS}
        for agent, names in DEFAULT_AGENT_TOOL_NAMES.items():
            for tname in names:
                tool = by_name[tname]
                cur.execute(
                    """
                    INSERT INTO builtin_agent_tools
                        (agent_name, tool_name, module_name, object_name, description, parameters, is_available)
                    VALUES (%s, %s, 'shared.tools.builtin.bench_tools', %s, %s, %s, 1)
                    ON DUPLICATE KEY UPDATE
                        module_name=VALUES(module_name), object_name=VALUES(object_name),
                        description=VALUES(description), parameters=VALUES(parameters),
                        is_available=1, updated_at=NOW()
                    """,
                    (
                        agent,
                        tname,
                        tname.upper() + "_TOOL",
                        tool.description,
                        json.dumps(tool.parameters, ensure_ascii=False),
                    ),
                )
        cur.close()
    finally:
        conn.close()
    return cfg


if __name__ == "__main__":
    c = ensure_database()
    print(f"✅ seeded database {c.get('database')} ({c.get('host')}:{c.get('port')})")
