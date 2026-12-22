"""engineer Agent - ReAct异步任务系统（自进化引擎）"""

import json
import sys
import time
import os
import uuid
import re
import asyncio
import threading
import concurrent.futures
from pathlib import Path
from typing import Optional, Dict, Any, List
from datetime import datetime
from openai import OpenAI

sys.path.insert(0, str(Path(__file__).parent.parent))

from conductor.core.file_transfer import get_file_transfer
from conductor.memory.agent_memory import AgentMemory
from conductor.llm_config import get_llm_config
from conductor.utils import log_with_timestamp

from .models import Task, TaskStatus, SubtaskStatus, SubTask, CancelRequest
from .utils import (
    log_with_timestamp as log,
    log_process,
    is_task_cancelled,
    mark_task_cancelled,
    clear_cancelled_task,
    send_callback
)
from .rag.knowledge_base import KnowledgeBase
from shared.config import get_mysql_config
from conductor.rag import RAGManager, RAGExperience


def _append_engineer_tool_event(task, tool_name: str, tool_args, *,
                                result: str, success: bool, error: str, elapsed: float):
    """记录 Engineer ReAct 中的工具调用事件，供经验线使用。"""
    try:
        from shared.experience import get_tool_categories
        try:
            categories = get_tool_categories("engineer", tool_name)
        except Exception:
            categories = ["general"]
        events = getattr(task, "tool_events", None)
        if events is None:
            events = []
            task.tool_events = events
        events.append({
            "tool": tool_name,
            "args": tool_args if isinstance(tool_args, dict) else {"raw": str(tool_args)},
            "result": result,
            "success": bool(success),
            "error": error or "",
            "elapsed": float(elapsed or 0.0),
            "categories": categories,
        })
    except Exception:
        pass


class EngineerAgent:
    """engineer Agent - 自进化引擎，ReAct异步任务系统"""

    def __init__(self):
        self.name = "engineer"
        self.display_name = "🔧 Engineer"

        # 文件通道
        self.file_transfer = get_file_transfer()

        # 记忆系统
        memory_dir = Path(__file__).parent / "memory"
        
        # RAG 知识库
        rag_dir = Path(__file__).parent / "rag"
        self.knowledge_base = KnowledgeBase(rag_dir)

        # LLM 配置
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
                    max_tokens=300
                )
                return response.choices[0].message.content
            except Exception as e:
                log(self.name, "WARNING", f"摘要生成失败: {e}")
                return None

        self.mysql_config = get_mysql_config("engineer")
        self.memory = AgentMemory(
            self.name,
            memory_dir,
            config={"mysql": self.mysql_config, "redis": {"host": "localhost", "port": 6379, "db": 0}},
            llm_callback=llm_summary_callback,
        )
        self.rag_manager = RAGManager(self.mysql_config)

        # 调试：输出记忆路径
        print(f"🔍 [DEBUG] Engineer 记忆目录: {memory_dir}")
        permanent_file = memory_dir / "permanent.yaml"
        print(f"🔍 [DEBUG] Engineer permanent.yaml 是否存在: {permanent_file.exists()}")
        if permanent_file.exists():
            try:
                with open(permanent_file, 'r', encoding='utf-8') as f:
                    content = f.read()
                    print(f"🔍 [DEBUG] Engineer permanent.yaml 内容长度: {len(content)} 字符")
            except:
                pass
        test_prompt = self.memory.get_permanent_prompt()
        print(f"🔍 [DEBUG] Engineer get_permanent_prompt() 长度: {len(test_prompt)} 字符")

        # 工具注册器
        from .tools import get_tool_registry, init_engineer_tools
        self.tools = get_tool_registry()
        init_engineer_tools()

        # ========== 统一状态机（与其他子 Agent 同构） ==========
        try:
            from shared.states import get_state_registry
            from shared.selfheal.states import ensure_engineer_states
            ensure_engineer_states(self.mysql_config)
            self.states = get_state_registry()
            self.states.init_mysql(self.mysql_config)
            state_count = self.states.load_states_for_agent(self.name)
            print(f"[engineer] 已加载 {state_count} 个状态（统一状态机）")
        except Exception as e:
            print(f"[engineer] 状态机初始化失败: {e}")
            self.states = None

        # ========== 数据目录 ==========
        self.input_dir = Path(__file__).parent / "data" / "input"
        self.output_dir = Path(__file__).parent / "data" / "output"
        self.input_dir.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # ========== 任务管理 ==========
        self._tasks: Dict[str, Task] = {}
        self._task_lock = threading.Lock()
        self._task_counter = 0

        # ========== 过程消息回调（调试用） ==========
        self._process_callback = None

        log(self.name, "INFO", f"初始化完成（ReAct异步任务系统）")
        log(self.name, "INFO", f"记忆目录: {memory_dir}")
        log(self.name, "INFO", f"RAG 文档数: {self.knowledge_base.get_stats()['document_count']}")
        log(self.name, "INFO", f"LLM: {self.llm_config.provider}/{self.model}")
        log(self.name, "INFO", f"已注册 {len(self.tools.list_tools())} 个工具")

    # ========== 过程消息回调 ==========

    def set_process_callback(self, callback):
        """设置过程消息回调（调试用）"""
        self._process_callback = callback
        log(self.name, "INFO", "📡 过程消息回调已注册")

    def _emit_process(self, content: str, emoji: str = "🔧"):
        """发送过程消息"""
        log_process(self.name, content, emoji)
        if self._process_callback:
            try:
                self._process_callback(content, emoji)
            except Exception as e:
                log(self.name, "WARNING", f"过程回调失败: {e}")

    # ========== 任务管理 ==========

    def _generate_task_id(self) -> str:
        with self._task_lock:
            self._task_counter += 1
            return f"eng_task_{self._task_counter:06d}"

    def _get_task(self, task_id: str) -> Optional[Task]:
        with self._task_lock:
            return self._tasks.get(task_id)

    def _update_task_status(self, task_id: str, status: TaskStatus):
        with self._task_lock:
            task = self._tasks.get(task_id)
            if task:
                task.status = status
                task.updated_at = datetime.now()

    def submit_task(self, user_id: str, instruction: str) -> str:
        """
        提交任务 - UI调用入口（同步方法）
        
        与 Conductor.submit_task 保持一致的设计：
        - 同步方法，立即返回 task_id
        - 内部启动后台异步任务
        """
        # 生成 task_id
        with self._task_lock:
            self._task_counter += 1
            task_id = f"eng_task_{self._task_counter:06d}"
        
        # 创建任务
        task = self._create_task_with_id(task_id, user_id, instruction)
        task.callback_url = None  # UI 调用不需要回调
        
        log(self.name, "INFO", f"📋 任务已提交: {task_id} (用户: {user_id})")
        
        # 启动后台执行（不阻塞）
        asyncio.create_task(self._execute_task(task_id))
        
        return task_id

    # ========== 核心：处理任务（供Conductor调用） ==========

    def cancel_task(self, task_id: str) -> bool:
        """取消任务"""
        mark_task_cancelled(task_id)

        task = self._get_task(task_id)
        if task:
            task.status = TaskStatus.CANCELLED
            task.updated_at = datetime.now()
            log(self.name, "INFO", f"⏹️ 任务已取消: {task_id}")

        return True

    # ========== 自进化：落库与自动修复 ==========

    def _record_task_error(self, task: Task, error_type: str, message: str):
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
                    "subtasks": [st.to_dict() for st in task.subtasks][-5:],
                    "reasoning_history": task.reasoning_history[-5:],
                },
                source_file=__file__,
                auto_dispatch=False,
            )
        except Exception:
            pass
        if not getattr(task, "heal_context", None):
            try:
                from shared.experience import safe_finalize_task_experience
                safe_finalize_task_experience(self, task, False)
            except Exception:
                pass

    def _persist_task(self, task: Task, success: bool):
        """把 engineer 任务写入 MySQL raw/summary，便于审计与量化。"""
        if not getattr(task, "heal_context", None):
            try:
                from shared.experience import safe_finalize_task_experience
                safe_finalize_task_experience(self, task, success)
            except Exception:
                pass
        try:
            if task.completed_at is None:
                task.completed_at = datetime.now()
            store = self.memory.store
            store.save_raw_memory(
                task_id=task.task_id,
                user_id=task.user_id,
                instruction=task.instruction,
                final_result=task.final_result,
                isolated_memory=task.isolated_memory,
                subtasks=[st.to_dict() for st in task.subtasks],
                duration=(task.completed_at - task.created_at).total_seconds(),
                iteration_count=task.iteration_count,
                completed_at=task.completed_at,
            )
            summary = (task.final_result or task.error or "")[:500]
            store.save_summary_memory(
                task_id=task.task_id,
                user_id=task.user_id,
                summary=summary or "engineer task",
                key_points=[st.tool_name for st in task.subtasks][-5:],
                lessons_learned=task.error or "",
                useful_tools_used=[st.tool_name for st in task.subtasks if st.status == SubtaskStatus.COMPLETED],
                instruction_preview=task.instruction[:200],
                result_preview=(task.final_result or "")[:200],
                tags=["engineer", "success" if success else "failed"],
                importance_score=0.6 if success else 0.3,
                completed_at=task.completed_at,
            )
        except Exception as e:
            log(self.name, "WARNING", f"engineer 任务落库失败: {e}")

    # ========== 统一状态机 + 错误自愈状态机实现 ==========

    async def _call_llm_text(self, system_prompt: str, user_prompt: str, max_tokens: int = 2000, task=None) -> str:
        payload = await self._call_llm_payload(system_prompt, user_prompt, max_tokens=max_tokens, task=task)
        return payload.get("content", "")

    async def _call_llm_payload(self, system_prompt: str, user_prompt: str, max_tokens: int = 4096, task=None) -> Dict[str, Any]:
        """返回 content / reasoning_content / finish_reason / tool_calls 的原始结构。"""
        # 兼容测试/外部对实例 _call_llm_text 的临时替换；恢复为原始 bound method 时不触发覆盖
        override = self.__dict__.get("_call_llm_text")
        if override is not None and getattr(override, "__func__", None) is type(self)._call_llm_text:
            override = None
        if override is not None:
            try:
                res = override(system_prompt, user_prompt, max_tokens=max_tokens, task=task)
            except TypeError:
                res = override(system_prompt, user_prompt)
            if hasattr(res, "__await__"):
                res = await res
            if isinstance(res, dict):
                return {
                    "content": res.get("content") or "",
                    "reasoning": res.get("reasoning") or "",
                    "finish_reason": res.get("finish_reason") or "",
                    "tool_calls": res.get("tool_calls"),
                }
            return {"content": str(res or ""), "reasoning": "", "finish_reason": "", "tool_calls": None}

        def _sync():
            resp = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.2,
                max_tokens=max_tokens,
            )
            if task is not None:
                try:
                    from shared.judge.metrics import accumulate_usage
                    accumulate_usage(task, resp, agent_name="engineer", model=self.model)
                except Exception:
                    pass
            choice = resp.choices[0]
            msg = choice.message
            return {
                "content": msg.content or "",
                "reasoning": getattr(msg, "reasoning_content", "") or "",
                "finish_reason": getattr(choice, "finish_reason", "") or "",
                "tool_calls": getattr(msg, "tool_calls", None),
            }
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _sync)

    async def _heal_llm_json(self, system_prompt: str, user_prompt: str) -> Optional[Dict[str, Any]]:
        from shared.llm_json import call_json_with_retries
        async def call_fn(sys_p: str, usr_p: str, tokens: int):
            return await self._call_llm_payload(
                sys_p, usr_p, max_tokens=tokens, task=getattr(self, "_current_heal_task", None)
            )
        obj, _meta = await call_json_with_retries(
            call_fn, system_prompt, user_prompt,
            agent_name=self.name, max_attempts=3, max_tokens=4096, normalize=False,
            log_fn=lambda msg: log(self.name, "WARNING", msg),
        )
        return obj

    async def _repair_plan_graph(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Plan-repair mode: Engineer reads root→failed-branch context and returns
        a bounded patch for the failed branch only.  It must not modify final/
        merge contract nodes or other parallel branches.
        """
        plan_ctx = payload.get("plan_context") or (payload.get("context") or {}).get("plan_context") or {}
        if not isinstance(plan_ctx, dict):
            return {"status": "failed", "terminal_failed": True, "error": "缺少 plan_context"}
        editable = list(plan_ctx.get("editable_node_ids") or [])
        final_node = str(plan_ctx.get("final_node") or "")
        immutable = list(plan_ctx.get("immutable_node_ids") or [])
        system_prompt = """你是 SOLAR Engineer 的计划图修复器。
你收到了从主任务创建到当前失败分支节点的计划上下文。你只能修复失败分支线内部：
- 允许修改/替换 editable_node_ids 中的节点，或在该分支线内新增节点；
- 严禁修改 immutable_node_ids、final_node 以及任何合并/最终输出契约；
- 新增节点可以依赖上游只读节点、分支内节点或新增节点，但不能依赖其他并行分支；
- 不得删除节点、不得改 final_node，不能产生依赖环。

只输出严格 JSON，不要 markdown，不要解释：
成功时输出：{"action":"patch","description":"修复说明","nodes":[{...完整节点定义，字段与计划节点一致...}]}
无法修复时输出：{"action":"fail","reason":"..."}
节点字段：id,type,title,agent,tool,operation,instruction,args,depends_on,resources,run_on_failure,on_failure,retry
节点类型只允许原计划中允许的类型（子 Agent 线只能是 subagent/llm/rule/merge；工具线只能是 tool/llm/rule/merge）。"""
        user_prompt = (
            "【计划修复上下文（JSON）】\n"
            + json.dumps(plan_ctx, ensure_ascii=False, default=str)[:9000]
            + f"\n\n【边界提醒】可修改节点: {editable}\n不可修改节点: {immutable}\n最终节点必须保持: {final_node}\n"
            + "请只输出修复 JSON。"
        )
        try:
            obj = await self._heal_llm_json(system_prompt, user_prompt)
        except Exception as e:
            return {"status": "failed", "terminal_failed": True, "error": f"计划修复 LLM 调用失败: {e}"}
        if not isinstance(obj, dict):
            return {"status": "failed", "terminal_failed": True, "error": "计划修复未返回合法 JSON"}
        action = str(obj.get("action") or "").strip().lower()
        if action in ("fail", "no_patch", "reject") or not obj.get("nodes"):
            return {"status": "failed", "terminal_failed": True,
                    "error": str(obj.get("reason") or "Engineer 无法生成计划修复")}
        nodes = obj.get("nodes")
        if not isinstance(nodes, list) or not nodes:
            return {"status": "failed", "terminal_failed": True, "error": "计划修复缺少 nodes"}
        patch = {
            "nodes": nodes,
            "description": str(obj.get("description") or "Engineer 局部计划修复")[:500],
            "final_node": final_node,
        }
        return {
            "status": "success",
            "message": "计划修复方案已生成（仅限失败分支）",
            "plan_patch": patch,
            "task_id": str(payload.get("task_id") or ""),
            "repaired": True,
        }

    def _parse_json_obj(self, content: str) -> Optional[Dict[str, Any]]:
        from shared.llm_json import extract_json_dict
        return extract_json_dict(content)

    def _format_iso_memory(self, memory: List[Dict]) -> str:
        from shared.llm_json import clip_text
        lines = ["【任务完整上下文】"]
        for item in memory:
            role = item.get("role", "unknown")
            content = clip_text(item.get("content", ""), 6000)
            if item.get("tool_name"):
                lines.append(f"[{role}:{item.get('tool_name')}] {content}")
            else:
                lines.append(f"[{role}] {content}")
        return "\n".join(lines)

    def _build_engineer_states_desc(self, task: Task) -> str:
        if not self.states:
            return "【可用状态】\n- reply: 完成任务并返回结果\n- fail: 任务失败"
        states = self.states.get_agent_state_list(self.name, getattr(task, "level", 1))
        is_heal = bool(getattr(task, "heal_context", None))
        lines = ["【可用状态】"]
        for s in states:
            if not is_heal and s.state_id.startswith("heal_"):
                continue
            if is_heal and s.state_id == "reply":
                continue
            lines.append(f"- {s.state_id}: {s.description}")
        lines.append("")
        lines.append('输出 JSON 格式：{"state":"状态ID","reasoning":"理由","data":{...}}')
        return "\n".join(lines)

    async def _decide_next_state(self, task: Task) -> Optional[Dict[str, Any]]:
        if getattr(task, "_forced_state", None):
            forced = task._forced_state
            data = getattr(task, "_forced_data", None) or {}
            task._forced_state = None
            task._forced_data = {}
            self._emit_process(f"⚡ 确定性预匹配 → {forced}", "⚡")
            return {"state": forced, "reasoning": "strict deterministic pre-match", "data": data}
        memory_text = self._format_iso_memory(task.isolated_memory)
        states_desc = self._build_engineer_states_desc(task)
        tools_summary = self.tools.get_tools_summary() if self.tools and self.tools.list_tools() else "暂无可用工具"
        is_heal = bool(getattr(task, "heal_context", None))
        heal_guide = ""
        if is_heal:
            from shared.selfheal.constants import SELFHEAL_GUIDE
            heal_guide = "\n" + SELFHEAL_GUIDE
        system_prompt = (
            "你是 Engineer，SOLAR_MA 的统一状态机 Agent，和 Creator/Scavenger 使用同一套状态运行时。"
            "你的工具赋予你诊断、生成工具、修改工具元数据、验证代码补丁与恢复任务的能力。\n"
            "通用规则：只返回严格 JSON（不要 markdown）；根据上下文选择最合适的下一步状态；"
            "工具调用使用 state=call_tool, data={\"tool_name\":\"...\",\"args\":{...}}；"
            "任务结束用 reply 或 fail。不要修改其他子 Agent 的经验库；Engineer 自身错误不递归自愈。"
            + heal_guide
        )
        try:
            from shared.evolution import guards
            guard_hint = guards.collect_prompt_guard_hint(self.name, task)
            if guard_hint:
                system_prompt = system_prompt + "\n\n" + guard_hint
        except Exception:
            pass
        user_prompt = (
            f"{memory_text}\n\n{states_desc}\n\n【可用工具】\n{tools_summary}\n\n"
            "请选择下一步状态并只返回 JSON。"
        )
        from shared.llm_json import call_json_with_retries, clip_text

        def compact_builder():
            recent = task.isolated_memory[-5:]
            mem_lines = ["【最近上下文（精简）】"]
            for item in recent:
                role = item.get("role", "unknown")
                mem_lines.append(f"[{role}] {clip_text(item.get('content', ''), 2500)}")
            compact_tools = "\n".join(
                [line[:220] for line in str(tools_summary).splitlines()[:80]]
            )[:7000]
            sys_c = (
                "你是 Engineer，SOLAR_MA 的统一状态机 Agent。"
                "必须只返回严格 JSON：{\"state\":\"状态ID\",\"reasoning\":\"理由\",\"data\":{...}}。"
                "工具调用 state=call_tool, data={\"tool_name\":\"...\",\"args\":{...}}。"
            )
            if heal_guide:
                sys_c += "\n" + heal_guide[:1800]
            usr_c = (
                "\n".join(mem_lines)
                + f"\n\n{states_desc}\n\n【可用工具（精简）】\n{compact_tools}\n\n"
                "请直接输出最终 JSON，不要输出思考过程或 markdown。"
            )
            return sys_c, usr_c

        async def call_fn(sys_p: str, usr_p: str, tokens: int):
            return await self._call_llm_payload(sys_p, usr_p, max_tokens=tokens, task=task)

        try:
            decision, meta = await call_json_with_retries(
                call_fn, system_prompt, user_prompt,
                agent_name=self.name, max_attempts=3, max_tokens=4096,
                normalize=True, compact_prompt=compact_builder,
                log_fn=lambda msg: log(self.name, "WARNING", msg),
            )
            if decision is None:
                log(self.name, "ERROR",
                    f"LLM 决策在 {meta.get('attempts', 3)} 次尝试后仍无法解析为 JSON，终止当前任务",
                    error=True)
                return None
            if meta.get("attempts", 1) > 1:
                log(self.name, "INFO", f"LLM 决策经 {meta.get('attempts')} 次尝试解析成功")
            return decision
        except Exception as e:
            log(self.name, "ERROR", f"LLM 状态决策失败: {e}", error=True)
            return None

    async def _execute_state(self, task: Task, state_id: str, data: Dict) -> Optional[Dict[str, Any]]:
        if not self.states:
            return await self._finalize_task(task, success=False, error="状态机未初始化")
        state_info = self.states.get_state(state_id)
        if not state_info:
            log(self.name, "WARNING", f"未找到匹配状态: {state_id}")
            fail_state = self.states.get_state("fail")
            if fail_state:
                return await fail_state.handler(self, task, {"error": f"未知状态: {state_id}"})
            return await self._finalize_task(task, success=False, error=f"未知状态: {state_id}")
        try:
            self.states.update_state_execution(state_id, self.name)
        except Exception:
            pass
        task.state_path.append(state_id)
        try:
            from shared.evolution import state_stats
            state_stats.record_state_selected(self.name, state_id)
            from shared.judge import metrics as _metrics
            _metrics.record_state_task_metric(task, state_id)
        except Exception:
            pass
        try:
            result = await state_info.handler(self, task, data or {})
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
            return await self._finalize_task(task, success=False, error=f"状态执行失败: {str(e)}")

    async def _execute_task(self, task_id: str) -> Dict[str, Any]:
        """统一状态机执行循环（Engineer 与 Creator/Scavenger 同构；含检查点）。"""
        from shared.selfheal import recovery
        task = self._get_task(task_id)
        if not task:
            return {"status": "error", "error": f"任务不存在: {task_id}"}
        self._update_task_status(task_id, TaskStatus.RUNNING)
        self._emit_process(f"▶️ 执行任务: {task_id[:12]}...", "🚀")
        try:
            recovery.save_task_checkpoint("engineer", task)
        except Exception:
            pass
        # 计划图执行：仅普通 Engineer 任务；自愈任务保留专用状态机
        if not getattr(task, "heal_context", None) and not getattr(task, "skip_heal", False):
            try:
                from shared.plan_graph.integration import maybe_execute_local_plan
                _plan_result = await maybe_execute_local_plan(self, task)
                if _plan_result is not None:
                    return _plan_result
            except Exception as _plan_e:
                log(self.name, "WARNING", f"计划图执行异常，回退状态机: {_plan_e}")
        try:
            while task.iteration_count < task.max_iterations:
                task.iteration_count += 1
                if task.status == TaskStatus.CANCELLED or is_task_cancelled(task_id):
                    self._emit_process("⏹️ 任务已取消", "⏹️")
                    recovery.finish_task_checkpoint("engineer", task, "cancelled")
                    return {"status": "cancelled", "message": "任务被取消", "task_id": task_id}
                decision = await self._decide_next_state(task)
                if decision is None:
                    task.error = "无法解析LLM决策"
                    self._record_task_error(task, "llm_decision_failed", task.error)
                    result = await self._finalize_task(task, success=False, error=task.error)
                    recovery.finish_task_checkpoint("engineer", task, "failed")
                    return result
                state_id = decision.get("state")
                data = decision.get("data", {}) or {}
                log(self.name, "INFO", f"📋 选择状态: {state_id}")
                self._emit_process(f"📋 选择: {state_id}", "📋")
                result = await self._execute_state(task, state_id, data)
                try:
                    from shared.judge import metrics as _metrics
                    _metrics.persist_task_metrics(task, "engineer", status="running")
                except Exception:
                    pass
                if result is not None:
                    try:
                        recovery.finish_task_checkpoint("engineer", task)
                    except Exception:
                        pass
                    return result
                try:
                    recovery.save_task_checkpoint("engineer", task)
                except Exception:
                    pass
                if task.status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED):
                    break
            task.error = f"达到最大迭代次数 ({task.max_iterations})"
            self._record_task_error(task, "max_iterations", task.error)
            result = await self._finalize_task(task, success=False, error=task.error)
            recovery.finish_task_checkpoint("engineer", task, "failed")
            return result
        except Exception as e:
            log(self.name, "ERROR", f"任务执行异常: {task_id} - {e}", error=True)
            task.error = str(e)
            self._record_task_error(task, "task_exception", str(e))
            try:
                result = await self._finalize_task(task, success=False, error=str(e))
            except Exception:
                result = {"status": "failed", "error": str(e), "task_id": task_id}
            recovery.finish_task_checkpoint("engineer", task, "failed")
            return result

    async def _finalize_task(self, task: Task, success: bool, message: str = None, error: str = None) -> Dict[str, Any]:
        if getattr(task, "heal_context", None):
            if success:
                task.final_result = message or task.final_result or "任务完成"
                self._update_task_status(task.task_id, TaskStatus.COMPLETED)
                self._persist_task(task, True)
                try:
                    from shared.selfheal import states as heal_states
                    res = heal_states._final_result_success(
                        self, task, {"status": "success", "message": task.final_result}, "engineer_reply",
                    )
                    try:
                        from shared.judge import metrics
                        metrics.finalize_task_metrics(task, "engineer", res)
                    except Exception:
                        pass
                    return res
                except Exception as e:
                    return {"status": "failed", "error": f"修复结果整理异常: {e}", "task_id": task.task_id}
            task.error = error or task.error or "任务失败"
            self._update_task_status(task.task_id, TaskStatus.FAILED)
            self._persist_task(task, False)
            try:
                from shared.selfheal import states as heal_states
                res = heal_states._final_result_failed(
                    self, task, task.error, (task.heal_context or {}).get("error_type"),
                )
                try:
                    from shared.judge import metrics
                    metrics.finalize_task_metrics(task, "engineer", res)
                except Exception:
                    pass
                return res
            except Exception:
                return {"status": "failed", "error": task.error, "task_id": (task.heal_context or {}).get("task_id", task.task_id), "terminal_failed": True}
        if success:
            task.final_result = message or task.final_result or "任务完成"
            if task.completed_at is None:
                task.completed_at = datetime.now()
            self._update_task_status(task.task_id, TaskStatus.COMPLETED)
            self._emit_process(f"✅ 任务完成: {(task.final_result or '')[:50]}...", "✅")
            log(self.name, "INFO", f"✅ 任务完成: {task.task_id}")
        else:
            task.error = error or task.error or "任务失败"
            if task.completed_at is None:
                task.completed_at = datetime.now()
            self._update_task_status(task.task_id, TaskStatus.FAILED)
            self._emit_process(f"❌ 任务失败: {task.error[:50]}", "❌")
            log(self.name, "WARNING", f"❌ 任务失败: {task.task_id} - {task.error}")
            self._record_task_error(task, "task_failed", task.error)
        self._persist_task(task, success)
        try:
            from shared.experience import extract_used_categories
            used_categories = extract_used_categories(self.name, task)
        except Exception:
            used_categories = []
        if success:
            res = {"status": "success", "message": task.final_result, "task_id": task.task_id, "used_categories": used_categories}
        else:
            res = {"status": "failed", "error": task.error, "task_id": task.task_id, "used_categories": used_categories}
        try:
            if not getattr(task, "skip_heal", False):
                from shared.judge.scoring import spawn_task_scoring
                spawn_task_scoring("engineer", task, res)
        except Exception:
            pass
        try:
            from shared.judge import metrics
            metrics.finalize_task_metrics(task, "engineer", res)
        except Exception:
            pass
        return res

    def _build_heal_task_memory(self, task: Task, user_id: str, instruction: str, heal_context: Dict[str, Any]) -> None:
        from shared.selfheal.constants import SELFHEAL_GUIDE
        permanent_prompt = self.memory.get_permanent_prompt()
        ctx = heal_context or {}
        view = {
            "source_agent": ctx.get("source_agent"),
            "task_id": ctx.get("task_id"),
            "attempt_no": ctx.get("attempt_no"),
            "max_attempts": ctx.get("max_attempts", 3),
            "instruction": ctx.get("instruction"),
            "current_error": ctx.get("current_error"),
            "error_history": ctx.get("error_history"),
            "context": {
                "tool_events": (ctx.get("context") or {}).get("tool_events"),
                "reference_experience": (ctx.get("context") or {}).get("reference_experience"),
                "state_path": (ctx.get("context") or {}).get("state_path"),
                "result": (ctx.get("context") or {}).get("result"),
            },
        }
        task.isolated_memory = [
            {"role": "system", "content": permanent_prompt},
            {"role": "system", "content": SELFHEAL_GUIDE},
            {"role": "system", "content": "【修复任务上下文】\n" + json.dumps(view, ensure_ascii=False, default=str)[:12000]},
            {"role": "user", "content": instruction},
        ]

    def _create_task_with_id(
        self, task_id: str, user_id: str, instruction: str,
        *, attempt_no: int = 1, heal_context: Optional[Dict[str, Any]] = None, skip_heal: bool = False,
        rag_replan: Optional[Dict[str, Any]] = None,
    ) -> Task:
        task = Task(task_id=task_id, user_id=user_id, instruction=instruction)
        task.attempt_no = int(attempt_no or 1)
        task.skip_heal = bool(skip_heal)
        task.heal_context = heal_context
        task.rag_replan = rag_replan if isinstance(rag_replan, dict) else None
        try:
            if heal_context is not None:
                self._build_heal_task_memory(task, user_id, instruction, heal_context)
            else:
                permanent_prompt = self.memory.get_permanent_prompt()
                all_messages = self.memory.short_term.get_messages()
                recent_messages = all_messages[-5:] if len(all_messages) > 5 else all_messages
                isolated = [
                    {"role": "system", "content": permanent_prompt},
                    {"role": "system", "content": "【以下是你执行任务时可以参考的最近对话上下文】"},
                ]
                for msg in recent_messages:
                    content = msg.get("content", "")
                    if len(content) > 500:
                        content = content[:500] + "..."
                    isolated.append({"role": msg.get("role", "user"), "content": content})
                isolated.append({"role": "user", "content": instruction})
                task.isolated_memory = isolated
        except Exception as e:
            log(self.name, "WARNING", f"任务独立记忆初始化失败: {e}")
            task.isolated_memory = [
                {"role": "system", "content": self.memory.get_permanent_prompt()},
                {"role": "user", "content": instruction},
            ]
        if heal_context is None:
            try:
                from shared.experience import safe_append_experience_context
                safe_append_experience_context(self, task)
            except Exception:
                pass
        with self._task_lock:
            self._tasks[task_id] = task
        return task

    async def handle_task(
        self,
        instruction: str,
        input_files: list = None,
        task_id: str = None,
        subtask_id: str = "",
        callback_url: str = None,
        user_id: str = "default",
        attempt_no: int = 1,
        skip_heal: bool = False,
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
            return {"status": "cancelled", "message": f"任务 {task_id} 已被取消", "task_id": task_id}
        before_files = set(self._list_output_files())
        local_files = self._process_input_files(input_files or [])
        task = self._create_task_with_id(
            task_id, user_id, instruction, attempt_no=attempt_no,
            heal_context=None, skip_heal=skip_heal, rag_replan=rag_replan,
        )
        task.subtask_id = subtask_id
        task.callback_url = callback_url
        task.async_mode = bool(async_mode)
        task.parent_task_id = parent_task_id
        self.memory.add_short_term("user", instruction)
        if local_files:
            self.memory.add_short_term("system", f"用户提供了输入文件: {[f.name for f in local_files]}")
        self._emit_process(f"▶️ 开始执行任务: {task_id[:12]}...", "🚀")
        self._update_task_status(task_id, TaskStatus.RUNNING)
        result = await self._execute_task(task_id)
        after_files = set(self._list_output_files())
        new_files = list(after_files - before_files)
        if result.get("status") == "success":
            result["output_files"] = new_files
        result["task_id"] = task_id
        self.memory.add_short_term("assistant", str(result.get("message", "")))
        if callback_url and task_id and not async_mode:
            status = result.get("status", "error")
            if status == "success":
                await send_callback(
                    callback_url=callback_url, task_id=task_id, subtask_id=subtask_id,
                    status="completed", result=result.get("message", "任务完成"), output_files=new_files,
                )
            elif status == "cancelled":
                await send_callback(callback_url=callback_url, task_id=task_id, subtask_id=subtask_id, status="cancelled", error="用户取消")
            else:
                await send_callback(
                    callback_url=callback_url, task_id=task_id, subtask_id=subtask_id,
                    status="failed", error=result.get("error", "未知错误"),
                )
            clear_cancelled_task(task_id)
        return result

    async def handle_heal(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Engineer 修复任务入口（由失败网关自动调用，Conductor 不主动调用修复）。"""
        from shared.selfheal import classifier, store, recovery
        from shared.selfheal import states as heal_states
        from shared.selfheal.constants import SELFHEAL_GUIDE, STATE_FOR_ERROR, ERROR_UNKNOWN, MAX_ATTEMPTS
        payload = payload if isinstance(payload, dict) else {}
        if str(payload.get("mode") or "").strip().lower() in ("plan_repair", "plan_patch"):
            return await self._repair_plan_graph(payload)
        repair_id = str(payload.get("repair_id") or f"repair_{uuid.uuid4().hex[:12]}")
        task_id = str(payload.get("task_id") or payload.get("context", {}).get("task_id") or f"heal_{repair_id}")
        source = str(payload.get("source_agent") or payload.get("context", {}).get("source_agent") or "")
        instruction = str(payload.get("instruction") or payload.get("context", {}).get("instruction") or f"修复 {source} 的任务失败")
        error_text = str(payload.get("error") or payload.get("context", {}).get("task_error") or "未知错误")
        attempt_no = int(payload.get("attempt_no") or payload.get("context", {}).get("attempt_no") or 1)
        payload_ctx = payload.get("context") if isinstance(payload.get("context"), dict) else {}
        ctx = dict(payload_ctx)
        ctx.update({
            "repair_id": repair_id,
            "task_id": task_id,
            "source_agent": source,
            "instruction": payload.get("instruction") or ctx.get("instruction") or instruction,
            "attempt_no": attempt_no,
            "max_attempts": int(payload.get("max_attempts", MAX_ATTEMPTS)),
            "error": error_text,
            "current_error": error_text,
            "error_history": list(payload.get("error_history") or []),
            "context": payload_ctx,
        })
        # 保留网关传入的原始工作上下文（工具输入输出等）
        if payload_ctx.get("instruction"):
            ctx["instruction"] = payload.get("instruction") or payload_ctx.get("instruction")
        if payload_ctx.get("user_id"):
            ctx["user_id"] = payload_ctx.get("user_id")
        if payload_ctx.get("source_agent"):
            source = payload_ctx.get("source_agent")
            ctx["source_agent"] = source

        # 如果该任务历史已存在（首次调用由网关创建 case），确保 case 可查
        try:
            store.ensure_selfheal_tables()
            if store.get_case(repair_id) is None:
                store.create_case(
                    repair_id, task_id, source, ctx.get("instruction", instruction),
                    error_text, ctx, error_type="", status="repairing", attempt_no=attempt_no,
                )
            else:
                store.update_case(repair_id, status="repairing", attempt_count=attempt_no, context=ctx)
        except Exception:
            pass

        # 第一轮：严格的确定性预匹配（命中则跳过 triage LLM）
        cls = classifier.classify_error(error_text, ctx.get("context") or ctx)
        ctx["classification"] = cls
        forced_state = None
        if cls.get("matched"):
            etype = cls["error_type"]
            ctx["error_type"] = etype
            forced_state = STATE_FOR_ERROR.get(etype)
        else:
            ctx["error_type"] = ERROR_UNKNOWN
        task = self._create_task_with_id(
            task_id, ctx.get("user_id") or "default", instruction,
            attempt_no=attempt_no, heal_context=ctx, skip_heal=True,
        )
        # 统一防线：Engineer 入口拦截/确定性自动处理（每个任务最多命中一次）
        try:
            from shared.evolution import guards
            guard_rule = guards.check_engineer_intake_guard(task, ctx, cls)
            if guard_rule:
                ga = guard_rule.get("action") or {}
                gat = str(guard_rule.get("action_type") or ga.get("type") or "")
                ctx["guard"] = {
                    "guard_id": int(guard_rule.get("id") or 0),
                    "action_type": gat,
                    "hint": ga.get("hint") or "",
                }
                if ga.get("forced_state") or gat == "engineer_auto_state":
                    gstate = ga.get("forced_state")
                    if gstate:
                        forced_state = str(gstate)
                        gcls = ga.get("classification") if isinstance(ga.get("classification"), dict) else {}
                        gcls.setdefault("matched", True)
                        gcls.setdefault("error_type", ctx.get("error_type") or ERROR_UNKNOWN)
                        gcls.setdefault("source", "guard")
                        ctx["classification"] = gcls
                        ctx["error_type"] = gcls.get("error_type") or ctx.get("error_type")
                        task._forced_state = forced_state
                        task._forced_data = {"classification": gcls, "guard": ctx["guard"]}
                elif ga.get("hint"):
                    try:
                        task.isolated_memory.append({
                            "role": "system",
                            "content": "【Engineer入口前置防线提示】" + str(ga.get("hint")),
                        })
                    except Exception:
                        pass
        except Exception:
            pass
        if forced_state:
            task._forced_state = forced_state
            fdata = dict(getattr(task, "_forced_data", None) or {})
            fdata.setdefault("classification", cls)
            task._forced_data = fdata
        try:
            self._current_heal_task = task
            try:
                recovery.save_task_checkpoint("engineer", task)
            except Exception:
                pass
            result = await self._execute_task(task_id)
        except Exception as e:
            # Engineer 自身错误：不再递归自愈；记录审计并返回彻底失败
            log(self.name, "ERROR", f"Engineer 自愈执行异常: {e}", error=True)
            self._record_task_error(task, "engineer_heal_exception", str(e))
            result = heal_states._final_result_failed(self, task, f"Engineer 自身执行异常: {e}", ctx.get("error_type") or ERROR_UNKNOWN)
        finally:
            self._current_heal_task = None
        if not isinstance(result, dict):
            result = heal_states._final_result_failed(self, task, "Engineer 未返回有效结果", ctx.get("error_type") or ERROR_UNKNOWN)
        if result.get("status") != "success" and not result.get("terminal_failed"):
            result = heal_states._final_result_failed(
                self, task, str(result.get("error") or result.get("message") or "修复失败"),
                ctx.get("error_type") or ERROR_UNKNOWN,
            )
        # 回填 case 上下文（错误来源经验已由状态处理器按来源+类型写入）
        try:
            store.update_case(
                repair_id,
                error_type=ctx.get("error_type") or ERROR_UNKNOWN,
                context=ctx,
                status="success" if result.get("status") == "success" else "terminal_failed",
                attempt_count=int(ctx.get("attempt_no", attempt_no) or attempt_no),
                final_error="" if result.get("status") == "success" else str(result.get("error", ""))[:4000],
                error_chain=ctx.get("error_history") or [],
            )
        except Exception:
            pass
        result["task_id"] = task_id
        result.setdefault("attempts_used", int(ctx.get("attempt_no", attempt_no) or attempt_no))
        return result

    async def resume_interrupted_tasks(self) -> int:
        """启动时读取断电/热补丁中断的 Engineer 任务并自动继续（从最后输出继续决策）。"""
        from shared.selfheal import recovery
        if str(os.getenv("SOLAR_DISABLE_RECOVERY", "0")).lower() in ("1", "true", "on", "yes"):
            return 0
        try:
            rows = recovery.list_resumable("engineer")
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
                task = Task(task_id=task_id, user_id=row.get("user_id") or "default", instruction=row.get("instruction") or "")
                task.status = TaskStatus.RUNNING
                task.isolated_memory = list(r.get("isolated_memory") or [])
                task.state_path = list(r.get("state_path") or [])
                task.iteration_count = int(row.get("iteration_count") or 0)
                task.level = int(row.get("level") or 1)
                task.attempt_no = int(row.get("attempt_no") or 1)
                task.subtask_id = row.get("subtask_id") or ""
                task.callback_url = row.get("callback_url") or None
                task.heal_context = extra.get("heal_context") if isinstance(extra, dict) else None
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
                with self._task_lock:
                    self._tasks[task_id] = task
                asyncio.create_task(self._resume_one(task_id))
                resumed += 1
            except Exception:
                continue
        return resumed

    async def _resume_one(self, task_id: str):
        try:
            result = await self._execute_task(task_id)
            task = self._get_task(task_id)
            if task is not None and getattr(task, "async_mode", False):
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

    async def repair_error(self, error_id: str) -> Dict[str, Any]:
        """自进化修复入口：供 /api/repair 与 Conductor 调用。"""
        from .repair import repair_error as _repair_error

        return await _repair_error(self, error_id)

    # ========== 原有方法 ==========

    def _process_input_files(self, input_files: List[str]) -> List[Path]:
        local_files = []
        if not input_files:
            return local_files

        for filename in input_files:
            dest = self.file_transfer.receive_file(
                source_agent="conductor",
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

    # ========== 兼容旧接口 ==========

    def get_status(self) -> Dict[str, Any]:
        tools_count = len(self.tools.list_tools()) if self.tools else 0
        return {
            "name": self.name,
            "display_name": self.display_name,
            "status": "active",
            "capabilities": ["error_diagnosis", "tool_generation", "code_repair"],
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

_engineer = None


def get_engineer() -> EngineerAgent:
    global _engineer
    if _engineer is None:
        _engineer = EngineerAgent()
    return _engineer
