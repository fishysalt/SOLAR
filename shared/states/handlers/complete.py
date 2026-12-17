"""complete 状态处理函数 - 任务完成并保存"""

from typing import Dict, Any
from datetime import datetime
from .common import TaskStatus
from creator.utils import log_with_timestamp as log


async def handle_complete(agent, task, data: Dict) -> Dict[str, Any]:
    agent._update_task_status(task.task_id, TaskStatus.COMPLETED)
    task.completed_at = datetime.now()

    await agent._save_task_memory(task)
    # 已停用（保留旧函数与旧数据表，未来评估/记忆转换可能复用）：
    # 原任务完结时的 LLM RAG 摘要/分类写入，由 shared.experience 的算法经验线替代。
    # await agent._save_rag_experience(task)

    agent.store.delete_task_memory(task.task_id)

    agent._emit_process(f"✅ 任务完成并保存", "✅")
    log(agent.name, "INFO", f"✅ 任务完成: {task.task_id}")

    return {
        "status": "success",
        "message": task.final_result or "任务已完成",
        "task_id": task.task_id
    }
