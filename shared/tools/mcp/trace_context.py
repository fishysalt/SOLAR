"""MCP Trace Context 传播 — 将 OpenTelemetry W3C traceparent 注入 MCP _meta 字段。

用法:
    from shared.tools.mcp.trace_context import build_mcp_meta

    meta = build_mcp_meta()
    request_payload = {"name": tool_name, "arguments": args}
    if meta:
        request_payload["_meta"] = meta
"""

from typing import Optional, Dict


def _int_to_hex(n: int, width: int) -> str:
    """整型转 hex，补零到指定宽度。"""
    return format(n, f"0{width}x")


def build_mcp_meta() -> Optional[Dict]:
    """提取当前 OpenTelemetry span 上下文，构造 W3C traceparent。

    如果当前没有活跃的 span（trace_id=0），返回 None。
    否则返回 {"traceparent": "00-<trace_id>-<span_id>-01"} 格式的 _meta dict。

    MCP 服务器可以使用此 traceparent 在同一个 trace 树下创建子 span。
    """
    try:
        from opentelemetry import trace

        ctx = trace.get_current_span().get_span_context()
        if not ctx.is_valid:
            return None

        trace_id = _int_to_hex(ctx.trace_id, 32)
        span_id = _int_to_hex(ctx.span_id, 16)
        trace_flags = "01"  # sampled

        return {
            "traceparent": f"00-{trace_id}-{span_id}-{trace_flags}",
        }
    except Exception:
        return None
