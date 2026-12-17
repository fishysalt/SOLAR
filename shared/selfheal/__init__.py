"""错误自愈线（Engineer 统一状态机 + 自动失败拦截 + 验证闸门 + 断电恢复）。

目录约定：
- shared/selfheal/verify/  所有验证闸门集中存放
- shared/selfheal/         失败拦截、错误分类、状态处理、审计与恢复
"""

from .constants import (
    ERROR_TYPES,
    ERROR_TRANSIENT,
    ERROR_CAPABILITY,
    ERROR_USAGE,
    ERROR_CONFIG,
    ERROR_CODE,
    ERROR_UNKNOWN,
    MAX_ATTEMPTS,
    TERMINAL_FAILED,
    STATE_FOR_ERROR,
)
from .classifier import classify_error
from .store import (
    ensure_selfheal_tables,
    create_case,
    get_case,
    update_case,
    append_error_chain,
    add_attempt,
    finish_attempt,
    record_heal_experience,
    list_heal_experiences,
    list_code_patches,
)
from .service import intercept_subagent_failure, terminal_failure_text
from . import transport

__all__ = [
    "ERROR_TYPES", "ERROR_TRANSIENT", "ERROR_CAPABILITY", "ERROR_USAGE",
    "ERROR_CONFIG", "ERROR_CODE", "ERROR_UNKNOWN", "MAX_ATTEMPTS",
    "TERMINAL_FAILED", "STATE_FOR_ERROR",
    "classify_error", "ensure_selfheal_tables", "create_case", "get_case",
    "update_case", "append_error_chain", "add_attempt", "finish_attempt",
    "record_heal_experience", "list_heal_experiences", "list_code_patches",
    "intercept_subagent_failure", "terminal_failure_text", "transport",
]
