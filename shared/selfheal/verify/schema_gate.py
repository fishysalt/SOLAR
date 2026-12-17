"""工具 schema/描述修改验证闸门（带版本备份与回滚）。"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional, Tuple

import pymysql

from shared.config import get_mysql_config
from shared.selfheal import store as heal_store


def _cfg(mysql_config=None):
    return dict(mysql_config) if mysql_config else get_mysql_config()


def _connect(cfg):
    return pymysql.connect(
        host=cfg.get("host", "localhost"), port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"), password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"), charset="utf8mb4",
        autocommit=True, cursorclass=pymysql.cursors.DictCursor,
    )


def _find_tool_row(cur, agent_name: str, tool_name: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    for table in ("builtin_agent_tools", "mcp_agent_tools"):
        cur.execute(
            f"SELECT * FROM `{table}` WHERE agent_name=%s AND tool_name=%s LIMIT 1",
            (agent_name, tool_name),
        )
        row = cur.fetchone()
        if row:
            return table, row
    return None


def validate_tool_meta(
    agent_name: str,
    tool_name: str,
    description: Optional[str] = None,
    parameters: Optional[Dict[str, Any]] = None,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    cfg = _cfg(mysql_config)
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        found = _find_tool_row(cur, agent_name, tool_name)
        cur.close()
        if not found:
            return {"ok": False, "error": f"工具不存在: {agent_name}/{tool_name}"}
        table, row = found
    finally:
        conn.close()
    if description is not None and (not isinstance(description, str) or not description.strip()):
        return {"ok": False, "error": "工具描述不能为空"}
    if parameters is not None:
        if not isinstance(parameters, dict) or parameters.get("type") != "object" or not isinstance(parameters.get("properties", {}), dict):
            return {"ok": False, "error": "工具 parameters 必须是合法的 object JSON Schema"}
    return {"ok": True, "table": table, "row": row, "agent_name": agent_name, "tool_name": tool_name}


def apply_tool_meta_patch(
    agent_name: str,
    tool_name: str,
    *,
    description: Optional[str] = None,
    parameters: Optional[Dict[str, Any]] = None,
    repair_id: str = "",
    task_id: str = "",
    mysql_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    heal_store.ensure_selfheal_tables(mysql_config)
    check = validate_tool_meta(agent_name, tool_name, description, parameters, mysql_config)
    if not check.get("ok"):
        return check
    table = check["table"]
    row = check["row"]
    before = {k: v for k, v in row.items()}
    if "parameters" in before and isinstance(before["parameters"], str):
        try:
            before["parameters"] = json.loads(before["parameters"])
        except Exception:
            pass
    new_desc = description if description is not None else row.get("description", "")
    new_params = parameters if parameters is not None else before.get("parameters")
    after = dict(before)
    after["description"] = new_desc
    after["parameters"] = new_params
    cfg = _cfg(mysql_config)
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        cur.execute(
            f"UPDATE `{table}` SET description=%s, parameters=%s WHERE agent_name=%s AND tool_name=%s",
            (new_desc, json.dumps(new_params, ensure_ascii=False) if isinstance(new_params, (dict, list)) else new_params, agent_name, tool_name),
        )
        cur.execute(
            """
            INSERT INTO selfheal_tool_versions
                (agent_name, tool_name, table_name, before_json, after_json, repair_id, task_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            """,
            (agent_name, tool_name, table, json.dumps(before, ensure_ascii=False, default=str),
             json.dumps(after, ensure_ascii=False, default=str), repair_id, task_id),
        )
        vid = int(cur.lastrowid)
        cur.close()
    finally:
        conn.close()
    try:
        from shared.tools.factory import notify_agents_reload
        notify_agents_reload([agent_name], timeout=1.0)
    except Exception:
        pass
    return {"ok": True, "version_id": vid, "table": table, "description": new_desc, "parameters": new_params}


def rollback_tool_meta(version_id: int, mysql_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    heal_store.ensure_selfheal_tables(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM selfheal_tool_versions WHERE id=%s", (int(version_id),))
        ver = cur.fetchone()
        if not ver:
            cur.close()
            return {"ok": False, "error": "版本不存在"}
        before = json.loads(ver["before_json"] or "{}")
        table = ver["table_name"]
        if table not in ("builtin_agent_tools", "mcp_agent_tools"):
            cur.close()
            return {"ok": False, "error": "非法工具表"}
        params = before.get("parameters")
        cur.execute(
            f"UPDATE `{table}` SET description=%s, parameters=%s WHERE agent_name=%s AND tool_name=%s",
            (before.get("description", ""), json.dumps(params, ensure_ascii=False) if isinstance(params, (dict, list)) else params,
             ver["agent_name"], ver["tool_name"]),
        )
        cur.execute("UPDATE selfheal_tool_versions SET rolled_back=1 WHERE id=%s", (int(version_id),))
        cur.close()
    finally:
        conn.close()
    try:
        from shared.tools.factory import notify_agents_reload
        notify_agents_reload([ver["agent_name"]], timeout=1.0)
    except Exception:
        pass
    return {"ok": True, "version_id": int(version_id)}
