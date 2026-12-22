"""Creator Agent - 常规Agent，ReAct异步任务系统（统一框架版，数据库驱动工具）"""

import json
import yaml
import sys
import asyncio
import threading
import concurrent.futures
import re

import numpy as np
from pathlib import Path
from typing import Optional, Dict, Any, List
from datetime import datetime
from enum import Enum
# ⚠️ 必须在所有导入之前加载 .env（override=True），确保子 agent 使用自己的 LiteFuse key
from dotenv import load_dotenv
from pathlib import Path
load_dotenv(dotenv_path=Path(__file__).parent / ".env", override=False)

import os

# ========== Langfuse/Litefuse 上报已停用（保留 .env 配置，不再初始化客户端/上报） ==========
from openai import OpenAI
from shared.states import get_state_registry
from shared.config import apply_mysql_override
sys.path.insert(0, str(Path(__file__).parent.parent))
# 新的工具调用模式（数据库驱动）
from shared.tools import get_tool_registry, ToolInfo, ToolType
from .core.file_transfer import get_file_transfer
from .memory.agent_memory import AgentMemory
from creator.llm_config import get_llm_config
from .memory.memory_store import MemoryStore
from .rag import RAGManager
from .rag import RAGExperience
from .utils import (
    log_with_timestamp as log,
    log_process,
    is_task_cancelled,
    mark_task_cancelled,
    clear_cancelled_task,
    send_callback
)
from .rag.knowledge_base import KnowledgeBase


# ========== 任务数据模型 ==========
from shared.states.handlers.common import TaskStatus

class Task:
    """主任务 - 所有信息存储在 isolated_memory 中"""
    def __init__(self, task_id: str, user_id: str, instruction: str):
        self.task_id = task_id
        self.user_id = user_id
        self.instruction = instruction
        self.status = TaskStatus.CREATED
        self.level: int = 1
        self.created_at = datetime.now()
        self.updated_at = datetime.now()
        self.completed_at = None
        self.iteration_count = 0
        self.max_iterations = 30
        self.state_path: List[str] = []
        
        # ========== 唯一信息存储 ==========
        self.isolated_memory: List[Dict[str, str]] = []
        
        # 最终结果
        self.final_result = None
        self.error = None
        
        # ========== 回调信息 ==========
        self.subtask_id: str = ""
        self.callback_url: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "user_id": self.user_id,
            "instruction": self.instruction[:100],
            "status": self.status.value,
            "level": self.level,
            "final_result": self.final_result[:500] if self.final_result else None,
            "error": self.error[:200] if self.error else None,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "iteration": self.iteration_count,
            "memory_count": len(self.isolated_memory)
        }


# ========== 提示词模板 ==========

PROMPT_SUMMARIZE = """你是一个信息筛选助手。以下是用户最近完成的3个任务的摘要。

{summaries}

【当前新任务】
{instruction}

规则：
1. 只提取与当前任务直接相关的信息（用户偏好、常见做法、已知限制、参考案例）
2. 如果没有任何信息对当前任务有帮助，只返回"无"
3. 输出简洁，不超过150字
"""


# ========== CreatorAgent 主类 ==========

class CreatorAgent:
    def __init__(self):
        self.name = "creator"
        self.display_name = "✨ Creator"

        # 文件通道
        self.file_transfer = get_file_transfer()

        # ========== 1. LLM 配置 ==========
        self.llm_config = get_llm_config()
        if not self.llm_config.validate():
            log(self.name, "WARNING", "LLM API Key 未配置")

        self.client = OpenAI(**self.llm_config.get_openai_kwargs())
        self.model = self.llm_config.model
        self.temperature = self.llm_config.temperature
        # LLM 摘要回调
        def llm_summary_callback(prompt: str) -> str:
            try:
                response = self.client.chat.completions.create(
                    model=self.model,
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.3,
                    max_tokens=800
                )
                return response.choices[0].message.content
            except Exception as e:
                log(self.name, "WARNING", f"摘要生成失败: {e}")
                return None

        # ========== 2. 加载配置 ==========
        config_path = Path(__file__).parent / "config.yaml"
        self.config = self._load_config(config_path)
        self.config = apply_mysql_override(self.config, self.name)

        # ========== 3. RAG 知识库 ==========
        rag_dir = Path(__file__).parent / "rag"
        self.knowledge_base = KnowledgeBase(rag_dir)
        #embedding
        self.use_embedding = False
        if self.use_embedding:
            from sentence_transformers import SentenceTransformer

            self._embedding_model = SentenceTransformer('paraphrase-multilingual-MiniLM-L12-v2')
        else:
            self._embedding_model = None
        # ========== 4. 记忆系统 ==========
        memory_dir = Path(__file__).parent / "memory"
        self.memory = AgentMemory(
            self.name, 
            memory_dir, 
            self.config.get("memory", {}), 
            llm_callback=llm_summary_callback
        )

        # ========== 5. 记忆存储层 ==========
        self.store = MemoryStore(self.name, self.config.get("memory", {}))

        # ========== 6. RAG 管理器 ==========
        mysql_config = self.config.get("memory", {}).get("mysql", {})
        self.rag_manager = RAGManager(mysql_config)

        # ========== 7. 工具注册器 ==========
        self.tools = get_tool_registry()
        self.tools.init_mysql(mysql_config)
        self.states = get_state_registry()
        #状态注册
        # 在 __init__ 中，初始化 tools 后
        self.states = get_state_registry()
        self.states.init_mysql(mysql_config)
        state_count = self.states.load_states_for_agent(self.name)
        log(self.name, "INFO", f"已加载 {state_count} 个状态")
        # ========== 从数据库加载属于本 Agent 的所有工具 ==========
        loaded_count = self.tools.load_tools_for_agent(self.name)
        log(self.name, "INFO", f"已从数据库加载 {loaded_count} 个工具")

        # ========== 8. 数据目录 ==========
        self.input_dir = Path(__file__).parent / "data" / "input"
        self.output_dir = Path(__file__).parent / "data" / "output"
        self.input_dir.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # ========== 9. 任务管理 ==========
        self._tasks: Dict[str, Task] = {}
        self._task_lock = threading.Lock()

        # ========== 10. 过程消息回调 ==========
        self._process_callback = None

        log(self.name, "INFO", f"初始化完成（统一框架版）")
        log(self.name, "INFO", f"记忆目录: {memory_dir}")
        log(self.name, "INFO", f"RAG 文档数: {self.knowledge_base.get_stats()['document_count']}")
        log(self.name, "INFO", f"LLM: {self.llm_config.provider}/{self.model}")
        log(self.name, "INFO", f"已注册 {len(self.tools.list_tools(self.name))} 个工具（本Agent）")

        # ========== Langfuse 启动自检 trace 已停用（不做任何上报） ==========
        # from shared.tools.tracing import trace_startup_check
        # trace_startup_check(self.name)

    # ========== 配置加载 ==========

    def _load_config(self, config_path: Path) -> dict:
        if not config_path.exists():
            return self._get_default_config()
        with open(config_path, 'r', encoding='utf-8') as f:
            return yaml.safe_load(f)

    def _get_default_config(self) -> dict:
        return {
            "name": "creator",
            "memory": {
                "summary_limit": 3,
                "short_term_window": 30,
                "redis": {
                    "host": "localhost",
                    "port": 6379,
                    "db": 0
                },
                "mysql": {
                    "host": "localhost",
                    "port": 3306,
                    "database": "solar_ma",
                    "user": "root",
                    "password": ""
                }
            }
        }

    # ========== 过程消息回调 ==========

    def set_process_callback(self, callback):
        self._process_callback = callback
        log(self.name, "INFO", "📡 过程消息回调已注册")

    def _emit_process(self, content: str, emoji: str = "✨"):
        log_process(self.name, content, emoji)
        if self._process_callback:
            try:
                self._process_callback(content, emoji)
            except Exception as e:
                log(self.name, "WARNING", f"过程回调失败: {e}")

    # ========== 任务管理 ==========

    def _generate_task_id(self) -> str:
        import random
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        random_suffix = f"{random.randint(0, 65535):04x}"
        return f"crt_task_{timestamp}_{random_suffix}"

    def _get_task(self, task_id: str) -> Optional[Task]:
        with self._task_lock:
            return self._tasks.get(task_id)

    def _update_task_status(self, task_id: str, status: TaskStatus):
        with self._task_lock:
            task = self._tasks.get(task_id)
            if task:
                task.status = status
                task.updated_at = datetime.now()

    # ========== 创建任务 ==========

    def _create_task(self, user_id: str, instruction: str) -> Task:
        task_id = self._generate_task_id()
        task = Task(task_id, user_id, instruction)

        # ===== 已停用（保留原函数/旧表，未来评估或记忆转换可能复用）=====
        # 原 LLM 摘要筛选 + 旧 RAG 经验上下文（由 shared.experience 算法经验线替代）
        # recent_summaries = self.store.get_recent_summaries_sync(user_id, limit=3)
        # useful_info = self._extract_useful_info(recent_summaries, instruction)
        # rag_context = self._get_rag_context(instruction)

        # 4. 初始化 isolated_memory
        permanent_prompt = self.memory.get_permanent_prompt()
        task.isolated_memory = [
            {"role": "system", "content": permanent_prompt},
            {"role": "user", "content": instruction}
        ]
        self._append_evolution_lessons(task)
        try:
            from shared.experience import safe_append_experience_context
            safe_append_experience_context(self, task)
        except Exception:
            pass

        # 5. 存储到Redis
        self.store.save_task_memory(task.task_id, task.isolated_memory)

        with self._task_lock:
            self._tasks[task_id] = task

        log(self.name, "INFO", f"📋 任务创建: {task_id} (记忆: {len(task.isolated_memory)} 条)")
        return task

    def _create_task_with_id(
        self, task_id: str, user_id: str, instruction: str,
        rag_replan: Optional[Dict[str, Any]] = None, parent_task_id: str = "",
    ) -> Task:
        """使用指定task_id创建任务（供handle_task调用）"""
        task = Task(task_id, user_id, instruction)
        task.parent_task_id = parent_task_id or ""
        task.rag_replan = rag_replan if isinstance(rag_replan, dict) else None
        # 自进化：每次任务开始前刷新本 Agent 工具（刚生成的工具可立即被使用）
        try:
            self.tools.reload_agent_tools(self.name)
        except Exception as e:
            log(self.name, "WARNING", f"工具重载失败: {e}")

        # ===== 已停用（保留原函数/旧表）：原 LLM 摘要筛选 + 旧 RAG 经验上下文 =====
        # recent_summaries = self.store.get_recent_summaries_sync(user_id, limit=3)
        # useful_info = self._extract_useful_info(recent_summaries, instruction)
        # rag_context = self._get_rag_context(instruction)

        permanent_prompt = self.memory.get_permanent_prompt()
        task.isolated_memory = [
            {"role": "system", "content": permanent_prompt},
            {"role": "user", "content": instruction}
        ]
        self._append_evolution_lessons(task)
        try:
            from shared.experience import safe_append_experience_context
            safe_append_experience_context(self, task)
        except Exception:
            pass

        self.store.save_task_memory(task.task_id, task.isolated_memory)

        with self._task_lock:
            self._tasks[task_id] = task

        log(self.name, "INFO", f"📋 任务创建: {task_id}")
        return task

    def _append_evolution_lessons(self, task: "Task"):
        try:
            from evolution.experience import get_lessons, format_lessons_block

            lessons = get_lessons(self.name, task.instruction, limit=3)
            block = format_lessons_block(lessons)
            if block:
                idx = max(0, len(task.isolated_memory) - 1)
                task.isolated_memory.insert(idx, {"role": "system", "content": block})
        except Exception:
            pass

    def _extract_useful_info(self, summaries: List[Dict], instruction: str) -> str:
        if not summaries:
            return ""

        summary_text = ""
        for i, s in enumerate(summaries, 1):
            summary_text += f"\n任务{i}: {s.get('summary', '')[:300]}"
            if s.get('key_points'):
                summary_text += f"\n  关键点: {', '.join(s.get('key_points', [])[:3])}"

        prompt = PROMPT_SUMMARIZE.format(
            summaries=summary_text,
            instruction=instruction
        )

        try:
            response = self._call_llm_sync(prompt, temperature=0.3)
            result = response.strip()
            if result == "无" or len(result) < 5:
                return ""
            return result
        except Exception as e:
            log(self.name, "WARNING", f"历史信息提炼失败: {e}")
            return ""

    def _extract_keywords(self, instruction: str) -> List[str]:
        words = instruction.replace('，', ' ').replace('、', ' ').split()
        return [w for w in words if len(w) > 1][:5]
#rag========
    def _get_rag_context(self, instruction: str) -> str:
        if self.use_embedding and self._embedding_model is not None:
            return self._get_rag_context_embedding(instruction)
        else:
            return self._get_rag_context_keyword(instruction)
    def _get_rag_embedding(self, instruction: str) -> str:
        try:
            print(f"[DEBUG] _get_rag_context 开始, instruction='{instruction[:50]}...'")
            
            # 获取所有分类
            categories = self.rag_manager.get_all_categories(self.name)
            if not categories:
                print("[DEBUG] 无分类 → 返回空字符串")
                return ""
            
            cat_names = [cat.category for cat in categories]
            print(f"[DEBUG] 分类列表: {cat_names}")

            # 编码分类和指令
            print("[DEBUG] 开始编码分类...")
            cat_embs = self._embedding_model.encode(cat_names, convert_to_numpy=True)
            print(f"[DEBUG] 分类编码完成, shape: {cat_embs.shape}")
            
            print("[DEBUG] 开始编码指令...")
            inst_emb = self._embedding_model.encode(instruction, convert_to_numpy=True)
            print(f"[DEBUG] 指令编码完成, shape: {inst_emb.shape}")

            # 计算余弦相似度
            print("[DEBUG] 计算余弦相似度...")
            sim = np.dot(cat_embs, inst_emb) / (np.linalg.norm(cat_embs, axis=1) * np.linalg.norm(inst_emb))
            best_idx = np.argmax(sim)
            max_sim = sim[best_idx]
            
            print(f"[DEBUG] 最高相似度: {max_sim:.4f}, 对应分类: '{cat_names[best_idx]}'")
            
            threshold = 0.25  # 可调
            if max_sim < threshold:
                print(f"[DEBUG] 相似度 {max_sim:.4f} < 阈值 {threshold} → 无匹配，返回空字符串")
                return ""

            matched_category = cat_names[best_idx]
            print(f"[DEBUG] 匹配成功: '{matched_category}'")

            # 检索经验
            print(f"[DEBUG] 开始检索分类 '{matched_category}' 的经验...")
            experiences = self.rag_manager.get_experiences(
                agent_name=self.name,
                category=matched_category,
                user_id=None,
                limit=5
            )
            if not experiences:
                print(f"[DEBUG] 分类 '{matched_category}' 下无经验 → 返回空字符串")
                return ""
            
            print(f"[DEBUG] 获取到 {len(experiences)} 条经验")

            # 构建返回内容
            lines = ["【历史工作经验参考】"]
            from datetime import datetime
            for idx, exp in enumerate(experiences):
                created_at = exp.get('created_at')
                if isinstance(created_at, datetime):
                    created_at_str = created_at.strftime("%Y-%m-%d %H:%M")
                else:
                    created_at_str = str(created_at)[:16] if created_at else ""
                summary = exp.get('summary', '')[:150] if exp.get('summary') else ""
                lines.append(f"- [{created_at_str}] {summary}")
                print(f"[DEBUG] 经验 {idx+1}: {created_at_str} - {summary[:30]}...")

            result = "\n".join(lines)
            print(f"[DEBUG] 成功构建上下文，长度 {len(result)} 字符")
            return result

        except Exception as e:
            print(f"[DEBUG] 异常: {type(e).__name__}: {e}")
            import traceback
            traceback.print_exc()
            log(self.name, "WARNING", f"RAG 检索失败: {e}")
            return ""

    def _get_rag_context_keyword(self, instruction: str) -> str:
        # 原有的关键词匹配实现（从旧版恢复）
        try:
            from evolution.experience import search_agent_rag

            hits = search_agent_rag(self.rag_manager, self.name, instruction, limit=5)
            if hits:
                lines = ["【历史工作经验参考】"]
                for exp in hits:
                    summary = (exp.get('summary') or '')[:180]
                    lines.append(f"- [{exp.get('category', '')}] {summary}")
                return "\n".join(lines)

            keywords = self._extract_keywords(instruction)
            categories = self.rag_manager.get_all_categories(self.name)
            if not categories:
                return ""

            matched_category = None
            for cat in categories:
                for kw in keywords:
                    if kw.lower() in cat.category.lower():
                        matched_category = cat.category
                        break
                if matched_category:
                    break

            if not matched_category:
                return ""

            experiences = self.rag_manager.get_experiences(
                agent_name=self.name,
                category=matched_category,
                user_id=None,
                limit=5
            )

            if not experiences:
                return ""

            lines = ["【历史工作经验参考】"]
            for exp in experiences:
                created_at = exp.get('created_at')
                if isinstance(created_at, datetime):
                    created_at_str = created_at.strftime("%Y-%m-%d %H:%M")
                else:
                    created_at_str = str(created_at)[:16] if created_at else ""
                summary = exp.get('summary', '')[:150] if exp.get('summary') else ""
                lines.append(f"- [{created_at_str}] {summary}")

            return "\n".join(lines)

        except Exception as e:
            log(self.name, "WARNING", f"RAG 检索失败: {e}")
            return ""

    def _call_llm_sync(self, prompt: str, temperature: float = 0.3) -> str:
        response = self.client.chat.completions.create(
            model=self.model,
            messages=[{"role": "user", "content": prompt}],
            temperature=temperature,
            max_tokens=1000
        )
        return response.choices[0].message.content

    async def _call_llm_async(self, system_prompt: str, user_prompt: str) -> str:
        def _sync_call():
            return self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt}
                ],
                temperature=0.3,
                max_tokens=2000
            )

        with concurrent.futures.ThreadPoolExecutor() as executor:
            loop = asyncio.get_event_loop()
            response = await loop.run_in_executor(executor, _sync_call)
        return response.choices[0].message.content

    # ========== 提交任务（UI调试） ==========

    def submit_task(self, user_id: str, instruction: str) -> str:
        task = self._create_task(user_id, instruction)
        log(self.name, "INFO", f"📋 任务已提交: {task.task_id}")
        asyncio.create_task(self._run_submitted_task(task.task_id, task))
        return task.task_id

    async def _run_submitted_task(self, task_id: str, task=None):
        result = await self._execute_task(task_id)
        if task is None:
            task = self._get_task(task_id)
        if task is not None:
            try:
                from shared.selfheal import recovery
                recovery.finish_task_checkpoint(self.name, task)
            except Exception:
                pass
            try:
                from shared.selfheal.service import finalize_subagent_result
                result = await finalize_subagent_result(self, task, result)
            except Exception:
                pass
            try:
                with self._task_lock:
                    cur = self._tasks.get(task_id)
                    if cur is not None and cur is not task:
                        cur.status = task.status
                        cur.final_result = task.final_result
                        cur.error = task.error
            except Exception:
                pass

    # ========== 核心：处理任务（creator调用） ==========

    async def handle_task(
        self,
        instruction: str,
        input_files: list = None,
        task_id: str = None,
        subtask_id: str = "",
        callback_url: str = None,
        user_id: str = "default",
        skip_heal: bool = False,
        attempt_no: int = 1,
        repair_id: str = "",
        async_mode: bool = False,
        parent_task_id: str = "",
        rag_replan: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if not task_id:
            task_id = self._generate_task_id()
            log(self.name, "INFO", f"📥 收到任务（无task_id，自动生成）: {instruction[:50]}...")
        else:
            log(self.name, "INFO", f"📥 收到任务: {task_id} | {instruction[:50]}...")

        if is_task_cancelled(task_id):
            log(self.name, "INFO", f"⏹️ 任务 {task_id} 已被取消，跳过执行")
            return {
                "status": "cancelled",
                "message": f"任务 {task_id} 已被取消",
                "task_id": task_id
            }

        before_files = set(self._list_output_files())
        local_files = self._process_input_files(input_files or [])

        task = self._create_task_with_id(task_id, user_id, instruction, rag_replan=rag_replan, parent_task_id=parent_task_id)
        task.subtask_id = subtask_id
        task.callback_url = callback_url
        task.skip_heal = bool(skip_heal)
        task.attempt_no = int(attempt_no or 1)
        task.repair_id = repair_id
        task.async_mode = bool(async_mode)
        task.parent_task_id = parent_task_id

        self.memory.add_short_term("user", instruction)
        if local_files:
            file_info = f"用户提供了输入文件: {[f.name for f in local_files]}"
            self.memory.add_short_term("system", file_info)

        self._emit_process(f"▶️ 开始执行任务: {task_id[:12]}...", "🚀")
        self._update_task_status(task_id, TaskStatus.RUNNING)

        result = await self._execute_task(task_id)

        try:
            from shared.selfheal import recovery
            recovery.finish_task_checkpoint(self.name, task)
        except Exception:
            pass
        # 失败自动交 Engineer 内部消化（skip_heal 的重试请求只把原始结果交回 Engineer）
        try:
            from shared.selfheal.service import finalize_subagent_result
            result = await finalize_subagent_result(self, task, result, skip_heal=skip_heal)
        except Exception as e:
            log(self.name, "WARNING", f"失败自愈收尾异常: {e}")

        after_files = set(self._list_output_files())
        new_files = list(after_files - before_files)

        if result.get("status") == "success":
            result["output_files"] = new_files
        result["task_id"] = task_id

        self.memory.add_short_term("assistant", result.get("message", "") or result.get("error", ""))

        # ========== 发送回调 ==========
        if callback_url and task_id and not async_mode:
            status = result.get("status", "error")
            if status == "success":
                await send_callback(
                    callback_url=callback_url,
                    task_id=task_id,
                    subtask_id=subtask_id,
                    status="completed",
                    result=result.get("message", "任务完成"),
                    output_files=new_files
                )
            else:
                await send_callback(
                    callback_url=callback_url,
                    task_id=task_id,
                    subtask_id=subtask_id,
                    status="failed",
                    error=result.get("error", "未知错误")
                )

            clear_cancelled_task(task_id)

        log(self.name, "INFO", f"📤 任务完成: {result.get('status')}")
        return result

    # ========== 核心执行循环 ==========

    async def _execute_task(self, task_id: str) -> Dict[str, Any]:
        task = self._get_task(task_id)
        if not task:
            return {"status": "error", "error": f"任务不存在: {task_id}"}

        self._update_task_status(task_id, TaskStatus.RUNNING)
        self._emit_process(f"\u25b6\ufe0f 执行任务: {task_id[:12]}...", "\U0001f680")
        try:
            from shared.selfheal import recovery
            recovery.save_task_checkpoint(self.name, task)
        except Exception:
            pass
        # 计划图执行（两级规划：本 Agent 工具级本地计划）；失败/未启用时回退旧状态机
        try:
            from shared.plan_graph.integration import maybe_execute_local_plan
            _plan_result = await maybe_execute_local_plan(self, task)
            if _plan_result is not None:
                return _plan_result
        except Exception as _plan_e:
            log(self.name, "WARNING", f"计划图执行异常，回退状态机: {_plan_e}")

        # ========== Langfuse Root Span 已停用：保留无操作占位，不创建/上报任何 trace ==========
        class _NoopSpan:
            trace_id = "disabled"

            def update(self, *args, **kwargs):
                return None

        class _NoopCtx:
            def __enter__(self):
                return _NoopSpan()

            def __exit__(self, *args):
                return False

        with _NoopCtx() as _root_span:
            with _NoopCtx():
                log(self.name, "INFO", f"[任务] {task_id} 开始执行（Langfuse 上报已禁用）")

                try:
                    while task.iteration_count < task.max_iterations:
                        task.iteration_count += 1

                        if task.status == TaskStatus.CANCELLED:
                            self._emit_process("\u23f9\ufe0f 任务已取消", "\u23f9\ufe0f")
                            _root_span.update(output="task cancelled", level="WARNING", status_message="cancelled")
                            return {"status": "cancelled", "message": "任务被取消"}

                        # 1. LLM 决策 → langfuse.openai 自动创建子 generation
                        decision = await self._decide_next_state(task)
                        if decision is None:
                            task.error = "无法解析LLM决策"
                            self._update_task_status(task_id, TaskStatus.FAILED)
                            self._record_task_error(task, "llm_decision_failed", task.error)
                            _root_span.update(output="LLM decision failed", level="ERROR", status_message=task.error)
                            return {"status": "failed", "error": task.error}

                        state_id = decision.get("state")
                        data = decision.get("data", {})

                        log(self.name, "INFO", f"\U0001f4cb 选择状态: {state_id}")
                        self._emit_process(f"\U0001f4cb 选择: {state_id}", "\U0001f4cb")

                        # 2. 执行状态
                        result = await self._execute_state(task, state_id, data)

                        # 3. 如果状态执行返回了结果（reply或fail），直接返回
                        if result is not None:
                            _root_span.update(output=str(result)[:500], level="DEFAULT")
                            return result

                        try:
                            from shared.selfheal import recovery
                            recovery.save_task_checkpoint(self.name, task)
                        except Exception:
                            pass

                        # 4. 检查是否应该结束循环
                        if task.status in [TaskStatus.COMPLETED, TaskStatus.FAILED]:
                            break

                    # 达到最大迭代次数
                    if task.iteration_count >= task.max_iterations and task.status != TaskStatus.COMPLETED:
                        task.error = f"达到最大迭代次数 ({task.max_iterations})"
                        self._update_task_status(task_id, TaskStatus.FAILED)
                        self._record_task_error(task, "max_iterations", task.error)
                        _root_span.update(output=task.error, level="ERROR", status_message="max_iterations")
                        return {"status": "failed", "error": task.error}

                except Exception as e:
                    log(self.name, "ERROR", f"任务执行异常: {task_id} - {e}", error=True)
                    self._update_task_status(task_id, TaskStatus.FAILED)
                    task.error = str(e)
                    self._record_task_error(task, "task_exception", str(e))
                    _root_span.update(output=str(e), level="ERROR", status_message="exception")
                    return {"status": "failed", "error": str(e)}

                # 如果循环结束但没有返回结果（理论上不会发生）
                _root_span.update(output="unexpected end", level="ERROR", status_message="no result")
                return {"status": "failed", "error": "任务执行结束但未返回结果"}

    async def resume_interrupted_tasks(self) -> int:
        """启动时从检查点恢复断电/热补丁中断的任务（从最后一次输出继续）。"""
        from shared.selfheal import recovery
        if str(os.getenv("SOLAR_DISABLE_RECOVERY", "0")).lower() in ("1", "true", "on", "yes"):
            return 0
        try:
            rows = recovery.list_resumable(self.name)
        except Exception:
            return 0
        resumed = 0
        for r in rows:
            task_id = r["task_id"]
            if task_id in self._tasks:
                continue
            try:
                row = r["row"]
                extra = r.get("extra") or {}
                task = Task(task_id, row.get("user_id") or "default", row.get("instruction") or "")
                task.status = TaskStatus.RUNNING
                task.isolated_memory = list(r.get("isolated_memory") or [])
                task.state_path = list(r.get("state_path") or [])
                task.iteration_count = int(row.get("iteration_count") or 0)
                task.level = int(row.get("level") or 1)
                task.attempt_no = int(row.get("attempt_no") or 1)
                task.skip_heal = bool(extra.get("skip_heal", False)) if isinstance(extra, dict) else False
                task.async_mode = bool(extra.get("async_mode", False)) if isinstance(extra, dict) else False
                task.parent_task_id = extra.get("parent_task_id", "") if isinstance(extra, dict) else ""
                if isinstance(extra, dict):
                    for _k in ("root_task_id", "plan_graph", "plan_state", "plan_run_id", "plan_version"):
                        if extra.get(_k) is not None:
                            setattr(task, _k, extra.get(_k))
                    if extra.get("plan_graph"):
                        task._plan_graph_attempted = True
                if isinstance(extra, dict) and isinstance(extra.get("rag_replan"), dict):
                    task.rag_replan = extra.get("rag_replan")
                task.subtask_id = row.get("subtask_id") or ""
                task.callback_url = row.get("callback_url") or None
                with self._task_lock:
                    self._tasks[task_id] = task
                asyncio.create_task(self._resume_one(task_id))
                resumed += 1
            except Exception:
                continue
        return resumed

    async def _resume_one(self, task_id: str):
        try:
            task = self._get_task(task_id)
            result = await self._execute_task(task_id)
            if task is not None:
                try:
                    from shared.selfheal.service import finalize_subagent_result
                    result = await finalize_subagent_result(self, task, result, skip_heal=bool(getattr(task, "skip_heal", False)))
                except Exception:
                    pass
                try:
                    from shared.selfheal import recovery
                    recovery.finish_task_checkpoint(self.name, task)
                except Exception:
                    pass
                if getattr(task, "async_mode", False):
                    try:
                        from shared.async_comm import deliver_async_result
                        await deliver_async_result(
                            self, task_id, result,
                            callback_url=getattr(task, "callback_url", None),
                            subtask_id=getattr(task, "subtask_id", ""),
                        )
                    except Exception:
                        pass
            log(self.name, "INFO", f"🔁 恢复任务完成: {task_id} status={result.get('status') if isinstance(result, dict) else '?'}")
        except Exception as e:
            log(self.name, "ERROR", f"恢复任务异常: {task_id} - {e}", error=True)

    async def _decide_next_state(self, task: Task) -> Optional[Dict[str, Any]]:
        memory_text = self._format_memory(task.isolated_memory)
        # 每次决策前刷新状态描述，让 Judge 对 wait 等状态的自动优化无需重启立即生效
        try:
            self.states.refresh_agent_states(self.name)
        except Exception:
            pass
        states_desc = self._build_states_description(task.level)  # 动态生成状态列表
        tools_summary = self.tools.get_tools_summary(self.name) if self.tools else "（当前没有可用工具）"
        # 运行时注入实时学习的异步工具等待估计（无需等 Judge 巡检即可指导 LLM 决定 wait_time）
        try:
            from shared.evolution import wait_estimates
            hints = []
            for e in wait_estimates.list_async_estimates(self.name, limit=5):
                hints.append(
                    f"- {e.get('tool_name')}: {e.get('summary')}（建议 wait_time={e.get('recommended_wait_s')}）"
                )
            pending = getattr(task, "_pending_async_job", None)
            if isinstance(pending, dict):
                ft = wait_estimates.resolve_fetch_tool(self, pending) or str(pending.get("submit_tool") or "")
                est = wait_estimates.get_tool_estimate(self.name, ft, limit=8) if ft else None
                if est:
                    hints.append(
                        f"- 当前 pending 异步任务请用 {ft} 查询: {est.get('summary')}（建议 wait_time={est.get('recommended_wait_s')}）"
                    )
            if hints:
                states_desc += "\n\n【异步工具等待估计（实时学习，wait_time 请参考）】\n" + "\n".join(hints[:6])
        except Exception:
            pass

        user_prompt = f"""{memory_text}

    {states_desc}

【可用工具】
{tools_summary}

调用工具时请输出 state=call_tool，data={{"tool_name": "工具名", "args": {{...}}}}。
    请根据当前任务状态，从上述可用状态中选择最合适的下一步状态。只返回JSON。"""

        system_prompt = r"""你是任务执行专家，负责决定任务的下一个状态。

通用规则：
- 根据当前任务上下文和提供的可用状态列表，选择最合适的下一步状态。
- 如果调用工具（call_tool）且结果需要保存到本地，默认输出目录为 "E:\Agents\SOLAR_MA\creator\data\output"。
- 如果任务完成并返回链接（reply），请确保返回完整的链接，包括所有权限参数（如 expired=xxx）。
- 完成任务需要外部能力（如读取/写入文件、访问环境信息）时，必须优先选择 call_tool 调用工具（即使不确定工具是否存在，也按最贴切的 tool_name 与 args 尝试；系统会记录能力缺口并自动补齐）。
- 长耗时异步工具（尤其 Wan26 视频生成）：submit 后先调用 fetch/query 工具查看状态；若返回 PENDING/RUNNING，再选择 wait 并按状态描述中的等待估计填写 data.wait_time；等待处理器会在等待结束后自动调用 fetch/query 并把真实结果写入上下文；你下一轮必须基于最新工具结果决定 reply 或继续等待，禁止无视结果连续多次只选 wait。
- 不要编造需要从环境/文件获得的数据；没有证据时尝试调用工具。
- 当任务要求读写“工作区文件”时，文件路径使用相对路径（如 out.txt），不要拼接 data/output 目录或绝对路径。
- 只返回JSON，不要附加其他文字。"""

        try:
            from shared.evolution import guards
            guard_hint = guards.collect_prompt_guard_hint(self.name, task)
            if guard_hint:
                system_prompt = system_prompt + "\n\n" + guard_hint
        except Exception:
            pass

        from shared.llm_json import call_json_with_retries, clip_text

        async def call_fn(sys_p: str, usr_p: str, tokens: int):
            def _sync_call():
                return self.client.chat.completions.create(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": sys_p},
                        {"role": "user", "content": usr_p}
                    ],
                    temperature=0.3,
                    max_tokens=tokens
                )
            with concurrent.futures.ThreadPoolExecutor() as executor:
                loop = asyncio.get_event_loop()
                response = await loop.run_in_executor(executor, _sync_call)
            try:
                from shared.judge.metrics import accumulate_usage
                accumulate_usage(task, response, agent_name=self.name, model=self.model)
            except Exception:
                pass
            choice = response.choices[0]
            message = choice.message
            return {
                "content": message.content or "",
                "reasoning": getattr(message, "reasoning_content", "") or "",
                "finish_reason": getattr(choice, "finish_reason", "") or "",
                "tool_calls": getattr(message, "tool_calls", None),
            }

        def compact_builder():
            recent = task.isolated_memory[-5:]
            mem_lines = ["【最近上下文（精简）】"]
            for item in recent:
                mem_lines.append(f"[{item.get('role', 'unknown')}] {clip_text(item.get('content', ''), 2500)}")
            compact_tools = "\n".join(
                [line[:220] for line in str(tools_summary).splitlines()[:80]]
            )[:7000]
            sys_c = (
                "你是任务执行专家，负责决定任务的下一个状态。"
                "必须只返回严格 JSON：{\"state\":\"状态ID\",\"reasoning\":\"理由\",\"data\":{...}}。"
                "工具调用 state=call_tool, data={\"tool_name\":\"...\",\"args\":{...}}；只返回JSON。"
            )
            usr_c = (
                "\n".join(mem_lines)
                + f"\n\n{states_desc}\n\n【可用工具（精简）】\n{compact_tools}\n\n"
                "请直接输出最终 JSON，不要输出思考过程或 markdown。"
            )
            return sys_c, usr_c

        try:
            decision, meta = await call_json_with_retries(
                call_fn, system_prompt, user_prompt,
                agent_name=self.name, max_attempts=3, max_tokens=4096,
                normalize=True, compact_prompt=compact_builder,
                log_fn=lambda msg: log(self.name, "WARNING", msg),
            )
            if decision is None:
                log(self.name, "ERROR",
                    f"LLM 决策在 {meta.get('attempts', 3)} 次尝试后仍无法解析为 JSON",
                    error=True)
                return None
            if meta.get("attempts", 1) > 1:
                log(self.name, "INFO", f"LLM 决策经 {meta.get('attempts')} 次尝试解析成功")
            return decision
        except Exception as e:
            log(self.name, "ERROR", f"LLM决策失败: {e}", error=True)
            return None
    def _parse_json(self, content: str) -> Optional[Dict[str, Any]]:
        from shared.llm_json import extract_json_dict
        return extract_json_dict(content)

    def _format_memory(self, memory: List[Dict]) -> str:
        from shared.llm_json import clip_text
        lines = ["【任务完整上下文】"]
        for item in memory:
            role = item.get("role", "unknown")
            content = clip_text(item.get("content", ""), 6000)
            lines.append(f"[{role}] {content}")
        return "\n".join(lines)

    def _build_states_description(self, level: int) -> str:
        """从状态注册器动态构建状态描述"""
        states = self.states.get_agent_state_list(self.name, level)
        if not states:
            return "【可用状态】\n无可用状态"

        lines = ["【可用状态】"]
        for s in states:
            lines.append(f"- {s.state_id}: {s.description}")
        lines.append("")
        lines.append('{"state": "状态ID", "reasoning": "理由", "data": {...}}')
        lines.append("")
        return "\n".join(lines)

    # ========== 状态执行 ==========

    async def _execute_state(self, task: Task, state_id: str, data: Dict) -> Optional[Dict[str, Any]]:
        """执行状态（由状态注册器动态路由）"""
        state_info = self.states.get_state(state_id)
        if not state_info:
            log(self.name, "WARNING", f"未找到匹配状态: {state_id}")
            # 尝试获取 fail 状态
            fail_state = self.states.get_state("fail")
            if fail_state:
                return await fail_state.handler(self, task, {"error": f"未知状态: {state_id}"})
            else:
                return {"status": "failed", "error": f"未知状态: {state_id}"}

        # 更新执行计数
        self.states.update_state_execution(state_id, self.name)

        task.state_path.append(state_id)
        try:
            from shared.evolution import state_stats
            state_stats.record_state_selected(self.name, state_id)
            from shared.judge import metrics as _metrics
            _metrics.record_state_task_metric(task, state_id)
        except Exception:
            pass
        try:
            result = await state_info.handler(self, task, data)
            try:
                from shared.evolution import state_stats
                failed = isinstance(result, dict) and (
                    str(result.get("status") or "") in ("failed", "error", "cancelled")
                    or bool(result.get("terminal_failed"))
                )
                state_stats.record_state_outcome(self.name, state_id, not failed)
            except Exception:
                pass
            if state_info.is_final and result is not None:
                return result
            return result
        except Exception as e:
            log(self.name, "ERROR", f"状态执行异常 {state_id}: {e}", error=True)
            try:
                from shared.evolution import state_stats
                state_stats.record_state_outcome(self.name, state_id, False)
            except Exception:
                pass
            fail_state = self.states.get_state("fail")
            if fail_state:
                return await fail_state.handler(self, task, {"error": f"状态执行失败: {str(e)}"})
            else:
                return {"status": "failed", "error": f"状态执行失败: {str(e)}"}
    async def _fallback_fail(self, task: Task, data: Dict) -> Dict[str, Any]:
        """紧急失败处理（不经过状态机）"""
        error = data.get("error", "状态执行出现错误（选择状态后执行时出现错误）")
        task.error = error
        task.completed_at = datetime.now()
        self._update_task_status(task.task_id, TaskStatus.FAILED)
        return await self._finalize_task(task, success=False, error=error)

    # ========== 状态处理器 ==========
    #已迭代为状态注册器动态路由，不再需要单独定义
    # ========== 统一回传方法 ==========

    def _record_task_error(self, task: Task, error_type: str, message: str, auto_dispatch: bool = True):
        """记录任务级错误并触发自进化派单（每个任务只记一次任务级错误）。"""
        if getattr(task, "error_recorded", False):
            return
        try:
            from evolution.recorder import record_error

            record_error(
                agent=self.name,
                original_task=task.instruction,
                error_type=error_type,
                message=message,
                task_id=task.task_id,
                user_id=task.user_id,
                context={
                    "iteration": task.iteration_count,
                    "state_path": list(task.state_path),
                    "error": task.error,
                },
                source_file=__file__,
                auto_dispatch=auto_dispatch,
            )
            task.error_recorded = True
        except Exception:
            pass
        try:
            from shared.experience import safe_finalize_task_experience
            safe_finalize_task_experience(self, task, False)
        except Exception:
            pass

    async def _finalize_task(self, task: Task, success: bool, message: str = None, error: str = None) -> Dict[str, Any]:
        """
        统一任务完结方法
        
        1. 更新任务状态
        2. 存储任务记忆到MySQL（完整版 + 摘要版）
        3. 存储RAG工作经验
        4. 清理Redis
        5. 发送过程消息
        6. 返回结果
        """
        # 1. 更新状态
        if success:
            self._update_task_status(task.task_id, TaskStatus.COMPLETED)
            self._emit_process(f"✅ 任务完成: {message[:50] if message else '无结果'}...", "✅")
            log(self.name, "INFO", f"✅ 任务完成: {task.task_id}")
        else:
            self._update_task_status(task.task_id, TaskStatus.FAILED)
            self._emit_process(f"❌ 任务失败: {error[:50] if error else '未知错误'}", "❌")
            log(self.name, "WARNING", f"❌ 任务失败: {task.task_id} - {error}")
            self._record_task_error(task, "task_failed", error or "未知错误")

        # 2. 存储完整记忆到MySQL（无LLM）
        self.store.save_raw_memory(
            task_id=task.task_id,
            user_id="creator",
            instruction=task.instruction,
            final_result=task.final_result,
            isolated_memory=task.isolated_memory,
            subtasks=[],
            duration=(task.completed_at - task.created_at).total_seconds(),
            iteration_count=task.iteration_count,
            completed_at=task.completed_at
        )

        # ===== 已停用（保留原函数/旧表，未来评估或记忆转换可能复用）：LLM 合并簿记摘要 + 旧 RAG 经验 =====
        # bookkeeping = await self._generate_task_bookkeeping(task)
        # ts = bookkeeping.get("task_summary", {})
        # self.store.save_summary_memory(...)
        # rag_data = bookkeeping.get("rag_experience", {})
        # ... self.rag_manager.save_experience(self.name, exp) ...

        # 新经验线：任务段结束按能力类别记录经验（零 LLM）并回填注入经验战绩
        try:
            from shared.experience import safe_finalize_task_experience, extract_used_categories
            safe_finalize_task_experience(self, task, success)
            used_categories = extract_used_categories(self.name, task)
        except Exception:
            used_categories = []

        # 6. 清理Redis
        self.store.delete_task_memory(task.task_id)

        # 5. 记录修正（Correction Score）与 Langfuse trace 摘要均已停用，不再上报
        # self._record_task_score(task, success, message, error)
        # self._fetch_trace_summary(task)

        # 5. 返回结果
        if success:
            return {
                "status": "success",
                "message": message or "任务完成",
                "output_files": self._list_output_files(),
                "task_id": task.task_id,
                "used_categories": used_categories,
            }
        else:
            return {
                "status": "failed",
                "error": error or "未知错误",
                "task_id": task.task_id,
                "used_categories": used_categories,
            }

    def _record_task_score(self, task, success, message=None, error=None):
        """Record task-level correction score to Langfuse.

        Uses dataType=CORRECTION, name=output for human-in-the-loop review
        and fine-tuning dataset construction.
        """
        # Langfuse 上报已停用（保留空函数避免调用点报错）
        return
        try:
            from langfuse import get_client
            client = get_client()
            trace_id = client.get_current_trace_id() or client.create_trace_id(seed=task.task_id)
            if success:
                correction = f"[correction] task success: {message[:200] if message else 'no output'}"
            else:
                correction = f"[correction] task failed: {error[:200] if error else 'unknown'}. expected: [expert review needed]"
            client.create_score(
                trace_id=trace_id,
                name="output",
                value=correction,
                data_type="CORRECTION",
                comment=f"[statusMessage] success={success}, iteration={task.iteration_count}",
            )
            log(self.name, "INFO", f"[Correction] recorded: {task.task_id[:12]}...")
        except Exception as e:
            log(self.name, "WARNING", f"[Correction] record failed: {e}")


    def _fetch_trace_summary(self, task):
        """Fetch recent trace observations via Litefuse API and print summary."""
        # Langfuse 上报已停用
        return
        if str(os.getenv("LANGFUSE_TRACING_ENABLED", "")).lower() in ("0", "false", "off", "no") or not os.getenv("LANGFUSE_PUBLIC_KEY"):
            return
        try:
            from langfuse import get_client
            lf = get_client()
            trace_id = lf.get_current_trace_id()
            if not trace_id:
                trace_id = lf.create_trace_id(seed=task.task_id)
            result = lf.api.legacy.observations_v1.get_many(
                trace_id=trace_id,
                limit=20,
            )
            print(f"\n[Trace] Task: {task.task_id[:12]}...  trace_id={trace_id[:16]}...")
            print(f"[Trace] Observations: {len(result.data)} total")
            for i, obs in enumerate(result.data, 1):
                usage = ""
                if hasattr(obs, "total_usage") and obs.total_usage:
                    usage = f" tokens={obs.total_usage}"
                level = getattr(obs, "level", "")
                print(f"  {i}. [{obs.type}] {obs.name}  level={level}{usage}")
            print(f"[Trace Obs] --- end ---\n")

            # --- 追加测试：Traces API ---
            try:
                trace_obj = lf.api.trace.get(trace_id)
                print(f"[Trace API] name={trace_obj.name}, userId={trace_obj.user_id}, "
                      f"sessionId={trace_obj.session_id}, tags={trace_obj.tags}")
            except Exception as te:
                print(f"[Trace API] failed: {te}")

            # --- 追加测试：Scores API ---
            try:
                scores = lf.api.scores.get_many(trace_id=trace_id, limit=10)
                if scores and hasattr(scores, "data"):
                    print(f"[Scores API] {len(scores.data)} scores found")
                    for s in scores.data[:3]:
                        print(f"  score: name={s.name}, value={str(s.value)[:80]}, type={s.data_type}")
            except Exception as se:
                print(f"[Scores API] failed: {se}")

            print(f"[Trace] --- end ---\n")
        except Exception as e:
            print(f"[Trace] fetch failed: {e}")

    # ========== 任务存储 ==========

    async def _save_task_memory(self, task: Task):
        """存储任务记忆到MySQL（完整版 + 摘要版）"""
        # 完整版
        self.store.save_raw_memory(
            task_id=task.task_id,
            user_id="creator",
            instruction=task.instruction,
            final_result=task.final_result,
            isolated_memory=task.isolated_memory,
            subtasks=[],
            duration=(task.completed_at - task.created_at).total_seconds(),
            iteration_count=task.iteration_count,
            completed_at=task.completed_at
        )

        # ===== 已停用（保留原函数/旧表，未来评估或记忆转换可能复用）：LLM 任务摘要 =====
        # summary_data = await self._generate_task_summary(task)
        # self.store.save_summary_memory(
        #     task_id=task.task_id,
        #     user_id="creator",
        #     summary=summary_data.get("summary", ""),
        #     key_points=summary_data.get("key_points", []),
        #     lessons_learned=summary_data.get("lessons_learned", ""),
        #     useful_tools_used=summary_data.get("useful_tools_used", []),
        #     instruction_preview=task.instruction[:200],
        #     result_preview=task.final_result[:200] if task.final_result else "",
        #     tags=summary_data.get("tags", []),
        #     importance_score=summary_data.get("importance_score", 0.5),
        #     completed_at=task.completed_at
        # )

        log(self.name, "INFO", f"💾 任务记忆已存储: {task.task_id}")

    async def _generate_task_summary(self, task: Task) -> Dict:
        """LLM 生成任务摘要"""
        memory_snippet = self._format_memory(task.isolated_memory[-10:])

        prompt = f"""请为以下任务生成摘要。

【任务指令】{task.instruction}
【执行结果】{task.final_result if task.final_result else "无"}
【执行记录摘要】{memory_snippet[:800]}

返回JSON格式：
{{
    "summary": "任务摘要（80-150字）",
    "key_points": ["关键点1", "关键点2", "关键点3"],
    "lessons_learned": "",
    "useful_tools_used": [],
    "tags": [],
    "importance_score": 0.5
}}"""

        try:
            response = await self._call_llm_async("生成任务摘要", prompt)
            result = self._parse_json(response)
            if result:
                return result
        except Exception as e:
            log(self.name, "WARNING", f"摘要生成失败: {e}")

        return {
            "summary": f"任务: {task.instruction[:50]}... 结果: {task.final_result[:50] if task.final_result else '完成'}",
            "key_points": [],
            "lessons_learned": "",
            "useful_tools_used": [],
            "tags": [],
            "importance_score": 0.5
        }

    # ========== ✅ 合并簿记（一次LLM替代3次） ==========

    async def _generate_task_bookkeeping(self, task: Task) -> Dict[str, Any]:
        """合并生成任务摘要 + RAG工作经验 + 分类 —— 一次 LLM 调用"""
        memory_snippet = self._format_memory(task.isolated_memory[-15:])

        existing_categories = self.rag_manager.get_all_categories(self.name)
        category_list = "\n".join([
            f"- {c.category}: {c.description or c.category}"
            for c in existing_categories
        ]) if existing_categories else "（暂无分类）"

        prompt = f"""请为以下已完成的任务，一次性生成任务摘要和工作经验记录。

【任务指令】{task.instruction}
【执行结果】{task.final_result if task.final_result else "无"}
【执行记录】{memory_snippet[:1000]}

【已有RAG分类】
{category_list}

返回严格JSON格式（不要markdown代码块，不要额外文字，只返回JSON）：
{{
    "task_summary": {{
        "summary": "任务摘要（80-150字，概述做了什么、怎么做的、结果如何）",
        "key_points": ["关键点1", "关键点2", "关键点3"],
        "lessons_learned": "经验教训（如果有），否则为空字符串",
        "useful_tools_used": ["工具1", "工具2"],
        "tags": ["标签1", "标签2"],
        "importance_score": 0.5
    }},
    "rag_experience": {{
        "summary": "工作经验总结（包含任务目标、执行方法、执行结果，不超过80字）",
        "category": "分类名（匹配已有分类或新建，简短英文小写下划线，如video_generate）"
    }}
}}"""

        try:
            response = await self._call_llm_async("生成任务簿记", prompt)
            result = self._parse_json(response)
            if result and "task_summary" in result and "rag_experience" in result:
                log(self.name, "INFO", "📋 合并簿记生成成功")
                return result
        except Exception as e:
            log(self.name, "WARNING", f"合并簿记生成失败: {e}")

        # fallback
        fallback_summary = f"任务: {task.instruction[:50]}..."
        if task.final_result:
            fallback_summary += f" 结果: {task.final_result[:50]}"
        return {
            "task_summary": {
                "summary": fallback_summary,
                "key_points": [],
                "lessons_learned": "",
                "useful_tools_used": [],
                "tags": [],
                "importance_score": 0.5
            },
            "rag_experience": {
                "summary": fallback_summary,
                "category": "general"
            }
        }

    # ========== RAG 工作经验（保留，供外部调用） ==========

    async def _generate_rag_experience_summary(self, task: Task) -> str:
        memory_snippet = self._format_memory(task.isolated_memory[-15:])

        prompt = f"""你是一个经验提炼专家。请从以下任务执行记录中提取工作经验。

【任务执行记录】
{memory_snippet}

【任务结果】
{task.final_result if task.final_result else "未明确记录"}

请生成一条工作经验总结，要求：
1. 包含：任务目标、执行方法、执行结果
2. 精简，不超过80字
3. 格式自然

只输出总结内容，不要其他格式。"""

        try:
            response = await self._call_llm_async("生成工作经验", prompt)
            return response.strip()[:300]
        except Exception as e:
            log(self.name, "WARNING", f"工作经验生成失败: {e}")
            return f"任务: {task.instruction[:50]}... 结果: {task.final_result[:50] if task.final_result else '完成'}"

    async def _save_rag_experience(self, task: Task):
        try:
            experience_summary = await self._generate_rag_experience_summary(task)

            # 1. 先分类
            category = self.rag_manager.classify_category(
                agent_name=self.name,
                instruction=task.instruction,
                summary=experience_summary,
                llm_call_func=self._call_llm_sync
            )

            state_path_str = "→".join(task.state_path) if task.state_path else "created→completed"

            # 2. 构建经验对象（包含 category）
            exp = RAGExperience(
                task_id=task.task_id,
                user_id="creator",
                instruction=task.instruction,
                summary=experience_summary,
                state_path=state_path_str,
                key_steps="[]",
                result_preview=task.final_result[:500] if task.final_result else "",
                success=task.status == TaskStatus.COMPLETED,
                time_cost=int((task.completed_at - task.created_at).total_seconds()),
                category=category  # ← 传入分类
            )

            # 3. 保存
            self.rag_manager.save_experience(self.name, exp)  # save_experience 内部使用 exp.category

            log(self.name, "INFO", f"📚 RAG 经验已保存: {category}")

        except Exception as e:
            log(self.name, "WARNING", f"RAG 经验生成失败: {e}")

    def _process_input_files(self, input_files: List[str]) -> List[Path]:
        local_files = []
        if not input_files:
            return local_files

        for filename in input_files:
            dest = self.file_transfer.receive_file(
                source_agent="creator",
                filename=filename,
                target_dir=self.input_dir
            )
            if dest:
                local_files.append(dest)
                log(self.name, "INFO", f"收到输入文件: {filename} -> {dest}")
            else:
                log(self.name, "WARNING", f"未找到输入文件: {filename}")

        return local_files

    def _list_input_files(self) -> List[str]:
        files = list(self.input_dir.glob("*"))
        return [f.name for f in files if f.is_file()]

    def _list_output_files(self) -> List[str]:
        files = list(self.output_dir.glob("*"))
        return [f.name for f in files if f.is_file()]

    # ========== 取消任务 ==========

    def cancel_task(self, task_id: str) -> bool:
        mark_task_cancelled(task_id)

        task = self._get_task(task_id)
        if task:
            task.status = TaskStatus.CANCELLED
            task.updated_at = datetime.now()
            log(self.name, "INFO", f"⏹️ 任务已取消: {task_id}")

        return True

    # ========== 任务查询 ==========

    def get_all_tasks(self) -> List[Task]:
        with self._task_lock:
            return list(self._tasks.values())

    def get_task_summary(self, task_id: str) -> Dict[str, Any]:
        task = self._get_task(task_id)
        if not task:
            return {"error": f"任务 {task_id} 不存在"}
        return task.to_dict()

    # ========== 兼容旧接口 ==========

    def get_status(self) -> Dict[str, Any]:
        tools_count = len(self.tools.list_tools(self.name)) if self.tools else 0
        return {
            "name": self.name,
            "display_name": self.display_name,
            "status": "active",
            "capabilities": ["video_generation", "model_generation", "web_search"],
            "memory_stats": self.memory.get_stats(),
            "rag_stats": self.knowledge_base.get_stats(),
            "tools_count": tools_count,
            "llm_provider": self.llm_config.provider,
            "llm_model": self.model,
            "input_files": self._list_input_files(),
            "output_files": self._list_output_files()
        }

    # ========== 记忆管理方法 ==========

    def delete_memory(self, memory_id: int) -> bool:
        return self.memory.delete_long_term(memory_id)

    def delete_memories_batch(self, ids: List[int]) -> int:
        return self.memory.delete_long_term_batch(ids)

    def clear_memory_by_category(self, category: str) -> int:
        return self.memory.clear_long_term_by_category(category)

    def clear_all_memory(self) -> int:
        return self.memory.clear_long_term()

    def get_short_term_stats(self) -> dict:
        return self.memory.get_short_term_stats()

    def clear_short_term(self):
        self.memory.clear_short_term()

    # ========== RAG 管理方法 ==========

    def add_knowledge_document(self, content: str, filename: str = None) -> str:
        return self.knowledge_base.add_document(content, filename)

    def search_knowledge(self, query: str) -> List[Dict]:
        return self.knowledge_base.search(query)

    def get_all_knowledge_documents(self) -> List[Dict]:
        return self.knowledge_base.get_all_documents()

    def get_knowledge_document_content(self, filename: str) -> Optional[str]:
        return self.knowledge_base.get_document_content(filename)

    def delete_knowledge_document(self, filename: str) -> bool:
        return self.knowledge_base.delete_document(filename)

    def get_knowledge_stats(self) -> dict:
        return self.knowledge_base.get_stats()

    def reload_knowledge(self):
        self.knowledge_base.reload()

    # ========== 文件管理方法 ==========

    def get_input_files(self) -> List[str]:
        return self._list_input_files()

    def get_output_files(self) -> List[str]:
        return self._list_output_files()

    def clear_input_files(self):
        for f in self.input_dir.iterdir():
            if f.is_file():
                f.unlink()
        log(self.name, "INFO", "输入目录已清空")

    def clear_output_files(self):
        for f in self.output_dir.iterdir():
            if f.is_file():
                f.unlink()
        log(self.name, "INFO", "输出目录已清空")


# ========== 单例 ==========

_creator = None


def get_creator() -> CreatorAgent:
    global _creator
    if _creator is None:
        _creator = CreatorAgent()
    return _creator
