"""Judge Agent：基于统一状态机运行评估，不进入 Conductor 任务体系。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml
from openai import OpenAI

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shared.config import get_mysql_config
from shared.judge import store, triggers
from shared.judge.states import ensure_judge_states


@dataclass
class JudgeTask:
    task_id: str
    trigger: Dict[str, Any]
    eval_no: int
    max_iterations: int = 12
    iteration_count: int = 0
    state_path: List[str] = field(default_factory=list)
    isolated_memory: List[Dict[str, Any]] = field(default_factory=list)
    eval_context: Dict[str, Any] = field(default_factory=dict)
    report_text: str = ""
    final_result: Any = None
    error: Optional[str] = None
    status: Any = "running"


class JudgeAgent:
    def __init__(self):
        self.name = "judge"
        self.display_name = "⚖️ Judge"
        self.mysql_config = get_mysql_config()
        store.ensure_judge_tables(self.mysql_config)
        ensure_judge_states(self.mysql_config)
        from shared.states import get_state_registry
        self.states = get_state_registry()
        self.states.init_mysql(self.mysql_config)
        self.states.load_states_for_agent(self.name)

        # 人设
        prompt_path = Path(__file__).parent / "memory" / "permanent.yaml"
        try:
            data = yaml.safe_load(prompt_path.read_text(encoding="utf-8"))
            self.permanent_prompt = "\n".join(str(data.get(k, "")) for k in ("identity", "speech_style", "duties") if data.get(k))
        except Exception:
            self.permanent_prompt = "你是 judge（评估者），SOLAR_MA 的风纪委员猫娘。向用户汇报时每句话句尾标点前加“的说”。"

        # LLM（复用 conductor llm 配置与 .env）
        try:
            from conductor.llm_config import get_llm_config
            self.llm_config = get_llm_config()
            self.client = OpenAI(**self.llm_config.get_openai_kwargs())
            self.model = self.llm_config.model
        except Exception as e:
            print(f"[judge] LLM 配置加载失败: {e}")
            self.llm_config = None
            self.client = None
            self.model = "offline"
        self._running = False
        self._worker_task = None
        self._current_task: Optional[JudgeTask] = None

    def parse_json_obj(self, text: str) -> Optional[Dict[str, Any]]:
        if not text:
            return None
        t = re.sub(r"```json\s*", "", str(text))
        t = re.sub(r"```\s*", "", t)
        try:
            obj = json.loads(t)
            return obj if isinstance(obj, dict) else None
        except Exception:
            pass
        s, e = t.find("{"), t.rfind("}") + 1
        if s >= 0 and e > s:
            try:
                obj = json.loads(t[s:e])
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None
        return None

    async def call_llm_text(self, system_prompt: str, user_prompt: str, max_tokens: int = 1800) -> str:
        if self.client is None:
            raise RuntimeError("Judge LLM 未初始化")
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
            usage = getattr(resp, "usage", None)
            inp = int(getattr(usage, "prompt_tokens", 0) or 0) if usage is not None else 0
            out = int(getattr(usage, "completion_tokens", 0) or 0) if usage is not None else 0
            return resp.choices[0].message.content or "", inp, out
        loop = asyncio.get_running_loop()
        content, inp, out = await loop.run_in_executor(None, _sync)
        task = self._current_task
        if task is not None:
            try:
                u = getattr(task, "llm_usage", None)
                if not isinstance(u, dict):
                    u = {"input_tokens": 0, "output_tokens": 0, "llm_calls": 0, "model": self.model}
                    task.llm_usage = u
                u["input_tokens"] = int(u.get("input_tokens", 0) or 0) + inp
                u["output_tokens"] = int(u.get("output_tokens", 0) or 0) + out
                u["llm_calls"] = int(u.get("llm_calls", 0) or 0) + 1
                u["model"] = self.model
                from shared.judge import store as _store
                _store.upsert_task_metrics("judge", f"judge_eval_{getattr(task, 'eval_no', 0)}", "", {
                    "input_tokens": u["input_tokens"], "output_tokens": u["output_tokens"],
                    "total_tokens": u["input_tokens"] + u["output_tokens"],
                    "duration_ms": int((datetime.now() - getattr(task, "started_at", datetime.now())).total_seconds() * 1000),
                    "iteration_count": getattr(task, "iteration_count", 0),
                    "tool_calls": 0, "error_count": 0, "llm_calls": u["llm_calls"],
                    "state_calls": getattr(task, "iteration_count", 0), "repair_count": 0,
                    "model": self.model, "status": "running",
                })
            except Exception:
                pass
        return content

    async def _run_state(self, task: JudgeTask, state_id: str) -> Optional[Dict[str, Any]]:
        info = self.states.get_state(state_id)
        if not info:
            raise RuntimeError(f"Judge 状态未注册: {state_id}")
        try:
            self.states.update_state_execution(state_id, self.name)
        except Exception:
            pass
        task.state_path.append(state_id)
        try:
            from shared.evolution import state_stats
            state_stats.record_state_selected(self.name, state_id)
        except Exception:
            pass
        try:
            result = await info.handler(self, task, {})
            try:
                from shared.evolution import state_stats
                failed = isinstance(result, dict) and str(result.get("status") or "") == "failed"
                state_stats.record_state_outcome(self.name, state_id, not failed)
            except Exception:
                pass
            return result
        except Exception:
            try:
                from shared.evolution import state_stats
                state_stats.record_state_outcome(self.name, state_id, False)
            except Exception:
                pass
            raise

    async def run_evaluation(self, trigger: Dict[str, Any]) -> Dict[str, Any]:
        """执行一次完整评估（由触发队列/手动接口调用）。"""
        trigger = trigger if isinstance(trigger, dict) else {}
        trigger.setdefault("payload", {})
        eval_no = store.create_evaluation_placeholder(trigger, mysql_config=self.mysql_config)
        task = JudgeTask(
            task_id=f"judge_eval_{eval_no}_{uuid.uuid4().hex[:6]}",
            trigger=trigger, eval_no=eval_no,
        )
        task.started_at = datetime.now()
        task.llm_usage = {"input_tokens": 0, "output_tokens": 0, "llm_calls": 0, "model": self.model}
        try:
            from shared.evolution import state_stats
            state_stats.record_state_selected("judge", f"evaluation:{trigger.get('trigger_type', '')}")
        except Exception:
            pass
        self._current_task = task
        state_order = ["judge_collect", "judge_assess", "judge_inspect", "judge_decide", "judge_apply", "judge_record", "judge_report"]
        try:
            for state_id in state_order:
                task.iteration_count += 1
                if task.iteration_count > task.max_iterations:
                    raise RuntimeError("Judge 状态迭代超限")
                result = await self._run_state(task, state_id)
                if isinstance(result, dict):
                    task.final_result = result
                    return result
            result = {"status": "success", "eval_no": eval_no, "report_text": task.report_text, "trigger_type": trigger.get("trigger_type", "")}
            task.final_result = result
            return result
        except Exception as e:
            err = f"Judge 评估执行失败: {type(e).__name__}: {e}"
            print(f"[judge] {err}")
            try:
                store.update_evaluation(eval_no, status="failed", report_text=err)
            except Exception:
                pass
            try:
                if trigger.get("id"):
                    store.finish_trigger(int(trigger["id"]), "failed", eval_no)
            except Exception:
                pass
            try:
                triggers.finish_agent_eval_health(trigger, eval_no)
            except Exception:
                pass
            return {"status": "failed", "eval_no": eval_no, "error": err}
        finally:
            self._current_task = None

    def _schedule_judge_restart(self):
        if str(os.getenv("SOLAR_JUDGE_AUTO_RESTART", "1")).lower() in ("0", "false", "off", "no"):
            return
        script = ROOT / "shared" / "judge" / "restart_judge.py"
        if not script.exists():
            return
        try:
            flags = 0
            if os.name == "nt":
                flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            subprocess.Popen([sys.executable, str(script)], cwd=str(ROOT), creationflags=flags)
        except Exception as e:
            print(f"[judge] 调度自重启失败: {e}")

    async def monitor_loop(self) -> None:
        """后台触发监控循环：空闲时检查待重启标记与触发队列，单飞执行评估。"""
        self._running = True
        poll = float(os.getenv("JUDGE_POLL_INTERVAL", "2"))
        while self._running:
            try:
                # 先消费一次性重启标记；消费记录按 patch_id 持久化，同标记不会二次触发
                marker = store.claim_judge_restart_marker(self.mysql_config)
                if marker:
                    print(f"[judge] 检测到待重启标记 patch_id={marker.get('patch_id')}，安排空闲自重启")
                    self._schedule_judge_restart()
                trigger = store.claim_next_trigger(self.mysql_config)
                if trigger:
                    await self.run_evaluation(trigger)
                    continue
            except Exception as e:
                print(f"[judge] 监控循环异常: {type(e).__name__}: {e}")
            await asyncio.sleep(poll)

    def start_worker(self):
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self.monitor_loop())

    async def stop_worker(self):
        self._running = False
        if self._worker_task:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except Exception:
                pass

    def get_status(self) -> Dict[str, Any]:
        return {
            "status": "active",
            "agent": "judge",
            "current_eval": self._current_task.eval_no if self._current_task else None,
            "pending_triggers": store.count_pending_triggers(self.mysql_config),
            "llm_model": self.model,
        }


_judge = None


def get_judge() -> JudgeAgent:
    global _judge
    if _judge is None:
        _judge = JudgeAgent()
    return _judge
