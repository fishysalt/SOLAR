"""Judge Agent HTTP API（内部评估服务，端口 7865）。"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from judge.agent import get_judge
from shared.judge import store

judge = get_judge()
app = FastAPI(title="Judge Agent API", version="1.0.0")
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_credentials=True,
    allow_methods=["*"], allow_headers=["*"],
)


class TriggerRequest(BaseModel):
    trigger_type: str = "manual"
    trigger_target: str = ""
    payload: Optional[Dict[str, Any]] = {}


@app.get("/api/health")
async def health():
    return {"status": "ok", "agent": "judge"}


@app.get("/api/status")
async def status():
    return judge.get_status()


@app.post("/api/judge/trigger")
async def enqueue_trigger(req: TriggerRequest):
    tid = store.enqueue_trigger(req.trigger_type, req.trigger_target, req.payload or {})
    return {"status": "ok", "trigger_id": tid}


@app.post("/api/judge/evaluate")
async def evaluate(req: Optional[TriggerRequest] = None):
    """调试/测试用：领取一个待处理触发（或使用给定触发）并同步执行一次评估。"""
    if req is not None and (req.trigger_type or req.trigger_target or req.payload):
        trigger = {"trigger_type": req.trigger_type, "trigger_target": req.trigger_target,
                   "payload": req.payload or {}, "id": 0}
    else:
        trigger = store.claim_next_trigger(judge.mysql_config)
        if not trigger:
            return {"status": "idle", "message": "没有待处理触发"}
    return await judge.run_evaluation(trigger)


@app.get("/api/judge/evaluations")
async def evaluations(limit: int = 10):
    return {"evaluations": store.list_evaluations(limit=limit)}


@app.on_event("startup")
async def _startup():
    if str(os.getenv("SOLAR_DISABLE_JUDGE_WORKER", "0")).lower() not in ("1", "true", "on", "yes"):
        judge.start_worker()


@app.on_event("shutdown")
async def _shutdown():
    await judge.stop_worker()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=7865)
