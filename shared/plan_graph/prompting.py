"""Planner prompts and LLM plan generation for the two-level plan graph.

Conductor planner: only knows sub-agent capabilities (sub-agent granularity).
Local planner: each execution agent plans its own tool sequence (tool granularity).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
from typing import Any, Dict, List, Optional

from .models import PlanGraph, PlanValidationError
from . import templates as plan_templates


def plan_graph_enabled(agent_name: str = "") -> bool:
    """Plan graph is the mainline runtime; legacy state machine is opt-in."""
    raw_env = os.getenv("SOLAR_PLAN_GRAPH_ENABLED")
    if raw_env is None or str(raw_env).strip() == "":
        if str(os.getenv("SOLAR_LEGACY_STATE_MACHINE", "0")).strip().lower() in ("1", "true", "on", "yes"):
            return False
        raw = "1"
    else:
        raw = str(raw_env).strip().lower()
    if raw in ("1", "true", "on", "yes"):
        return True
    enabled_agents = str(os.getenv("SOLAR_PLAN_GRAPH_AGENTS", "")).strip().lower()
    if enabled_agents:
        names = {x.strip() for x in enabled_agents.split(",") if x.strip()}
        return bool(agent_name and agent_name in names)
    if raw in ("0", "false", "off", "no"):
        return False
    return False


def _clip(text: Any, limit: int) -> str:
    s = str(text or "")
    return s if len(s) <= limit else s[:limit] + "...(截断)"


def compact_memory_hints(task: Any, max_chars: int = 3200) -> str:
    """Extract experience/useful-hint/guard/chain blocks injected into task memory."""
    mem = list(getattr(task, "isolated_memory", None) or [])
    picked: List[str] = []
    keywords = ("历史经验", "useful_hint", "反面提示", "教训", "防线", "任务链", "usage_hint", "经验参考")
    for msg in mem:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "")
        content = str(msg.get("content") or "")
        if role == "system" and any(k in content for k in keywords):
            picked.append(content)
    if not picked:
        # Keep last system hints (exclude huge permanent prompt if possible)
        system_msgs = [str(m.get("content") or "") for m in mem if isinstance(m, dict) and m.get("role") == "system"]
        picked = system_msgs[-2:]
    text = "\n\n".join(picked)
    return _clip(text, max_chars)


def tool_specs_text(agent: Any, max_chars: int = 4200, max_tools: int = 45) -> str:
    tools_obj = getattr(agent, "tools", None)
    name = str(getattr(agent, "name", "") or "")
    try:
        tools = tools_obj.get_agent_tools(name) if tools_obj and hasattr(tools_obj, "get_agent_tools") else []
    except Exception:
        tools = []
    if not tools:
        try:
            summary = tools_obj.get_tools_summary(name) if tools_obj and hasattr(tools_obj, "get_tools_summary") else ""
            return _clip(summary, max_chars)
        except Exception:
            return ""
    lines: List[str] = []
    for t in tools[:max_tools]:
        if getattr(t, "is_available", True) is False:
            continue
        params = (getattr(t, "parameters", None) or {}).get("properties", {}) or {}
        required = set((getattr(t, "parameters", None) or {}).get("required", []) or [])
        p_parts = []
        for k, v in params.items():
            if not isinstance(v, dict):
                v = {}
            typ = v.get("type", "any")
            star = "*" if k in required else ""
            p_parts.append(f"{k}{star}:{typ}")
        flags = []
        if getattr(t, "is_async", False):
            flags.append("async")
        extra = " ".join(flags)
        desc = _clip(getattr(t, "description", "") or "", 180)
        lines.append(f"- {getattr(t, 'name', '')}({', '.join(p_parts)}){(' [' + extra + ']') if extra else ''}: {desc}")
    return _clip("\n".join(lines), max_chars)


def subagent_specs_text(conductor: Any, max_chars: int = 2600) -> str:
    try:
        txt = conductor.registry.get_subagent_prompt_summary()
        # judge is background evaluator; remove from callable planner targets
        lines = [ln for ln in str(txt or "").splitlines() if not ln.strip().startswith("- judge")]
        return _clip("\n".join(lines), max_chars)
    except Exception:
        return ""


def templates_text(agent_name: str, instruction: str, max_chars: int = 2200) -> str:
    try:
        rows = plan_templates.retrieve_plan_templates(agent_name, instruction, limit=2)
    except Exception:
        rows = []
    if not rows:
        return ""
    lines = ["【可参考的成功链路模板（仅作计划参考，按当前任务重新绑定参数/校验前置条件）】"]
    used = 0
    for r in rows:
        try:
            raw = json.dumps(r.get("plan") or {}, ensure_ascii=False, default=str)
        except Exception:
            raw = str(r.get("plan"))
        piece = f"- 模板{r.get('id')}（相似度 {r.get('score')}）：{raw}"
        if used + len(piece) > max_chars:
            piece = piece[:max(80, max_chars - used)]
        lines.append(piece)
        used += len(piece)
        if used >= max_chars:
            break
    return "\n".join(lines)


CONDUCTOR_SYSTEM = """你是 SOLAR 的 Conductor 全局规划器。
你只了解子 Agent 的职责与能力边界，不规划子 Agent 内部的具体工具调用；每个子 Agent 会在收到任务后自行生成工具级本地计划。

只输出严格 JSON 对象（不要 markdown，不要解释），格式：
{
  "description": "计划说明",
  "nodes": [
    {"id":"n1","type":"subagent","agent":"creator","instruction":"...", "depends_on":[], "resources":[]},
    {"id":"n2","type":"subagent","agent":"creator","instruction":"...", "depends_on":["n1"]},
    {"id":"n3","type":"merge","operation":"collect","depends_on":["n1","n2"]},
    {"id":"n4","type":"llm","instruction":"综合上游结果...", "depends_on":["n3"]},
    {"id":"n5","type":"rule","operation":"final","depends_on":["n4"]}
  ],
  "final_node": "n5"
}

规则：
1. 节点类型：subagent / llm / rule / merge。只能使用给定子 Agent。
2. 能确定的数据汇总/等待/取结果用 rule 或 merge（operation 可为 collect / all_success / any_success / concat / compare / text / final）；需要语义判断、生成内容、合并决策时才用 llm 节点。
3. 只有互不依赖且不冲突的节点才可以并行（depends_on 为空或指向已完成的共同前置）；共享写资源时声明 resources（如 "workspace"）或改为串行依赖。
4. 依赖失败的节点默认不会执行；如果合并节点需要在某个分支失败后仍运行并做决策，设置 "run_on_failure": true（llm/merge 节点）。
5. 必须有一个 final_node，且所有结果最终能汇入 final_node。
6. 不要规划子 Agent 内部工具，不要在 subagent instruction 里假设子 Agent 的内部步骤。
7. 不要新增计划图之外的机制；只输出计划。"""


LOCAL_SYSTEM = """你是 {agent} 的本地工具规划器。
你只负责把当前子任务规划成本 Agent 自己的工具级计划图；你不能调用其他子 Agent，也不能修改父计划。

只输出严格 JSON 对象（不要 markdown，不要解释），格式：
{
  "description": "计划说明",
  "nodes": [
    {"id":"n1","type":"tool","tool":"工具名","args":{...}, "depends_on":[], "resources":[]},
    {"id":"n2","type":"llm","instruction":"基于上游结果做...", "depends_on":["n1"]},
    {"id":"n3","type":"llm","instruction":"按任务要求生成最终回复文本", "depends_on":["n2"]},
    {"id":"n4","type":"rule","operation":"final","depends_on":["n3"]}
  ],
  "final_node": "n4"
}

规则：
1. 节点类型：tool / llm / rule / merge。tool 只能使用【可用工具】中的工具名和参数。
2. tool 的 args 写静态字面量；引用上游节点输出用 {"$ref":"n1"}（可加 "path"）；不确定的参数不要编造，让前置工具先产出或安排 llm 节点生成参数。
   每个 tool 节点必须提供该工具 schema 要求的全部参数（例如 write_file 必须同时有 path 和 content）；参数缺失属于计划错误。
3. 能确定地取结果/比较/汇总用 rule 或 merge（operation: collect / all_success / any_success / concat / compare / compare_numbers / text / final）；需要语义分析或内容生成才用 llm 节点。
   compare / compare_numbers 需要至少两个值：直接连接两个上游节点到 depends_on，或在 args 里写 {"a": ..., "b": ...} 或 {"values": [...]}。
4. 只有互不依赖且不冲突的工具节点才可并行；若任务说明多个工具调用彼此独立，请让它们 depends_on=[] 并行执行，不要额外加串行依赖。写操作/共享文件/外部副作用必须声明 resources（例如 "workspace_file:out.txt"、"workspace" 或 "external:工具名"），依赖同一资源的节点也可用 depends_on 串行化。
5. 依赖默认只在前置成功时执行；如果合并节点需要在前置失败后运行并判断，设置 "run_on_failure": true。
6. 必须指定 final_node，且所有需要的输出汇入 final_node。final_node 必须产出面向用户的最终回复文本：
   如果任务要求回复特定确认词/格式（如 DONE:...、RESULT:...、PAR:...、CHECKSUM:...），必须在 final_node 的最终输出中包含它；
   不要直接把 write_file 等工具的 "OK: wrote ..." 返回值当作最终回答，可在其后接一个 llm 节点生成要求文本，或使用 text 节点。
   llm 节点必须在 depends_on 中列出它需要读取的所有上游节点；例如最终回复既要摘要又要写入结果时，同时依赖摘要节点与写入节点，
   否则该 llm 节点只能看到被依赖节点的输出。
7. 参考 useful_hint / 正面经验 / 反面提示与成功链路模板；只选最少必要步骤，不要为每一步都安排 llm 节点。
8. 需要等待异步工具时，优先规划后续查询/等待节点或依赖；不要凭空编造尚未返回的结果。
9. 如果任务必须使用某个当前【可用工具】列表里不存在的具名工具（例如要求调用 file_checksum 但工具列表没有），不要用 llm 节点伪造结果，直接输出 {"fallback_legacy": true, "reason": "缺少工具: ..."}，让系统走旧状态机/Engineer 能力补齐流程。"""


def build_conductor_plan_prompt(agent: Any, task: Any) -> tuple[str, str]:
    subagents = subagent_specs_text(agent)
    hints = compact_memory_hints(task)
    tpl = templates_text("conductor", str(getattr(task, "instruction", "")))
    user = f"""【用户任务】
{getattr(task, 'instruction', '')}

【可调度子 Agent（只了解其职责边界）】
{subagents}

【已有参考：useful_hint / 任务链 / 防线提示（仅作参考）】
{hints}

{tpl}

请输出严格 JSON 计划图。"""
    return CONDUCTOR_SYSTEM, user


def build_local_plan_prompt(agent: Any, task: Any) -> tuple[str, str]:
    name = str(getattr(agent, "name", "agent"))
    tools = tool_specs_text(agent)
    hints = compact_memory_hints(task)
    tpl = templates_text(name, str(getattr(task, "instruction", "")))
    inputs = list(getattr(task, "input_files", None) or [])
    user = f"""【当前子任务】
{getattr(task, 'instruction', '')}
{('【输入文件】' + json.dumps(inputs, ensure_ascii=False)) if inputs else ''}

【可用工具（名称、参数、说明）】
{tools or '（无可用工具）'}

【useful_hint / 正面经验 / 反面提示 / 防线】
{hints}

{tpl}

请输出严格 JSON 计划图。"""
    return LOCAL_SYSTEM.replace("{agent}", name), user


async def _call_planner_json(agent: Any, task: Any, system_prompt: str,
                             user_prompt: str) -> Optional[Dict[str, Any]]:
    client = getattr(agent, "client", None)
    model = getattr(agent, "model", None)
    if client is None or not model:
        return None
    try:
        from shared.llm_json import call_json_with_retries
    except Exception:
        return None
    agent_name = str(getattr(agent, "name", "agent"))

    async def call_fn(sys_p: str, usr_p: str, tokens: int) -> Dict[str, Any]:
        def _sync_call():
            resp = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": sys_p},
                    {"role": "user", "content": usr_p},
                ],
                temperature=0.2,
                max_tokens=tokens,
            )
            try:
                from shared.judge.metrics import accumulate_usage
                accumulate_usage(task, resp, agent_name=agent_name, model=model)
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

        with concurrent.futures.ThreadPoolExecutor() as executor:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(executor, _sync_call)

    try:
        decision, meta = await call_json_with_retries(
            call_fn, system_prompt, user_prompt,
            agent_name=agent_name, max_attempts=2, max_tokens=4096,
            normalize=False,
            log_fn=lambda msg: None,
        )
        return decision if isinstance(decision, dict) else None
    except Exception:
        return None


def _decorate_plan(raw: Dict[str, Any], *, agent_name: str, task: Any,
                   mode: str) -> PlanGraph:
    if not isinstance(raw, dict):
        raise PlanValidationError("planner result is not an object")
    data = dict(raw)
    # Accept planner wrapping under "plan"
    if "nodes" not in data and isinstance(data.get("plan"), dict):
        data = dict(data["plan"])
    data.setdefault("agent_name", agent_name)
    task_id = str(getattr(task, "task_id", "") or "")
    root_id = str(getattr(task, "root_task_id", "") or task_id)
    data.setdefault("task_id", task_id)
    data.setdefault("root_task_id", root_id)
    data.setdefault("parent_task_id", str(getattr(task, "parent_task_id", "") or ""))
    data.setdefault("mode", mode)
    # Normalize common planner key aliases
    nodes = data.get("nodes") or data.get("steps") or []
    if isinstance(nodes, list):
        norm_nodes = []
        for n in nodes:
            if not isinstance(n, dict):
                continue
            n = dict(n)
            if "deps" in n and "depends_on" not in n:
                n["depends_on"] = n.get("deps")
            if "tool_name" in n and "tool" not in n:
                n["tool"] = n.get("tool_name")
            if "prompt" in n and "instruction" not in n:
                n["instruction"] = n.get("prompt")
            norm_nodes.append(n)
        data["nodes"] = norm_nodes
    plan = PlanGraph.from_dict(data)
    return plan


async def generate_conductor_plan(agent: Any, task: Any) -> Optional[PlanGraph]:
    if not plan_graph_enabled(getattr(agent, "name", "conductor")):
        return None
    system_prompt, user_prompt = build_conductor_plan_prompt(agent, task)
    raw = await _call_planner_json(agent, task, system_prompt, user_prompt)
    if not raw:
        return None
    if raw.get("fallback_legacy") or str(raw.get("action") or "").lower() == "fallback_legacy":
        return None
    try:
        plan = _decorate_plan(raw, agent_name="conductor", task=task, mode="conductor")
        # Conductor-level guardrails: only subagent/llm/rule/merge and allowed agents.
        allowed_agents = set()
        try:
            from shared.agent_catalog import list_agents
            for a in list_agents():
                if a.get("kind") in ("functional", "support") and a.get("name") not in ("conductor", "judge"):
                    allowed_agents.add(str(a.get("name")))
        except Exception:
            allowed_agents = {"creator", "scavenger", "analyst", "engineer"}
        for n in plan.nodes:
            if n.type == "tool":
                raise PlanValidationError("Conductor plan cannot contain tool nodes")
            if n.type == "subagent":
                if n.agent not in allowed_agents:
                    raise PlanValidationError(f"unknown subagent: {n.agent}")
        return plan
    except Exception:
        return None


async def generate_local_plan(agent: Any, task: Any) -> Optional[PlanGraph]:
    name = str(getattr(agent, "name", "agent"))
    if not plan_graph_enabled(name):
        return None
    if name == "engineer" and (
        getattr(task, "heal_context", None)
        or getattr(task, "skip_heal", False)
        or getattr(task, "_forced_state", None)
    ):
        # Engineer repair tasks retain their dedicated self-heal state machine.
        return None
    system_prompt, user_prompt = build_local_plan_prompt(agent, task)
    raw = await _call_planner_json(agent, task, system_prompt, user_prompt)
    if not raw:
        return None
    if raw.get("fallback_legacy") or str(raw.get("action") or "").lower() == "fallback_legacy":
        return None
    try:
        plan = _decorate_plan(raw, agent_name=name, task=task, mode="local")
        tools = set()
        try:
            tools = set(agent.tools.list_tools(name))
        except Exception:
            tools = set()
        for n in plan.nodes:
            if n.type == "subagent":
                raise PlanValidationError("local plan cannot call other agents")
            if n.type == "tool" and tools and n.tool not in tools:
                raise PlanValidationError(f"unknown tool: {n.tool}")
        return plan
    except Exception:
        return None
