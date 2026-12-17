"""验证闸门调度器：工具 / schema / 配置 / 代码 / 恢复检查点。"""

from __future__ import annotations

from typing import Any, Dict


def run_gate(kind: str, **kwargs: Any) -> Dict[str, Any]:
    if kind == "tool":
        from .tool_gate import verify_and_register_local_tool
        res = verify_and_register_local_tool(**kwargs)
    elif kind == "schema":
        from .schema_gate import validate_tool_meta
        res = validate_tool_meta(**kwargs)
    elif kind == "config":
        from .config_gate import locate_and_verify
        res = locate_and_verify(**kwargs)
    elif kind == "code":
        from .code_gate import verify_code_patch
        res = verify_code_patch(**kwargs)
    elif kind == "recovery":
        from .recovery_gate import verify_checkpoint_row
        res = verify_checkpoint_row(**kwargs)
    else:
        res = {"ok": False, "error": f"未知验证闸门类型: {kind}"}
    return res
