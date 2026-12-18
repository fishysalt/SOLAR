"""共享工具调用 trace 模块 — 用 Langfuse v4 SDK 记录非 LLM 的工具调用。

用法:
    # 工具调用 trace
    async with trace_tool_call(tool_name="search_web", args={"query": "..."}, task_id="xxx") as span:
        result = do_something()
        span.update(output=result)

    # Agent 启动自检 trace（验证上传可行性）
    trace_startup_check(agent_name="creator")
"""

from contextlib import asynccontextmanager
from typing import Optional, Dict, Any, AsyncIterator
import time

# Langfuse/Litefuse 上报已全局停用：保留函数接口与本地配置，但不再初始化客户端、创建 span 或上传数据
LANGFUSE_REPORTING_ENABLED = False


class _ToolTraceSpan:
    """工具调用 trace span 包装器"""

    def __init__(self, langfuse_client, span, tool_name: str):
        self._client = langfuse_client
        self._span = span
        self._tool_name = tool_name

    @property
    def span(self):
        return self._span

    def update(
        self,
        *,
        output: Optional[str] = None,
        status_message: Optional[str] = None,
        level: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ):
        """更新 span 的属性和输出。"""
        if self._span is None:
            return

        update_kwargs: Dict[str, Any] = {}
        if output is not None:
            update_kwargs["output"] = output
        if status_message is not None:
            update_kwargs["status_message"] = status_message
        if level is not None:
            update_kwargs["level"] = level
        if metadata is not None:
            update_kwargs["metadata"] = metadata

        if update_kwargs:
            try:
                self._span.update(**update_kwargs)
            except Exception as e:
                print(f"[tracing] ⚠️ span.update() 失败: {e}")


# ---------- v4 正确 API ----------

@asynccontextmanager
async def trace_tool_call(
    tool_name: str,
    args: Dict[str, Any],
    task_id: str = "",
    agent_name: str = "creator",
) -> AsyncIterator[_ToolTraceSpan]:
    """异步上下文管理器：为工具调用创建一个 Langfuse trace（v4 API）。

    使用 langfuse v4 的 start_as_current_observation 作为根 span，
    as_type="tool"。在 finally 中自动 flush。

    Args:
        tool_name: 工具名称
        args: 调用参数
        task_id: 关联的任务 ID（写入 metadata）
        agent_name: agent 名称
    """
    if not LANGFUSE_REPORTING_ENABLED:
        # 停用上报：直接返回无操作 span，不创建 Langfuse trace
        yield _ToolTraceSpan(None, None, tool_name)
        return
    client = None
    obs_ctx = None
    span = None
    t0 = time.time()

    # ---------- Step 1: 获取客户端 ----------
    try:
        from langfuse import get_client
        client = get_client()
        print(f"[tracing] ✅ langfuse client 获取成功 (v{client.__class__.__module__})")
    except Exception as e:
        print(f"[tracing] ❌ langfuse client 获取失败: {e}")
        yield _ToolTraceSpan(None, None, tool_name)
        return

    # ---------- Step 2: 创建根 span（自动创建 trace）----------
    try:
        obs_ctx = client.start_as_current_observation(
            as_type="tool",
            name=f"{agent_name}:{tool_name}",
            input=args,
            metadata={
                "tool_name": tool_name,
                "agent": agent_name,
                "task_id": task_id,
            },
        )
        span = obs_ctx.__enter__()
        print(f"[tracing] ✅ span 创建成功: {tool_name} (type={type(span).__name__})")
    except Exception as e:
        print(f"[tracing] ❌ span 创建失败: {e}")
        yield _ToolTraceSpan(None, None, tool_name)
        return

    # ---------- Step 3: Yield 给调用方 ----------
    wrapper = _ToolTraceSpan(client, span, tool_name)
    try:
        yield wrapper
    except Exception as e:
        print(f"[tracing] ❌ 工具执行异常: {e}")
        try:
            span.update(
                output=str(e),
                status_message="exception",
                level="ERROR",
            )
        except Exception:
            pass
        raise
    finally:
        # ---------- Step 4: 关闭 span ----------
        elapsed_ms = round((time.time() - t0) * 1000, 2)
        try:
            span.update(
                metadata={
                    "duration_ms": elapsed_ms,
                    "tool_name": tool_name,
                }
            )
            obs_ctx.__exit__(None, None, None)
            print(f"[tracing] ✅ span 关闭: {tool_name} ({elapsed_ms}ms)")
        except Exception as e:
            print(f"[tracing] ⚠️ span 关闭失败: {e}")

        # ---------- Step 5: Flush 推送 ----------
        try:
            client.flush()
            print(f"[tracing] ✅ flush 完成: {tool_name}")
        except Exception as e:
            print(f"[tracing] ⚠️ flush 失败: {e}")


def trace_startup_check(agent_name: str = "creator"):
    """Agent 启动时发送一条自检 trace 到 Litefuse，验证手动上传可行性。

    调用方式：在 CreatorAgent.__init__ 末尾调用 trace_startup_check("creator")
    """
    # Langfuse 上报已停用
    return
    print(f"[tracing] 🚀 启动自检 trace: {agent_name}")

    client = None
    obs_ctx = None
    span = None

    try:
        from langfuse import get_client
        client = get_client()
        print(f"[tracing] ✅ client 获取成功")
    except Exception as e:
        print(f"[tracing] ❌ client 获取失败: {e}")
        return

    try:
        obs_ctx = client.start_as_current_observation(
            as_type="span",
            name=f"{agent_name}-startup",
            input={"event": "agent_startup", "agent": agent_name},
            metadata={
                "agent": agent_name,
                "event": "startup_check",
            },
        )
        span = obs_ctx.__enter__()
        span.update(
            output=f"{agent_name} agent started successfully",
            status_message="ok",
            level="DEFAULT",
        )
        print(f"[tracing] ✅ 自检 span 创建成功: {agent_name}-startup")
    except Exception as e:
        print(f"[tracing] ❌ 自检 span 创建失败: {e}")
        return
    finally:
        if obs_ctx is not None:
            try:
                obs_ctx.__exit__(None, None, None)
                print(f"[tracing] ✅ 自检 span 关闭")
            except Exception as e:
                print(f"[tracing] ⚠️ 自检 span 关闭失败: {e}")

        if client is not None:
            try:
                client.flush()
                print(f"[tracing] ✅ 自检 flush 完成")
            except Exception as e:
                print(f"[tracing] ⚠️ 自检 flush 失败: {e}")
