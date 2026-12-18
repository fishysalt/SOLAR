"""call_tool 状态处理函数"""

import inspect
from typing import Optional, Dict, Any
from creator.utils import log_with_timestamp as log


async def handle_call_tool(agent, task, data: Dict) -> Optional[Dict[str, Any]]:
    """处理 call_tool 状态 - 调用工具（带 Langfuse trace）"""
    tool_name = data.get("tool_name")
    tool_args = data.get("args", {})

    if not tool_name:
        log(agent.name, "WARNING", "call_tool 缺少 tool_name")
        return None

    task.isolated_memory.append({
        "role": "assistant",
        "content": f"[决策] 调用工具: {tool_name}"
    })

    agent._emit_process(f"\U0001f527 调用工具: {tool_name}", "\U0001f527")

    # ========== Langfuse 工具调用 trace ==========
    from shared.tools.tracing import trace_tool_call

    async with trace_tool_call(
        tool_name=tool_name,
        args=tool_args,
        task_id=getattr(task, "task_id", ""),
        agent_name=agent.name,
    ) as tool_span:
        try:
            raw = agent.tools.execute(tool_name, **tool_args)
            if inspect.isawaitable(raw):
                raw = await raw
            if isinstance(raw, tuple) and len(raw) == 2:
                result, elapsed = raw
            else:
                result, elapsed = raw, 0.0
            full_result_str = str(result)
            result_str = full_result_str

            # 共享工具注册表把异常包成 "❌ 工具执行失败: ..." 返回；统一视为失败进入失败路径
            if result_str.lstrip().startswith("❌"):
                raise RuntimeError(result_str)

            if len(result_str) > 2000:
                result_str = result_str[:2000] + "... (截断)"

            _append_tool_event(
                task, agent.name, tool_name, tool_args,
                result=full_result_str, success=True, error="", elapsed=elapsed,
            )

            task.isolated_memory.append({
                "role": "tool",
                "content": result_str,
                "tool_name": tool_name,
                "elapsed": elapsed
            })

            # 上报成功结果到 Langfuse（含日志级别）
            tool_span.update(
                output=result_str[:1000],
                status_message="success",
                level="DEFAULT",
                metadata={"elapsed_s": round(elapsed, 2)},
            )

            log(agent.name, "INFO", f"工具 {tool_name} 执行耗时: {elapsed:.2f}s")
            return None

        except Exception as e:
            error_str = str(e)
            from evolution.recorder import record_error, format_exception

            _append_tool_event(
                task, agent.name, tool_name, tool_args,
                result="", success=False, error=error_str, elapsed=0.0,
            )

            task.isolated_memory.append({
                "role": "tool",
                "content": f"工具执行失败: {error_str}"
            })

            # 上报失败信息到 Langfuse（ERROR 级别）
            tool_span.update(
                output=error_str,
                status_message="error",
                level="ERROR",
                metadata={"error": error_str},
            )

            # ========== 修正后的输出（Correction Score）==========
            #  记录领域专家期望的正确结果，用于微调数据集和人在回路工作流
            _add_correction_score(
                agent_name=agent.name,
                tool_name=tool_name,
                task_id=getattr(task, "task_id", ""),
                error=error_str,
                expected=f"[待专家标注] 工具 {tool_name} 的正确调用应为: args={tool_args}",
            )

            # 自进化入口：记录错误并自动派单给 Engineer
            record_error(
                agent=agent.name,
                original_task=getattr(task, "instruction", ""),
                error_type="tool_execution_error",
                message=error_str,
                tool_name=tool_name,
                args=tool_args if isinstance(tool_args, dict) else {"raw": str(tool_args)},
                task_id=getattr(task, "task_id", ""),
                user_id=getattr(task, "user_id", ""),
                context={
                    "task_id": getattr(task, "task_id", ""),
                    "iteration": getattr(task, "iteration_count", 0),
                    "state_path": list(getattr(task, "state_path", [])),
                    "traceback": format_exception(e),
                },
                source_file=__file__,
            )
            try:
                task.error_recorded = True
            except Exception:
                pass

            log(agent.name, "ERROR", f"工具调用失败: {e}", error=True)
            from .fail import handle_fail
            return await handle_fail(agent, task, {"error": f"工具执行失败: {error_str}"})


def _append_tool_event(task, agent_name: str, tool_name: str, tool_args, *,
                       result: str, success: bool, error: str, elapsed: float):
    """把本次工具调用写入 task.tool_events，供经验线无 LLM 记录。"""
    try:
        from shared.experience import get_tool_categories
        try:
            categories = get_tool_categories(agent_name, tool_name)
        except Exception:
            categories = ["general"]
        events = getattr(task, "tool_events", None)
        if events is None:
            events = []
            task.tool_events = events
        events.append({
            "tool": tool_name,
            "args": tool_args if isinstance(tool_args, dict) else {"raw": str(tool_args)},
            "result": result,
            "success": bool(success),
            "error": error or "",
            "elapsed": float(elapsed or 0.0),
            "categories": categories,
        })
    except Exception:
        pass
    try:
        from shared.evolution import wait_estimates
        wait_estimates.observe_tool_event(
            task, agent_name, tool_name, tool_args, result, success, elapsed
        )
    except Exception:
        pass


def _add_correction_score(
    agent_name: str,
    tool_name: str,
    task_id: str,
    error: str,
    expected: str,
):
    """添加修正后的输出 score（dataType=CORRECTION, name=output）。

    用于记录领域专家期望的正确结果，为微调数据集和人在回路工作流提供数据源。

    Args:
        agent_name: agent 名称
        tool_name: 工具名称
        task_id: 任务 ID
        error: 实际错误信息
        expected: 期望的正确输出
    """
    # Langfuse 上报已停用（不再写入 correction score）
    return
    try:
        from langfuse import get_client
        client = get_client()

        # 用 task_id 作为 seed 生成确定性 trace_id，确保修正关联到正确的 trace
        trace_id = client.get_current_trace_id() or client.create_trace_id(seed=task_id)
        client.create_score(
            trace_id=trace_id,
            name="output",
            value=expected[:500],
            data_type="CORRECTION",
            comment=f"[statusMessage] tool_error={error[:100]}",
        )
        log(agent_name, "INFO", f"[Correction] 已添加修正记录: {tool_name} (trace={trace_id[:12]}...)")
    except Exception as e:
        log(agent_name, "WARNING", f"[Correction] 添加修正记录失败: {e}")
