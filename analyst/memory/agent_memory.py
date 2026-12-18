"""Analyst 记忆管理器"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))
from conductor.memory.agent_memory import (
    AgentMemory,
    ShortTermMemory,
    LongTermMemory,
    PermanentMemory,
)


class AnalystMemory(AgentMemory):
    """Analyst 专用记忆管理器"""
    
    def __init__(self, agent_name: str = "analyst"):
        # 使用 analyst 专用路径
        memory_dir = Path(__file__).parent
        super().__init__(agent_name, memory_dir)
