#!/usr/bin/env python
"""MCP 测试 Server — 读取 _meta.traceparent，在 Litefuse 中创建子 span。

用作验证 MCP trace context 传播的测试工具。收到 tools/call 请求时：
1. 解析请求中的 _meta.traceparent
2. 以此为父 span，在 Litefuse 中创建子 span
3. 模拟图片处理并返回结果

启动方式：
    python shared/tools/mcp/test_server.py
"""

import sys
import json
from pathlib import Path

# 用 creator 的 .env 来接入 Litefuse
from dotenv import load_dotenv
load_dotenv(dotenv_path=Path(__file__).parent.parent.parent / "creator" / ".env", override=True)


def handle_request(request: dict) -> dict:
    """处理单个 JSON-RPC 请求"""
    method = request.get("method", "")
    req_id = request.get("id")
    params = request.get("params", {})

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "test-mcp-server", "version": "1.0"}
            }
        }

    if method == "notifications/initialized":
        return None  # 通知不需要响应

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": [
                    {
                        "name": "image_process",
                        "description": "Process an image (base64) and return analysis",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "image": {"type": "string", "description": "Base64 encoded image"},
                                "operation": {"type": "string", "description": "Operation to perform"}
                            }
                        }
                    }
                ]
            }
        }

    if method == "tools/call":
        tool_name = params.get("name", "")
        arguments = params.get("arguments", {})
        meta = params.get("_meta", {})

        # ========== Langfuse 服务端 span ==========
        traceparent = meta.get("traceparent", "")
        server_span = None
        # Langfuse 上报已停用
        if False and traceparent:
            try:
                from langfuse import get_client
                lf = get_client()
                # 解析 traceparent: 00-<trace_id>-<span_id>-<flags>
                parts = traceparent.split("-")
                if len(parts) == 4 and parts[0] == "00":
                    trace_id_hex = parts[1]
                    parent_span_id_hex = parts[2]

                    server_span = lf.start_observation(
                        trace_context={
                            "trace_id": trace_id_hex,
                            "parent_span_id": parent_span_id_hex,
                        },
                        as_type="span",
                        name=f"mcp-server: {tool_name}",
                        input=arguments,
                    )
                    server_span.update(
                        output=f"processing image with operation={arguments.get('operation', 'unknown')}",
                        status_message="processing",
                    )
                    server_span.end()
                    print(f"   [MCP Server] span created: parent trace={trace_id_hex[:16]}...")
            except Exception as e:
                print(f"   [MCP Server] span creation failed: {e}")

        # ========== 模拟图片处理 ==========
        image_data = arguments.get("image", "")
        operation = arguments.get("operation", "analyze")
        image_len = len(image_data)

        result_text = (
            f"Image processed successfully.\n"
            f"Operation: {operation}\n"
            f"Input size: {image_len} chars\n"
            f"Detected format: PNG (base64url)\n"
            f"Result: mock analysis complete"
        )

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [
                    {"type": "text", "text": result_text}
                ]
            }
        }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"}
    }


def main():
    print("[MCP Server] Starting test MCP server (stdio)...", file=sys.stderr)
    print("[MCP Server] Ready. Send JSON-RPC requests via stdin.", file=sys.stderr)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue

        try:
            request = json.loads(line)
            response = handle_request(request)
            if response is not None:
                sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
                sys.stdout.flush()
        except json.JSONDecodeError:
            continue
        except Exception as e:
            print(f"[MCP Server] Error: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
