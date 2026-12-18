"""经验/能力类别静态定义与工具→类别映射（纯算法，不调用 LLM）。

类别在工具录入/注册时创建或分配；现有工具的默认映射在这里维护。
新工具可通过 register_tool_category(..., category=..., keywords=...) 创建/分配类别。
"""

from __future__ import annotations

import re
from typing import Dict, List

AGENTS = ("conductor", "creator", "scavenger", "engineer", "analyst")

# 类别默认关键词：用于任务开始时确定该从哪些类别检索经验（纯词面匹配）
CATEGORY_KEYWORDS: Dict[str, List[str]] = {
    "image_generate": ["图片", "图像", "画图", "生图", "配图", "海报", "插画", "image", "picture", "photo", "poster"],
    "video_generate": ["视频", "短片", "动画", "剪辑", "video", "clip", "animation"],
    "audio_generate": ["音频", "音乐", "配音", "语音", "声音", "audio", "music", "voice", "sound"],
    "model_generate": ["3d", "三维", "建模", "模型生成", "model_generate", "3d model"],
    "web_search": ["搜索", "查一下", "检索", "查找", "百度", "search", "google", "baidu"],
    "web_scrape": ["抓取", "爬取", "采集", "网页内容", "抖音", "小说", "scrape", "crawl", "fetch", "douyin", "novel"],
    "content_summary": ["总结", "摘要", "归纳", "提炼", "summary", "summarize"],
    "file_ops": ["文件", "目录", "读取文件", "写入文件", "文件操作", "file", "directory", "folder"],
    "memory_ops": ["记忆", "回忆", "memory"],
    "error_fix": ["错误", "报错", "修复", "诊断", "bug", "error", "fix", "diagnose"],
    "tool_generate": ["生成工具", "工具生成", "新工具", "创建工具", "tool_generate", "generate tool"],
    "data_analysis": ["分析", "统计", "表格", "数据", "计算", "图表", "csv", "excel", "data", "analysis", "chart", "table"],
    "document_ops": ["文档", "整理", "报告", "pdf", "word", "markdown", "document", "report"],
    "rag_ops": ["经验", "知识库", "rag", "经验库"],
    "general": [],
}

# 每个 Agent 独立的一套类别集合（conductor 包含子 Agent 的全部能力类别）
AGENT_CATEGORIES: Dict[str, List[str]] = {
    "conductor": [
        "image_generate", "video_generate", "audio_generate", "model_generate",
        "web_search", "web_scrape", "content_summary",
        "file_ops", "memory_ops", "general",
    ],
    "creator": [
        "image_generate", "video_generate", "audio_generate", "model_generate",
        "web_search", "file_ops", "memory_ops", "general",
    ],
    "scavenger": ["web_search", "web_scrape", "content_summary", "file_ops", "general"],
    "engineer": ["error_fix", "tool_generate", "rag_ops", "memory_ops", "file_ops", "general"],
    "analyst": ["data_analysis", "document_ops", "content_summary", "web_search", "file_ops", "memory_ops", "general"],
}

# 工具→类别规则（按顺序匹配，命中即返回）
TOOL_RULES: Dict[str, List[tuple[str, str]]] = {
    "conductor": [
        (r"file|directory|read_text|view_image|open_with_player|copy_file|move_file|delete_file|list_dir", "file_ops"),
        (r"memory|view_my_memory|add_to_my_memory|search_my_memory|delete_from_my_memory|clear_", "memory_ops"),
        (r"sub_agent|agent_status|list_agents|get_user_feedback", "general"),
    ],
    "creator": [
        # 视频规则放前面，避免 image_to_video 被 image 抢先匹配
        (r"video|text_to_video|image_to_video|fetch_result", "video_generate"),
        (r"audio|music|voice|play_audio", "audio_generate"),
        (r"image|wanx|text_to_image|image_edit|interleave", "image_generate"),
        (r"3d|model_generate|modelgen|text_to_model|model_generation", "model_generate"),
        (r"search|baidu|web_search", "web_search"),
        (r"memory|view_my_memory|add_to_my_memory|search_my_memory|delete_from_my_memory|clear_", "memory_ops"),
        (r"file|directory|read_text|write_text|list_dir", "file_ops"),
    ],
    "scavenger": [
        (r"search|baidu|web_search", "web_search"),
        (r"scrape|crawl|fetch|douyin|novel|shuqi|web", "web_scrape"),
        (r"summar", "content_summary"),
        (r"file|directory|read_text|write_text", "file_ops"),
    ],
    "engineer": [
        (r"diagnos|error|treatment|error_fix", "error_fix"),
        (r"generate_local_tool|create_mcp_tool|normalize_mcp_config|rollback_generated_tool|list_generated_tools|tool_gen", "tool_generate"),
        (r"rag|classify_treatment", "rag_ops"),
        (r"memory", "memory_ops"),
        (r"file|directory|read_text|write_text", "file_ops"),
    ],
    "analyst": [
        (r"search|baidu|web_search", "web_search"),
        (r"calc|data|csv|excel|chart|analysis|table|stat", "data_analysis"),
        (r"doc|pdf|word|markdown|report|summar", "document_ops"),
        (r"memory", "memory_ops"),
        (r"file|directory|read_text|write_text", "file_ops"),
    ],
}


def default_categories(agent: str) -> List[str]:
    return list(AGENT_CATEGORIES.get(agent, ["data_analysis", "document_ops", "content_summary", "file_ops", "memory_ops", "general"]))


def default_keywords(category: str) -> List[str]:
    return list(CATEGORY_KEYWORDS.get(category, []))


def category_for_tool(agent: str, tool_name: str) -> str:
    """按工具录入时的静态规则确定类别；无规则则落入 general。"""
    name = str(tool_name or "").lower()
    rules = TOOL_RULES.get(agent)
    if rules is None:
        rules = list(TOOL_RULES.get("analyst", [])) + list(TOOL_RULES.get("scavenger", []))
    for pattern, category in rules:
        if re.search(pattern, name, re.I):
            return category
    return "general"


def is_valid_agent(agent: str) -> bool:
    """允许内置 Agent + agent_catalog 中注册的动态 Agent。"""
    if not agent:
        return False
    if agent in AGENTS:
        return True
    try:
        from shared.agent_catalog import is_registered_agent
        return bool(is_registered_agent(agent))
    except Exception:
        return False
