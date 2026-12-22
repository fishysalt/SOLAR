"""Conductor 核心逻辑 - ReAct异步任务系统（统一框架版，状态驱动）"""

import json
import os
import yaml
import re
import time
import uuid
import asyncio
import threading
import concurrent.futures
from .rag import RAGManager
import numpy as np

# 在 __init__ 中，初始化 LLM 后

from pathlib import Path
from typing import Optional, Dict, Any, List
from datetime import datetime
from enum import Enum
# Langfuse/Litefuse 上报已停用（保留本地配置，不再使用 langfuse.openai 自动上报）
from openai import OpenAI
from .safety import safe_process, SAFETY_REJECT_MESSAGE, set_llm_func_for_safety
from .core.file_transfer import get_file_transfer
from .memory.agent_memory import AgentMemory
from .memory.memory_store import MemoryStore
from .llm_config import get_llm_config
from .utils import log_with_timestamp
from .agent_registry import get_agent_registry
from shared.states import get_state_registry  # ✅ 新增：导入状态注册器
from shared.states.handlers.common import TaskStatus
from shared.config import apply_mysql_override

# ========== 任务数据模型 ==========
#改为从公共模块导入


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
        self.max_iterations = 20
        self.state_path: List[str] = []
        self.isolated_memory: List[Dict[str, str]] = []
        self.final_result = None
        self.error = None
        self.awaiting_since = None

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
            "memory_count": len(self.isolated_memory),
            "awaiting_since": self.awaiting_since.isoformat() if getattr(self, "awaiting_since", None) else None,
            "awaiting_timeout_s": awaiting_confirmation_timeout(),
        }


# ========== 提示词模板（保留） ==========

PROMPT_SUMMARIZE = """你是一个信息筛选助手。以下是用户最近完成的3个任务的摘要。

{summaries}

【当前新任务】
{instruction}

规则：
1. 只提取与当前任务直接相关的信息（用户偏好、常见做法、已知限制、参考案例）
2. 如果没有任何信息对当前任务有帮助，只返回"无"
3. 输出简洁，不超过150字
"""


def awaiting_confirmation_timeout() -> float:
    """等待用户确认的超时秒数（默认 300 秒；设置为 0 可关闭自动结束）。"""
    try:
        return max(0.0, float(os.getenv("SOLAR_AWAITING_CONFIRMATION_TIMEOUT", "300")))
    except Exception:
        return 300.0


# ========== ConductorAgent 主类 ==========

class ConductorAgent:
    def __init__(self, config_path: Optional[Path] = None):
        self.name = "conductor"

        if config_path is None:
            config_path = Path(__file__).parent / "config.yaml"
        self.config = self._load_config(config_path)
        self.config = apply_mysql_override(self.config, self.name)
        self.sub_agents = self.config.get("sub_agents", [])
        self.registry = get_agent_registry()
        self.file_transfer = get_file_transfer()
        mysql_config = self.config.get("memory", {}).get("mysql", {})
        self.rag_manager = RAGManager(mysql_config)
        self.llm_config = get_llm_config()
        if not self.llm_config.validate():
            log_with_timestamp(self.name, "WARNING", "LLM API Key 未配置")

        self.client = OpenAI(**self.llm_config.get_openai_kwargs())
        self.model = self.llm_config.model
        self.temperature = self.llm_config.temperature
        set_llm_func_for_safety(self._call_llm_sync)

        # ========== 记忆系统 ==========
        memory_dir = Path(__file__).parent / "memory"
        self.memory = AgentMemory(self.name, memory_dir, self.config.get("memory", {}))
        self.store = MemoryStore(self.name, self.config.get("memory", {}))
        #embedding
        self.use_embedding = False
        if self.use_embedding:
            from sentence_transformers import SentenceTransformer

            self._embedding_model = SentenceTransformer('paraphrase-multilingual-MiniLM-L12-v2')
        else:
            self._embedding_model = None
        # ========== 工具注册器 ==========
        from .tools import get_tool_registry, init_conductor_tools
        self.tools = get_tool_registry()
        init_conductor_tools()
        log_with_timestamp(self.name, "INFO", f"已注册 {len(self.tools.list_tools())} 个工具")

        # ========== ✅ 状态注册器（新增） ==========
        self.states = get_state_registry()
        self.states.init_mysql(mysql_config)
        state_count = self.states.load_states_for_agent(self.name)
        log_with_timestamp(self.name, "INFO", f"已加载 {state_count} 个状态")

        # ========== 任务管理 ==========
        self._tasks: Dict[str, Task] = {}
        self._user_tasks: Dict[str, List[str]] = {}
        self._task_counter = 0
        self._task_lock = threading.Lock()
        self._pending_subtasks: Dict[str, asyncio.Future] = {}
        self._auto_complete_timers: Dict[str, Any] = {}

        self.api_host = "localhost"
        self.api_port = 7860
        self.callback_base_url = f"http://{self.api_host}:{self.api_port}"
        self._process_callback = None

        log_with_timestamp(self.name, "INFO", f"Conductor 初始化完成（统一框架版）")
        log_with_timestamp(self.name, "INFO", f"回调地址: {self.callback_base_url}/api/callback")
        log_with_timestamp(self.name, "INFO", f"LLM: {self.llm_config.provider}/{self.model}")

    # ========== 过程消息回调 ==========

    def log(self, agent_name: str, level: str, message: str, error: bool = False):
        """兼容 shared.states.handlers 的日志接口。"""
        log_with_timestamp(agent_name, level, message, error=error)

    def set_process_callback(self, callback):
        self._process_callback = callback
        log_with_timestamp(self.name, "INFO", "📡 过程消息回调已注册")

    def _emit_process(self, content: str, emoji: str = "🤔"):
        self._log_activity("process", f"{emoji} {content}")
        if self._process_callback:
            try:
                self._process_callback(content, emoji)
            except Exception as e:
                log_with_timestamp(self.name, "WARNING", f"过程回调失败: {e}")

    def _log_activity(self, category: str, message: str, meta: Optional[Dict[str, Any]] = None):
        try:
            from shared.activity import log_activity
            log_activity(category, message, meta)
        except Exception:
            pass

    # ========== 基础方法 ==========

    def _load_config(self, config_path: Path) -> dict:
        if not config_path.exists():
            return self._get_default_config()
        with open(config_path, 'r', encoding='utf-8') as f:
            return yaml.safe_load(f)

    def _get_default_config(self) -> dict:
        return {
            "name": "conductor",
            "sub_agents": [
                {"name": "creator", "enabled": True, "description": "内容生成 Agent"}
            ],
            "communication": {"timeout": 60},
            "memory": {"summary_limit": 3}
        }

    def _generate_task_id(self) -> str:
        import random
        import time
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        random_suffix = f"{random.randint(0, 65535):04x}"
        return f"task_{timestamp}_{random_suffix}"

    def _get_task(self, task_id: str) -> Optional[Task]:
        with self._task_lock:
            return self._tasks.get(task_id)

    def _update_task_status(self, task_id: str, status: TaskStatus):
        with self._task_lock:
            task = self._tasks.get(task_id)
            if task:
                task.status = status
                task.updated_at = datetime.now()

    # ========== 创建任务（保持不变） ==========

    def _create_task(self, user_id: str, instruction: str) -> Task:
        task_id = self._generate_task_id()

        is_safe, processed_instruction = safe_process(instruction)

        if not is_safe:
            log_with_timestamp(
                self.name,
                "WARNING",
                f"⚠️ 安全过滤拦截: 用户 {user_id} 的输入被拒绝"
            )
            task = Task(task_id, user_id, instruction)
            task.status = TaskStatus.FAILED
            task.error = processed_instruction
            task.final_result = processed_instruction
            task.completed_at = datetime.now()

            with self._task_lock:
                self._tasks[task_id] = task
                if user_id not in self._user_tasks:
                    self._user_tasks[user_id] = []
                self._user_tasks[user_id].append(task_id)

            self.store.save_task_memory(task.task_id, task.isolated_memory)
            self._emit_process(f"⚠️ 安全过滤拦截: 输入被拒绝", "⚠️")
            return task

        instruction = processed_instruction
        task = Task(task_id, user_id, instruction)

        # ===== 已停用（保留原函数/旧数据表，未来评估或记忆转换可能复用）=====
        # 原任务创建时的 LLM 摘要筛选与旧 RAG 经验注入；改由 shared.experience 算法经验线处理。
        # recent_summaries = self.store.get_recent_summaries_sync(user_id, limit=3)
        # long_term_info = self._search_long_term_memory(user_id, instruction, limit=10)
        # useful_info = self._extract_useful_info_v2(
        #     recent_summaries=recent_summaries,
        #     long_term_memories=long_term_info,
        #     instruction=instruction
        # )
        # rag_context = self._get_rag_context(instruction)

        permanent_prompt = self.memory.get_permanent_prompt()
        task.isolated_memory = [
            {"role": "system", "content": permanent_prompt},
            {"role": "user", "content": instruction}
        ]
        try:
            from evolution.experience import get_lessons, format_lessons_block

            block = format_lessons_block(get_lessons(self.name, instruction, limit=3))
            if block:
                task.isolated_memory.insert(max(0, len(task.isolated_memory) - 1), {"role": "system", "content": block})
        except Exception:
            pass
        # 新经验线：按能力类别自动检索历史经验（算法检索，无 LLM 调用）
        try:
            from shared.experience import safe_append_experience_context
            safe_append_experience_context(self, task)
        except Exception:
            pass
        self.store.save_task_memory(task.task_id, task.isolated_memory)

        with self._task_lock:
            self._tasks[task_id] = task
            if user_id not in self._user_tasks:
                self._user_tasks[user_id] = []
            self._user_tasks[user_id].append(task_id)

        log_with_timestamp(
            self.name, "INFO",
            f"📋 任务创建: {task_id} (记忆: {len(task.isolated_memory)} 条)"
        )
        self._log_activity("user", f"收到用户任务：{instruction[:500]}", {"task_id": task_id, "user_id": user_id})
        return task

    def _search_long_term_memory(self, user_id: str, instruction: str, limit: int = 10) -> List[Dict]:
        keywords = self._extract_keywords(instruction)
        results = []
        for keyword in keywords[:3]:
            results.extend(self.store.search_summaries(user_id, keyword, limit=limit//2))

        seen = set()
        unique_results = []
        for r in results:
            if r.get('task_id') not in seen:
                seen.add(r.get('task_id'))
                unique_results.append(r)

        return unique_results[:limit]

    def _extract_keywords(self, instruction: str) -> List[str]:
        words = instruction.replace('，', ' ').replace('、', ' ').split()
        return [w for w in words if len(w) > 1][:5]

    def _extract_useful_info_v2(
        self,
        recent_summaries: List[Dict],
        long_term_memories: List[Dict],
        instruction: str
    ) -> str:
        info_text = ""

        if recent_summaries:
            info_text += "【最近完成的任务】\n"
            for i, s in enumerate(recent_summaries, 1):
                info_text += f"任务{i}: {s.get('summary', '')[:300]}\n"
                if s.get('key_points'):
                    info_text += f"  关键点: {', '.join(s.get('key_points', [])[:3])}\n"

        if long_term_memories:
            info_text += "\n【长期记忆中的相关信息】\n"
            for i, m in enumerate(long_term_memories, 1):
                info_text += f"记忆{i}: {m.get('summary', '')[:300]}\n"
                if m.get('key_points'):
                    info_text += f"  关键点: {', '.join(m.get('key_points', [])[:3])}\n"

        if not info_text:
            return ""

        prompt = f"""你是一个信息筛选助手。以下是用户的历史记忆信息，请提取对当前任务有帮助的部分。

{info_text}

【当前任务】
{instruction}

规则：
1. 只提取与当前任务直接相关的信息
2. 相关包括：用户偏好、常见做法、已知限制、参考案例
3. 如果没有任何信息有帮助，返回"无"
4. 输出简洁，不超过200字
"""

        try:
            response = self._call_llm_sync(prompt, temperature=0.3)
            result = response.strip()
            if result == "无" or len(result) < 5:
                return ""
            return result
        except Exception as e:
            log_with_timestamp(self.name, "WARNING", f"历史信息提炼失败: {e}")
            return ""
 #rag===========
    def _get_rag_context(self, instruction: str) -> str:
        if self.use_embedding and self._embedding_model is not None:
            return self._get_rag_context_embedding(instruction)
        else:
            return self._get_rag_context_keyword(instruction)
        
    def _get_rag_embedding(self, instruction: str) -> str:
        try:
            print(f"[DEBUG] _get_rag_context 开始, instruction='{instruction[:50]}...'")
            
            categories = self.rag_manager.get_all_categories(self.name)
            if not categories:
                print("[DEBUG] 无分类 → 返回空字符串")
                return ""
            
            cat_names = [cat.category for cat in categories]
            print(f"[DEBUG] 分类列表: {cat_names}")

            print("[DEBUG] 开始编码分类...")
            cat_embs = self._embedding_model.encode(cat_names, convert_to_numpy=True)
            print(f"[DEBUG] 分类编码完成, shape: {cat_embs.shape}")
            
            print("[DEBUG] 开始编码指令...")
            inst_emb = self._embedding_model.encode(instruction, convert_to_numpy=True)
            print(f"[DEBUG] 指令编码完成, shape: {inst_emb.shape}")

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
            log_with_timestamp(self.name, "WARNING", f"RAG 检索失败: {e}")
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
            log_with_timestamp(self.name, "WARNING", f"RAG 检索失败: {e}")
            return ""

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
            log_with_timestamp(self.name, "WARNING", f"历史信息提炼失败: {e}")
            return ""

    def _call_llm_sync(self, prompt: str, temperature: float = 0.3) -> str:
        response = self.client.chat.completions.create(
            model=self.model,
            messages=[{"role": "user", "content": prompt}],
            temperature=temperature,
            max_tokens=1500
        )
        return response.choices[0].message.content

    async def _call_llm_async(self, system_prompt: str, user_prompt: str, task=None) -> str:
        payload = await self._call_llm_payload_async(system_prompt, user_prompt, task=task, max_tokens=2000)
        return payload.get("content", "")

    async def _call_llm_payload_async(self, system_prompt: str, user_prompt: str, task=None, max_tokens: int = 4096) -> Dict[str, Any]:
        def _sync_call():
            return self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt}
                ],
                temperature=0.3,
                max_tokens=max_tokens
            )

        with concurrent.futures.ThreadPoolExecutor() as executor:
            loop = asyncio.get_event_loop()
            response = await loop.run_in_executor(executor, _sync_call)
        if task is not None:
            try:
                from shared.judge.metrics import accumulate_usage
                accumulate_usage(task, response, agent_name="conductor", model=self.model)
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

    # ========== 提交任务 ==========

    def submit_task(self, user_id: str, instruction: str) -> str:
        task = self._create_task(user_id, instruction)
        log_with_timestamp(self.name, "INFO", f"📋 任务已提交: {task.task_id}")
        asyncio.create_task(self._execute_task(task.task_id))
        return task.task_id

    async def chat(self, user_input: str, user_id: str = "default") -> str:
        log_with_timestamp(self.name, "INFO", f"收到: {user_input[:50]}...")
        task = self._create_task(user_id, user_input)
        asyncio.create_task(self._execute_task(task.task_id))
        return f"✅ 任务已创建: {task.task_id}"

    # ========== 用户回复（保留特殊逻辑） ==========

    def reply_to_task(self, task_id: str, user_input: str) -> str:
        """
        处理用户对任务的回复
        
        Args:
            task_id: 任务ID
            user_input: 用户输入内容
        
        Returns:
            操作结果信息
        """
        import threading
        import asyncio
        import traceback
        
        task = self._get_task(task_id)
        if not task:
            return f"❌ 任务 {task_id} 不存在"

        if task.status in [TaskStatus.COMPLETED, TaskStatus.CANCELLED, TaskStatus.FAILED]:
            return f"⚠️ 任务 {task_id} 状态为 {task.status.value}，无法继续"

        self._log_activity("user", f"用户回复任务 {task_id}：{str(user_input)[:300]}",
                           {"task_id": task_id, "status": task.status.value})

        # ========== 确认词检测 ==========
        confirm_words = ["确认", "好的", "结束", "可以", "没问题", "就这样", "ok", "yes", "是", "完成", "行"]
        user_input_clean = user_input.strip().lower()
        
        is_pure_confirmation = False
        for word in confirm_words:
            if user_input_clean == word or user_input_clean.startswith(word):
                is_pure_confirmation = True
                break

        # ========== 确认词分支 ==========
        if is_pure_confirmation and task.status == TaskStatus.AWAITING_CONFIRMATION:
            log_with_timestamp(self.name, "INFO", f"✅ 检测到确认词，直接完成任务: {task_id}")
            self._log_activity("complete", f"用户确认完成任务 {task_id}", {"task_id": task_id})
            self._cancel_auto_complete(task_id)
            task.awaiting_since = None
            
            if "complete" not in task.state_path:
                task.state_path.append("complete")
            
            # 直接执行完成（使用 asyncio.create_task，因为此时可能在事件循环中）
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self._complete_awaiting_task(task_id, reason="用户确认结束", by="user_reply"))
            except RuntimeError:
                # 如果没有运行中的事件循环，使用线程
                def _run_complete():
                    asyncio.run(self._complete_awaiting_task(task_id, reason="用户确认结束", by="user_reply"))
                threading.Thread(target=_run_complete, daemon=True).start()
            
            return f"✅ 任务 {task_id} 已确认完成。\n\n结果：{task.final_result or '无结果'}"

        # ========== 非确认词：继续执行 ==========
        print(f"[DEBUG] 用户回复: {user_input[:50]}...")
        log_with_timestamp(self.name, "INFO", f"📝 用户回复: {user_input[:50]}...")
        
        # 追加用户回复到记忆
        self._cancel_auto_complete(task_id)
        task.awaiting_since = None
        task.isolated_memory.append({"role": "user", "content": user_input})
        
        # 重置迭代和等级
        task.iteration_count = 0
        task.level = 1
        self._update_task_status(task_id, TaskStatus.RUNNING)
        self._emit_process(f"📝 用户回复: {user_input[:50]}...", "📝")

        # ========== 启动 _execute_task（健壮版本） ==========
        def _run_task():
            try:
                print(f"[DEBUG] 线程启动，准备执行 _execute_task, task_id={task_id}")
                # 使用 asyncio.run 确保独立事件循环
                asyncio.run(self._execute_task(task_id))
                print(f"[DEBUG] 线程执行 _execute_task 完成, task_id={task_id}")
            except Exception as e:
                print(f"[DEBUG] 线程执行 _execute_task 异常: {e}")
                traceback.print_exc()
                log_with_timestamp(self.name, "ERROR", f"线程执行 _execute_task 异常: {e}", error=True)

        # 启动独立线程
        thread = threading.Thread(target=_run_task, daemon=True)
        thread.start()
        print(f"[DEBUG] 已启动线程执行 _execute_task, task_id={task_id}")

        return f"✅ 已收到回复，继续执行任务 {task_id}"
    # ========== 核心执行循环（修改：使用状态注册器） ==========

    async def _execute_task(self, task_id: str):
        print(f"[DEBUG] _execute_task 开始, task_id='{task_id}'")
        task = self._get_task(task_id)
        if not task:
            log_with_timestamp(self.name, "ERROR", f"任务不存在: {task_id}", error=True)
            return

        self._update_task_status(task_id, TaskStatus.RUNNING)
        self._cancel_auto_complete(task_id)
        task.awaiting_since = None
        task._completing = False
        self._emit_process(f"▶️ 执行任务: {task_id[:12]}...", "🚀")
        log_with_timestamp(self.name, "INFO", f"▶️ _execute_task 开始: {task_id}, 迭代: {task.iteration_count}")

        # 断电/重启恢复：若检查点中记录着正在等待的子任务，先按 task_id 等结果回来再继续状态循环
        pending = getattr(task, "pending_call", None)
        if pending:
            log_with_timestamp(self.name, "INFO", f"🔁 恢复等待子任务: {pending.get('agent_name')} / {pending.get('child_task_id')}")
            try:
                from shared.selfheal import recovery
                recovery.save_task_checkpoint(self.name, task, extra={"pending_call": pending})
            except Exception:
                pass
            result = await self._wait_for_subtask_result(task, pending)
            self._apply_call_agent_result(task, pending, result)
            task.pending_call = None
            try:
                from shared.selfheal import recovery
                recovery.save_task_checkpoint(self.name, task)
            except Exception:
                pass
        try:
            from shared.selfheal import recovery
            recovery.save_task_checkpoint(self.name, task)
        except Exception:
            pass
        # 计划图执行（Conductor 子 Agent 粒度全局计划）；未启用/规划失败时回退旧状态机
        try:
            from shared.plan_graph.integration import maybe_execute_conductor_plan
            _plan_result = await maybe_execute_conductor_plan(self, task)
            if _plan_result is not None:
                return _plan_result
        except Exception as _plan_e:
            log_with_timestamp(self.name, "WARNING", f"计划图执行异常，回退状态机: {_plan_e}")

        try:
            while task.iteration_count < task.max_iterations:
                task.iteration_count += 1
                log_with_timestamp(self.name, "INFO", f"🔄 迭代 {task.iteration_count}/{task.max_iterations}")

                if task.status == TaskStatus.CANCELLED:
                    self._emit_process("⏹️ 任务已取消", "⏹️")
                    break

                # 1. LLM 决策
                log_with_timestamp(self.name, "INFO", f"🧠 调用 _decide_next_state...")
                decision = await self._decide_next_state(task)

                log_with_timestamp(self.name, "INFO", f"📋 decision 返回: {decision}")

                if decision is None:
                    log_with_timestamp(self.name, "WARNING", "decision 为 None，继续下一轮迭代")
                    continue

                state_id = decision.get("state")
                data = decision.get("data", {})

                log_with_timestamp(self.name, "INFO", f"📋 选择状态: {state_id}")
                self._emit_process(f"📋 选择: {state_id}", "📋")
                self._log_activity("decision", f"状态决策：{state_id} | {str(decision.get('reasoning',''))[:200]}",
                                   {"task_id": task_id, "state": state_id})

                # 2. 执行状态（使用动态路由）
                await self._execute_state(task, state_id, data)

                try:
                    from shared.selfheal import recovery
                    recovery.save_task_checkpoint(self.name, task)
                except Exception:
                    pass
                try:
                    from shared.judge import metrics
                    metrics.persist_task_metrics(task, "conductor", status="running")
                except Exception:
                    pass

                # 3. 检查是否应该结束循环
                if task.status in [TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.AWAITING_CONFIRMATION]:
                    log_with_timestamp(self.name, "INFO", f"⏹️ 任务状态变化: {task.status.value}，结束循环")
                    break

            if task.status == TaskStatus.AWAITING_CONFIRMATION:
                self._schedule_auto_complete(task_id)
            elif task.status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED):
                self._cancel_auto_complete(task_id)

            if task.iteration_count >= task.max_iterations and task.status not in [TaskStatus.COMPLETED, TaskStatus.AWAITING_CONFIRMATION]:
                task.error = f"达到最大迭代次数 ({task.max_iterations})"
                self._update_task_status(task_id, TaskStatus.FAILED)
                try:
                    from shared.selfheal import recovery
                    recovery.finish_task_checkpoint(self.name, task, "failed")
                except Exception:
                    pass
                try:
                    from shared.experience import safe_finalize_task_experience
                    safe_finalize_task_experience(self, task, False)
                except Exception:
                    pass
                try:
                    from evolution.recorder import record_error
                    record_error(
                        agent=self.name,
                        original_task=task.instruction,
                        error_type="max_iterations",
                        message=task.error,
                        task_id=task.task_id,
                        user_id=task.user_id,
                        context={"iteration": task.iteration_count, "state_path": list(task.state_path)},
                        source_file=__file__,
                    )
                except Exception:
                    pass

        except Exception as e:
            log_with_timestamp(self.name, "ERROR", f"任务执行异常: {task_id} - {e}", error=True)
            self._update_task_status(task_id, TaskStatus.FAILED)
            task.error = str(e)
            try:
                from shared.selfheal import recovery
                recovery.finish_task_checkpoint(self.name, task, "failed")
            except Exception:
                pass
            try:
                from shared.experience import safe_finalize_task_experience
                safe_finalize_task_experience(self, task, False)
            except Exception:
                pass
            try:
                from evolution.recorder import record_error, format_exception
                record_error(
                    agent=self.name,
                    original_task=task.instruction,
                    error_type="task_exception",
                    message=str(e),
                    task_id=task.task_id,
                    user_id=task.user_id,
                    context={"traceback": format_exception(e)},
                    source_file=__file__,
                )
            except Exception:
                pass
            import traceback
            traceback.print_exc()

    async def _decide_next_state(self, task: Task) -> Optional[Dict[str, Any]]:
        """LLM 决定下一个状态（使用动态状态列表）"""
        memory_text = self._format_memory(task.isolated_memory)
        states_desc = self._build_states_description(task.level)
        tools_summary = self.tools.get_tools_summary() if self.tools else "（当前没有可用工具）"

        user_prompt = f"""{memory_text}

{states_desc}

【可用工具】（call_tool 时 data={{"tool_name": "...", "args": {{...}}}}）
{tools_summary}

【任务要求】
请根据当前任务状态，从上述可用状态中选择最合适的下一步状态。

选择 reply 时：
1. 你是在直接回复用户
2. data 中必须包含 content 字段，内容是给用户的回复
3. 回复内容要自然、有用

选择 call_agent 时：data 必须包含 agent_name（使用下方【当前可调度的子 Agent】列表中的名称）和 instruction。
当子 Agent 返回结果后，你可以继续选择 reply 汇总结果，或继续其他步骤。

只返回JSON，不要其他内容。"""

        system_prompt = """你是任务执行专家，负责决定任务的下一个状态。

规则：
1. 根据任务进度和用户意图选择状态
2. 如果需要调用子Agent，选择 call_agent，data 中包含 agent_name 和 instruction
3. 如果需要调用本地工具，选择 call_tool，data 中包含 tool_name 和 args
4. 如果需要回复用户，选择 reply，data 中必须包含 content
5. 只有用户确认结束时才选择 complete
6. 任务已经成功完成时优先 reply 给出结果

只返回JSON。"""

        try:
            sub_agents_summary = self.registry.get_subagent_prompt_summary()
            if sub_agents_summary:
                system_prompt += "\n\n【当前可调度的子 Agent】\n" + sub_agents_summary
        except Exception:
            pass

        try:
            from shared.evolution import guards
            guard_hint = guards.collect_prompt_guard_hint(self.name, task)
            if guard_hint:
                system_prompt = system_prompt + "\n\n" + guard_hint
        except Exception:
            pass

        from shared.llm_json import call_json_with_retries, clip_text

        async def call_fn(sys_p: str, usr_p: str, tokens: int):
            return await self._call_llm_payload_async(sys_p, usr_p, task=task, max_tokens=tokens)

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
                "可调度子 Agent 以摘要为准（含动态创建的功能子 Agent）；judge 不通过 call_agent 调度。只返回JSON。"
            )
            try:
                summary = self.registry.get_subagent_prompt_summary()
                if summary:
                    sys_c += "\n【当前可调度的子 Agent】\n" + summary
            except Exception:
                pass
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
                log_fn=lambda msg: log_with_timestamp(self.name, "WARNING", msg),
            )
            if decision is None:
                log_with_timestamp(
                    self.name, "ERROR",
                    f"LLM 决策在 {meta.get('attempts', 3)} 次尝试后仍无法解析为 JSON",
                    error=True,
                )
                return None
            if meta.get("attempts", 1) > 1:
                log_with_timestamp(self.name, "INFO", f"LLM 决策经 {meta.get('attempts')} 次尝试解析成功")
            return decision
        except Exception as e:
            log_with_timestamp(self.name, "ERROR", f"LLM决策失败: {e}", error=True)
            return None

    def _parse_json(self, content: str) -> Optional[Dict[str, Any]]:
        from shared.llm_json import extract_json_dict
        obj = extract_json_dict(content)
        if obj is None:
            log_with_timestamp(self.name, "WARNING", f"无法解析 JSON: {str(content or '')[:100]}...")
        return obj

    def _format_memory(self, memory: List[Dict]) -> str:
        from shared.llm_json import clip_text
        lines = ["【任务完整上下文】"]
        for item in memory:
            role = item.get("role", "unknown")
            content = clip_text(item.get("content", ""), 6000)
            lines.append(f"[{role}] {content}")
        return "\n".join(lines)

    # ✅ 修改：使用状态注册器动态构建状态描述
    def _build_states_description(self, level: int) -> str:
        """从状态注册器动态构建状态描述，按当前等级过滤"""
        states = self.states.get_agent_state_list(self.name, level)
        if not states:
            return "【可用状态】\n无可用状态"

        lines = ["【可用状态】"]
        for s in states:
            lines.append(f"- {s.state_id}: {s.description}")
        lines.append("")
        lines.append('{"state": "状态ID", "reasoning": "理由", "data": {...}}')
        return "\n".join(lines)

    # ========== ✅ 状态执行（使用动态路由） ==========

    async def _execute_state(self, task: Task, state_id: str, data: Dict):
        """执行状态（由状态注册器动态路由）"""
        state_info = self.states.get_state(state_id)
        if not state_info:
            log_with_timestamp(self.name, "WARNING", f"未知状态: {state_id}")
            return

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
        except Exception as e:
            log_with_timestamp(self.name, "ERROR", f"状态执行异常 {state_id}: {e}", error=True)
            try:
                from shared.evolution import state_stats
                state_stats.record_state_outcome(self.name, state_id, False)
            except Exception:
                pass

    # ========== 状态处理器包装方法（供 reply_to_task 和动态路由调用） ==========

    async def _handle_complete(self, task: Task, data: Dict) -> Dict[str, Any]:
        """包装 complete 状态处理器，供 reply_to_task 调用"""
        from shared.states.handlers.complete import handle_complete
        try:
            from shared.evolution import state_stats
            state_stats.record_state_selected(self.name, "complete")
        except Exception:
            pass
        try:
            result = await handle_complete(self, task, data)
            try:
                from shared.evolution import state_stats
                state_stats.record_state_outcome(self.name, "complete", True)
            except Exception:
                pass
            return result
        except Exception:
            try:
                from shared.evolution import state_stats
                state_stats.record_state_outcome(self.name, "complete", False)
            except Exception:
                pass
            raise

    # ========== 等待确认：按钮确认 / 超时自动结束 ==========

    def _cancel_auto_complete(self, task_id: str) -> None:
        timers = getattr(self, "_auto_complete_timers", None)
        if timers is None:
            self._auto_complete_timers = {}
            timers = self._auto_complete_timers
        timer = timers.pop(task_id, None)
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def _schedule_auto_complete(self, task_id: str) -> None:
        timeout = awaiting_confirmation_timeout()
        self._cancel_auto_complete(task_id)
        task = self._get_task(task_id)
        if not task or task.status != TaskStatus.AWAITING_CONFIRMATION or timeout <= 0:
            return
        if not getattr(task, "awaiting_since", None):
            task.awaiting_since = datetime.now()
        elapsed = max(0.0, (datetime.now() - task.awaiting_since).total_seconds())
        remaining = max(0.0, timeout - elapsed)
        try:
            loop = asyncio.get_running_loop()
            timer = loop.create_task(self._auto_complete_after(task_id, remaining))
            self._auto_complete_timers[task_id] = timer
        except RuntimeError:
            timer = threading.Timer(
                remaining,
                lambda: asyncio.run(self._auto_complete_after(task_id, 0)),
            )
            timer.daemon = True
            timer.start()
            self._auto_complete_timers[task_id] = timer

    async def _auto_complete_after(self, task_id: str, delay: float) -> None:
        try:
            if delay and delay > 0:
                await asyncio.sleep(delay)
            task = self._get_task(task_id)
            if not task or task.status != TaskStatus.AWAITING_CONFIRMATION:
                return
            log_with_timestamp(self.name, "INFO",
                               f"⏱️ 任务 {task_id} 等待确认超时（{awaiting_confirmation_timeout():.0f}s），自动结束")
            await self._complete_awaiting_task(task_id, reason="等待确认超时自动结束", by="timeout")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log_with_timestamp(self.name, "ERROR", f"等待确认超时自动结束失败: {e}", error=True)
        finally:
            try:
                self._auto_complete_timers.pop(task_id, None)
            except Exception:
                pass

    async def _complete_awaiting_task(self, task_id: str, reason: str = "用户确认结束", by: str = "user_button") -> Dict[str, Any]:
        task = self._get_task(task_id)
        if not task:
            return {"status": "error", "error": f"任务 {task_id} 不存在", "task_id": task_id}
        if task.status == TaskStatus.COMPLETED:
            return {"status": "ok", "already_completed": True, "message": "任务已完成",
                    "task_id": task_id, "result": task.final_result}
        if task.status in (TaskStatus.CANCELLED, TaskStatus.FAILED):
            return {"status": "warning", "message": f"任务状态为 {task.status.value}，无需确认结束",
                    "task_id": task_id}
        if task.status != TaskStatus.AWAITING_CONFIRMATION:
            return {"status": "warning", "message": f"任务当前状态为 {task.status.value}，尚未等待确认",
                    "task_id": task_id}
        if getattr(task, "_completing", False):
            return {"status": "warning", "message": "任务正在结束中，请稍候", "task_id": task_id}
        task._completing = True
        self._cancel_auto_complete(task_id)
        try:
            task.awaiting_since = None
            if "complete" not in task.state_path:
                task.state_path.append("complete")
            if by == "timeout":
                self._log_activity("complete", f"⏱️ 等待确认超时，自动结束任务 {task_id}",
                                   {"task_id": task_id, "by": "timeout"})
                self._emit_process("⏱️ 等待确认超时，系统自动结束任务", "⏱️")
            else:
                self._log_activity("complete", f"✅ 用户确认结束任务 {task_id}",
                                   {"task_id": task_id, "by": by})
                self._emit_process("✅ 用户确认结束任务", "✅")
            try:
                from shared.selfheal import recovery
                recovery.save_task_checkpoint(self.name, task)
            except Exception:
                pass
            result = await self._handle_complete(task, {"reasoning": reason, "by": by})
            return {
                "status": "ok",
                "message": "任务已确认完成",
                "task_id": task_id,
                "result": task.final_result,
                "by": by,
                "complete_result": result,
            }
        except Exception as e:
            log_with_timestamp(self.name, "ERROR", f"结束等待确认任务失败: {task_id} - {e}", error=True)
            return {"status": "error", "error": str(e), "task_id": task_id}
        finally:
            task._completing = False

    async def confirm_task(self, task_id: str, reason: str = "用户点击确认结束") -> Dict[str, Any]:
        """供前端按钮/API 调用：用户手动确认结束等待确认的任务。"""
        return await self._complete_awaiting_task(task_id, reason=reason, by="user_button")

    # ========== 真异步子任务通信 ==========

    def _normalize_callback_result(self, payload: Dict[str, Any], child_task_id: str) -> Dict[str, Any]:
        raw = str((payload or {}).get("status") or "failed").lower()
        if raw in ("completed", "success"):
            status = "success"
        elif raw in ("cancelled", "canceled"):
            status = "cancelled"
        else:
            status = "failed"
        msg = (payload or {}).get("result") or ""
        err = (payload or {}).get("error") or ""
        out: Dict[str, Any] = {
            "status": status,
            "task_id": child_task_id,
            "message": msg if msg else ("" if status == "success" else (err or "子任务失败")),
            "output_files": (payload or {}).get("output_files") or [],
        }
        if status != "success":
            out["error"] = err or msg or "子任务失败"
        if (payload or {}).get("used_categories"):
            out["used_categories"] = payload["used_categories"]
        return out

    def _normalize_async_result(self, row: Dict[str, Any], child_task_id: str) -> Dict[str, Any]:
        raw_status = str(row.get("status") or "failed").lower()
        if raw_status in ("success", "completed"):
            status = "success"
        elif raw_status in ("cancelled", "canceled"):
            status = "cancelled"
        else:
            status = "failed"
        res = row.get("result") if isinstance(row.get("result"), dict) else {}
        out = dict(res or {})
        out["status"] = status
        out["task_id"] = child_task_id
        if not out.get("message"):
            out["message"] = "" if status == "success" else (out.get("error") or row.get("error") or "子任务失败")
        if status != "success":
            out["error"] = out.get("error") or row.get("error") or out.get("message") or "子任务失败"
        if not out.get("output_files"):
            out["output_files"] = out.get("output_files") or []
        return out

    async def _wait_for_subtask_result(self, task: Task, pending: Dict[str, Any]) -> Dict[str, Any]:
        """按 task_id 等待子任务结果：短 HTTP 提交 + 回调 Future / 共享结果表轮询（无长连接）。

        超时策略：SOLAR_CALL_AGENT_WAIT_TIMEOUT 默认 0（一直等）；>0 时超时判错。
        子任务重启/热补丁期间，此等待不受连接中断影响。
        """
        import os
        from shared.async_comm import ensure_async_results_table, get_async_result

        agent_name = str(pending.get("agent_name") or "")
        instruction = str(pending.get("instruction") or "")
        child_task_id = str(pending.get("child_task_id") or "")
        subtask_id = str(pending.get("subtask_id") or child_task_id)
        if not agent_name or not instruction or not child_task_id:
            return {"status": "failed", "error": "call_agent 缺少参数", "task_id": child_task_id}
        try:
            ensure_async_results_table()
        except Exception:
            pass
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self._pending_subtasks[child_task_id] = future
        try:
            timeout = float(os.getenv("SOLAR_CALL_AGENT_WAIT_TIMEOUT", "0") or 0)
        except Exception:
            timeout = 0.0
        deadline = (time.time() + timeout) if timeout > 0 else None
        submitted = False
        last_submit_error = ""
        callback_url = f"{self.callback_base_url}/api/callback"
        try:
            while True:
                # 1) 先查持久化结果表（断电恢复/回调丢失/子 Agent 已完成后重启）
                try:
                    row = get_async_result(agent_name, child_task_id)
                except Exception:
                    row = None
                if row and str(row.get("status") or "").lower() in ("success", "completed", "failed", "error", "cancelled"):
                    return self._normalize_async_result(row, child_task_id)
                # 2) 回调 Future
                if future.done():
                    try:
                        payload = future.result()
                    except Exception as e:
                        payload = {"status": "failed", "error": str(e)}
                    return self._normalize_callback_result(payload, child_task_id)
                # 3) 提交（短请求，立即返回 accepted；失败则重试直到结果/超时）
                if not submitted:
                    try:
                        from conductor.http_client import get_http_client
                        client = get_http_client()
                        resp = await client.send_task(
                            agent_name, instruction,
                            task_id=child_task_id,
                            subtask_id=subtask_id,
                            callback_url=callback_url,
                            user_id=getattr(task, "user_id", "default"),
                            parent_task_id=getattr(task, "task_id", ""),
                            async_mode=True,
                        )
                        if isinstance(resp, dict) and (resp.get("status") == "accepted" or resp.get("task_id")):
                            submitted = True
                            log_with_timestamp(self.name, "INFO", f"📤 子任务已异步受理: {agent_name}/{child_task_id}")
                            self._log_activity("call_agent", f"子任务已异步提交并受理：{agent_name} / {child_task_id}",
                                               {"agent": agent_name, "child_task_id": child_task_id,
                                                "instruction": instruction[:300]})
                        else:
                            last_submit_error = str(resp.get("error") if isinstance(resp, dict) else resp)
                    except Exception as e:
                        last_submit_error = f"{type(e).__name__}: {e}"
                if deadline is not None and time.time() >= deadline:
                    return {
                        "status": "failed",
                        "error": f"等待子 Agent {agent_name} 结果超时（{timeout:.0f}s）" + (f": {last_submit_error}" if last_submit_error else ""),
                        "task_id": child_task_id,
                        "timeout": True,
                    }
                wait_slice = 0.5 if submitted else 1.0
                try:
                    if not future.done():
                        await asyncio.wait_for(asyncio.shield(future), timeout=wait_slice)
                except asyncio.TimeoutError:
                    pass
                except Exception:
                    pass
        finally:
            self._pending_subtasks.pop(child_task_id, None)

    def _apply_call_agent_result(self, task: Task, pending: Dict[str, Any], result: Dict[str, Any]) -> None:
        agent_name = str(pending.get("agent_name") or "")
        instruction = str(pending.get("instruction") or "")
        result = result if isinstance(result, dict) else {"status": "failed", "error": str(result)}
        content = result.get("message") or result.get("error") or "执行完成"
        self._log_activity(
            "call_agent", f"子任务返回：{agent_name} / {pending.get('child_task_id')} → {result.get('status')} | {str(content)[:300]}",
            {"agent": agent_name, "child_task_id": pending.get("child_task_id"), "status": result.get("status")},
        )
        task.isolated_memory.append({
            "role": agent_name,
            "content": str(content),
        })
        if result.get("status") != "success":
            log_with_timestamp(self.name, "WARNING", f"子Agent调用失败: {result.get('error')}")
        try:
            from shared.experience import match_categories
            cats = result.get("used_categories") if isinstance(result.get("used_categories"), list) else []
            if not cats:
                try:
                    cats = match_categories("conductor", instruction)
                except Exception:
                    cats = []
            events = getattr(task, "tool_events", None)
            if events is None:
                events = []
                task.tool_events = events
            started_at = float(pending.get("started_at") or time.time())
            events.append({
                "tool": f"call_agent:{agent_name}",
                "args": {"agent_name": agent_name, "instruction": instruction},
                "result": str(content),
                "success": result.get("status") == "success",
                "error": "" if result.get("status") == "success" else str(result.get("error") or ""),
                "elapsed": round(max(0.0, time.time() - started_at), 3),
                "categories": cats,
            })
        except Exception:
            pass
        try:
            task.updated_at = datetime.now()
        except Exception:
            pass

    async def handle_callback(
        self,
        task_id: str,
        subtask_id: str = "",
        status: str = "",
        result: Optional[str] = None,
        error: Optional[str] = None,
        output_files: Optional[List[str]] = None,
    ) -> bool:
        """接收子 Agent 的异步回调（兼容 /api/callback）。"""
        fut = (getattr(self, "_pending_subtasks", None) or {}).get(task_id)
        if fut is not None and not fut.done():
            fut.set_result({
                "task_id": task_id,
                "subtask_id": subtask_id,
                "status": status,
                "result": result,
                "error": error,
                "output_files": output_files or [],
            })
            log_with_timestamp(self.name, "INFO", f"📥 回调已唤醒等待: {task_id} status={status}")
            self._log_activity("callback", f"收到子任务回调：{task_id} status={status} result={str(result or error or '')[:200]}",
                               {"child_task_id": task_id, "status": status})
            return True
        task = self._get_task(task_id)
        if not task:
            # 可能是子 Agent 异步回调：若等待循环已通过结果表拿到结果并清理了 Future，
            # 结果表里存在该 task_id 时视为已处理，不重复警告/追加记忆。
            try:
                from shared.async_comm import find_async_result_by_task
                if find_async_result_by_task(task_id):
                    log_with_timestamp(self.name, "INFO", f"📥 回调对应结果已由结果表处理: {task_id} status={status}")
                    return True
            except Exception:
                pass
            log_with_timestamp(self.name, "WARNING", f"收到未知任务的回调: {task_id}")
            return False
        payload = result if result is not None else (error or status)
        with self._task_lock:
            task.isolated_memory.append({
                "role": "sub_agent_callback",
                "content": f"[{subtask_id or 'callback'}] status={status} result={payload}",
            })
            task.updated_at = datetime.now()
        if status in ("failed", "error"):
            try:
                from evolution.recorder import record_error
                record_error(
                    agent=self.name,
                    original_task=task.instruction,
                    error_type="sub_agent_callback_failed",
                    message=error or "子 Agent 回调失败",
                    task_id=task.task_id,
                    user_id=task.user_id,
                    context={"subtask_id": subtask_id, "status": status},
                    source_file=__file__,
                )
            except Exception:
                pass
        log_with_timestamp(self.name, "INFO", f"📥 回调已处理: {task_id} status={status}")
        return True

    async def _finalize_task(self, task: Task, success: bool, message: str = None, error: str = None) -> Dict[str, Any]:
        """统一完结（失败状态处理器会调用到这里）。"""
        if success:
            self._update_task_status(task.task_id, TaskStatus.COMPLETED)
            if message:
                task.final_result = message
            log_with_timestamp(self.name, "INFO", f"✅ 任务完成: {task.task_id}")
        else:
            self._update_task_status(task.task_id, TaskStatus.FAILED)
            task.error = error or task.error or "未知错误"
            log_with_timestamp(self.name, "WARNING", f"❌ 任务失败: {task.task_id} - {task.error}")
        if task.completed_at is None:
            task.completed_at = datetime.now()

        try:
            from evolution.recorder import record_error

            if not success and not getattr(task, "error_recorded", False):
                record_error(
                    agent=self.name,
                    original_task=task.instruction,
                    error_type="task_failed",
                    message=task.error or error or "未知错误",
                    task_id=task.task_id,
                    user_id=task.user_id,
                    context={"iteration": task.iteration_count, "state_path": list(task.state_path)},
                    source_file=__file__,
                )
                task.error_recorded = True
        except Exception:
            pass

        try:
            await self._save_task_memory(task)
            # 已停用（保留旧函数/旧表）：原 LLM RAG 经验写入由 shared.experience 替代
            # await self._save_rag_experience(task)
            self.store.delete_task_memory(task.task_id)
        except Exception as e:
            log_with_timestamp(self.name, "WARNING", f"任务簿记失败: {e}")

        if success:
            return {
                "status": "success",
                "message": message or task.final_result or "任务完成",
                "task_id": task.task_id,
            }
        return {"status": "failed", "error": task.error or error or "未知错误", "task_id": task.task_id}

    # _handle_reply 不再需要单独存在，因为 _execute_state 会动态调用 shared.states.handlers.conductor_reply

    # ========== 任务存储（保留） ==========

    async def _save_task_memory(self, task: Task):
        # 新经验线：任务段结束记录经验 + 回填注入经验战绩（幂等）
        try:
            from shared.experience import safe_finalize_task_experience
            safe_finalize_task_experience(self, task, task.status == TaskStatus.COMPLETED)
        except Exception:
            pass
        self.store.save_raw_memory(
            task_id=task.task_id,
            user_id=task.user_id,
            instruction=task.instruction,
            final_result=task.final_result,
            isolated_memory=task.isolated_memory,
            subtasks=[],
            duration=(task.completed_at - task.created_at).total_seconds(),
            iteration_count=task.iteration_count,
            completed_at=task.completed_at
        )

        # ===== 已停用（保留原函数/旧表，未来评估或记忆转换可能复用）：LLM 任务摘要 + 旧 RAG =====
        # summary_data = await self._generate_task_summary(task)
        # self.store.save_summary_memory(
        #     task_id=task.task_id,
        #     user_id=task.user_id,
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

        log_with_timestamp(self.name, "INFO", f"💾 任务记忆已存储: {task.task_id}")
        try:
            from shared.selfheal import recovery
            recovery.finish_task_checkpoint(self.name, task)
        except Exception:
            pass
        try:
            from shared.judge import metrics
            metrics.finalize_task_metrics(
                task, "conductor",
                {"status": "success" if task.status == TaskStatus.COMPLETED else "failed"},
            )
        except Exception:
            pass
        # 评估者线：Conductor 主任务评分 + 每 20 个主任务自动巡检计数 + 信息流
        try:
            if not getattr(task, "_judge_scoring_done", False):
                task._judge_scoring_done = True
                from shared.judge.scoring import spawn_task_scoring
                from shared.judge import triggers
                res = {
                    "status": "success" if task.status == TaskStatus.COMPLETED else "failed",
                    "message": task.final_result or "",
                    "error": task.error or "",
                    "task_id": task.task_id,
                }
                spawn_task_scoring("conductor", task, res)
                triggers.register_conductor_task_done(task.task_id)
                self._log_activity("task_done", f"主任务 {task.task_id} 结束：{res['status']} {str(res['message'] or res['error'])[:200]}",
                                   {"task_id": task.task_id, "status": res["status"]})
        except Exception as e:
            log_with_timestamp(self.name, "WARNING", f"评分/计数触发失败: {e}")

    async def resume_interrupted_tasks(self) -> int:
        """系统启动时恢复断电/重启中断的 Conductor 任务（不含等待用户确认的任务）。"""
        import os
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
                task = Task(task_id, row.get("user_id") or "default", row.get("instruction") or "")
                task.status = TaskStatus.RUNNING
                task.isolated_memory = list(r.get("isolated_memory") or [])
                task.state_path = list(r.get("state_path") or [])
                task.iteration_count = int(row.get("iteration_count") or 0)
                task.level = int(row.get("level") or 1)
                task.final_result = row.get("final_result") or None
                extra = r.get("extra") or {}
                task.pending_call = extra.get("pending_call") if isinstance(extra, dict) else None
                if isinstance(extra, dict):
                    for _k in ("root_task_id", "plan_graph", "plan_state", "plan_run_id", "plan_version"):
                        if extra.get(_k) is not None:
                            setattr(task, _k, extra.get(_k))
                    if extra.get("plan_graph"):
                        task._plan_graph_attempted = True
                with self._task_lock:
                    self._tasks[task_id] = task
                    uid = task.user_id
                    if uid not in self._user_tasks:
                        self._user_tasks[uid] = []
                    if task_id not in self._user_tasks[uid]:
                        self._user_tasks[uid].append(task_id)
                asyncio.create_task(self._execute_task(task_id))
                resumed += 1
            except Exception:
                continue
        try:
            await_rows = recovery.list_awaiting_confirmation(self.name)
        except Exception:
            await_rows = []
        for r in await_rows:
            task_id = r["task_id"]
            if task_id in self._tasks:
                continue
            try:
                row = r["row"]
                task = Task(task_id, row.get("user_id") or "default", row.get("instruction") or "")
                task.status = TaskStatus.AWAITING_CONFIRMATION
                task.final_result = row.get("final_result") or ""
                task.isolated_memory = list(r.get("isolated_memory") or [])
                task.state_path = list(r.get("state_path") or [])
                task.iteration_count = int(row.get("iteration_count") or 0)
                task.level = 2
                task.awaiting_since = row.get("updated_at") or datetime.now()
                with self._task_lock:
                    self._tasks[task_id] = task
                    uid = task.user_id
                    if uid not in self._user_tasks:
                        self._user_tasks[uid] = []
                    if task_id not in self._user_tasks[uid]:
                        self._user_tasks[uid].append(task_id)
                self._schedule_auto_complete(task_id)
                resumed += 1
            except Exception:
                continue
        return resumed

    async def _generate_task_summary(self, task: Task) -> Dict:
        memory_snippet = self._format_memory(task.isolated_memory[-10:])

        prompt = f"""请为以下任务生成摘要。

【任务指令】{task.instruction}
【执行结果】{task.final_result if task.final_result else "无"}
【执行记录摘要】{memory_snippet[:800]}

返回JSON格式：
{{
    "summary": "任务摘要（80-150字，概述做了什么、怎么做的、结果如何）",
    "key_points": ["关键点1", "关键点2", "关键点3"],
    "lessons_learned": "经验教训（如果有），否则为空字符串",
    "useful_tools_used": ["工具1", "工具2"],
    "tags": ["标签1", "标签2"],
    "importance_score": 0.5
}}"""

        try:
            response = await self._call_llm_async("生成任务摘要", prompt)
            result = self._parse_json(response)
            if result:
                return result
        except Exception as e:
            log_with_timestamp(self.name, "WARNING", f"摘要生成失败: {e}")

        return {
            "summary": f"任务: {task.instruction[:50]}... 结果: {task.final_result[:50] if task.final_result else '完成'}",
            "key_points": [],
            "lessons_learned": "",
            "useful_tools_used": [],
            "tags": [],
            "importance_score": 0.5
        }

    async def _generate_rag_experience_summary(self, task: Task) -> str:
        memory_snippet = self._format_memory(task.isolated_memory[-15:])

        prompt = f"""你是一个经验提炼专家。请从以下任务执行记录中提取工作经验。

【任务执行记录】
{memory_snippet}

【任务结果】
{task.final_result if task.final_result else "未明确记录"}

请生成一条工作经验总结，要求：
1. 包含：任务目标、执行方法（调用了什么/做了什么）、执行结果
2. 精简，不超过 80 字
3. 格式自然，便于后续检索参考

只输出总结内容，不要其他格式。"""

        try:
            response = await self._call_llm_async("生成工作经验", prompt)
            return response.strip()[:300]
        except Exception as e:
            log_with_timestamp(self.name, "WARNING", f"工作经验生成失败: {e}")
            return f"任务: {task.instruction[:50]}... 结果: {task.final_result[:50] if task.final_result else '完成'}"

    async def _save_rag_experience(self, task: Task):
        try:
            experience_summary = await self._generate_rag_experience_summary(task)

            category = self.rag_manager.classify_category(
                agent_name=self.name,
                instruction=task.instruction,
                summary=experience_summary,
                llm_call_func=self._call_llm_sync
            )

            state_path_str = "→".join(task.state_path) if task.state_path else "created→completed"

            from .rag import RAGExperience

            exp = RAGExperience(
                task_id=task.task_id,
                user_id=task.user_id,
                instruction=task.instruction,
                summary=experience_summary,
                state_path=state_path_str,
                key_steps="[]",
                result_preview=task.final_result[:500] if task.final_result else "",
                success=task.status == TaskStatus.COMPLETED,
                time_cost=int((task.completed_at - task.created_at).total_seconds())
            )

            saved_category = self.rag_manager.save_experience(self.name, exp)
            log_with_timestamp(self.name, "INFO", f"📚 RAG 经验已保存: {saved_category}")

        except Exception as e:
            log_with_timestamp(self.name, "WARNING", f"RAG 经验生成失败: {e}")

    # ========== 任务查询和取消 ==========

    def get_task_summary(self, task_id: str) -> Dict[str, Any]:
        task = self._get_task(task_id)
        if not task:
            return {"error": f"任务 {task_id} 不存在"}
        return task.to_dict()

    def get_user_tasks(self, user_id: str) -> List[Task]:
        with self._task_lock:
            task_ids = self._user_tasks.get(user_id, [])
            return [self._tasks[tid] for tid in task_ids if tid in self._tasks]

    async def cancel_task(self, task_id: str, reason: str = "user_cancelled") -> bool:
        task = self._get_task(task_id)
        if not task:
            return False
        if task.status in [TaskStatus.COMPLETED, TaskStatus.CANCELLED]:
            return False
        self._update_task_status(task_id, TaskStatus.CANCELLED)
        self._cancel_auto_complete(task_id)
        log_with_timestamp(self.name, "INFO", f"⏹️ 任务已取消: {task_id}")
        self._emit_process(f"⏹️ 任务已取消: {reason}", "⏹️")
        return True


# ========== 单例 ==========

_conductor = None


def get_conductor() -> ConductorAgent:
    global _conductor
    if _conductor is None:
        _conductor = ConductorAgent()
    return _conductor
