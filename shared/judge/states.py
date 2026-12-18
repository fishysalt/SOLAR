"""Judge 状态处理器（精简状态机）。"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, List, Optional

from . import store, inspection, capabilities, triggers
from .style import enforce_de_style


VALID_TARGETS = ["scores", "efficiency", "engineer_errors", "mcp", "tools", "states", "architecture", "memory"]


def _persona(agent) -> str:
    return getattr(agent, "permanent_prompt", "") or (
        "你是 judge（评估者），SOLAR_MA 的风纪委员猫娘，严肃认真。"
        "向用户汇报时每句话句尾在标点前加“的说”；内部 JSON 不带口癖。"
    )


async def _llm_json(agent, system_prompt: str, user_prompt: str) -> Dict[str, Any]:
    from shared.llm_json import call_json_with_retries
    async def call_fn(sys_p: str, usr_p: str, tokens: int):
        return await agent.call_llm_text(sys_p, usr_p, max_tokens=tokens)
    try:
        obj, _meta = await call_json_with_retries(
            call_fn, system_prompt, user_prompt,
            agent_name="judge", max_attempts=3, max_tokens=3000, normalize=False,
            log_fn=lambda msg: print(msg),
        )
        return obj or {}
    except Exception as e:
        print(f"[judge] LLM 调用失败: {e}")
        return {}


async def handle_collect(agent, task, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    trigger = getattr(task, "trigger", {}) or {}
    ctx = inspection.collect_eval_context(trigger)
    try:
        from shared.evolution import guards, state_stats
        ctx["guard_proposals"] = guards.prepare_guard_review(eval_no=getattr(task, "eval_no", 0))
        ctx["state_stats"] = state_stats.get_state_stats(limit=40)
        ctx["repair_stats"] = state_stats.get_repair_stats()
    except Exception as e:
        ctx.setdefault("guard_proposals", [])
        print(f"[judge] 进化统计/防线评审准备失败: {e}")
    task.eval_context = ctx
    try:
        store.update_evaluation(
            task.eval_no,
            window=ctx.get("window", {}),
            metrics={
                "score_overview": ctx.get("score_overview", {}),
                "efficiency_overview": ctx.get("efficiency_overview", {}),
                "scoring_errors": ctx.get("scoring_errors", []),
                "state_stats": ctx.get("state_stats", []),
                "repair_stats": ctx.get("repair_stats", []),
                "guard_proposals": ctx.get("guard_proposals", []),
            },
        )
    except Exception:
        pass
    return None


async def handle_assess(agent, task, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    ctx = task.eval_context
    compact = {
        "trigger": ctx.get("trigger"),
        "previous_evaluation": ctx.get("previous_evaluation"),
        "optimization_history": ctx.get("optimization_history"),
        "score_overview": ctx.get("score_overview"),
        "efficiency_overview": ctx.get("efficiency_overview"),
        "scoring_errors": ctx.get("scoring_errors"),
        "window": ctx.get("window"),
        "engineer_errors": ctx.get("engineer_errors"),
        "guard_proposals": ctx.get("guard_proposals") or [],
        "state_stats": ctx.get("state_stats") or [],
        "repair_stats": ctx.get("repair_stats") or [],
        "created_agent": ctx.get("created_agent"),
    }
    proposals = ctx.get("guard_proposals") or []
    guard_note = ""
    if proposals:
        guard_note = (
            "\n当前存在非当勤防线分数超过现任/空缺槽位的门控提案（guard_proposals）："
            "只有这些提案才允许在 decide 中返回 guard_replace（decision=replace/keep），"
            "需结合近期任务判断是否值得更换；没有提案时不要提出防线动作。"
        )
    system = _persona(agent) + (
        "\n你是评估者，需要先基于评分趋势、效率指标、错误自愈情况及历史评估做初判，"
        "决定下一步要深入检查哪些对象；不要一次性读取全部记忆。只返回严格 JSON："
        '{"assessment":"总体判断（简洁）","findings":["发现"],'
        '"inspected_targets":["scores","efficiency","engineer_errors","mcp","tools","states","architecture","memory"],'
        '"need_change":true/false}。inspected_targets 只能从列表中选择 1~4 个；'
        "若涉及子 Agent RAG 冗余/效率问题可加入 memory；若涉及工具选择/描述可加入 tools/mcp。"
    ) + guard_note
    user = json.dumps(compact, ensure_ascii=False, default=str)[:18000]
    result = await _llm_json(agent, system, user)
    trig_type = (ctx.get("trigger") or {}).get("type")
    default_targets = ["states", "tools", "mcp", "memory"] if trig_type == "agent_created" else ["scores", "efficiency", "engineer_errors"]
    targets = result.get("inspected_targets")
    if not isinstance(targets, list):
        targets = default_targets
    targets = [t for t in targets if t in VALID_TARGETS][:4] or default_targets
    assessment = {
        "assessment": str(result.get("assessment") or "基于当前指标进行常规检查"),
        "findings": result.get("findings") if isinstance(result.get("findings"), list) else [],
        "inspected_targets": targets,
        "need_change": bool(result.get("need_change", False)) if result else False,
    }
    ctx["assessment"] = assessment
    try:
        store.update_evaluation(task.eval_no, findings=assessment.get("findings") or [])
    except Exception:
        pass
    return None


async def handle_inspect(agent, task, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    ctx = task.eval_context
    targets = (ctx.get("assessment") or {}).get("inspected_targets") or ["scores", "efficiency", "engineer_errors"]
    inspected = inspection.inspect_targets(targets, ctx, task.trigger)
    ctx["inspected"] = inspected
    try:
        store.update_evaluation(task.eval_no, inspected=inspected)
    except Exception:
        pass
    return None


async def handle_decide(agent, task, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    ctx = task.eval_context
    compact = {
        "trigger": ctx.get("trigger"),
        "assessment": ctx.get("assessment"),
        "previous_evaluation": ctx.get("previous_evaluation"),
        "optimization_history": ctx.get("optimization_history"),
        "engineer_errors": ctx.get("engineer_errors"),
        "inspected": ctx.get("inspected"),
        "score_overview": ctx.get("score_overview"),
        "efficiency_overview": ctx.get("efficiency_overview"),
        "guard_proposals": ctx.get("guard_proposals") or [],
        "state_stats": ctx.get("state_stats") or [],
        "repair_stats": ctx.get("repair_stats") or [],
        "created_agent": ctx.get("created_agent"),
    }
    proposals = ctx.get("guard_proposals") or []
    guard_note = ""
    if proposals:
        guard_note = (
            "\n8) guard_replace/guard_keep: 仅当 guard_proposals 非空且候选分数超过现任时，"
            "综合分析该 Agent/状态近期任务后决定是否更换防线。格式 "
            '{"action":"guard_replace","proposal_id":"...","candidate_id":123,"incumbent_id":45,'
            '"decision":"replace|keep|retire","reason":"..."}。'
            "若判断不应更换请用 decision=keep。"
        )
    system = _persona(agent) + (
        "\n根据已检查的证据判断是否需要优化，并给出最小、可验证、可回滚的动作列表。"
        "只返回严格 JSON：{\"findings\":[\"最终发现\"],\"report_summary\":\"给用户的摘要，不要加口癖\","
        "\"actions\":[...] }。actions 可为空数组；可选动作：\n"
        "1) rag_compress: 仅当 RAG 记录冗长且可压缩，并且严格确认不丢失有效信息时使用。"
        "格式 {\"action\":\"rag_compress\",\"agent\":\"creator\",\"entries\":[{\"id\":123,\"instruction\":\"压缩后指令\","
        "\"events\":[{\"tool\":\"工具名\",\"summary\":\"保留要点的压缩结果\"}]}],\"preserved_facts\":[\"必须保留的事实字符串\"],"
        "\"reason\":\"原因\"}。注意：必须保留原记录中出现的所有工具名、错误信息片段与 preserved_facts；"
        "同一 Agent+类别近期已优化过不要重复压缩。\n"
        "2) tool_meta_patch: {\"action\":\"tool_meta_patch\",\"agent\":\"...\",\"tool_name\":\"...\",\"description\":\"...\","
        "\"parameters\":{...可选完整 schema},\"reason\":\"...\"}\n"
        "3) generate_local_tool: {\"action\":\"generate_local_tool\",\"target_agent\":\"creator\","
        "\"tool_plan\":{\"name\":\"...\",\"description\":\"...\",\"parameters\":{...},\"code\":\"def run(**kwargs):...\",\"test_args\":{...}}}\n"
        "4) reuse_existing_tool: {\"action\":\"reuse_existing_tool\",\"target_agent\":\"...\",\"tool_name\":\"...\"}\n"
        "5) code_patch: {\"action\":\"code_patch\",\"edits\":[{\"path\":\"...\",\"old_text\":\"...\",\"new_text\":\"...\"}],"
        "\"test_command\":[\"python\",\"-m\",\"unittest\",\"discover\",\"-s\",\"tests\",\"-p\",\"test_*.py\"]|null}\n"
        "6) state_meta_patch: {\"action\":\"state_meta_patch\",\"agent_name\":\"...\",\"state_id\":\"...\",\"description\":\"...\"}\n"
        "7) rag_maintenance: {\"action\":\"rag_maintenance\",\"agent\":\"creator\",\"category\":\"video_generate\"}"
        "（可选；20 任务巡检会自动执行 RAG 治理）\n"
        + guard_note +
        "最多 5 个动作；不要修改其他 Agent 的经验之外的无关内容；不需要改动时 actions 为空。"
    )
    user = json.dumps(compact, ensure_ascii=False, default=str)[:20000]
    result = await _llm_json(agent, system, user)
    actions = result.get("actions") if isinstance(result.get("actions"), list) else []
    actions = actions[:5]
    allowed = {"rag_compress", "tool_meta_patch", "generate_local_tool", "reuse_existing_tool",
               "code_patch", "state_meta_patch", "rag_maintenance", "guard_replace", "guard_keep"}
    clean_actions = []
    for a in actions:
        if not isinstance(a, dict):
            continue
        t = a.get("action") or a.get("type")
        if t in allowed:
            if t == "guard_replace":
                valid_p = {p.get("proposal_id") for p in proposals} | {p.get("candidate_id") for p in proposals}
                if a.get("proposal_id") not in valid_p and a.get("candidate_id") not in valid_p:
                    continue
            clean_actions.append(a)
    findings = result.get("findings") if isinstance(result.get("findings"), list) else (ctx.get("assessment") or {}).get("findings", [])
    summary = str(result.get("report_summary") or result.get("diagnosis") or "").strip()
    if not summary:
        if clean_actions:
            summary = f"本次评估发现 {len(findings)} 项问题，已尝试执行 {len(clean_actions)} 项优化。"
        else:
            summary = f"本次评估未发现需要修改的明显问题，系统运行基本正常。"
    ctx["actions"] = clean_actions
    ctx["final_findings"] = findings
    ctx["report_summary"] = summary
    try:
        store.update_evaluation(task.eval_no, findings=findings)
    except Exception:
        pass
    return None


async def handle_apply(agent, task, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    ctx = task.eval_context
    actions = ctx.get("actions") or []
    results = []
    for action in actions:
        try:
            res = capabilities.apply_judge_action(
                action, eval_no=task.eval_no, task_id=str(getattr(task, "eval_task_id", task.task_id)),
            )
        except Exception as e:
            res = {"ok": False, "action_type": action.get("action") if isinstance(action, dict) else "unknown",
                   "error": f"{type(e).__name__}: {e}"}
        results.append(res)
    # 每 20 个 Conductor 主任务巡检：自动执行 RAG 合并/吸收权重/usage_hint/冷处理/配额维护
    try:
        trigger = getattr(task, "trigger", {}) or {}
        if trigger.get("trigger_type") == "auto_inspection":
            from shared.evolution import rag_lifecycle
            maint = rag_lifecycle.maintain_all_rag(eval_no=task.eval_no)
            for m in maint:
                if m.get("changed"):
                    results.append(m)
    except Exception as e:
        results.append({"ok": False, "action_type": "rag_maintenance", "error": str(e)})
    # 每次巡检也自动优化 Creator 的 wait 状态：根据最近 Wan26 视频生成总用时更新等待估计
    try:
        trigger = getattr(task, "trigger", {}) or {}
        if trigger.get("trigger_type") == "auto_inspection":
            from shared.evolution import wait_estimates
            wres = wait_estimates.refresh_creator_wait_state(
                task.eval_no, mysql_config=getattr(agent, "mysql_config", None)
            )
            if wres.get("changed") or not wres.get("ok"):
                results.append(wres)
    except Exception as e:
        results.append({"ok": False, "action_type": "wait_estimate_patch", "error": str(e)})
    ctx["action_results"] = results
    try:
        store.update_evaluation(task.eval_no, actions={"requested": actions, "results": results})
    except Exception:
        pass
    return None


async def handle_record(agent, task, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    ctx = task.eval_context
    results = ctx.get("action_results") or []
    opt_parts = []
    verification = []
    for r in results:
        if not isinstance(r, dict):
            continue
        at = r.get("action_type") or ""
        if at and at != "none":
            status = r.get("status") or ("成功" if r.get("ok") else "失败")
            opt_parts.append(f"{at}:{status}")
            if r.get("error"):
                opt_parts.append(f"原因={str(r.get('error'))[:120]}")
        verification.append({
            "action_type": at, "ok": bool(r.get("ok")), "target_key": r.get("target_key"),
            "verification": r.get("verification"), "error": r.get("error"),
            "optimization_id": r.get("optimization_id"),
        })
    summary = str(ctx.get("report_summary") or "").strip()
    if opt_parts:
        summary += " 优化结果：" + "；".join(opt_parts) + "。"
    elif not results:
        summary += " 本次未执行系统修改。"
    report_text = enforce_de_style(summary)
    judge_usage = getattr(task, "llm_usage", None) or {}
    try:
        store.update_evaluation(
            task.eval_no,
            findings=ctx.get("final_findings") or (ctx.get("assessment") or {}).get("findings") or [],
            inspection=ctx.get("inspected"),
            actions={"requested": ctx.get("actions") or [], "results": results},
            verification=verification,
            optimization_summary="；".join(opt_parts) or "无优化动作",
            report_text=report_text,
            status="completed",
            metrics={
                "score_overview": ctx.get("score_overview", {}),
                "efficiency_overview": ctx.get("efficiency_overview", {}),
                "scoring_errors": ctx.get("scoring_errors", []),
                "state_stats": ctx.get("state_stats", []),
                "repair_stats": ctx.get("repair_stats", []),
                "judge_llm_usage": judge_usage,
            },
        )
    except Exception as e:
        print(f"[judge] 写入评估记录失败: {e}")
    # Judge 自身 LLM 指标也按任务 ID 落库，便于后续分析与展示
    try:
        started = getattr(task, "started_at", None)
        duration_ms = 0
        if hasattr(started, "total_seconds"):
            pass
        from datetime import datetime as _dt
        if isinstance(started, _dt):
            duration_ms = max(0, int((_dt.now() - started).total_seconds() * 1000))
        store.upsert_task_metrics("judge", f"judge_eval_{task.eval_no}", "", {
            "input_tokens": int(judge_usage.get("input_tokens", 0) or 0),
            "output_tokens": int(judge_usage.get("output_tokens", 0) or 0),
            "total_tokens": int(judge_usage.get("input_tokens", 0) or 0) + int(judge_usage.get("output_tokens", 0) or 0),
            "duration_ms": duration_ms,
            "iteration_count": 7,
            "tool_calls": len(results),
            "error_count": sum(1 for r in results if isinstance(r, dict) and not r.get("ok")),
            "llm_calls": int(judge_usage.get("llm_calls", 0) or 0),
            "state_calls": 7,
            "repair_count": 0,
            "model": str(judge_usage.get("model", "") or ""),
            "status": "completed",
        })
    except Exception:
        pass
    try:
        triggers.finish_agent_eval_health(task.trigger, task.eval_no)
    except Exception:
        pass
    try:
        if task.trigger.get("id"):
            store.finish_trigger(int(task.trigger["id"]), "done", task.eval_no)
    except Exception:
        pass
    task.report_text = report_text
    return None


async def handle_report(agent, task, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    report_text = getattr(task, "report_text", "") or enforce_de_style("评估已完成")
    trigger = getattr(task, "trigger", {}) or {}
    payload = {
        "eval_no": task.eval_no,
        "trigger_type": trigger.get("trigger_type", ""),
        "trigger_target": trigger.get("trigger_target", ""),
        "trigger_reason": (
            f"某 Agent 近期评分不健康（{trigger.get('trigger_target')}）"
            if trigger.get("trigger_type") == "agent_unhealthy"
            else "每 20 个 Conductor 主任务自动巡检"
        ),
        "report_text": report_text,
        "optimization_summary": "",
        "findings": (task.eval_context or {}).get("final_findings") or [],
    }
    try:
        ev = None
        import requests
        base = os.getenv("CONDUCTOR_API_URL", "http://localhost:7860").rstrip("/")
        resp = requests.post(f"{base}/api/judge/report", json=payload, timeout=float(os.getenv("CONDUCTOR_REPORT_TIMEOUT", "8")))
        if resp.status_code != 200:
            print(f"[judge] 向 Conductor 汇报返回 {resp.status_code}: {resp.text[:200]}")
    except Exception as e:
        print(f"[judge] 向 Conductor 汇报失败（已写入评估记录）: {type(e).__name__}: {e}")
    return {
        "status": "success",
        "eval_no": task.eval_no,
        "trigger_type": trigger.get("trigger_type", ""),
        "trigger_target": trigger.get("trigger_target", ""),
        "report_text": report_text,
        "actions": (task.eval_context or {}).get("action_results") or [],
    }


def ensure_judge_states(mysql_config=None) -> None:
    from shared.states.registry import StateRegistry
    from shared.config import get_mysql_config
    import pymysql

    cfg = dict(mysql_config) if mysql_config else get_mysql_config()
    reg = StateRegistry()
    reg.init_mysql(cfg)
    rows = [
        ("judge_collect", "收集触发信息、评分趋势、效率指标、错误记录与上次评估", "shared.judge.states", "handle_collect", 1, 0, 1),
        ("judge_assess", "初步评估趋势并决定检查目标", "shared.judge.states", "handle_assess", 1, 0, 2),
        ("judge_inspect", "按需检查 MCP/工具/状态/架构/记忆/效率", "shared.judge.states", "handle_inspect", 1, 0, 3),
        ("judge_decide", "制定最小可验证优化方案", "shared.judge.states", "handle_decide", 1, 0, 4),
        ("judge_apply", "通过共享验证/回滚能力执行优化", "shared.judge.states", "handle_apply", 1, 0, 5),
        ("judge_record", "写入第 n 次评估记录与优化历史", "shared.judge.states", "handle_record", 1, 0, 6),
        ("judge_report", "向 Conductor 汇报评估结果", "shared.judge.states", "handle_report", 1, 1, 7),
    ]
    conn = pymysql.connect(
        host=cfg.get("host", "localhost"), port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"), password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"), charset="utf8mb4", autocommit=True,
    )
    try:
        cur = conn.cursor()
        for state_id, desc, mod, handler, level, is_final, order in rows:
            cur.execute(
                """
                INSERT INTO agent_states
                    (agent_name, state_id, description, handler_module, handler_name,
                     estimated_duration, permission_level, execution_count, is_final, is_available, `order`)
                VALUES ('judge', %s, %s, %s, %s, 1.0, %s, 0, %s, 1, %s)
                ON DUPLICATE KEY UPDATE
                    description=VALUES(description), handler_module=VALUES(handler_module),
                    handler_name=VALUES(handler_name), permission_level=VALUES(permission_level),
                    is_final=VALUES(is_final), is_available=1, `order`=VALUES(`order`), updated_at=NOW()
                """,
                (state_id, desc, mod, handler, level, is_final, order),
            )
        cur.close()
    finally:
        conn.close()
