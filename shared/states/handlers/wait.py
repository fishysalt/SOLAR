"""wait 状态处理函数"""

import asyncio
from typing import Optional, Dict, Any
from creator.utils import log_with_timestamp as log
from .common import TaskStatus


async def handle_wait(agent, task, data: Dict) -> Optional[Dict[str, Any]]:
    """处理 wait 状态 - 等待长时间工具完成"""
    tool_name = data.get("tool_name", "未知工具")
    wait_time = data.get("wait_time")
    if wait_time is None:
        # Wan26 视频生成：优先使用 Judge/历史样本给出的动态等待估计
        try:
            from shared.evolution import wait_estimates
            if wait_estimates.is_wan_video_tool(str(tool_name)):
                est = wait_estimates.get_estimate(getattr(agent, "name", "creator"), limit=8)
                if est.get("recommended_wait_s"):
                    wait_time = float(est["recommended_wait_s"])
        except Exception:
            wait_time = None
    if wait_time is None:
        wait_time = agent.tools.get_wait_time(tool_name) if agent.tools else 0.0
        if wait_time <= 0:
            wait_time = 40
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

    # 等待完成后给下一轮 LLM 一个明确提示：必须查询实际工具结果，不能无信息连续 wait
    try:
        memory = getattr(task, "isolated_memory", None)
        if isinstance(memory, list):
            memory.append({
                "role": "system",
                "content": (
                    f"[等待完成] 已等待 {tool_name} {wait_time:.0f} 秒。请立即调用工具查询/获取实际结果；"
                    "如果是视频生成任务，请调用 modelstudio_wan_video_fetch_result 查询任务状态，"
                    "不要只重复 wait 而不查询结果。"
                ),
            })
    except Exception:
        pass

    return None
