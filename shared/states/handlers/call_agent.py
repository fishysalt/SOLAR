"""call_agent 状态处理函数 - 调用子Agent"""

import time
from typing import Dict, Any
from creator.utils import log_with_timestamp as log


async def handle_call_agent(agent, task, data: Dict) -> None:
    agent_name = data.get("agent_name")
    instruction = data.get("instruction")

    if not agent_name or not instruction:
        log(agent.name, "WARNING", "call_agent 缺少参数")
        return

    task.isolated_memory.append({
        "role": "assistant",
        "content": f"[决策] 调用 {agent_name}: {instruction}"
    })

    agent._emit_process(f"📤 调用 {agent_name}", "📤")

    # 直接导入 http_client 并调用
    from conductor.http_client import get_http_client
    client = get_http_client()
    t0 = time.time()
    result = await client.send_task(agent_name, instruction)
    elapsed = time.time() - t0

    # 记录 Conductor 的任务段工具事件：子 Agent 在其视角等价于“复合工具”，其能力类别从子任务返回/META 中取得
    try:
        from shared.experience import match_categories
        cats = result.get("used_categories") if isinstance(result, dict) else None
        if not isinstance(cats, list) or not cats:
            try:
                cats = match_categories("conductor", instruction)
            except Exception:
                cats = []
        events = getattr(task, "tool_events", None)
        if events is None:
            events = []
            task.tool_events = events
        events.append({
            "tool": f"call_agent:{agent_name}",
            "args": {"agent_name": agent_name, "instruction": instruction},
            "result": str(result.get("message") or result.get("error") or ""),
            "success": result.get("status") == "success",
            "error": "" if result.get("status") == "success" else str(result.get("error") or ""),
            "elapsed": round(elapsed, 3),
            "categories": cats,
        })
    except Exception:
        pass

    task.isolated_memory.append({
        "role": agent_name,
        "content": result.get("message", result.get("error", "执行完成"))
    })

    if result.get("status") == "error":
        log(agent.name, "WARNING", f"子Agent调用失败: {result.get('error')}")
