"""代码缺陷修复验证闸门：路径白名单 → 隔离副本应用补丁 → 编译/测试 → 备份应用/回滚。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from shared.config import ROOT, get_mysql_config
from shared.selfheal import store as heal_store

_APPLY_LOCK = threading.Lock()
ALLOWED_ROOTS = ("conductor", "creator", "scavenger", "engineer", "shared", "evolution", "tests")
ALLOWED_ROOT_FILES = ("launch.py",)
DENY_PATTERNS = (
    "/.env", "/config.yaml", "/config.json", "/mcp/config.json", "/_history/", "/_archive/",
    "/_spider_release/", "/baseline/", "/benchmarks/", "/climber/", "/.git/", "/SOLAR/",
    "/evolution_runs/", "/shared/errors/", "/shared/tools/generated/", "/memory/long_term/",
)


def _normalize_rel(path: str) -> Optional[str]:
    rel = str(path or "").replace("\\", "/").strip()
    if not rel or rel.startswith("/") or ":" in rel or ".." in Path(rel).parts:
        return None
    p = Path(rel).as_posix()
    top = p.split("/")[0]
    if top not in ALLOWED_ROOTS and p not in ALLOWED_ROOT_FILES:
        return None
    low = "/" + p.lower()
    if any(pat in low for pat in DENY_PATTERNS) or low.endswith(".pyc"):
        return None
    return p


def validate_edits(edits: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(edits, list) or not edits:
        return {"ok": False, "error": "补丁 edits 不能为空"}
    if len(edits) > 10:
        return {"ok": False, "error": "单次补丁最多修改 10 个文件"}
    clean = []
    seen = set()
    for e in edits:
        if not isinstance(e, dict):
            return {"ok": False, "error": "补丁条目格式非法"}
        rel = _normalize_rel(e.get("path") or e.get("file"))
        if not rel:
            return {"ok": False, "error": f"禁止修改的路径: {e.get('path') or e.get('file')}"}
        if rel in seen:
            return {"ok": False, "error": f"重复修改同一文件: {rel}"}
        seen.add(rel)
        if "content" in e:
            content = str(e.get("content") or "")
            if len(content) > 300_000:
                return {"ok": False, "error": f"文件内容过大: {rel}"}
            clean.append({"path": rel, "content": content})
        elif "old_text" in e and "new_text" in e:
            old = str(e.get("old_text") or "")
            new = str(e.get("new_text") or "")
            if not old:
                return {"ok": False, "error": f"old_text 为空: {rel}"}
            if len(new) > 300_000:
                return {"ok": False, "error": f"替换内容过大: {rel}"}
            clean.append({"path": rel, "old_text": old, "new_text": new})
        else:
            return {"ok": False, "error": f"补丁条目需提供 content 或 old_text/new_text: {rel}"}
    return {"ok": True, "edits": clean}


def _resolve_edits(base_dir: Path, edits: List[Dict[str, Any]]) -> Dict[str, Any]:
    resolved: Dict[str, Any] = {}
    for e in edits:
        rel = _normalize_rel(e.get("path"))
        if not rel:
            return {"ok": False, "error": f"禁止修改的路径: {e.get('path')}"}
        target = base_dir / rel
        existed = target.exists()
        old_content = target.read_text(encoding="utf-8", errors="surrogateescape") if existed and target.is_file() else ""
        if "content" in e:
            new_content = str(e.get("content") or "")
        else:
            old = str(e.get("old_text") or "")
            new = str(e.get("new_text") or "")
            cnt = old_content.count(old)
            if cnt != 1:
                return {"ok": False, "error": f"old_text 在 {rel} 中匹配次数为 {cnt}（需恰好 1 次）"}
            new_content = old_content.replace(old, new, 1)
        resolved[rel] = {"existed": existed, "old_content": old_content, "new_content": new_content}
    return {"ok": True, "resolved": resolved}


def _ignore_sandbox(dir_path: str, names: List[str]) -> List[str]:
    skip_dirs = {"__pycache__", "data", "logs", "backgrounds", "portraits", "long_term", "evolution_runs", ".git"}
    ignored = []
    for n in names:
        if n in skip_dirs or n.endswith(".pyc") or n.endswith(".db") or n.endswith(".log"):
            ignored.append(n)
        elif n == "short_term.json":
            ignored.append(n)
    return ignored


def _build_sandbox(patch_id: str) -> Path:
    sandbox = Path(tempfile.mkdtemp(prefix=f"solar_patch_{patch_id}_"))
    for top in ALLOWED_ROOTS:
        src = ROOT / top
        if src.exists():
            shutil.copytree(src, sandbox / top, ignore=_ignore_sandbox, dirs_exist_ok=True)
    for f in ALLOWED_ROOT_FILES:
        src = ROOT / f
        if src.exists():
            shutil.copy2(src, sandbox / f)
    return sandbox


def verify_code_patch(
    edits: List[Dict[str, Any]],
    *,
    test_command: Optional[List[str]] = None,
    timeout: int = 120,
    run_tests: bool = True,
    mysql_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    val = validate_edits(edits)
    if not val.get("ok"):
        return {"ok": False, "errors": [val["error"]], "stage": "validate"}
    patch_id = f"patch_{os.getpid()}_{int(__import__('time').time())}"
    sandbox = _build_sandbox(patch_id)
    try:
        res = _resolve_edits(sandbox, val["edits"])
        if not res.get("ok"):
            return {"ok": False, "errors": [res["error"]], "stage": "apply_sandbox"}
        changed = list(res["resolved"].keys())
        for rel, item in res["resolved"].items():
            target = sandbox / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(item["new_content"], encoding="utf-8")
        py_files = [rel for rel in changed if rel.endswith(".py")]
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env.setdefault("SOLAR_DISABLE_SELFHEAL", "1")
        compile_res: Dict[str, Any] = {"ok": True, "output": ""}
        if py_files:
            try:
                proc = subprocess.run(
                    [sys.executable, "-m", "py_compile"] + py_files,
                    cwd=str(sandbox), capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=60, env=env,
                )
                compile_res = {
                    "ok": proc.returncode == 0,
                    "returncode": proc.returncode,
                    "output": (proc.stdout + proc.stderr)[-2000:],
                }
            except Exception as e:
                compile_res = {"ok": False, "error": str(e)}
        if not compile_res.get("ok"):
            return {"ok": False, "stage": "compile", "compile": compile_res, "errors": ["语法编译失败"], "patch_id": patch_id}
        tests_res: Dict[str, Any] = {"ok": True, "skipped": True}
        if run_tests:
            cmd = test_command or [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"]
            if isinstance(cmd, str):
                cmd = [sys.executable, "-c", cmd]
            try:
                proc = subprocess.run(
                    cmd, cwd=str(sandbox), capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=timeout, env=env,
                )
                tests_res = {
                    "ok": proc.returncode == 0,
                    "returncode": proc.returncode,
                    "output": (proc.stdout + "\n" + proc.stderr)[-4000:],
                    "skipped": False,
                }
            except subprocess.TimeoutExpired:
                tests_res = {"ok": False, "error": f"验证测试超时 ({timeout}s)", "skipped": False}
            except Exception as e:
                tests_res = {"ok": False, "error": str(e), "skipped": False}
        ok = bool(compile_res.get("ok") and tests_res.get("ok"))
        return {
            "ok": ok,
            "stage": "done" if ok else "tests",
            "compile": compile_res,
            "tests": tests_res,
            "changed_files": changed,
            "patch_id": patch_id,
            "errors": [] if ok else ["测试验证未通过"],
        }
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)


def apply_verified_patch(
    edits: List[Dict[str, Any]],
    patch_id: str,
    *,
    repair_id: str = "",
    task_id: str = "",
    verification: Optional[Dict[str, Any]] = None,
    status: str = "pending",
    mysql_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """把已通过验证的补丁应用到主工作区并保留备份；只写 allowed 路径。"""
    val = validate_edits(edits)
    if not val.get("ok"):
        return {"ok": False, "error": val["error"]}
    live_res = _resolve_edits(ROOT, val["edits"])
    if not live_res.get("ok"):
        return {"ok": False, "error": live_res["error"]}
    backup_dir = ROOT / "evolution_runs" / "hotfix_backups" / patch_id
    backup_dir.mkdir(parents=True, exist_ok=True)
    files_meta = []
    try:
        with _APPLY_LOCK:
            for rel, item in live_res["resolved"].items():
                bpath = backup_dir / rel
                bpath.parent.mkdir(parents=True, exist_ok=True)
                if item["existed"]:
                    bpath.write_text(item["old_content"], encoding="utf-8")
                target = ROOT / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp = target.with_suffix(target.suffix + ".selfheal.tmp")
                tmp.write_text(item["new_content"], encoding="utf-8")
                os.replace(tmp, target)
                files_meta.append({"path": rel, "existed": item["existed"], "backup": str(bpath)})
            heal_store.record_code_patch(
                patch_id, repair_id, task_id, files_meta, verification or {}, str(backup_dir), status,
                mysql_config=mysql_config,
            )
    except Exception as e:
        # 回滚本次已写入文件
        for meta in files_meta:
            try:
                target = ROOT / meta["path"]
                bpath = Path(meta["backup"])
                if meta["existed"] and bpath.exists():
                    target.write_text(bpath.read_text(encoding="utf-8"), encoding="utf-8")
                elif not meta["existed"] and target.exists():
                    target.unlink()
            except Exception:
                pass
        return {"ok": False, "error": f"应用补丁失败: {type(e).__name__}: {e}"}
    return {"ok": True, "patch_id": patch_id, "backup_dir": str(backup_dir), "files": files_meta}


def remember_verified_patch(
    edits: List[Dict[str, Any]],
    patch_id: str,
    *,
    repair_id: str = "",
    task_id: str = "",
    verification: Optional[Dict[str, Any]] = None,
    status: str = "verified_pending",
    mysql_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    heal_store.record_code_patch(
        patch_id, repair_id, task_id, edits, verification or {}, "", status,
        mysql_config=mysql_config,
    )
    return {"ok": True, "patch_id": patch_id, "status": status}


def rollback_code_patch(patch_id: str, mysql_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    patch = heal_store.get_code_patch(patch_id, mysql_config=mysql_config)
    if not patch:
        return {"ok": False, "error": f"补丁不存在: {patch_id}"}
    restored = []
    try:
        with _APPLY_LOCK:
            for meta in patch.get("files") or []:
                rel = _normalize_rel(meta.get("path"))
                if not rel:
                    continue
                target = ROOT / rel
                bpath = Path(meta.get("backup") or "")
                if meta.get("existed") and bpath.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(bpath.read_text(encoding="utf-8"), encoding="utf-8")
                elif not meta.get("existed") and target.exists():
                    target.unlink()
                restored.append(rel)
        conn_cfg = dict(mysql_config) if mysql_config else get_mysql_config()
        import pymysql
        conn = pymysql.connect(
            host=conn_cfg.get("host", "localhost"), port=int(conn_cfg.get("port", 3306)),
            user=conn_cfg.get("user", "root"), password=str(conn_cfg.get("password", "")),
            database=conn_cfg.get("database", "solar_ma"), charset="utf8mb4", autocommit=True,
        )
        try:
            cur = conn.cursor()
            cur.execute("UPDATE selfheal_code_patches SET status='rolled_back', updated_at=NOW() WHERE patch_id=%s", (patch_id,))
            cur.close()
        finally:
            conn.close()
    except Exception as e:
        return {"ok": False, "error": f"回滚失败: {type(e).__name__}: {e}", "restored": restored}
    return {"ok": True, "patch_id": patch_id, "restored": restored}
