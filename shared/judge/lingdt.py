"""LingDT-Decision 评分模型客户端（真实 HTTP 接口，严格校验响应）。"""

from __future__ import annotations

import json
import math
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import requests

from shared.config import ROOT

DEFAULT_GATEWAY = "https://maas-api.antdigital.com/v1"
DEFAULT_MODEL = "lingdt-decision-1.0"


def _env_file_value(file_path: Path, key: str) -> str:
    try:
        if not file_path.exists():
            return ""
        for line in file_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


def get_lingdt_config() -> Dict[str, str]:
    gateway = os.getenv("MAAS_GATEWAY") or os.getenv("LINGDT_GATEWAY") or DEFAULT_GATEWAY
    gateway = gateway.rstrip("/")
    if not gateway.endswith("/v1"):
        gateway = gateway + "/v1"
    model = os.getenv("LINGDT_MODEL") or DEFAULT_MODEL
    api_key = os.getenv("API_KEY") or os.getenv("LINGDT_API_KEY") or ""
    if not api_key:
        for p in (ROOT / "conductor" / ".env", ROOT / ".env"):
            api_key = _env_file_value(p, "API_KEY") or _env_file_value(p, "LINGDT_API_KEY")
            if api_key:
                break
    return {"gateway": gateway, "model": model, "api_key": api_key}


# 每个 Agent 对应不同职能的评分量表（从低到高 5 档）
AGENT_SCORE_CRITERIA: Dict[str, Tuple[str, str, list]] = {
    "conductor": (
        "评估 Conductor 主任务完成质量：是否正确理解用户目标、拆解并选择合适子 Agent、"
        "下达清晰可执行指令、正确汇总子 Agent 结果并回复用户、流程是否收敛无无效循环。",
        "Conductor 任务质量",
        [
            "很差：误解任务/未交付，或流程无效循环/严重跑偏",
            "较差：任务完成明显缺漏，委派或指令错误导致返工",
            "一般：基本完成但拆解/委派/汇总有可改进之处",
            "良好：目标理解准确、委派合理、结果正确完整",
            "优秀：高效拆解并准确委派，结果完整可靠，无无效循环",
        ],
    ),
    "creator": (
        "评估 Creator 内容生成任务质量：产出内容（图片/视频/音频/文本/文件等）是否符合指令需求、"
        "是否选择并正确调用对应工具、结果是否完整可用。",
        "Creator 任务质量",
        [
            "很差：未产出可用内容或方向完全错误",
            "较差：产出明显不符合要求或关键内容缺失",
            "一般：基本产出但质量/完整性/工具使用有缺陷",
            "良好：符合要求，内容完整可用，工具使用正确",
            "优秀：超出基本要求且准确高效，结果可直接使用",
        ],
    ),
    "scavenger": (
        "评估 Scavenger 信息搜集任务质量：检索/抓取内容是否与任务相关且覆盖充分、"
        "来源与内容有效、整理/总结是否忠实完整。",
        "Scavenger 任务质量",
        [
            "很差：未获取有效信息或内容完全无关",
            "较差：信息缺失严重或抓取/检索结果无效",
            "一般：获取了部分相关信息但覆盖或整理有缺漏",
            "良好：信息相关有效、覆盖较充分、整理忠实",
            "优秀：信息充分准确、组织清晰且高度满足任务",
        ],
    ),
    "engineer": (
        "评估 Engineer 任务质量：错误诊断是否准确、修复/工具生成/代码修补是否有效且通过验证、"
        "是否保留可回滚记录且未引入新问题。",
        "Engineer 任务质量",
        [
            "很差：诊断错误且造成新问题或无法工作",
            "较差：未能解决关键问题或修复不可靠",
            "一般：部分解决问题但验证/方案不完整",
            "良好：正确定位并有效修复，通过验证",
            "优秀：准确诊断、修复可靠、验证充分且可回滚",
        ],
    ),
    "analyst": (
        "评估 Analyst 数据分析与文档处理任务质量：是否正确理解分析目标、数据/文档处理是否准确、"
        "统计计算是否可验证、结论与报告是否清晰完整、是否合理使用工具。",
        "Analyst 任务质量",
        [
            "很差：未完成分析/输出明显错误或编造数据",
            "较差：关键数据或步骤错误，结论不可用",
            "一般：基本完成但分析深度、准确性或表达有缺漏",
            "良好：分析准确、结构清晰、结论有依据",
            "优秀：分析严谨、结果可验证、表达清晰且直接满足需求",
        ],
    ),
}


def build_questions(agent_name: str) -> Dict[str, Any]:
    if agent_name in AGENT_SCORE_CRITERIA:
        instructions, _legend, criteria = AGENT_SCORE_CRITERIA[agent_name]
    else:
        instructions = (
            f"评估子 Agent {agent_name} 的任务完成质量：是否准确理解并完成指令、"
            "结果是否正确可验证、工具使用是否恰当、输出是否清晰完整。"
        )
        criteria = [
            "很差：未完成或结果错误/无效",
            "较差：关键内容缺失或明显错误",
            "一般：基本完成但准确性/完整性有缺漏",
            "良好：正确完成且结果可用",
            "优秀：准确高效、结果完整可靠",
        ]
    return {
        "quality": {
            "type": "score",
            "instructions": instructions,
            "criteria": list(criteria),
        },
        "issues": {
            "type": "multi-choice",
            "instructions": "选择该任务中所有有明确证据支持的问题标签；没有明显问题则选 none。",
            "criteria": {
                "none": "没有明显问题",
                "requirement_miss": "未满足或遗漏用户/上游要求",
                "tool_error": "工具选择、参数或执行出错",
                "reasoning_error": "推理、规划或内容判断错误",
                "format_error": "输出格式、交付完整性或结果不可用",
                "efficiency_issue": "步骤、轮次或 token 消耗明显冗余低效",
                "other": "其他问题",
            },
        },
    }


def _trim(v: Any, n: int) -> Any:
    if isinstance(v, str):
        return v if len(v) <= n else v[:n] + "...(截断)"
    if isinstance(v, dict):
        return {str(k): _trim(val, n) for k, val in v.items()}
    if isinstance(v, list):
        return [_trim(x, n) for x in v[:20]]
    return v


def build_state(agent_name: str, task_info: Dict[str, Any]) -> Dict[str, Any]:
    tools = []
    for ev in (task_info.get("tool_events") or [])[:12]:
        if not isinstance(ev, dict):
            continue
        tools.append({
            "tool": ev.get("tool") or ev.get("tool_name"),
            "success": bool(ev.get("success", True)),
            "args": _trim(ev.get("args"), 500),
            "result": _trim(ev.get("result"), 800),
            "error": _trim(ev.get("error"), 500),
        })
    return {
        "agent": agent_name,
        "task_id": task_info.get("task_id", ""),
        "instruction": _trim(task_info.get("instruction", ""), 2000),
        "result": _trim(task_info.get("result") or task_info.get("message") or "", 2500),
        "success": task_info.get("status") == "success",
        "error": _trim(task_info.get("error", ""), 1200),
        "tool_events": tools,
        "metrics": {
            "duration_ms": int(task_info.get("duration_ms", 0) or 0),
            "iteration_count": int(task_info.get("iteration_count", 0) or 0),
            "tool_calls": int(task_info.get("tool_calls", 0) or 0),
            "input_tokens": int(task_info.get("input_tokens", 0) or 0),
            "output_tokens": int(task_info.get("output_tokens", 0) or 0),
        },
    }


def _validate_response(resp: Any, request: Dict[str, Any]) -> Tuple[bool, str, Dict[str, Any]]:
    if not isinstance(resp, dict):
        return False, "响应不是 JSON 对象", {}
    if resp.get("errorCode") != 0:
        return False, f"errorCode={resp.get('errorCode')} errorDesc={resp.get('errorDesc') or resp.get('error')}", {}
    answers = resp.get("answers")
    if not isinstance(answers, dict):
        return False, "缺少 answers", {}
    for qid, q in (request.get("questions") or {}).items():
        ans = answers.get(qid)
        if not isinstance(ans, dict) or ans.get("type") != q.get("type"):
            return False, f"问题 {qid} 答案缺失或类型不匹配", {}
    q_ans = answers.get("quality") or {}
    score = q_ans.get("score")
    levels = len((request["questions"]["quality"]["criteria"]) or [])
    if not isinstance(score, (int, float)) or not math.isfinite(float(score)):
        return False, "quality.score 不是有效数字", {}
    if score < -1e-6 or score > (levels - 1) + 1e-6:
        return False, f"quality.score 超出范围 [0,{levels - 1}]: {score}", {}
    i_ans = answers.get("issues") or {}
    choices = i_ans.get("choices")
    allowed = request["questions"]["issues"]["criteria"].keys()
    if not isinstance(choices, list) or any(c not in allowed for c in choices):
        return False, "issues.choices 非法", {}
    return True, "", {
        "raw_score": float(score),
        "levels": levels,
        "normalized_score": max(0.0, min(100.0, float(score) / max(1, levels - 1) * 100.0)),
        "issues": list(choices),
        "confidence": q_ans.get("confidence"),
    }


def call_lingdt_score(agent_name: str, task_info: Dict[str, Any]) -> Dict[str, Any]:
    """同步调用 LingDT-Decision；任何失败都返回 score=0 与完整错误记录，不抛异常。"""
    cfg = get_lingdt_config()
    request_id = f"score-{agent_name}-{uuid.uuid4().hex[:10]}"
    questions = build_questions(agent_name)
    request_body = {
        "model": cfg["model"],
        "state": build_state(agent_name, task_info),
        "questions": questions,
    }
    url = f"{cfg['gateway']}/systemone"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {cfg['api_key']}",
        "X-Request-Id": request_id,
    }
    t0 = time.time()
    result: Dict[str, Any] = {
        "agent_name": agent_name,
        "task_id": task_info.get("task_id", ""),
        "parent_task_id": task_info.get("parent_task_id", ""),
        "score": 0.0,
        "raw_score": None,
        "issues": [],
        "status": "error",
        "model": cfg["model"],
        "request_id": request_id,
        "request_json": json.dumps(request_body, ensure_ascii=False, default=str),
        "response_json": "",
        "error": "",
        "input_tokens": 0,
        "output_tokens": 0,
        "latency_ms": 0,
    }
    try:
        if not cfg["api_key"]:
            raise RuntimeError("缺少 API_KEY（环境变量或 conductor/.env）")
        resp = requests.post(url, headers=headers, json=request_body, timeout=float(os.getenv("LINGDT_TIMEOUT", "30")))
        result["latency_ms"] = int((time.time() - t0) * 1000)
        result["response_json"] = resp.text[:100000]
        if resp.status_code < 200 or resp.status_code >= 300:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
        try:
            body = resp.json()
        except Exception as e:
            raise RuntimeError(f"JSON 解析失败: {e}")
        ok, reason, parsed = _validate_response(body, request_body)
        usage = body.get("usage") if isinstance(body, dict) else {}
        if isinstance(usage, dict):
            result["input_tokens"] = int(usage.get("input_tokens", 0) or 0)
            result["output_tokens"] = int(usage.get("output_tokens", 0) or 0)
        if isinstance(body, dict) and body.get("model"):
            result["model"] = str(body.get("model"))
        if not ok:
            raise RuntimeError(reason)
        result.update({
            "status": "success",
            "score": float(parsed["normalized_score"]),
            "raw_score": parsed["raw_score"],
            "issues": parsed["issues"],
            "confidence": parsed.get("confidence"),
            "error": "",
        })
    except Exception as e:
        result["latency_ms"] = int((time.time() - t0) * 1000) if not result["latency_ms"] else result["latency_ms"]
        result["status"] = "error"
        result["score"] = 0.0
        result["error"] = f"{type(e).__name__}: {e}"[:2000]
    return result
