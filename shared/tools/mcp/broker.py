"""MCP Broker：让 SOLAR/Engineer 按需从托管平台发现、获取、验证并调用 MCP。

当前适配器：
- BailianAdapter：阿里云百炼 MCP API（官方 MCP 列表/推荐/开通/工具/调用）
- TencentAdapter：腾讯云 MCP 广场 Local 模式（官方 uvx/npx 包白名单，SecretId/SecretKey/Region）

安全原则：
- 平台密钥只在本模块内解析使用，不进入 LLM prompt/日志/活动信息流；
- 默认只允许只读/查询类工具，付费生成/删除/执行命令类工具默认过滤；
- 获取的 MCP 可注册给目标 Agent（Creator/Scavenger 走共享 DB + 热重载），可回滚；
- 所有外部平台调用均有超时，失败不阻塞主流程。
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pymysql
import requests

ROOT = Path(__file__).resolve().parents[3]

PAID_RISK_KEYWORDS = (
    "generate", "generation", "video", "image_gen", "text_to_image", "text_to_video",
    "music", "voice_clone", "audio", "tts", "create_tts", "pay", "purchase", "order",
    "delete", "destroy", "terminate", "reboot", "reset", "runcommand", "run_command",
    "putobject", "putstring", "write_file", "exec_command", "apply_patch", "apply_changes",
    "audit", "transcode", "compress",
)


def _load_env_file(path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not path.exists():
        return out
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except Exception:
        pass
    return out


def _env() -> Dict[str, str]:
    env = dict(os.environ)
    # 后加载的覆盖先加载的；engineer/.env 作为平台凭证主要来源
    for p in (ROOT / ".env", ROOT / "creator" / ".env", ROOT / "scavenger" / ".env", ROOT / "engineer" / ".env"):
        for k, v in _load_env_file(p).items():
            if v and not env.get(k):
                env[k] = v
            elif v and p == ROOT / "engineer" / ".env":
                env[k] = v
    return env


def _field(env: Dict[str, str], *names: str) -> str:
    for n in names:
        v = env.get(n)
        if v:
            return v.strip()
    return ""


def broker_disabled() -> bool:
    return str(os.getenv("SOLAR_DISABLE_MCP_BROKER", "0")).lower() in ("1", "true", "on", "yes")


def _mysql_cfg() -> Dict[str, Any]:
    try:
        from shared.config import get_mysql_config
        return get_mysql_config()
    except Exception:
        return {"host": "localhost", "port": 3306, "user": "root", "password": "", "database": "solar_ma"}


def _db_conn():
    cfg = _mysql_cfg()
    return pymysql.connect(
        host=cfg.get("host", "localhost"), port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"), password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"), charset="utf8mb4",
        autocommit=True, cursorclass=pymysql.cursors.DictCursor,
    )


def _ensure_broker_tables() -> None:
    conn = _db_conn()
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS mcp_broker_acquisitions (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                provider VARCHAR(40) NOT NULL,
                server_ref VARCHAR(120) NOT NULL,
                server_name VARCHAR(120) DEFAULT '',
                target_agent VARCHAR(50) DEFAULT '',
                tools_json LONGTEXT,
                status VARCHAR(30) DEFAULT 'active',
                meta_json LONGTEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                KEY idx_target (target_agent, provider, server_ref)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.close()
    finally:
        conn.close()


def _risk_level(server_name: str, tool_names: List[str], description: str = "") -> str:
    text = f"{server_name} {description} {' '.join(tool_names)}".lower()
    hits = [k for k in PAID_RISK_KEYWORDS if k in text]
    return "high" if hits else "low"


def _read_only_tool(tool_name: str, description: str = "") -> bool:
    """默认只读/查询类判断：允许 Describe/Get/List/Query/Search/Read/Fetch 等前缀。"""
    name = str(tool_name or "").strip()
    low = name.lower()
    if any(k in low for k in (
        "delete", "remove", "terminate", "reboot", "reset", "runcommand", "run_command",
        "execute", "exec", "write", "put", "create", "update", "modify", "apply", "stop",
        "start", "restart", "kill", "invoke", "transcode", "audit", "clone", "copyobject",
        "upload", "download", "set", "enable", "disable", "release", "modify", "pay",
        "purchase", "generate", "generate_video", "text_to_audio", "text_to_image",
    )):
        return False
    prefixes = ("describe", "get", "list", "query", "search", "read", "fetch", "lookup",
                "find", "check", "weather", "maps_", "amap_", "websearch", "web_search",
                "copyright", "internet", "convert_", "dict_", "ocr_parse",
                "analyze_", "calculate_", "text_", "regex_", "json_")
    return low.startswith(prefixes) or low in ("websearch", "amap_weather_query")


def _normalize_schema(schema: Any) -> Dict[str, Any]:
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    out = schema.copy()
    out.setdefault("type", "object")
    if out.get("type") == "object" and "properties" not in out:
        out["properties"] = {}
    return out


def _probe_http_mcp(name: str, base_url: str, headers: Dict[str, str], timeout: float = 25.0) -> Tuple[bool, List[Dict[str, Any]], str]:
    def send(method: str, params: Dict[str, Any], rid: Any = "auto"):
        body: Dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if rid != "none":
            body["id"] = str(time.time_ns()) if rid == "auto" else rid
        try:
            r = requests.post(base_url.rstrip("/"), headers=headers, json=body, timeout=timeout)
        except Exception as e:
            return None, f"{type(e).__name__}: {e}"
        if r.status_code != 200:
            return None, f"HTTP {r.status_code}"
        try:
            data = r.json()
        except Exception as e:
            return None, f"non-json: {e}"
        if isinstance(data, dict) and "error" in data:
            return None, str(data["error"])[:250]
        return data.get("result") if isinstance(data, dict) else None, ""
    init_res, err = send("initialize", {
        "protocolVersion": "2024-11-05", "capabilities": {},
        "clientInfo": {"name": "solar-broker", "version": "1.0"},
    })
    if err or not init_res:
        return False, [], err or "initialize 无响应"
    send("notifications/initialized", {}, rid="none")
    tools_res, err = send("tools/list", {})
    if err or tools_res is None:
        return False, [], err or "tools/list 无响应"
    tools = tools_res.get("tools", []) if isinstance(tools_res, dict) else []
    return True, tools, ""


def _probe_stdio_mcp(command: str, args: List[str], env: Dict[str, str], timeout: float = 45.0) -> Tuple[bool, List[Dict[str, Any]], str]:
    merged_env = {**os.environ, **{k: v for k, v in env.items() if isinstance(v, str)}}
    proc = None
    try:
        proc = subprocess.Popen(
            [command] + list(args or []), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="ignore", env=merged_env,
        )
        outq: "queue.Queue[str]" = queue.Queue()
        errs: List[str] = []
        threading.Thread(target=lambda: [outq.put(l) for l in iter(proc.stdout.readline, "")], daemon=True).start()
        threading.Thread(target=lambda: [errs.append(l.rstrip()) for l in iter(proc.stderr.readline, "")], daemon=True).start()

        def send(msg: Dict[str, Any]):
            proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
            proc.stdin.flush()

        def wait(rid: str, tmo: float):
            end = time.time() + tmo
            while time.time() < end:
                try:
                    line = outq.get(timeout=max(0.1, end - time.time()))
                except queue.Empty:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if obj.get("id") == rid:
                    return obj
            return None

        send({"jsonrpc": "2.0", "id": "init", "method": "initialize",
              "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                         "clientInfo": {"name": "solar-broker", "version": "1.0"}}})
        r = wait("init", timeout)
        if not r or "error" in r:
            detail = (" | ".join(errs[-2:]))[:220] if errs else ""
            return False, [], f"initialize 失败/超时 {detail}".strip()
        send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        send({"jsonrpc": "2.0", "id": "tools", "method": "tools/list", "params": {}})
        r = wait("tools", max(10.0, timeout * 0.5))
        if not r or "error" in r:
            return False, [], f"tools/list 失败: {str((r or {}).get('error') or 'timeout')[:200]}"
        tools = (r.get("result") or {}).get("tools", []) if isinstance(r.get("result"), dict) else []
        return True, tools, ""
    except Exception as e:
        return False, [], f"{type(e).__name__}: {e}"
    finally:
        if proc is not None:
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=8)
                else:
                    proc.kill()
            except Exception:
                pass
            for s in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    s.close()
                except Exception:
                    pass


class BailianAdapter:
    provider = "bailian"

    def __init__(self, env: Optional[Dict[str, str]] = None):
        self.env = env or _env()
        self.workspace = _field(self.env, "BAILIAN_WORKSPACE_ID", "DASHSCOPE_WORKSPACE_ID")
        self.api_key = _field(self.env, "DASHSCOPE_API_KEY", "BAILIAN_API_KEY")
        self.base = f"https://{self.workspace}.cn-beijing.maas.aliyuncs.com/api/v1/mcp/servers" if self.workspace else ""

    def available(self) -> bool:
        return bool(self.workspace and self.api_key)

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}

    def _req(self, method: str, path: str, *, params=None, body=None, timeout: float = 25.0) -> Dict[str, Any]:
        if not self.available():
            return {"success": False, "error_msg": "缺少 BAILIAN_WORKSPACE_ID 或 DASHSCOPE_API_KEY"}
        try:
            r = requests.request(method, self.base + path, headers=self._headers(), params=params, json=body, timeout=timeout)
            if r.status_code >= 400:
                return {"success": False, "error_msg": f"HTTP {r.status_code}: {r.text[:200]}"}
            obj = r.json()
            return obj if isinstance(obj, dict) else {"success": False, "error_msg": "non-dict response"}
        except Exception as e:
            return {"success": False, "error_msg": f"{type(e).__name__}: {e}"}

    def list_servers(self, keywords: str = "", type_: str = "", page_size: int = 20) -> Dict[str, Any]:
        params: Dict[str, Any] = {"pageNo": 1, "pageSize": max(1, min(100, int(page_size or 20)))}
        if keywords:
            params["keywords"] = keywords
        if type_:
            params["type"] = type_
        return self._req("GET", "/list", params=params)

    def recommend(self, query: str, top_n: int = 6) -> Dict[str, Any]:
        return self._req("GET", "/tools/recommend", params={"query": query, "topN": max(1, min(20, int(top_n or 6)))})

    def get_server(self, mcp_code: str) -> Dict[str, Any]:
        return self._req("GET", f"/{mcp_code}")

    def list_tools(self, mcp_code: str) -> Dict[str, Any]:
        return self._req("GET", f"/{mcp_code}/tools")

    def activate(self, mcp_code: str) -> Dict[str, Any]:
        return self._req("POST", f"/{mcp_code}/activate", body={})

    def deactivate(self, mcp_code: str) -> Dict[str, Any]:
        return self._req("POST", f"/{mcp_code}/deactivate", body={})

    def call_tool_via_api(self, mcp_code: str, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        return self._req("POST", f"/{mcp_code}/tools/call", body={"tool_name": tool_name, "arguments": arguments}, timeout=90.0)

    def endpoint_for(self, mcp_code: str, detail: Optional[Dict[str, Any]] = None) -> str:
        detail = detail or {}
        ep = detail.get("dashscope_endpoint")
        if ep:
            return ep
        return f"https://{self.workspace}.cn-beijing.maas.aliyuncs.com/api/v1/mcps/{mcp_code}/mcp"

    def search(self, query: str, top_n: int = 6) -> List[Dict[str, Any]]:
        if not self.available():
            return []
        rec = self.recommend(query, top_n=top_n)
        if not rec.get("success"):
            return []
        items = rec.get("data") if isinstance(rec.get("data"), list) else []
        out: List[Dict[str, Any]] = []
        details: Dict[str, Dict[str, Any]] = {}
        for item in items[:max(1, top_n)]:
            if not isinstance(item, dict):
                continue
            code = str(item.get("mcp_code") or "")
            tool_name = str(item.get("tool_name") or "")
            if not code or not tool_name:
                continue
            if code not in details:
                d = self.get_server(code)
                details[code] = d.get("data") if isinstance(d.get("data"), dict) else {}
            detail = details.get(code) or {}
            desc = str(item.get("tool_description") or detail.get("description") or "")
            risk = _risk_level(str(detail.get("server_name") or code), [tool_name], desc)
            out.append({
                "provider": self.provider,
                "server_ref": code,
                "server_name": str(detail.get("server_name") or code),
                "server_status": str(detail.get("server_status") or ""),
                "server_type": str(detail.get("server_type") or ""),
                "is_onekey": bool((detail.get("meta_info") or {}).get("is_onekey")),
                "tool_name": tool_name,
                "description": desc[:300],
                "input_schema": _normalize_schema(item.get("tool_input_schema") or {}),
                "risk": risk,
                "read_only": _read_only_tool(tool_name, desc),
            })
        return out

    def acquire(self, server_ref: str, tool_names: Optional[List[str]] = None,
                allow_paid: bool = False, allow_activate: bool = True) -> Dict[str, Any]:
        detail_resp = self.get_server(server_ref)
        if not detail_resp.get("success"):
            return {"ok": False, "provider": self.provider, "server_ref": server_ref,
                    "error": detail_resp.get("error_msg") or "查询 MCP 详情失败"}
        detail = detail_resp.get("data") if isinstance(detail_resp.get("data"), dict) else {}
        server_name = str(detail.get("server_name") or server_ref)
        status = str(detail.get("server_status") or "")
        description = str(detail.get("description") or "")
        if status != "ACTIVATED":
            if not allow_activate:
                return {"ok": False, "provider": self.provider, "server_ref": server_ref,
                        "error": f"MCP 未开通({status})且策略不允许自动开通"}
            if not allow_paid and _risk_level(server_name, [], description) == "high":
                return {"ok": False, "provider": self.provider, "server_ref": server_ref,
                        "error": "高风险/付费类 MCP 需显式允许开通"}
            act = self.activate(server_ref)
            if not act.get("success"):
                return {"ok": False, "provider": self.provider, "server_ref": server_ref,
                        "error": act.get("error_msg") or "开通 MCP 失败"}
            # 轮询等待开通完成（最多 25 秒）
            for _ in range(10):
                time.sleep(2.0)
                d2 = self.get_server(server_ref)
                detail = d2.get("data") if isinstance(d2.get("data"), dict) else detail
                status = str(detail.get("server_status") or "")
                if status == "ACTIVATED":
                    break
        endpoint = self.endpoint_for(server_ref, detail)
        headers = {"Authorization": f"Bearer {self.api_key}"}
        ok, tools, err = _probe_http_mcp(server_name, endpoint, headers)
        if not ok:
            return {"ok": False, "provider": self.provider, "server_ref": server_ref,
                    "error": f"MCP 探测失败: {err}"}
        selected = []
        wanted = set(str(x) for x in (tool_names or []) if x)
        for t in tools:
            if not isinstance(t, dict) or not t.get("name"):
                continue
            tn = str(t["name"])
            if wanted and tn not in wanted:
                continue
            if not allow_paid and not _read_only_tool(tn, str(t.get("description") or "")):
                continue
            selected.append({
                "name": tn,
                "description": str(t.get("description") or "")[:2000],
                "input_schema": _normalize_schema(t.get("inputSchema") or {}),
            })
        if not selected:
            return {"ok": False, "provider": self.provider, "server_ref": server_ref,
                    "error": "未找到符合策略的工具（默认只允许只读/查询工具）"}
        return {
            "ok": True,
            "provider": self.provider,
            "server_ref": server_ref,
            "server_name": server_name,
            "status": status or "ACTIVATED",
            "endpoint": endpoint,
            "config": {
                "server_type": "http",
                "base_url": endpoint,
                "headers": headers,
                "env": {},
                "timeout": 240,
                "tools": selected,
                "server_name": server_name,
                "provider_server_ref": server_ref,
            },
            "tools": [t["name"] for t in selected],
        }

    def call_tool(self, server_ref: str, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        detail_resp = self.get_server(server_ref)
        detail = detail_resp.get("data") if isinstance(detail_resp.get("data"), dict) else {}
        endpoint = self.endpoint_for(server_ref, detail)
        headers = {"Authorization": f"Bearer {self.api_key}"}
        ok, tools, err = _probe_http_mcp(server_ref, endpoint, headers)
        if not ok:
            return {"ok": False, "error": err}
        # 直接 JSON-RPC tools/call
        body = {
            "jsonrpc": "2.0", "id": str(time.time_ns()), "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments or {}},
        }
        try:
            r = requests.post(endpoint.rstrip("/"), headers=headers, json=body, timeout=90)
            if r.status_code != 200:
                return {"ok": False, "error": f"HTTP {r.status_code}"}
            obj = r.json()
            if isinstance(obj, dict) and obj.get("error"):
                return {"ok": False, "error": str(obj["error"])[:300]}
            result = obj.get("result") if isinstance(obj, dict) else obj
            text_parts = []
            if isinstance(result, dict):
                for c in result.get("content", []) or []:
                    if isinstance(c, dict) and c.get("type") == "text":
                        text_parts.append(str(c.get("text", "")))
            return {"ok": True, "result": "\n".join(text_parts) or str(result)[:4000],
                    "is_error": bool(result.get("isError")) if isinstance(result, dict) else False}
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}


class TencentAdapter:
    provider = "tencent"

    # 腾讯云 MCP 广场 Local 模式白名单（已实测可启动；uvx 包固定 mcp<2 兼容旧版写法）
    CATALOG: List[Dict[str, Any]] = [
        {
            "server_ref": "tencent-cvm",
            "server_name": "TencentCVM",
            "description": "腾讯云 CVM 云服务器/网络/监控查询与管理（只读工具优先）",
            "keywords": ["cvm", "云服务器", "实例", "腾讯云", "服务器", "云资源", "监控", "网络", "vpc", "安全组"],
            "command": "uvx",
            "args": ["--with", "mcp<2", "mcp-server-cvm"],
            "verified": True,
        },
        {
            "server_ref": "tencent-tat",
            "server_name": "TencentTAT",
            "description": "腾讯云自动化助手 TAT 命令执行与任务查询（默认仅开放 QueryTask 只读工具）",
            "keywords": ["tat", "自动化助手", "远程命令", "云服务器命令", "任务查询", "腾讯云"],
            "command": "uvx",
            "args": ["--with", "mcp<2", "mcp-server-tat"],
            "verified": True,
        },
        {
            "server_ref": "tencent-cos",
            "server_name": "TencentCOS",
            "description": "腾讯云对象存储 COS 与数据万象（只读查询/读取工具优先）",
            "keywords": ["cos", "对象存储", "存储桶", "bucket", "文件", "腾讯云", "图片信息", "数据集"],
            "command": os.getenv("TENCENT_NPX_CMD", "C:/Program Files/nodejs/npx.cmd") if os.name == "nt" else "npx",
            "args": ["-y", "cos-mcp"],
            "verified": True,
        },
    ]

    def __init__(self, env: Optional[Dict[str, str]] = None):
        self.env = env or _env()
        self.secret_id = _field(self.env, "TENCENTCLOUD_SECRET_ID", "TENCENT_SECRET_ID", "SecretId")
        self.secret_key = _field(self.env, "TENCENTCLOUD_SECRET_KEY", "TENCENT_SECRET_KEY", "SecretKey")
        self.region = _field(self.env, "TENCENTCLOUD_REGION", "TENCENT_REGION") or "ap-guangzhou"

    def available(self) -> bool:
        return bool(self.secret_id and self.secret_key)

    def _env_for_child(self) -> Dict[str, str]:
        return {
            "TENCENTCLOUD_SECRET_ID": self.secret_id,
            "TENCENTCLOUD_SECRET_KEY": self.secret_key,
            "TENCENTCLOUD_REGION": self.region,
        }

    def search(self, query: str, top_n: int = 6) -> List[Dict[str, Any]]:
        if not self.available():
            return []
        q = str(query or "").lower()
        q_tokens = [t for t in re.findall(r"[a-z0-9_]{2,}|[\u4e00-\u9fff]{2,}", q) if t]
        out = []
        for entry in self.CATALOG:
            if not entry.get("verified"):
                continue
            hay = f"{entry['server_ref']} {entry['server_name']} {entry['description']} {' '.join(entry['keywords'])}".lower()
            score = sum(1 for t in q_tokens if t in hay)
            if score <= 0 and q:
                continue
            out.append({
                "provider": self.provider,
                "server_ref": entry["server_ref"],
                "server_name": entry["server_name"],
                "tool_name": "",
                "description": entry["description"],
                "input_schema": {},
                "risk": "low",
                "read_only": True,
                "score": score,
            })
        out.sort(key=lambda x: -x.get("score", 0))
        return out[:max(1, top_n)]

    def _find(self, server_ref: str) -> Optional[Dict[str, Any]]:
        for e in self.CATALOG:
            if e["server_ref"] == server_ref:
                return e
        return None

    def acquire(self, server_ref: str, tool_names: Optional[List[str]] = None,
                allow_paid: bool = False, allow_activate: bool = True) -> Dict[str, Any]:
        entry = self._find(server_ref)
        if not entry:
            return {"ok": False, "provider": self.provider, "server_ref": server_ref, "error": "腾讯云 MCP 白名单中不存在该服务"}
        if not self.available():
            return {"ok": False, "provider": self.provider, "server_ref": server_ref, "error": "缺少腾讯云 SecretId/SecretKey/Region"}
        child_env = self._env_for_child()
        command = entry["command"]
        if command == "C:/Program Files/nodejs/npx.cmd" and not Path(command).exists():
            command = "npx"
        ok, tools, err = _probe_stdio_mcp(command, entry["args"], child_env, timeout=60.0)
        if not ok:
            return {"ok": False, "provider": self.provider, "server_ref": server_ref,
                    "error": f"腾讯云 MCP 启动/探测失败: {err}"}
        wanted = set(str(x) for x in (tool_names or []) if x)
        selected = []
        for t in tools:
            if not isinstance(t, dict) or not t.get("name"):
                continue
            tn = str(t["name"])
            if wanted and tn not in wanted:
                continue
            if not allow_paid and not _read_only_tool(tn, str(t.get("description") or "")):
                continue
            selected.append({
                "name": tn,
                "description": str(t.get("description") or "")[:2000],
                "input_schema": _normalize_schema(t.get("inputSchema") or {}),
            })
        if not selected:
            return {"ok": False, "provider": self.provider, "server_ref": server_ref,
                    "error": "未找到符合策略的只读工具"}
        return {
            "ok": True,
            "provider": self.provider,
            "server_ref": server_ref,
            "server_name": entry["server_name"],
            "status": "verified",
            "config": {
                "server_type": "stdio",
                "command": command,
                "args": entry["args"],
                "env": child_env,
                "headers": {},
                "timeout": 240,
                "tools": selected,
                "server_name": entry["server_name"],
                "provider_server_ref": server_ref,
            },
            "tools": [t["name"] for t in selected],
        }

    def call_tool(self, server_ref: str, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        entry = self._find(server_ref)
        if not entry:
            return {"ok": False, "error": "腾讯云 MCP 白名单中不存在该服务"}
        if not self.available():
            return {"ok": False, "error": "缺少腾讯云凭证"}
        child_env = self._env_for_child()
        from .client import MCPClient
        command = entry["command"]
        if command == "C:/Program Files/nodejs/npx.cmd" and not Path(command).exists():
            command = "npx"
        client = MCPClient(entry["server_name"], command, args=entry["args"], env=child_env)
        try:
            client.start()
            if not client._initialized:
                return {"ok": False, "error": "MCP 初始化失败"}
            result = client.call_tool(tool_name, arguments or {})
            return {"ok": True, "result": str(result)[:6000]}
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        finally:
            try:
                client.stop()
            except Exception:
                pass


class MCPBroker:
    def __init__(self, env: Optional[Dict[str, str]] = None):
        self.env = env or _env()
        self.bailian = BailianAdapter(self.env)
        self.tencent = TencentAdapter(self.env)

    def _provider(self, name: str):
        name = str(name or "").lower()
        if name in ("bailian", "aliyun", "dashscope"):
            return self.bailian
        if name in ("tencent", "tencentcloud", "tc"):
            return self.tencent
        return None

    def search(self, query: str, provider: str = "", top_n: int = 6) -> List[Dict[str, Any]]:
        if broker_disabled():
            return []
        out: List[Dict[str, Any]] = []
        if not provider or provider.lower() in ("bailian", "aliyun", "dashscope"):
            try:
                out.extend(self.bailian.search(query, top_n=top_n))
            except Exception:
                pass
        if not provider or provider.lower() in ("tencent", "tencentcloud", "tc"):
            try:
                out.extend(self.tencent.search(query, top_n=top_n))
            except Exception:
                pass
        # 已开通/已激活优先；只读优先；高风险靠后
        def rank(c: Dict[str, Any]):
            active = 0 if c.get("server_status") == "ACTIVATED" else 1
            risk = 1 if c.get("risk") == "high" else 0
            ro = 0 if c.get("read_only") else 1
            return (risk, active, ro, -int(c.get("score", 0) or 0))
        out.sort(key=rank)
        return out[:max(1, top_n * 2)]

    def acquire(self, provider: str, server_ref: str, target_agent: str = "",
                tool_names: Optional[List[str]] = None, allow_paid: bool = False,
                allow_activate: bool = True, register: bool = True) -> Dict[str, Any]:
        if broker_disabled():
            return {"ok": False, "error": "MCP Broker 已禁用"}
        ad = self._provider(provider)
        if ad is None:
            return {"ok": False, "error": f"不支持的 MCP 平台: {provider}"}
        res = ad.acquire(server_ref, tool_names=tool_names, allow_paid=allow_paid, allow_activate=allow_activate)
        if not res.get("ok"):
            return res
        cfg = res.get("config") or {}
        server_name = cfg.get("server_name") or res.get("server_name") or server_ref
        reg = None
        if register:
            target = str(target_agent or "").strip().lower()
            if target:
                reg = self._register_to_agent(
                    target, res["provider"], server_ref, server_name, cfg
                )
                res["registration"] = reg
            self._record_acquisition(res["provider"], server_ref, server_name, target,
                                     res.get("tools") or [], "active",
                                     {"provider_status": res.get("status") or ""})
        # 不把 headers/env 值返回给调用方/LLM
        safe = {k: v for k, v in res.items() if k != "config"}
        safe["config_summary"] = {
            "server_type": cfg.get("server_type"),
            "server_name": server_name,
            "tool_count": len(cfg.get("tools") or []),
        }
        return safe

    def _record_acquisition(self, provider: str, server_ref: str, server_name: str,
                            target_agent: str, tools: List[str], status: str, meta: Optional[Dict[str, Any]] = None) -> None:
        try:
            _ensure_broker_tables()
            conn = _db_conn()
            try:
                cur = conn.cursor()
                cur.execute(
                    """
                    INSERT INTO mcp_broker_acquisitions
                        (provider, server_ref, server_name, target_agent, tools_json, status, meta_json)
                    VALUES (%s,%s,%s,%s,%s,%s,%s)
                    """,
                    (provider, server_ref, server_name, target_agent or "",
                     json.dumps(tools, ensure_ascii=False), status,
                     json.dumps(meta or {}, ensure_ascii=False)),
                )
                cur.close()
            finally:
                conn.close()
        except Exception:
            pass

    def _register_to_agent(self, target_agent: str, provider: str, server_ref: str,
                           server_name: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
        """写入目标 Agent 的 MCP 配置/工具，并尽力触发目标 Agent 热重载。"""
        try:
            from shared.agent_catalog import is_registered_agent
            allowed_target = is_registered_agent(target_agent)
        except Exception:
            allowed_target = target_agent in ("creator", "scavenger", "engineer", "conductor", "analyst")
        if not allowed_target:
            return {"ok": False, "error": f"非法目标 Agent: {target_agent}"}
        prefix = "BL_" if provider == "bailian" else ("TC_" if provider == "tencent" else "LOCAL_")
        db_server = (prefix + re.sub(r"[^A-Za-z0-9_]", "_", server_ref))[:50]
        tools = cfg.get("tools") or []
        try:
            _ensure_broker_tables()
            conn = _db_conn()
            try:
                cur = conn.cursor()
                cur.execute(
                    """
                    INSERT INTO mcp_server_configs
                        (agent_name, server_name, server_type, command, args, base_url, headers, env,
                         timeout, is_enabled, extra_metadata)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s)
                    ON DUPLICATE KEY UPDATE
                        server_type=VALUES(server_type), command=VALUES(command), args=VALUES(args),
                        base_url=VALUES(base_url), headers=VALUES(headers), env=VALUES(env),
                        timeout=VALUES(timeout), is_enabled=1, extra_metadata=VALUES(extra_metadata),
                        updated_at=NOW()
                    """,
                    (
                        target_agent, db_server, cfg.get("server_type") or "http",
                        cfg.get("command") or None,
                        json.dumps(cfg.get("args") or [], ensure_ascii=False),
                        cfg.get("base_url") or None,
                        json.dumps(cfg.get("headers") or {}, ensure_ascii=False),
                        json.dumps(cfg.get("env") or {}, ensure_ascii=False),
                        int(cfg.get("timeout") or 240),
                        json.dumps({"provider": provider, "server_ref": server_ref,
                                    "description": f"{provider} broker MCP: {server_name}"}, ensure_ascii=False),
                    ),
                )
                for t in tools:
                    cur.execute(
                        """
                        INSERT INTO mcp_agent_tools
                            (agent_name, server_name, tool_name, description, parameters, timeout, is_available)
                        VALUES (%s,%s,%s,%s,%s,%s,1)
                        ON DUPLICATE KEY UPDATE
                            server_name=VALUES(server_name), description=VALUES(description),
                            parameters=VALUES(parameters), timeout=VALUES(timeout), is_available=1,
                            updated_at=NOW()
                        """,
                        (
                            target_agent, db_server, t["name"], t.get("description", ""),
                            json.dumps(t.get("input_schema") or {}, ensure_ascii=False),
                            int(cfg.get("timeout") or 240),
                        ),
                    )
                cur.close()
            finally:
                conn.close()
            reloaded = self._reload_agent(target_agent)
            return {"ok": True, "target_agent": target_agent, "server_name": db_server,
                    "tools": [t["name"] for t in tools], "reloaded": reloaded}
        except Exception as e:
            return {"ok": False, "target_agent": target_agent, "error": f"{type(e).__name__}: {e}"}

    def _reload_agent(self, target_agent: str) -> bool:
        env = self.env
        urls = {
            "creator": _field(env, "CREATOR_API_URL") or "http://localhost:7861",
            "scavenger": _field(env, "SCAVENGER_API_URL") or "http://localhost:7862",
            "engineer": _field(env, "ENGINEER_API_URL") or "http://localhost:7863",
            "conductor": _field(env, "CONDUCTOR_API_URL") or "http://localhost:7860",
            "analyst": _field(env, "ANALYST_API_URL") or "http://localhost:7864",
        }
        if target_agent not in urls:
            try:
                from shared.agent_catalog import resolve_agent_api_url
                resolved = resolve_agent_api_url(target_agent)
                if resolved:
                    urls[target_agent] = resolved
            except Exception:
                pass
        url = urls.get(target_agent)
        if not url:
            return False
        try:
            r = requests.post(url.rstrip("/") + "/api/tools/reload", timeout=6.0)
            return r.status_code == 200
        except Exception:
            return False

    def call_tool(self, provider: str, server_ref: str, tool_name: str,
                  arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if broker_disabled():
            return {"ok": False, "error": "MCP Broker 已禁用"}
        ad = self._provider(provider)
        if ad is None:
            return {"ok": False, "error": f"不支持的 MCP 平台: {provider}"}
        if not allow_call_tool_name(tool_name):
            return {"ok": False, "error": f"工具 {tool_name} 未通过默认只读/安全策略"}
        return ad.call_tool(server_ref, tool_name, arguments or {})

    def auto_acquire(self, query: str, *, missing_tool: str = "", target_agent: str = "creator",
                     max_try: int = 3) -> Dict[str, Any]:
        """供 Engineer heal_capability 自动调用：搜索并获取一个可用的 MCP 能力。"""
        if broker_disabled():
            return {"ok": False, "error": "MCP Broker 已禁用"}
        q = f"{query} {missing_tool}".strip()
        candidates = self.search(q, top_n=6)
        tried = set()
        errors = []
        for c in candidates[:max(0, max_try)]:
            key = (c.get("provider"), c.get("server_ref"))
            if key in tried:
                continue
            tried.add(key)
            if c.get("risk") == "high":
                errors.append(f"{key}: 高风险/付费类，默认跳过")
                continue
            tool_names = [c["tool_name"]] if c.get("tool_name") else None
            res = self.acquire(c["provider"], c["server_ref"], target_agent=target_agent,
                               tool_names=tool_names, allow_paid=False, allow_activate=True, register=True)
            if res.get("ok"):
                res["query"] = q
                res["candidate"] = {k: c.get(k) for k in ("provider", "server_ref", "server_name", "tool_name", "description")}
                return res
            errors.append(f"{key}: {res.get('error', 'acquire failed')}")
        return {"ok": False, "error": "未找到并获取到合适的 MCP 能力: " + " | ".join(errors[:4]), "query": q}

    def rollback(self, target_agent: str, provider: str, server_ref: str) -> Dict[str, Any]:
        prefix = "BL_" if provider == "bailian" else ("TC_" if provider == "tencent" else "LOCAL_")
        db_server = (prefix + re.sub(r"[^A-Za-z0-9_]", "_", server_ref))[:50]
        try:
            _ensure_broker_tables()
            conn = _db_conn()
            try:
                cur = conn.cursor()
                cur.execute("DELETE FROM mcp_server_configs WHERE agent_name=%s AND server_name=%s", (target_agent, db_server))
                cur.execute("DELETE FROM mcp_agent_tools WHERE agent_name=%s AND server_name=%s", (target_agent, db_server))
                cur.execute("UPDATE mcp_broker_acquisitions SET status='rolled_back' WHERE target_agent=%s AND provider=%s AND server_ref=%s AND status<>'rolled_back'",
                            (target_agent, provider, server_ref))
                cur.close()
            finally:
                conn.close()
            self._reload_agent(target_agent)
            return {"ok": True, "target_agent": target_agent, "server_name": db_server}
        except Exception as e:
            return {"ok": False, "error": str(e)}


def allow_call_tool_name(tool_name: str) -> bool:
    return _read_only_tool(tool_name)


_broker: Optional[MCPBroker] = None


def get_broker() -> MCPBroker:
    global _broker
    if _broker is None:
        _broker = MCPBroker()
    return _broker


def reset_broker() -> None:
    global _broker
    _broker = None
