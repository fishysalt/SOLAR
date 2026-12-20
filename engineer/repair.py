"""Engineer 自动修复控制器：错误 → 诊断 → 生成修复动作 → 验证 → 固化/回滚。"""

from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import pymysql

from shared.config import ROOT, get_mysql_config
from shared.error_logger import get_error_logger
from shared.text_match import tokenize
from evolution.experience import (
    ensure_evolution_tables,
    list_repairs,
    save_lesson,
    save_repair_record,
)


_in_progress: set = set()
_lock = asyncio.Lock()

class _SupportedToolAgents:
    def __contains__(self, item):
        try:
            from shared.agent_catalog import functional_agent_names
            return str(item) in functional_agent_names()
        except Exception:
            return item in ("creator", "scavenger", "analyst")

    def __iter__(self):
        try:
            from shared.agent_catalog import functional_agent_names
            return iter(functional_agent_names())
        except Exception:
            return iter(("creator", "scavenger", "analyst"))


SUPPORTED_TOOL_AGENTS = _SupportedToolAgents()
WORKSPACE_DEFAULT = str((ROOT / "evolution_runs" / "workspace").resolve()).replace("\\", "/")


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    if not text:
        return None
    text = re.sub(r"```json\s*", "", text)
    text = re.sub(r"```\s*", "", text)
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    start = text.find("{")
    end = text.rfind("}") + 1
    if start >= 0 and end > start:
        try:
            obj = json.loads(text[start:end])
            if isinstance(obj, dict):
                return obj
        except Exception:
            return None
    return None


def _call_llm(engineer, system_prompt: str, user_prompt: str) -> str:
    resp = engineer.client.chat.completions.create(
        model=engineer.model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.1,
        max_tokens=1800,
    )
    return resp.choices[0].message.content or ""


def _missing_tool_name(error_log: Dict[str, Any]) -> str:
    err = error_log.get("error", {}) or {}
    msg = str(err.get("message", ""))
    m = re.search(r"工具不存在[:：]\s*([A-Za-z0-9_]+)", msg)
    if m:
        return m.group(1)
    m = re.search(r"tool[^A-Za-z0-9_]+([A-Za-z0-9_]+)[^A-Za-z0-9_]+not found", msg, re.I)
    if m:
        return m.group(1)
    if err.get("type") == "tool_execution_error" and err.get("tool"):
        return str(err["tool"])
    return ""


def _fallback_actions(error_log: Dict[str, Any], target_agent: str) -> List[Dict[str, Any]]:
    """LLM 不可用/输出无效时的确定性兜底修复。"""
    err = error_log.get("error", {}) or {}
    msg = str(err.get("message", ""))
    original = str(error_log.get("original_task", ""))
    missing = _missing_tool_name(error_log)
    combined = f"{missing} {msg} {original}".lower()
    actions: List[Dict[str, Any]] = []

    missing_l = (missing or "").lower()
    # 只有缺失工具名本身确实像文件写/读工具时才走确定性文件兜底；
    # 避免把 file_checksum / csv_sum 等专用工具错误地替换成 write_file（会静默生成错误工具且验证通过）。
    name_is_write = bool(missing_l) and any(k in missing_l for k in ("write", "save", "append", "create_file", "output_file"))
    name_is_read = bool(missing_l) and any(k in missing_l for k in ("read", "cat", "view", "load_file", "open_file"))
    is_write_task = any(k in combined for k in ("write", "写入", "保存文件", "写文件", "保存到", "输出到")) and (not missing_l or name_is_write)
    if is_write_task:
        tool_name = re.sub(r"[^a-zA-Z0-9_]", "_", missing).lower() if missing else "write_workspace_file"
        if not re.search(r"(write|save|file)", tool_name):
            tool_name = "write_workspace_file"
        code = f'''
def run(**kwargs):
    import os
    from pathlib import Path
    root = Path(os.environ.get("SOLAR_TOOL_WORKSPACE", {WORKSPACE_DEFAULT!r})).resolve()
    root.mkdir(parents=True, exist_ok=True)
    p = kwargs.get("file_path") or kwargs.get("path") or kwargs.get("filename")
    content = kwargs.get("content", "")
    if not p:
        return "缺少 file_path 参数"
    target = (root / str(p)).resolve()
    if root not in target.parents:
        return "拒绝访问 workspace 之外的路径"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(str(content), encoding="utf-8")
    return "写入成功: " + str(target)
'''
        actions.append(
            {
                "type": "generate_local_tool",
                "name": tool_name,
                "description": "将文本写入工作区文件（自动修复生成）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "file_path": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["file_path", "content"],
                },
                "code": code,
                "target_agents": [target_agent] if target_agent in SUPPORTED_TOOL_AGENTS else ["creator"],
                "test_args": {"file_path": "smoke_write.txt", "content": "ok"},
            }
        )
    elif any(k in combined for k in ("read", "读取", "secret", "token", "cat ")) and (not missing_l or name_is_read):
        tool_name = re.sub(r"[^a-zA-Z0-9_]", "_", missing).lower() if missing else "read_workspace_file"
        if not re.search(r"(read|file|cat|读取)", tool_name):
            tool_name = "read_workspace_file"
        code = f'''
def run(**kwargs):
    import os
    from pathlib import Path
    root = Path(os.environ.get("SOLAR_TOOL_WORKSPACE", {WORKSPACE_DEFAULT!r})).resolve()
    p = kwargs.get("file_path") or kwargs.get("path") or kwargs.get("filename")
    if not p:
        return "缺少 file_path 参数"
    target = (root / str(p)).resolve() if not Path(str(p)).is_absolute() else Path(str(p)).resolve()
    if target != root and root not in target.parents:
        return "拒绝访问 workspace 之外的路径"
    if not target.exists():
        return f"文件不存在: {{p}}"
    return target.read_text(encoding="utf-8", errors="replace")[:8000]
'''
        actions.append(
            {
                "type": "generate_local_tool",
                "name": tool_name,
                "description": "读取工作区内的文本文件并返回其内容（自动修复生成）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "file_path": {"type": "string", "description": "工作区内的相对文件路径"},
                    },
                    "required": ["file_path"],
                },
                "code": code,
                "target_agents": [target_agent] if target_agent in SUPPORTED_TOOL_AGENTS else ["creator"],
                "test_args": {"file_path": "smoke.txt"},
            }
        )
    elif "base64" in combined:
        tool_name = "base64_codec"
        code = '''
def run(**kwargs):
    import base64
    text = str(kwargs.get("text", ""))
    mode = str(kwargs.get("mode", "encode")).lower()
    if mode == "decode":
        try:
            return base64.b64decode(text).decode("utf-8", errors="replace")
        except Exception as e:
            return f"解码失败: {e}"
    return base64.b64encode(text.encode("utf-8")).decode("ascii")
'''
        actions.append(
            {
                "type": "generate_local_tool",
                "name": tool_name,
                "description": "Base64 编码/解码工具（mode=encode|decode）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "mode": {"type": "string", "description": "encode 或 decode"},
                    },
                    "required": ["text"],
                },
                "code": code,
                "target_agents": [target_agent] if target_agent in SUPPORTED_TOOL_AGENTS else ["creator"],
                "test_args": {"text": "hello", "mode": "encode"},
            }
        )
    else:
        actions.append(
            {
                "type": "add_lesson",
                "target_agent": target_agent,
                "title": "错误处理经验",
                "lesson": f"此前任务失败于 {err.get('type')}: {msg[:200]}。请检查工具名/参数与可用工具列表，必要时先说明能力缺口，避免重复相同调用。",
                "keywords": tokenize(f"{original} {err.get('tool','')} {msg}")[:60],
            }
        )
    return actions


def _normalize_actions(actions: Any, error_log: Dict[str, Any], target_agent: str) -> List[Dict[str, Any]]:
    if not isinstance(actions, list):
        actions = []
    normalized: List[Dict[str, Any]] = []
    for a in actions:
        if not isinstance(a, dict):
            continue
        t = a.get("type") or a.get("action")
        if t in ("generate_local_tool", "generate_tool", "tool_generation"):
            a = dict(a)
            a["type"] = "generate_local_tool"
            agents = a.get("target_agents") or [target_agent]
            if target_agent in SUPPORTED_TOOL_AGENTS and target_agent not in agents:
                agents = list(agents) + [target_agent]
            a["target_agents"] = agents
            normalized.append(a)
        elif t in ("add_lesson", "lesson", "record_experience"):
            a = dict(a)
            a["type"] = "add_lesson"
            a.setdefault("target_agent", target_agent)
            normalized.append(a)
        elif t in ("create_mcp_tool", "mcp_tool", "mcp_config"):
            a = dict(a)
            a["type"] = "create_mcp_tool"
            normalized.append(a)
    return normalized


async def _llm_propose_actions(engineer, error_log: Dict[str, Any], target_agent: str) -> Dict[str, Any]:
    err = error_log.get("error", {}) or {}
    similar = []
    try:
        for r in list_repairs(limit=50):
            if r.get("fingerprint") == error_log.get("fingerprint") and r.get("error_id") != error_log.get("error_id"):
                similar.append(
                    {
                        "error_id": r.get("error_id"),
                        "diagnosis": r.get("diagnosis"),
                        "actions": r.get("actions"),
                        "status": r.get("status"),
                    }
                )
    except Exception:
        pass

    system_prompt = (
        "你是 SOLAR_MA 的自进化引擎 Engineer。你的任务是诊断其他 Agent 的失败，"
        "并产出可立即生效、可验证的修复动作。只返回严格 JSON（不要 markdown）。\n"
        "可选 action 类型：\n"
        "1) generate_local_tool: {type,name,description,parameters,code,target_agents,test_args}\n"
        "   - code 必须是纯 Python 标准库实现，定义 `def run(**kwargs) -> str`；\n"
        f"   - 读写文件时 workspace 根目录必须是 os.environ.get('SOLAR_TOOL_WORKSPACE', {WORKSPACE_DEFAULT!r})，禁止用 Path.cwd()；\n"
        "   - 不要访问 workspace 之外的文件，不要依赖网络；\n"
        "   - test_args 必须能通过冒烟测试；target_agents 只能是 creator/scavenger（按出错 agent 填）；\n"
        "   - 错误是工具不存在时，生成工具的 name 必须等于 agent 尝试调用的工具名，参数名要匹配原始 args。\n"
        "2) add_lesson: {type,target_agent,lesson,keywords} 写入目标 Agent 的经验库（后续任务自动注入上下文）。\n"
        "3) create_mcp_tool: {type,agent_name,tool_name,server_name,server_type,command,args,base_url,headers,description,parameters}。\n"
        "如果错误是工具不存在/工具调用失败，应生成目标 Agent 缺少的工具（名称尽量贴合 agent 尝试调用的工具名/参数）。\n"
        "返回 JSON 格式："
        '{"diagnosis":"...","root_cause":"...","actions":[...],"confidence":0.0}'
    )
    user_prompt = json.dumps(
        {
            "target_agent": target_agent,
            "error": error_log,
            "similar_past_repairs": similar[:5],
        },
        ensure_ascii=False,
        default=str,
    )[:9000]
    try:
        raw = await asyncio.to_thread(_call_llm, engineer, system_prompt, user_prompt)
        parsed = _extract_json(raw) or {}
        return parsed
    except Exception as e:
        return {"diagnosis": f"LLM 诊断失败: {e}", "actions": [], "llm_error": str(e)}


def _verify_generated_tool(tool_name: str, target_agents: List[str], mysql_config: Dict[str, Any]) -> Dict[str, Any]:
    from shared.tools.factory import GENERATED_DIR

    path = GENERATED_DIR / f"{tool_name}.py"
    exists_file = path.exists()
    rows_ok = True
    found = []
    try:
        conn = pymysql.connect(
            host=mysql_config.get("host", "localhost"),
            port=int(mysql_config.get("port", 3306)),
            user=mysql_config.get("user", "root"),
            password=str(mysql_config.get("password", "")),
            database=mysql_config.get("database", "solar_ma"),
            charset="utf8mb4",
        )
        cur = conn.cursor()
        for agent in target_agents:
            cur.execute(
                "SELECT is_available FROM builtin_agent_tools WHERE agent_name=%s AND tool_name=%s",
                (agent, tool_name),
            )
            row = cur.fetchone()
            if not row or not row[0]:
                rows_ok = False
            else:
                found.append(agent)
        cur.close()
        conn.close()
    except Exception as e:
        rows_ok = False
    return {"tool": tool_name, "file_exists": exists_file, "registered_agents": found, "ok": exists_file and rows_ok}


def _replay_generated_tool(tool_name: str, args: Dict[str, Any], timeout: int = 20) -> Dict[str, Any]:
    """用原始失败调用的参数重放生成工具，作为修复验证闸门的一部分。"""
    import subprocess
    import sys
    import shutil
    import tempfile

    args_literal = repr(json.dumps(args, ensure_ascii=False, default=str))
    script = (
        "import json, sys, importlib\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        f"m = importlib.import_module('shared.tools.generated.{tool_name}')\n"
        f"args = json.loads({args_literal})\n"
        "print('__RESULT__' + str(m.TOOL.func(**args)))\n"
    )
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    # 在 workspace 副本中重放，避免验证过程对真实任务工作区产生副作用
    temp_ws = None
    ws = os.getenv("SOLAR_TOOL_WORKSPACE")
    if ws and Path(ws).exists():
        try:
            temp_ws = tempfile.mkdtemp(prefix="solar_replay_ws_")
            shutil.copytree(ws, temp_ws, dirs_exist_ok=True)
            env["SOLAR_TOOL_WORKSPACE"] = temp_ws
        except Exception:
            temp_ws = None
    try:
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"重放超时 ({timeout}s)"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    finally:
        if temp_ws:
            try:
                shutil.rmtree(temp_ws, ignore_errors=True)
            except Exception:
                pass
    if proc.returncode != 0 or "__RESULT__" not in proc.stdout:
        return {"ok": False, "returncode": proc.returncode, "stderr": proc.stderr[-1000:]}
    output = proc.stdout.split("__RESULT__", 1)[1].strip()
    bad_prefix = re.match(r"^\s*(error\b|❌|not found\b|missing\b|文件不存在|拒绝访问|failed\b)", output, re.I)
    return {"ok": bool(output) and not bad_prefix, "output": output[:1000]}


async def repair_error(engineer, error_id: str) -> Dict[str, Any]:
    """执行一次完整的自动修复（可并发调用，同一 error_id 去重）。"""
    if error_id in _in_progress:
        return {"status": "in_progress", "error_id": error_id}
    _in_progress.add(error_id)
    logger = get_error_logger()
    mysql_cfg = get_mysql_config("engineer")
    try:
        ensure_evolution_tables(mysql_cfg)
        error_log = logger.get_error(error_id)
        if not error_log:
            return {"status": "error", "error": f"错误 {error_id} 不存在"}
        if error_log.get("status") == "fixed":
            return {"status": "already_fixed", "error_id": error_id}
        target_agent = error_log.get("agent", "")
        if target_agent == "engineer":
            return {"status": "skipped", "reason": "engineer 自身错误不递归自修复"}

        logger.update_repair(error_id, {"at": datetime.now().isoformat(), "stage": "diagnosing"}, status="repairing")

        proposal = await _llm_propose_actions(engineer, error_log, target_agent)
        diagnosis = str(proposal.get("diagnosis") or proposal.get("root_cause") or "")
        actions = _normalize_actions(proposal.get("actions"), error_log, target_agent)

        # 兜底：LLM 没给出有效动作时使用确定性修复
        if not actions:
            actions = _fallback_actions(error_log, target_agent)
            if not diagnosis:
                diagnosis = "LLM 未返回有效动作，使用确定性兜底修复"

        executed: List[Dict[str, Any]] = []
        verification: Dict[str, Any] = {"generated_tools": [], "lessons": [], "mcp_tools": []}
        errors: List[str] = []
        lessons_to_add: List[Dict[str, Any]] = []
        generated_ok = False

        from shared.tools.builtin.create_mcp_tool import create_mcp_tool as _create_mcp
        from shared.tools.factory import generate_local_tool, rollback_generated_tool

        err = error_log.get("error", {}) or {}
        base_lesson = (
            f"此前类似任务因 {err.get('type', 'error')} 失败：{str(err.get('message', ''))[:180]}。"
            "修复动作：{action_desc}。下次请直接按经验与可用工具处理。"
        )

        for action in actions:
            atype = action.get("type")
            if atype == "generate_local_tool":
                name = str(action.get("name") or "")
                # 如果是工具不存在错误，优先沿用 agent 尝试调用的工具名
                missing = _missing_tool_name(error_log)
                if missing and not re.search(r"[^A-Za-z0-9_]", missing):
                    name = missing
                code = str(action.get("code") or "")
                params = action.get("parameters")
                if isinstance(params, str):
                    try:
                        params = json.loads(params)
                    except Exception:
                        params = None
                agents = action.get("target_agents") or ([target_agent] if target_agent in SUPPORTED_TOOL_AGENTS else ["creator"])
                agents = [a for a in agents if a in SUPPORTED_TOOL_AGENTS]
                test_args = action.get("test_args") or action.get("test") or {}
                if isinstance(test_args, str):
                    try:
                        test_args = json.loads(test_args)
                    except Exception:
                        test_args = {}
                if not name or not code:
                    errors.append("generate_local_tool 缺少 name/code")
                    continue
                def _do_generate(gen_action: Dict[str, Any], forced_name: str = None):
                    gname = forced_name or str(gen_action.get("name") or "")
                    gcode = str(gen_action.get("code") or "")
                    gparams = gen_action.get("parameters")
                    if isinstance(gparams, str):
                        try:
                            gparams = json.loads(gparams)
                        except Exception:
                            gparams = None
                    g_agents = gen_action.get("target_agents") or ([target_agent] if target_agent in SUPPORTED_TOOL_AGENTS else ["creator"])
                    g_agents = [a for a in g_agents if a in SUPPORTED_TOOL_AGENTS] or ([target_agent] if target_agent in SUPPORTED_TOOL_AGENTS else ["creator"])
                    g_targs = gen_action.get("test_args") or gen_action.get("test") or {}
                    if isinstance(g_targs, str):
                        try:
                            g_targs = json.loads(g_targs)
                        except Exception:
                            g_targs = {}
                    raw_res = generate_local_tool(
                        name=gname,
                        description=str(gen_action.get("description") or gname),
                        code=gcode,
                        parameters=gparams or {"type": "object", "properties": {}, "required": []},
                        target_agents=g_agents,
                        test_args=g_targs,
                        mysql_config=mysql_cfg,
                    )
                    return json.loads(raw_res)

                try:
                    res = _do_generate(action, forced_name=name)
                except Exception as e:
                    res = {"status": "error", "error": str(e)}
                # LLM 生成失败（语法/冒烟测试/注册校验）时自动退回确定性兜底实现
                if res.get("status") != "ok":
                    fb_actions = [x for x in _fallback_actions(error_log, target_agent) if x.get("type") == "generate_local_tool"]
                    if fb_actions:
                        try:
                            res = _do_generate(fb_actions[0], forced_name=name or fb_actions[0].get("name"))
                            executed.append({"type": "generate_local_tool_fallback", "name": res.get("tool_name", name), "result": res})
                        except Exception as e:
                            res = {"status": "error", "error": f"{res.get('error')}; fallback failed: {e}"}
                executed.append({"type": atype, "name": name, "result": res})
                if res.get("status") == "ok":
                    tool_name = res.get("tool_name", name)
                    tool_agents = res.get("target_agents", agents)
                    ver = _verify_generated_tool(tool_name, tool_agents, mysql_cfg)
                    err_args = err.get("args") if isinstance(err.get("args"), dict) else {}
                    if ver.get("ok") and err_args and missing:
                        replay = _replay_generated_tool(tool_name, err_args)
                        ver["replay"] = replay
                        ver["ok"] = bool(ver.get("ok") and replay.get("ok"))
                        if not replay.get("ok"):
                            # 回滚不可用的 LLM 生成工具，改用确定性兜底实现重新生成同名工具
                            try:
                                rollback_generated_tool(tool_name, tool_agents, mysql_config=mysql_cfg)
                            except Exception:
                                pass
                            fb_actions = [x for x in _fallback_actions(error_log, target_agent) if x.get("type") == "generate_local_tool"]
                            if fb_actions:
                                res = _do_generate(fb_actions[0], forced_name=tool_name)
                                tool_agents = res.get("target_agents", tool_agents)
                                ver = _verify_generated_tool(tool_name, tool_agents, mysql_cfg)
                                ver["replay"] = _replay_generated_tool(tool_name, err_args)
                                ver["ok"] = bool(ver.get("ok") and ver["replay"].get("ok"))
                                executed.append({"type": "generate_local_tool_fallback", "name": tool_name, "result": res})
                    verification["generated_tools"].append(ver)
                    if ver.get("ok"):
                        generated_ok = True
                        desc = f"已生成并注册工具 {tool_name}（参数：{json.dumps((params or {}).get('properties', {}), ensure_ascii=False)[:200]}），可直接调用它。"
                        for ta in tool_agents:
                            lessons_to_add.append(
                                {
                                    "target_agent": ta,
                                    "lesson": f"此前任务失败原因：{str(err.get('message',''))[:160]}。{desc}",
                                    "keywords": tokenize(f"{error_log.get('original_task','')} {tool_name} {err.get('message','')}")[:60],
                                    "error_id": error_id,
                                    "fingerprint": error_log.get("fingerprint", ""),
                                }
                            )
                    else:
                        errors.append(f"生成工具 {tool_name} 注册校验失败")
                        try:
                            rollback_generated_tool(tool_name, tool_agents, mysql_config=mysql_cfg)
                        except Exception:
                            pass
                else:
                    errors.append(f"生成工具失败: {res.get('error')}")

            elif atype == "add_lesson":
                ta = action.get("target_agent") or target_agent
                lesson = str(action.get("lesson") or "").strip()
                if not lesson:
                    continue
                kw = action.get("keywords")
                if isinstance(kw, str):
                    kw = tokenize(kw)[:60]
                lessons_to_add.append(
                    {
                        "target_agent": ta,
                        "lesson": lesson,
                        "keywords": kw if isinstance(kw, list) and kw else tokenize(f"{error_log.get('original_task','')} {lesson}")[:60],
                        "error_id": error_id,
                        "fingerprint": error_log.get("fingerprint", ""),
                    }
                )
                executed.append({"type": atype, "target_agent": ta, "lesson": lesson[:300]})

            elif atype == "create_mcp_tool":
                try:
                    res = _create_mcp(
                        agent_name=action.get("agent_name") or target_agent,
                        tool_name=action.get("tool_name") or action.get("name") or "mcp_tool",
                        server_name=action.get("server_name") or "custom",
                        server_type=action.get("server_type") or "stdio",
                        command=action.get("command"),
                        args=action.get("args"),
                        base_url=action.get("base_url"),
                        headers=action.get("headers"),
                        description=action.get("description"),
                        parameters=action.get("parameters"),
                        timeout=int(action.get("timeout", 240)),
                        extra_metadata=action.get("extra_metadata"),
                    )
                    verification["mcp_tools"].append({"ok": res.startswith("✅"), "message": res})
                    executed.append({"type": atype, "result": res})
                except Exception as e:
                    errors.append(f"create_mcp_tool 失败: {e}")

        # 写入 lessons（去重字段）
        for item in lessons_to_add:
            try:
                lid = save_lesson(
                    target_agent=item["target_agent"],
                    instruction_hint=error_log.get("original_task", ""),
                    lesson=item["lesson"],
                    error_id=error_id,
                    fingerprint=error_log.get("fingerprint", ""),
                    keywords=item.get("keywords"),
                    mysql_config=mysql_cfg,
                )
                verification["lessons"].append({"id": lid, "target_agent": item["target_agent"]})
            except Exception as e:
                errors.append(f"写入经验失败: {e}")

        actions_ok = generated_ok or bool(verification["lessons"]) or any(m.get("ok") for m in verification["mcp_tools"])
        status = "fixed" if actions_ok else "repair_failed"
        verification["errors"] = errors
        repair_payload = {
            "at": datetime.now().isoformat(),
            "by": "engineer",
            "diagnosis": diagnosis,
            "actions": executed,
            "verification": verification,
            "status": status,
        }
        logger.update_repair(error_id, repair_payload, status=status)
        save_repair_record(
            error_id=error_id,
            fingerprint=error_log.get("fingerprint", ""),
            agent=target_agent,
            original_task=error_log.get("original_task", ""),
            diagnosis=diagnosis,
            actions=executed,
            verification=verification,
            status=status,
            mysql_config=mysql_cfg,
        )
        print(f"[engineer] repair {error_id} -> {status} actions={len(executed)} errors={errors}")
        return {
            "status": status,
            "error_id": error_id,
            "diagnosis": diagnosis,
            "actions": executed,
            "verification": verification,
            "llm_error": proposal.get("llm_error"),
        }
    except Exception as e:
        try:
            logger.update_repair(error_id, {"at": datetime.now().isoformat(), "error": str(e)}, status="repair_failed")
            save_repair_record(
                error_id=error_id,
                agent="",
                original_task="",
                diagnosis=f"repair exception: {e}",
                actions=[],
                verification={"error": str(e)},
                status="repair_failed",
                mysql_config=mysql_cfg,
            )
        except Exception:
            pass
        return {"status": "error", "error_id": error_id, "error": str(e)}
    finally:
        _in_progress.discard(error_id)
