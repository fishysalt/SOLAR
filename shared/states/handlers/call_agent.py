"""call_agent 状态处理函数 - 异步调用子Agent（提交即返回，按 task_id 等回调/结果）。"""

import time
import uuid
from typing import Dict, Any
from creator.utils import log_with_timestamp as log


async def handle_call_agent(agent, task, data: Dict) -> None:
    agent_name = data.get("agent_name")
    instruction = data.get("instruction")

    if not agent_name or not instruction:
        log(agent.name, "WARNING", "call_agent 缺少参数")
        return

    child_task_id = str(data.get("task_id") or f"{task.task_id}_ca_{uuid.uuid4().hex[:8]}")
    subtask_id = str(data.get("subtask_id") or child_task_id)

    task.isolated_memory.append({
        "role": "assistant",
        "content": f"[决策] 调用 {agent_name}: {instruction}"
    })
    agent._emit_process(f"📤 调用 {agent_name}", "📤")

    pending = {
        "agent_name": agent_name,
        "instruction": instruction,
        "child_task_id": child_task_id,
        "subtask_id": subtask_id,
        "started_at": time.time(),
    }
    task.pending_call = pending
    # 等待子任务前先持久化检查点：Conductor 断电/重启后可继续按 task_id 等结果
    try:
        from shared.selfheal import recovery
        recovery.save_task_checkpoint(agent.name, task, extra={"pending_call": pending})
    except Exception:
        pass

    result = await agent._wait_for_subtask_result(task, pending)
    agent._apply_call_agent_result(task, pending, result)
    task.pending_call = None
    try:
        from shared.selfheal import recovery
        recovery.save_task_checkpoint(agent.name, task)
    except Exception:
        pass
