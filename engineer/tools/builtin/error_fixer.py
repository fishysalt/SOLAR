"""错误诊断与治疗记录工具。"""

import json
from datetime import datetime
from typing import Dict, Any, List, Optional

from shared.error_logger import get_error_logger
from shared.config import get_mysql_config


def _format_experiences(experiences: list) -> str:
    lines = []
    for exp in experiences or []:
        lines.append(f"- **{exp.get('source', exp.get('category', '经验'))}**: {exp.get('content', exp.get('summary', ''))[:300]}")
    return "\n".join(lines) if lines else "暂无相关历史经验"


def diagnose_error(error_id: str) -> str:
    """读取错误日志、相关历史修复经验，生成诊断上下文供 LLM 自主决定修复方案。"""
    logger = get_error_logger()
    error_log = logger.get_error(error_id)
    if not error_log:
        return f"❌ 错误 {error_id} 不存在"

    # 1) 历史修复记录（DB）
    related = []
    try:
        from evolution.experience import list_repairs

        fp = error_log.get("fingerprint", "")
        for r in list_repairs(limit=100):
            if fp and r.get("fingerprint") == fp and r.get("error_id") != error_id:
                related.append(
                    {
                        "source": f"repair:{r.get('error_id')}",
                        "content": f"diagnosis={r.get('diagnosis','')[:150]}; status={r.get('status')}; actions={str(r.get('actions'))[:200]}",
                    }
                )
    except Exception:
        pass

    # 2) engineer 文档知识库
    try:
        from engineer.agent import get_engineer

        engineer = get_engineer()
        err_msg = error_log.get("error", {}).get("message", "")
        kb = engineer.knowledge_base.search(err_msg, top_k=3) if err_msg else []
        for item in kb or []:
            related.append({"source": "knowledge_base", "content": str(item.get("content", item))[:300]})
    except Exception:
        pass

    err = error_log.get("error", {})
    context = f"""
## 错误诊断任务

- **错误 ID**: {error_id}
- **错误指纹**: {error_log.get('fingerprint', '')}
- **出错的 Agent**: {error_log.get('agent')}
- **任务 ID**: {error_log.get('task_id', '')}
- **原始任务**: {error_log.get('original_task', '')}
- **错误类型**: {err.get('type')}
- **错误消息**: {err.get('message')}
- **相关工具**: {err.get('tool', '')}
- **工具参数**: {json.dumps(err.get('args', {}), ensure_ascii=False, default=str)[:800]}
- **上下文**: {json.dumps(error_log.get('context', {}), ensure_ascii=False, default=str)[:1200]}

### 相关历史修复经验
{_format_experiences(related)}

## 可用修复工具
- `generate_local_tool`: 生成/注册一个新的本地工具（会做语法检查 + 冒烟测试 + 自动注册 + 目标 Agent 热重载）
- `create_mcp_tool`: 注册 MCP 工具/配置
- `add_rag_record`: 记录 RAG 经验
- `record_treatment`: 记录治疗结果并把经验存入 RAG
- `classify_treatment`: 建议 RAG 分类
- `claude_read` / `claude_edit` / `claude_write` / `claude_run_command`: 代码读写与命令执行（谨慎使用）
"""
    return context


def record_treatment(
    error_id: str,
    diagnosis: str,
    solution: str,
    files_modified: str,
    rag_category: str = None,
    verification: str = "",
    status: str = "pending_verification",
    target_agent: str = None,
    lesson: str = "",
    tool_name: str = "",
) -> str:
    """记录诊断/治疗结果：更新错误日志、写入 MySQL RAG 与自进化经验表。"""
    logger = get_error_logger()
    error_log = logger.get_error(error_id)
    if not error_log:
        return f"❌ 错误 {error_id} 不存在"

    files_list = [f.strip() for f in str(files_modified or "").split(",") if f.strip()]
    category = rag_category or "error_fix"
    mysql_cfg = get_mysql_config()

    # 1) 更新错误日志状态
    repair_record = {
        "at": datetime.now().isoformat(),
        "by": "engineer",
        "diagnosis": diagnosis,
        "solution": solution,
        "files_modified": files_list,
        "rag_category": category,
        "verification": verification,
        "status": status,
        "tool_name": tool_name,
    }
    if status == "verified":
        try:
            logger.mark_fixed(error_id, diagnosis, solution, files_list)
        except Exception:
            pass
    logger.update_repair(error_id, repair_record, status="fixed" if status == "verified" else status)

    # 2) 写入 MySQL RAG（engineer 分类）
    rag_note = ""
    try:
        from conductor.rag import RAGManager, RAGExperience

        rag = RAGManager(mysql_cfg)
        exp = RAGExperience(
            task_id=error_log.get("task_id") or error_id,
            user_id=error_log.get("agent", "unknown"),
            instruction=(error_log.get("original_task") or error_id)[:500],
            summary=f"[{error_log.get('error',{}).get('type','error')}] {diagnosis[:120]} -> {solution[:160]}",
            state_path="diagnose->fix",
            key_steps=json.dumps({"files_modified": files_list, "tool_name": tool_name}, ensure_ascii=False),
            result_preview=verification[:500],
            success=status == "verified",
            time_cost=0,
            category=category,
        )
        rag.save_experience("engineer", exp)
        rag_note = f"\n📚 已存入 RAG 分类: {category}"
    except Exception as e:
        rag_note = f"\n⚠️ RAG 记录失败: {e}"

    # 3) 写入目标 Agent 的自进化经验（后续任务自动注入）
    lesson_note = ""
    if target_agent and lesson:
        try:
            from evolution.experience import save_lesson

            lid = save_lesson(
                target_agent=target_agent,
                instruction_hint=error_log.get("original_task", ""),
                lesson=lesson,
                error_id=error_id,
                fingerprint=error_log.get("fingerprint", ""),
            )
            lesson_note = f"\n🧠 已写入 {target_agent} 自进化经验 #{lid}"
        except Exception as e:
            lesson_note = f"\n⚠️ 写入经验失败: {e}"

    # 4) 写入修复审计表
    try:
        from evolution.experience import save_repair_record

        save_repair_record(
            error_id=error_id,
            fingerprint=error_log.get("fingerprint", ""),
            agent=error_log.get("agent", ""),
            original_task=error_log.get("original_task", ""),
            diagnosis=diagnosis,
            actions=[{"type": "record_treatment", "files_modified": files_list, "tool_name": tool_name}],
            verification={"text": verification},
            status=status,
        )
    except Exception:
        pass

    return (
        f"✅ 治疗记录已保存: error_id={error_id}\n"
        f"📋 状态: {status}\n"
        f"📁 修改文件: {files_modified}\n"
        f"{rag_note}{lesson_note}"
    )


DIAGNOSE_ERROR_TOOL = {
    "name": "diagnose_error",
    "description": "读取指定 error_id 的完整错误上下文与历史修复经验，用于自主诊断错误。",
    "func": diagnose_error,
    "parameters": {
        "type": "object",
        "properties": {"error_id": {"type": "string", "description": "错误 ID，如 creator_error_001"}},
        "required": ["error_id"],
    },
}

RECORD_TREATMENT_TOOL = {
    "name": "record_treatment",
    "description": "记录错误诊断与治疗结果，写入错误日志、MySQL RAG 经验与自进化经验表。",
    "func": record_treatment,
    "parameters": {
        "type": "object",
        "properties": {
            "error_id": {"type": "string", "description": "错误 ID"},
            "diagnosis": {"type": "string", "description": "诊断结论"},
            "solution": {"type": "string", "description": "修复方案"},
            "files_modified": {"type": "string", "description": "修改的文件列表（逗号分隔）"},
            "rag_category": {"type": "string", "description": "RAG 分类", "default": "error_fix"},
            "verification": {"type": "string", "description": "验证结果", "default": ""},
            "status": {
                "type": "string",
                "description": "状态",
                "enum": ["pending_verification", "verified", "failed"],
                "default": "pending_verification",
            },
            "target_agent": {"type": "string", "description": "需要吸取经验的目标 Agent"},
            "lesson": {"type": "string", "description": "给目标 Agent 的经验条目（后续任务自动注入）"},
            "tool_name": {"type": "string", "description": "涉及/生成的工具名", "default": ""},
        },
        "required": ["error_id", "diagnosis", "solution", "files_modified"],
    },
}
