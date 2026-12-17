"""Conductor HTTP API - 供UI和子Agent调用"""

import sys
import asyncio
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional, List, Dict, Any

from conductor.agent import get_conductor


# ========== 数据模型 ==========

class ChatRequest(BaseModel):
    user_id: str
    message: str


class ChatResponse(BaseModel):
    task_id: str
    status: str = "created"
    message: str


class CallbackRequest(BaseModel):
    task_id: str
    subtask_id: str = ""
    status: str
    result: Optional[str] = None
    error: Optional[str] = None
    output_files: List[str] = []


class CancelRequest(BaseModel):
    task_id: str
    reason: str = "user_cancelled"


class ReplyRequest(BaseModel):
    message: str


# ========== 创建应用 ==========

app = FastAPI(title="Conductor API", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

conductor = get_conductor()


# ========== 用户端 API ==========

@app.post("/api/chat")
async def chat(request: ChatRequest) -> ChatResponse:
    """用户发送消息 - 立即返回 task_id"""
    task_id = conductor.submit_task(
        user_id=request.user_id,
        instruction=request.message
    )
    return ChatResponse(
        task_id=task_id,
        status="created",
        message=f"任务已创建: {task_id}"
    )


@app.get("/api/task/{task_id}")
async def get_task(task_id: str):
    """获取任务状态"""
    summary = conductor.get_task_summary(task_id)
    if summary.get("error"):
        return {"status": "error", "error": summary["error"]}
    return summary


@app.get("/api/tasks/{user_id}")
async def get_user_tasks(user_id: str):
    """获取用户的所有任务（UI轮询用）"""
    tasks = conductor.get_user_tasks(user_id)
    return {"tasks": [t.to_dict() for t in tasks]}


@app.post("/api/task/cancel")
async def cancel_task(request: CancelRequest):
    """取消任务"""
    success = await conductor.cancel_task(request.task_id)
    return {
        "success": success,
        "task_id": request.task_id,
        "message": f"任务 {request.task_id} 已取消" if success else "取消失败"
    }


@app.post("/api/task/{task_id}/reply")
async def reply_to_task(task_id: str, request: ReplyRequest):
    """用户对等待确认的任务进行回复（例如“确认”以结束任务）"""
    return {"status": "ok", "message": conductor.reply_to_task(task_id, request.message)}


@app.post("/api/tools/reload")
async def reload_tools():
    return {"status": "ok", "tools": conductor.tools.list_tools()}


# ========== 子Agent回调 API ==========

@app.post("/api/callback")
async def receive_callback(request: CallbackRequest):
    """接收子Agent的任务完成回调"""
    print(f"📥 [API] 收到回调: task_id={request.task_id}, status={request.status}")
    
    success = await conductor.handle_callback(
        task_id=request.task_id,
        subtask_id=request.subtask_id,
        status=request.status,
        result=request.result,
        error=request.error,
        output_files=request.output_files
    )
    
    if success:
        return {"status": "ok", "message": f"回调处理成功: {request.task_id}"}
    else:
        return {"status": "error", "message": f"回调处理失败: 任务 {request.task_id} 不存在"}


# ========== 健康检查 ==========

@app.get("/api/health")
async def health_check():
    return {"status": "ok", "agent": "conductor"}


@app.get("/api/ready")
async def readiness_check():
    return {"status": "ready"}


# ========== 评估者 / 信息流 / 系统情况 API ==========

@app.get("/api/activity")
async def get_activity(limit: int = 100):
    try:
        from shared.activity import get_recent_activities
        return {"activities": get_recent_activities(limit)}
    except Exception as e:
        return {"activities": [], "error": str(e)}


@app.post("/api/judge/report")
async def judge_report(payload: Dict[str, Any]):
    """接收 Judge 汇报：写入信息流并返回确认（评估记录已由 Judge 自己落库）。"""
    try:
        eval_no = payload.get("eval_no")
        reason = payload.get("trigger_reason") or ""
        report_text = str(payload.get("report_text") or "").strip()
        msg = f"收到 Judge 汇报：第{eval_no}次评估已完成 | 触发原因：{reason} | {report_text[:800]}"
        conductor._log_activity("judge_report", msg, payload)
        return {"status": "ok", "eval_no": eval_no}
    except Exception as e:
        return {"status": "error", "error": str(e)}


@app.get("/api/judge/reports")
async def judge_reports(limit: int = 20):
    try:
        from shared.judge import store as judge_store
        return {"evaluations": judge_store.list_evaluations(limit=limit)}
    except Exception as e:
        return {"evaluations": [], "error": str(e)}


@app.get("/api/system/status")
async def system_status():
    result: Dict[str, Any] = {"evaluations": [], "overview": {}, "pending_triggers": 0}
    try:
        from shared.judge import store as judge_store
        result["evaluations"] = judge_store.list_evaluations(limit=20)
        result["pending_triggers"] = judge_store.count_pending_triggers()
    except Exception as e:
        result["judge_error"] = str(e)
    try:
        from shared.judge.inspection import metrics_summary
        result["overview"] = metrics_summary(limit=60)
    except Exception as e:
        result["overview_error"] = str(e)
    return result


@app.on_event("startup")
async def _resume_on_startup():
    try:
        if hasattr(conductor, "resume_interrupted_tasks"):
            asyncio.create_task(conductor.resume_interrupted_tasks())
    except Exception:
        pass


# ========== 启动入口 ==========

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=7860)
