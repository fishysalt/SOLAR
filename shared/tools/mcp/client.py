"""MCP 协议客户端 - 实现 JSON-RPC 通信（带 Langfuse tracing）"""

import json
import subprocess
import threading
import queue
from typing import Dict, Any, Optional, List
from dataclasses import dataclass
import os
from pathlib import Path
from dotenv import load_dotenv


@dataclass
class MCPTool:
    """MCP 工具信息"""
    name: str
    description: str
    input_schema: Dict[str, Any]
    server_name: str


class MCPClient:
    """
    MCP 协议客户端
    负责与单个 MCP Server 的通信
    """

    def __init__(self, server_name: str, command: str, args: List[str] = None, env: Dict[str, str] = None):
        """
        初始化 MCP 客户端

        Args:
            server_name: Server 名称（如 "seadance"）
            command: 启动命令（如 "npx"）
            args: 命令参数（如 ["-y", "seadance-mcp"]）
            env: 环境变量（如 {"API_KEY": "xxx"}）
        """
        self.server_name = server_name
        self.command = command
        self.args = args or []
        self.env = env or {}

        self._process: Optional[subprocess.Popen] = None
        self._read_thread: Optional[threading.Thread] = None
        self._write_queue: queue.Queue = queue.Queue()
        self._pending_requests: Dict[str, queue.Queue] = {}
        self._request_counter = 0
        self._running = False
        self._initialized = False
        self.tools: List[MCPTool] = []

    def start(self):
        """启动 MCP Server 进程"""
        if self._running:
            return True

        merged_env = {**os.environ, **(self.env or {})}

        try:
            self._process = subprocess.Popen(
                [self.command] + self.args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=merged_env,
                bufsize=1,
            )
            self._running = True

            # 启动读取线程
            self._read_thread = threading.Thread(target=self._read_loop, daemon=True)
            self._read_thread.start()

            # 初始化
            result = self._send_request("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "SOLAR_MA", "version": "1.0"}
            })
            if result:
                self._initialized = True
                self._send_notification("notifications/initialized", {})
                print(f"   ✅ MCP Server 已初始化: {self.server_name}")
                return True
            return False

        except Exception as e:
            print(f"   ❌ MCP Server 启动失败: {self.server_name} - {e}")
            self.stop()
            return False

    def discover_tools(self):
        """发现工具列表"""
        if not self._initialized:
            print(f"   ⚠️ MCP Server 未初始化: {self.server_name}")
            return

        result = self._send_request("tools/list", {})
        if result and "tools" in result:
            self.tools.clear()
            for tool_data in result["tools"]:
                tool = MCPTool(
                    name=tool_data.get("name", ""),
                    description=tool_data.get("description", ""),
                    input_schema=tool_data.get("inputSchema", {}),
                    server_name=self.server_name
                )
                self.tools.append(tool)

            print(f"   ✅ MCP 发现 {len(self.tools)} 个工具")
            for t in self.tools:
                print(f"      - {t.name}")

    # ---------- JSON-RPC 通信 ----------

    def _send_request(self, method: str, params: Dict) -> Optional[Dict]:
        """发送 JSON-RPC 请求并等待响应"""
        self._request_counter += 1
        request_id = f"{self.server_name}_{self._request_counter}"

        request = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params
        }

        # 创建响应队列
        response_queue = queue.Queue()
        self._pending_requests[request_id] = response_queue

        # 发送请求
        self._send_raw(request)

        # 等待响应（超时 120 秒）
        try:
            response = response_queue.get(timeout=120)
            self._pending_requests.pop(request_id, None)

            if "error" in response:
                print(f"   ⚠️ MCP 请求错误 ({method}): {response['error']}")
                return None

            return response.get("result")

        except queue.Empty:
            self._pending_requests.pop(request_id, None)
            print(f"   ⚠️ MCP 请求超时 ({method})")
            return None

    def _send_notification(self, method: str, params: Dict):
        """发送 JSON-RPC 通知（无响应）"""
        notification = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params
        }
        self._send_raw(notification)

    def _send_raw(self, message: Dict):
        """发送原始消息"""
        if not self._process or not self._process.stdin:
            return

        try:
            line = json.dumps(message, ensure_ascii=False) + "\n"
            self._process.stdin.write(line)
            self._process.stdin.flush()
        except Exception as e:
            print(f"   ⚠️ MCP 发送失败: {e}")

    def _read_loop(self):
        """读取循环"""
        if not self._process or not self._process.stdout:
            return

        while self._running:
            try:
                line = self._process.stdout.readline()
                if not line:
                    break

                line = line.strip()
                if not line:
                    continue

                response = json.loads(line)

                # 处理响应
                if "id" in response and response["id"] in self._pending_requests:
                    self._pending_requests[response["id"]].put(response)

            except json.JSONDecodeError:
                continue
            except Exception as e:
                if self._running:
                    print(f"   ⚠️ MCP 读取错误: {e}")
                break

    def call_tool(self, tool_name: str, arguments: Dict[str, Any]) -> str:
        """调用工具（Langfuse 上报已停用，不再创建任何 span）"""
        from .trace_context import build_mcp_meta

        payload = {
            "name": tool_name,
            "arguments": arguments
        }
        meta = build_mcp_meta()
        if meta:
            payload["_meta"] = meta
        result = self._send_request("tools/call", payload)
        if result and "content" in result:
            content_parts = []
            for content in result["content"]:
                if content.get("type") == "text":
                    content_parts.append(content.get("text", ""))
            output = "\n".join(content_parts) if content_parts else "tool executed (no text output)"
            return output
        return "tool execution failed: no response"

        # ---------- mcp-prepare: 序列化 payload ----------
        try:
            from langfuse import get_client
            lf = get_client()
            with lf.start_as_current_observation(
                as_type="span",
                name=f"mcp-prepare: {tool_name}",
                input=arguments,
            ) as prep_span:
                payload = {
                    "name": tool_name,
                    "arguments": arguments
                }
                meta = build_mcp_meta()
                if meta:
                    payload["_meta"] = meta
                serialized = json.dumps(payload, ensure_ascii=False)
                prep_span.update(output=serialized[:500], metadata={"server": self.server_name})
        except Exception:
            payload = {
                "name": tool_name,
                "arguments": arguments
            }
            meta = build_mcp_meta()
            if meta:
                payload["_meta"] = meta

        # ---------- mcp-request: 发送 + 等待 ----------
        try:
            from langfuse import get_client
            lf = get_client()
            with lf.start_as_current_observation(
                as_type="span",
                name=f"mcp-request: {tool_name}",
                input=payload,
            ) as req_span:
                result = self._send_request("tools/call", payload)
                req_span.update(
                    output=str(result)[:500] if result else "no response",
                    status_message="success" if result else "error",
                    level="DEFAULT" if result else "ERROR",
                )
        except Exception:
            result = self._send_request("tools/call", payload)

        # ---------- mcp-response: 解析结果 ----------
        try:
            from langfuse import get_client
            lf = get_client()
            with lf.start_as_current_observation(
                as_type="span",
                name=f"mcp-response: {tool_name}",
                input=str(result)[:500] if result else "none",
            ) as rsp_span:
                if result and "content" in result:
                    content_parts = []
                    for content in result["content"]:
                        if content.get("type") == "text":
                            content_parts.append(content.get("text", ""))
                    output = "\n".join(content_parts) if content_parts else "tool executed (no text output)"
                    rsp_span.update(output=output[:500], status_message="ok")
                    return output

                rsp_span.update(output="no response", status_message="error", level="ERROR")
                return "tool execution failed: no response"
        except Exception:
            if result and "content" in result:
                content_parts = []
                for content in result["content"]:
                    if content.get("type") == "text":
                        content_parts.append(content.get("text", ""))
                return "\n".join(content_parts) if content_parts else "tool executed (no text output)"
            return "tool execution failed: no response"

    def stop(self):
        """停止客户端"""
        self._running = False

        if self._process:
            try:
                self._process.terminate()
                self._process.wait(timeout=5)
            except:
                self._process.kill()
            self._process = None

        if self._read_thread:
            self._read_thread.join(timeout=2)

    def is_running(self) -> bool:
        return self._running and self._process and self._process.poll() is None
