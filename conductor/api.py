"""Conductor HTTP API - 供UI和子Agent调用"""

import sys
import asyncio
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from typing import Optional, List, Dict, Any
import os
import mimetypes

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

class MemoryDeleteRequest(BaseModel):
    id: Any

class RagDeleteRequest(BaseModel):
    filename: str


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
async def get_user_tasks(user_id: str, limit: int = 100):
    """获取用户的所有任务（UI轮询用）"""
    try:
        tasks = await asyncio.to_thread(conductor.get_user_tasks, user_id)
        if limit and int(limit) > 0:
            tasks = tasks[-int(limit):]
        return {"tasks": [t.to_dict() for t in tasks]}
    except Exception as e:
        return {"tasks": [], "error": str(e)}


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

@app.post("/api/task/{task_id}/confirm")
async def confirm_task(task_id: str):
    """用户点击按钮确认结束等待确认的任务。"""
    return await conductor.confirm_task(task_id)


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


# ========== 轻量只读 API（UI 成为纯前端，不再在 UI 进程实例化 Conductor） ==========

@app.get("/api/memory/permanent")
async def get_permanent_memory():
    try:
        data = getattr(getattr(conductor, "memory", None), "permanent", None)
        raw = getattr(data, "_data", {}) if data is not None else {}
        return {"permanent": {str(k): str(v)[:1000] for k, v in (raw or {}).items()}}
    except Exception as e:
        return {"permanent": {}, "error": str(e)}


@app.get("/api/memory/long-term")
async def get_long_term_memory(limit: int = 50):
    try:
        rows = await asyncio.to_thread(conductor.memory.get_long_term_all, limit)
        out = []
        for r in rows or []:
            if isinstance(r, dict):
                out.append({
                    "id": r.get("id"),
                    "content": str(r.get("content", ""))[:1000],
                    "category": r.get("category", "general"),
                    "importance": r.get("importance", 0.5),
                    "created_at": str(r.get("created_at", "") or ""),
                })
        return {"memories": out}
    except Exception as e:
        return {"memories": [], "error": str(e)}


@app.post("/api/memory/long-term/delete")
async def delete_long_term_memory(req: MemoryDeleteRequest):
    try:
        ok = await asyncio.to_thread(conductor.memory.delete_long_term, req.id)
        return {"success": bool(ok)}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.get("/api/memory/rag-documents")
async def get_rag_documents():
    try:
        kb = getattr(conductor.memory, "knowledge_base", None)
        if kb is None:
            return {"documents": []}
        docs = await asyncio.to_thread(kb.get_all_documents)
        out = []
        for d in docs or []:
            if isinstance(d, dict):
                out.append({
                    "filename": d.get("filename") or d.get("source") or "未知",
                    "content_preview": str(d.get("content_preview", ""))[:300],
                    "created_at": str(d.get("created_at", "") or ""),
                })
        return {"documents": out}
    except Exception as e:
        return {"documents": [], "error": str(e)}

@app.get("/api/memory/rag-hot")
async def get_rag_hot(limit: int = 12):
    """跨 Agent 的热门 RAG 经验条目及统一价值分数。"""
    try:
        from shared.config import get_mysql_config
        from shared.experience.hot import get_hot_experiences
        cfg = get_mysql_config()
        entries = await asyncio.to_thread(get_hot_experiences, limit, None, cfg)
        return {"entries": entries, "limit": limit}
    except Exception as e:
        return {"entries": [], "error": str(e)}

_MEDIA_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".mp4", ".webm", ".mov", ".m4v"}
_MEDIA_ROOTS = [
    Path(__file__).resolve().parent.parent / "creator" / "data",
    Path(__file__).resolve().parent.parent / "scavenger" / "data",
    Path(__file__).resolve().parent.parent / "engineer" / "data",
    Path(__file__).resolve().parent.parent / "conductor" / "data",
]

def _safe_media_path(raw_path: str) -> Optional[Path]:
    from shared.media_api import safe_media_path
    return safe_media_path(raw_path)

@app.get("/api/media")
async def get_media(path: str = Query(...)):
    """安全预览工作区 output/input 目录内的图片/视频文件（限制在允许目录）。"""
    resolved = _safe_media_path(path)
    if resolved is None:
        raise HTTPException(status_code=404, detail="媒体文件不存在或不在允许目录")
    media_type = mimetypes.guess_type(str(resolved))[0] or "application/octet-stream"
    return FileResponse(str(resolved), media_type=media_type, filename=resolved.name)


@app.post("/api/memory/rag-documents/delete")
async def delete_rag_document(req: RagDeleteRequest):
    try:
        kb = getattr(conductor.memory, "knowledge_base", None)
        if kb is None:
            return {"success": False, "error": "知识库不可用"}
        ok = await asyncio.to_thread(kb.delete_document, req.filename)
        return {"success": bool(ok)}
    except Exception as e:
        return {"success": False, "error": str(e)}


async def _probe_agent(name: str, url: str, timeout: float = 0.8) -> Dict[str, Any]:
    import requests
    def _get(path: str):
        try:
            r = requests.get(url.rstrip("/") + path, timeout=timeout)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        return None
    health = await asyncio.to_thread(_get, "/api/health")
    result: Dict[str, Any] = {"name": name, "api_url": url, "status": "running" if health and health.get("status") == "ok" else "stopped"}
    return result


@app.get("/api/agents/status")
async def agents_status():
    targets = {}
    try:
        from shared.agent_catalog import list_agents
        for a in list_agents():
            name = a.get("name")
            if not name or name == "conductor":
                continue
            url = os.getenv(f"{name.upper()}_API_URL") or (f"http://localhost:{a['api_port']}" if a.get("api_port") else "")
            if url:
                targets[name] = url.rstrip("/")
    except Exception:
        targets = {
            "creator": (os.getenv("CREATOR_API_URL") or "http://localhost:7861").rstrip("/"),
            "scavenger": (os.getenv("SCAVENGER_API_URL") or "http://localhost:7862").rstrip("/"),
            "analyst": (os.getenv("ANALYST_API_URL") or "http://localhost:7864").rstrip("/"),
            "engineer": (os.getenv("ENGINEER_API_URL") or "http://localhost:7863").rstrip("/"),
            "judge": (os.getenv("JUDGE_API_URL") or "http://localhost:7865").rstrip("/"),
        }
    results = await asyncio.gather(*[_probe_agent(n, u) for n, u in targets.items()])
    return {"agents": {r["name"]: r for r in results}}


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
