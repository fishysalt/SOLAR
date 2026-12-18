"""Agent 目录：内置 Agent + 运行期动态创建的 Agent（MySQL agent_catalog 表）。"""

from __future__ import annotations

import copy
import json
import os
import re
from typing import Any, Dict, List, Optional

import pymysql

from shared.config import get_mysql_config


def _cfg(mysql_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return dict(mysql_config) if mysql_config else get_mysql_config()


def _connect(cfg: Dict[str, Any]):
    return pymysql.connect(
        host=cfg.get("host", "localhost"), port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"), password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"), charset="utf8mb4",
        autocommit=True, cursorclass=pymysql.cursors.DictCursor,
    )


BUILTIN_AGENTS: Dict[str, Dict[str, Any]] = {
    "conductor": {
        "name": "conductor", "display_name": "🎵 Conductor", "description": "主控 Agent：理解需求、规划并调度子 Agent",
        "capabilities": ["planning", "scheduling", "memory"], "api_port": 7860, "ui_port": 7960,
        "kind": "conductor", "module": "conductor", "enabled": True, "created_by": "system",
    },
    "creator": {
        "name": "creator", "display_name": "✨ Creator", "description": "图片生成与编辑、视频生成、3D建模、网页搜索",
        "capabilities": ["image_generation", "image_edit", "video_generation", "model_generation", "web_search"],
        "api_port": 7861, "ui_port": 7961, "kind": "functional", "module": "creator",
        "enabled": True, "created_by": "system",
    },
    "scavenger": {
        "name": "scavenger", "display_name": "🔍 Scavenger", "description": "实时网页搜索、小说/书籍检索、网络爬虫与信息收集",
        "capabilities": ["web_search", "web_scraping", "novel_search", "data_extraction"],
        "api_port": 7862, "ui_port": 7962, "kind": "functional", "module": "scavenger",
        "enabled": True, "created_by": "system",
    },
    "engineer": {
        "name": "engineer", "display_name": "🔧 Engineer", "description": "错误诊断与自愈、MCP/工具能力获取、工具生成、代码与配置修复",
        "capabilities": ["error_diagnosis", "self_healing", "tool_generation", "mcp_broker", "code_repair", "agent_factory"],
        "api_port": 7863, "ui_port": 7963, "kind": "support", "module": "engineer",
        "enabled": True, "created_by": "system",
    },
    "analyst": {
        "name": "analyst", "display_name": "📊 Analyst", "description": "数据分析、表格与文档整理、统计计算与结构化报告",
        "capabilities": ["data_analysis", "document_processing", "report_generation", "structured_extraction"],
        "api_port": 7864, "ui_port": 7964, "kind": "functional", "module": "analyst",
        "enabled": True, "created_by": "system",
    },
    "judge": {
        "name": "judge", "display_name": "⚖️ Judge", "description": "评估者：任务评分、系统巡检与优化审查",
        "capabilities": ["evaluation", "inspection", "optimization"], "api_port": 7865, "ui_port": 0,
        "kind": "judge", "module": "judge", "enabled": True, "created_by": "system",
    },
}


def ensure_catalog_table(mysql_config: Optional[Dict[str, Any]] = None) -> None:
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_catalog (
                name VARCHAR(50) PRIMARY KEY,
                display_name VARCHAR(120) DEFAULT '',
                description TEXT,
                capabilities_json LONGTEXT,
                api_port INT DEFAULT 0,
                ui_port INT DEFAULT 0,
                kind VARCHAR(30) DEFAULT 'functional',
                module VARCHAR(100) DEFAULT '',
                enabled TINYINT(1) DEFAULT 1,
                created_by VARCHAR(50) DEFAULT '',
                persona TEXT,
                extra_json LONGTEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.close()
    finally:
        conn.close()


def _parse_caps(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw if x]
    try:
        data = json.loads(raw or "[]")
        return [str(x) for x in data if x] if isinstance(data, list) else []
    except Exception:
        return []


def _row_to_spec(row: Dict[str, Any]) -> Dict[str, Any]:
    extra = {}
    try:
        extra = json.loads(row.get("extra_json") or "{}")
    except Exception:
        extra = {}
    return {
        "name": row.get("name"),
        "display_name": row.get("display_name") or row.get("name"),
        "description": row.get("description") or "",
        "capabilities": _parse_caps(row.get("capabilities_json")),
        "api_port": int(row.get("api_port") or 0),
        "ui_port": int(row.get("ui_port") or 0),
        "kind": row.get("kind") or "functional",
        "module": row.get("module") or row.get("name"),
        "enabled": bool(row.get("enabled", 1)),
        "created_by": row.get("created_by") or "",
        "persona": row.get("persona") or "",
        "extra": extra,
        "dynamic": True,
    }


def list_agents(mysql_config: Optional[Dict[str, Any]] = None, include_disabled: bool = False) -> List[Dict[str, Any]]:
    """内置 + 动态 Agent 列表（DB 不可用时回退内置）。"""
    out: Dict[str, Dict[str, Any]] = {k: copy.deepcopy(v) for k, v in BUILTIN_AGENTS.items()}
    if not include_disabled:
        out = {k: v for k, v in out.items() if v.get("enabled", True)}
    try:
        ensure_catalog_table(mysql_config)
        conn = _connect(_cfg(mysql_config))
        try:
            cur = conn.cursor()
            sql = "SELECT * FROM agent_catalog"
            if not include_disabled:
                sql += " WHERE enabled=1"
            cur.execute(sql)
            rows = cur.fetchall()
            cur.close()
        finally:
            conn.close()
        for r in rows:
            spec = _row_to_spec(r)
            # 动态表可覆盖内置 Agent 的显示名/描述/能力，但不允许覆盖端口等核心内置身份时保留内置端口
            if spec["name"] in out:
                merged = dict(out[spec["name"]])
                merged.update({k: v for k, v in spec.items() if v not in (None, "", [], 0) or k in ("ui_port",)})
                if not merged.get("api_port"):
                    merged["api_port"] = out[spec["name"]]["api_port"]
                out[spec["name"]] = merged
            else:
                out[spec["name"]] = spec
    except Exception:
        pass
    return list(out.values())


def get_agent_spec(name: str, mysql_config: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    name = str(name or "")
    for a in list_agents(mysql_config):
        if a.get("name") == name:
            return a
    return None


def is_registered_agent(name: str, mysql_config: Optional[Dict[str, Any]] = None) -> bool:
    if not name:
        return False
    if name in BUILTIN_AGENTS and BUILTIN_AGENTS[name].get("enabled", True):
        return True
    return get_agent_spec(name, mysql_config) is not None


def functional_agent_names(mysql_config: Optional[Dict[str, Any]] = None) -> List[str]:
    """所有可承担业务任务的功能子 Agent（内置 Creator/Scavenger/Analyst + 动态功能 Agent）。"""
    return [
        a["name"] for a in list_agents(mysql_config)
        if a.get("kind") == "functional" and a.get("name") not in ("conductor", "engineer", "judge")
    ]


def subagent_names(mysql_config: Optional[Dict[str, Any]] = None, include_engineer: bool = True) -> List[str]:
    names = functional_agent_names(mysql_config)
    if include_engineer:
        names = names + ["engineer"]
    return names


def agent_names(mysql_config: Optional[Dict[str, Any]] = None, include_judge: bool = True) -> List[str]:
    out = [a["name"] for a in list_agents(mysql_config)]
    if not include_judge:
        out = [n for n in out if n != "judge"]
    return out


def resolve_agent_api_url(name: str, mysql_config: Optional[Dict[str, Any]] = None) -> str:
    env = os.getenv(f"{str(name).upper()}_API_URL")
    if env:
        return env.rstrip("/")
    spec = get_agent_spec(name, mysql_config)
    if spec and spec.get("api_port"):
        return f"http://localhost:{int(spec['api_port'])}"
    return ""


def register_agent(spec: Dict[str, Any], mysql_config: Optional[Dict[str, Any]] = None) -> None:
    """写入/更新动态 Agent 目录项（仅允许已通过 scaffold 校验的名称/端口）。"""
    ensure_catalog_table(mysql_config)
    name = str(spec.get("name") or "").strip()
    if not re.match(r"^[a-z][a-z0-9_]{2,31}$", name):
        raise ValueError("非法 Agent 名称")
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO agent_catalog
                (name, display_name, description, capabilities_json, api_port, ui_port, kind, module, enabled, created_by, persona, extra_json)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE
                display_name=VALUES(display_name), description=VALUES(description),
                capabilities_json=VALUES(capabilities_json), api_port=VALUES(api_port), ui_port=VALUES(ui_port),
                kind=VALUES(kind), module=VALUES(module), enabled=VALUES(enabled),
                created_by=VALUES(created_by), persona=VALUES(persona), extra_json=VALUES(extra_json),
                updated_at=NOW()
            """,
            (
                name, spec.get("display_name") or name, spec.get("description") or "",
                json.dumps(spec.get("capabilities") or [], ensure_ascii=False),
                int(spec.get("api_port") or 0), int(spec.get("ui_port") or 0),
                spec.get("kind") or "functional", spec.get("module") or name,
                1 if spec.get("enabled", True) else 0, spec.get("created_by") or "engineer",
                spec.get("persona") or "", json.dumps(spec.get("extra") or {}, ensure_ascii=False),
            ),
        )
        cur.close()
    finally:
        conn.close()


def remove_agent(name: str, mysql_config: Optional[Dict[str, Any]] = None) -> None:
    if name in BUILTIN_AGENTS:
        raise ValueError("内置 Agent 不可删除")
    ensure_catalog_table(mysql_config)
    conn = _connect(_cfg(mysql_config))
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM agent_catalog WHERE name=%s", (name,))
        cur.close()
    finally:
        conn.close()
