"""wait 状态处理函数（等待估计 + 等待后自动查询异步任务真实状态）"""

import asyncio
import inspect
from typing import Optional, Dict, Any
from creator.utils import log_with_timestamp as log
from .common import TaskStatus


def _append_memory(task, item: Dict[str, Any]) -> None:
    try:
        memory = getattr(task, "isolated_memory", None)
        if isinstance(memory, list):
            memory.append(item)
    except Exception:
        pass


async def _auto_fetch_pending(agent, task) -> Optional[Dict[str, Any]]:
    """等待结束后自动调用当前异步任务的 fetch/query 工具，把真实状态写回上下文。"""
    try:
        from shared.evolution import wait_estimates
        pending = getattr(task, "_pending_async_job", None)
        if not isinstance(pending, dict):
            return None
        fetch_tool = wait_estimates.resolve_fetch_tool(agent, pending)
        if not fetch_tool:
            return None
        tools = getattr(agent, "tools", None)
        if tools is None or not hasattr(tools, "execute"):
            return None
        args = wait_estimates.resolve_fetch_args(pending)
        try:
            if hasattr(agent, "_emit_process"):
                agent._emit_process(f"🔎 等待后自动查询: {fetch_tool}", "🔎")
        except Exception:
            pass
        _append_memory(task, {"role": "assistant", "content": f"[自动查询] 等待结束后调用工具: {fetch_tool}"})
        result_str = ""
        elapsed = 0.0
        success = False
        error = ""
        try:
            raw = tools.execute(fetch_tool, **args)
            if inspect.isawaitable(raw):
                raw = await raw
            if isinstance(raw, tuple) and len(raw) == 2:
                raw_result, elapsed = raw
            else:
                raw_result, elapsed = raw, 0.0
            result_str = str(raw_result)
            if result_str.lstrip().startswith("❌"):
                error = result_str
                raise RuntimeError(result_str)
            success = True
        except Exception as e:
            error = error or str(e)
        from .call_tool import _append_tool_event
        _append_tool_event(
            task, getattr(agent, "name", "unknown"), fetch_tool, args,
            result=result_str, success=success, error=error, elapsed=float(elapsed or 0.0),
        )
        if success:
            clipped = result_str[:2000] + ("... (截断)" if len(result_str) > 2000 else "")
            _append_memory(task, {
                "role": "tool", "content": clipped, "tool_name": fetch_tool, "elapsed": elapsed,
            })
        else:
            _append_memory(task, {"role": "tool", "content": f"自动查询工具失败: {error}", "tool_name": fetch_tool})
        log(getattr(agent, "name", "agent"), "INFO",
            f"等待后自动查询 {fetch_tool}: {'成功' if success else '失败'}")
        return {"tool": fetch_tool, "success": success, "result": result_str, "error": error, "args": args}
    except Exception as e:
        log(getattr(agent, "name", "agent"), "WARNING", f"等待后自动查询异常: {e}")
        return None


async def handle_wait(agent, task, data: Dict) -> Optional[Dict[str, Any]]:
    """处理 wait 状态 - 等待长时间工具完成"""
    tool_name = data.get("tool_name", "未知工具")
    wait_time = data.get("wait_time")
    # 计算等待下限：
    # - 异步任务优先使用 submit→fetch 历史总耗时估计（无样本默认 60s）；
    # - 普通长工具使用工具注册表 EMA 的 estimated_wait_time；
    # LLM 仍可传入更长的 wait_time，但不能把等待压到低于系统估计（避免每次只等 10s 空轮询）。
    wait_floor = 40.0
    try:
        from shared.evolution import wait_estimates
        agent_name = getattr(agent, "name", "creator")
        pending = getattr(task, "_pending_async_job", None)
        est = None
        if isinstance(pending, dict):
            fetch_tool = wait_estimates.resolve_fetch_tool(agent, pending) or str(tool_name)
            est = wait_estimates.get_tool_estimate(agent_name, fetch_tool, limit=8)
        elif wait_estimates.is_status_query_tool(str(tool_name)) or wait_estimates.is_wan_video_tool(str(tool_name)):
            est = wait_estimates.get_tool_estimate(agent_name, str(tool_name), limit=8)
        if est and est.get("recommended_wait_s"):
            wait_floor = float(est["recommended_wait_s"])
        else:
            try:
                tool_wait = float(agent.tools.get_wait_time(tool_name)) if getattr(agent, "tools", None) else 0.0
            except Exception:
                tool_wait = 0.0
            if tool_wait > 0:
                wait_floor = tool_wait
    except Exception:
        try:
            tool_wait = float(agent.tools.get_wait_time(tool_name)) if getattr(agent, "tools", None) else 0.0
        except Exception:
            tool_wait = 0.0
        wait_floor = tool_wait if tool_wait > 0 else 40.0
    if wait_time is None:
        wait_time = wait_floor
    else:
        try:
            wait_time = float(wait_time)
        except Exception:
            wait_time = wait_floor
        if wait_floor > 0:
            wait_time = max(wait_time, wait_floor)
    try:
        wait_time = float(wait_time)
    except Exception:
        wait_time = 40.0
    wait_time = max(1.0, min(300.0, wait_time))

    if wait_time > 0.5:
        agent._emit_process(f"⏳ 等待 {tool_name} 完成 (预估 {wait_time:.1f}s)", "⏳")
        agent._update_task_status(task.task_id, TaskStatus.WAITING)
        await asyncio.sleep(wait_time)
        agent._update_task_status(task.task_id, TaskStatus.RUNNING)
        agent._emit_process(f"✅ {tool_name} 等待完成", "✅")
        log(agent.name, "INFO", f"✅ 等待完成: {tool_name}")
    else:
        await asyncio.sleep(wait_time)

    # 等待结束后自动查询 pending 异步任务，保证 LLM 看到的是最新真实状态，而不是旧 RUNNING
    auto_result = await _auto_fetch_pending(agent, task)
    try:
        memory = getattr(task, "isolated_memory", None)
        if isinstance(memory, list):
            if auto_result and auto_result.get("success"):
                from shared.evolution import wait_estimates
                res_text = str(auto_result.get("result") or "")
                if wait_estimates._is_completed(res_text):
                    content = (
                        f"[等待完成] 已等待 {tool_name} {wait_time:.0f} 秒，并已自动调用 "
                        f"{auto_result.get('tool')} 查询到任务已完成。最新工具结果已在上下文中，"
                        "请直接 reply 输出结果并附上完整链接/文件，不要再次 wait。"
                    )
                elif wait_estimates._is_failed(res_text):
                    content = (
                        f"[等待完成] 已等待并自动调用 {auto_result.get('tool')}，查询到任务失败。"
                        "请根据错误信息处理或返回失败。"
                    )
                else:
                    content = (
                        f"[等待完成] 已等待 {tool_name} {wait_time:.0f} 秒，并已自动调用 "
                        f"{auto_result.get('tool')} 查询最新状态（结果已写入上下文）。"
                        "若仍 RUNNING/PENDING，可继续 wait（结束后系统会再次自动查询）；"
                        "若已完成请直接 reply 输出结果，不要只重复 wait。"
                    )
            elif auto_result:
                content = (
                    f"[等待完成] 已等待 {tool_name} {wait_time:.0f} 秒，自动调用 "
                    f"{auto_result.get('tool')} 查询失败: {auto_result.get('error', '')[:200]}。"
                    "请检查工具参数或返回失败。"
                )
            else:
                content = (
                    f"[等待完成] 已等待 {tool_name} {wait_time:.0f} 秒。请立即调用工具查询/获取实际结果；"
                    "如果是视频生成任务，请调用 modelstudio_wan_video_fetch_result 查询任务状态，"
                    "不要只重复 wait 而不查询结果。"
                )
            memory.append({"role": "system", "content": content})
    except Exception:
        pass

    return None
