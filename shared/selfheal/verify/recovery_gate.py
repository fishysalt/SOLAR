"""断电恢复检查点验证闸门。"""

from __future__ import annotations

import json
from typing import Any, Dict


def verify_checkpoint_row(agent_name: str, task_id: str, row: Dict[str, Any]) -> Dict[str, Any]:
    if not agent_name or not task_id:
        return {"ok": False, "error": "缺少 agent_name/task_id"}
    errors = []
    try:
        mem = row.get("isolated_memory")
        if isinstance(mem, str):
            mem = json.loads(mem)
        if not isinstance(mem, list):
            errors.append("isolated_memory 必须是列表")
    except Exception as e:
        errors.append(f"isolated_memory JSON 非法: {e}")
    try:
        sp = row.get("state_path")
        if isinstance(sp, str):
            sp = json.loads(sp)
        if not isinstance(sp, list):
            errors.append("state_path 必须是列表")
    except Exception as e:
        errors.append(f"state_path JSON 非法: {e}")
    return {"ok": not errors, "errors": errors, "agent_name": agent_name, "task_id": task_id}
