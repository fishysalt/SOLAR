"""共享配置工具：统一读取 MySQL 配置并支持环境变量覆盖。

用于把实验/自进化运行隔离到独立数据库（SOLAR_MYSQL_DB），
同时保证普通运行时仍沿用各 Agent 的 config.yaml。
"""

from __future__ import annotations

import os
import copy
from pathlib import Path
from typing import Any, Dict

import yaml


ROOT = Path(__file__).resolve().parent.parent

_MYSQL_ENV_MAP = {
    "SOLAR_MYSQL_HOST": "host",
    "SOLAR_MYSQL_PORT": "port",
    "SOLAR_MYSQL_USER": "user",
    "SOLAR_MYSQL_PASSWORD": "password",
    "SOLAR_MYSQL_DB": "database",
}


def read_agent_config(agent_name: str) -> Dict[str, Any]:
    """读取 agent 的 config.yaml；不存在时返回空字典。"""
    path = ROOT / agent_name / "config.yaml"
    if not path.exists():
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def get_mysql_config(agent_name: str = None, fallback_to_conductor: bool = True) -> Dict[str, Any]:
    """返回某个 Agent 的 MySQL 配置（带环境变量覆盖）。"""
    cfg: Dict[str, Any] = {}
    if agent_name:
        cfg = dict((read_agent_config(agent_name).get("memory") or {}).get("mysql") or {})
    if not cfg and fallback_to_conductor:
        cfg = dict((read_agent_config("conductor").get("memory") or {}).get("mysql") or {})

    # 环境变量覆盖（端口转 int，其余保持字符串）
    for env_key, cfg_key in _MYSQL_ENV_MAP.items():
        val = os.getenv(env_key)
        if val is not None and val != "":
            cfg[cfg_key] = int(val) if cfg_key == "port" else val
    if "port" in cfg:
        try:
            cfg["port"] = int(cfg["port"])
        except (TypeError, ValueError):
            cfg["port"] = 3306
    if "password" in cfg:
        cfg["password"] = str(cfg["password"])
    return cfg


def apply_mysql_override(config: Dict[str, Any], agent_name: str = None) -> Dict[str, Any]:
    """就地给 agent config 的 memory.mysql 应用环境变量覆盖，并补齐缺失字段。"""
    if not isinstance(config, dict):
        return config
    memory = config.setdefault("memory", {})
    current = memory.get("mysql") or {}
    base = get_mysql_config(agent_name, fallback_to_conductor=True)
    merged = copy.deepcopy(base)
    merged.update(current)
    # 环境变量拥有最高优先级
    for env_key, cfg_key in _MYSQL_ENV_MAP.items():
        val = os.getenv(env_key)
        if val is not None and val != "":
            merged[cfg_key] = int(val) if cfg_key == "port" else val
    if "port" in merged:
        try:
            merged["port"] = int(merged["port"])
        except (TypeError, ValueError):
            merged["port"] = 3306
    if "password" in merged:
        merged["password"] = str(merged["password"])
    memory["mysql"] = merged
    return config


def db_is_override_active() -> bool:
    return bool(os.getenv("SOLAR_MYSQL_DB"))
