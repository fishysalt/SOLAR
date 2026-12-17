"""经验/知识线（算法驱动，零 LLM 分类与摘要）。

每个 Agent 独立一套表：
- rag_categories_<agent>      能力类别（工具接入时创建/分配）
- rag_tool_categories_<agent> 工具 → 类别映射
- rag_experiences_<agent>     经验条目（每个任务段按类别分别沉淀）
- rag_experience_usage_<agent> 经验被注入/使用后的结果战绩
"""

from .taxonomy import AGENTS, category_for_tool, default_categories, default_keywords
from .store import (
    append_experience_context,
    categories_for_tool,
    ensure_agent_experience_schema,
    extract_used_categories,
    finalize_injection_outcomes,
    finalize_task_experience,
    get_tool_categories,
    match_categories,
    record_experience,
    record_injection,
    record_task_experience,
    register_tool_category,
    reset_schema_cache,
    retrieve_experience_context,
    safe_append_experience_context,
    safe_finalize_task_experience,
)

__all__ = [
    "AGENTS",
    "category_for_tool",
    "default_categories",
    "default_keywords",
    "append_experience_context",
    "safe_append_experience_context",
    "finalize_task_experience",
    "safe_finalize_task_experience",
    "categories_for_tool",
    "ensure_agent_experience_schema",
    "extract_used_categories",
    "finalize_injection_outcomes",
    "get_tool_categories",
    "match_categories",
    "record_experience",
    "record_injection",
    "record_task_experience",
    "register_tool_category",
    "reset_schema_cache",
    "retrieve_experience_context",
]
