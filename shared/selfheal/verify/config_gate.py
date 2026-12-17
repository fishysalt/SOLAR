"""配置/环境验证闸门：只读查找工作区配置与环境变量，不做猜测性修复。"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, List

from shared.config import ROOT

_ENV_PATTERNS = [
    r"(?:环境变量|env(?:ironment\s+variable)?|ENV)[^\n]{0,24}?([A-Z][A-Z0-9_]{2,})",
    r"([A-Z][A-Z0-9_]{2,})[^\n]{0,16}(?:未设置|未配置|缺失|missing|not\s+set|not\s+found)",
    r"['\"]([A-Z][A-Z0-9_]{2,})['\"][^\n]{0,20}(?:未设置|missing|not\s+found)",
]
_FILE_PATTERNS = [
    r"(?:配置文件|config\s+file|config\s+path|配置文件路径)[:：]?\s*[`'\"]?([^\s`'\",，。;；]+\.(?:ya?ml|json|env|ini|conf|toml))",
    r"FileNotFoundError[^\n]{0,160}?([^\s`'\"]+\.(?:ya?ml|json|env|ini|conf|toml))",
]
_CONFIG_ROOTS = (
    "conductor/config.yaml",
    "creator/config.yaml",
    "scavenger/config.yaml",
    "engineer/config.yaml",
    "conductor/.env.example",
    "creator/.env.example",
    "engineer/.env.example",
    "engineer/tools/mcp/config.json",
    "creator/tools/mcp/config.json",
    "scavenger/tools/mcp/config.json",
)


def _extract_requirements(error_text: str) -> Dict[str, List[str]]:
    text = str(error_text or "")
    envs: List[str] = []
    for p in _ENV_PATTERNS:
        for m in re.finditer(p, text, re.I):
            name = m.group(1)
            if name not in envs:
                envs.append(name)
    files: List[str] = []
    for p in _FILE_PATTERNS:
        for m in re.finditer(p, text, re.I):
            path = m.group(1)
            if path not in files:
                files.append(path)
    return {"env": envs[:10], "files": files[:10]}


def _config_candidates(workspace: str = "") -> List[Path]:
    roots = [ROOT]
    ws = workspace or os.getenv("SOLAR_TOOL_WORKSPACE", "")
    if ws:
        roots.append(Path(ws))
    out = []
    for base in roots:
        for rel in _CONFIG_ROOTS:
            p = base / rel
            if p.exists():
                out.append(p)
    return out


def locate_and_verify(error_text: str, instruction: str = "", workspace: str = "") -> Dict[str, Any]:
    """严格解析错误中声明的配置需求；找不到就返回 ok=False（调用方直接彻底失败）。"""
    req = _extract_requirements(error_text)
    if not req["env"] and not req["files"]:
        return {
            "ok": False,
            "found_env": [], "missing_env": [], "found_files": [], "missing_files": [],
            "message": "错误信息未给出可定位的具体配置项，无法在工作区自动修复",
            "requirements": req,
        }
    found_env, missing_env = [], []
    for name in req["env"]:
        if os.environ.get(name) is not None and os.environ.get(name) != "":
            found_env.append(name)
        else:
            # 在允许的配置文件中搜索键名（只查是否存在，不读取/输出值）
            in_file = False
            for p in _config_candidates(workspace):
                try:
                    txt = p.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    continue
                if re.search(rf"\b{re.escape(name)}\b", txt):
                    in_file = True
                    break
            if in_file:
                found_env.append(f"{name}(配置文件中存在，但当前环境未设置)")
                missing_env.append(name)
            else:
                missing_env.append(name)

    found_files, missing_files = [], []
    candidates = _config_candidates(workspace)
    search_roots = [ROOT]
    ws = workspace or os.getenv("SOLAR_TOOL_WORKSPACE", "")
    if ws:
        search_roots.append(Path(ws))
    for rel in req["files"]:
        p = Path(rel)
        found = False
        if p.is_absolute():
            found = p.exists()
        else:
            for base in search_roots:
                if (base / rel).exists():
                    found = True
                    break
            if not found:
                # 也按文件名在允许的配置位置找同名文件
                for c in candidates:
                    if c.name == p.name:
                        found = True
                        break
        (found_files if found else missing_files).append(rel)

    ok = not missing_env and not missing_files
    if ok:
        msg = "所需配置/环境已存在于工作区"
    else:
        parts = []
        if missing_env:
            parts.append(f"缺少环境变量: {', '.join(missing_env)}")
        if missing_files:
            parts.append(f"缺少配置文件: {', '.join(missing_files)}")
        msg = "未能在工作区找到所需配置（" + "；".join(parts) + "）"
    return {
        "ok": ok,
        "found_env": found_env,
        "missing_env": missing_env,
        "found_files": found_files,
        "missing_files": missing_files,
        "message": msg,
        "requirements": req,
    }
