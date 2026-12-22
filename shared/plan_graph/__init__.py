"""Plan Graph runtime for SOLAR_MA.

Two-level plan graphs:
- Conductor plans at sub-agent granularity (subagent / llm / rule / merge nodes).
- Execution agents plan locally at tool granularity (tool / llm / rule / merge nodes).

The legacy state machine stays available as a fallback.  The plan graph runtime
owns node lifecycle, dependencies, FIFO resource waiting, deterministic
completion barriers, recursive subtask ids and Engineer plan repair hooks.
"""

from .models import (
    PlanNode,
    PlanGraph,
    ResultEnvelope,
    PlanExecutionError,
    TERMINAL_STATUSES,
    NODE_STATUS_PENDING,
    NODE_STATUS_READY,
    NODE_STATUS_RUNNING,
    NODE_STATUS_WAITING,
    NODE_STATUS_SUCCESS,
    NODE_STATUS_FAILED,
    NODE_STATUS_SKIPPED,
    NODE_STATUS_CANCELLED,
)

__all__ = [
    "PlanNode",
    "PlanGraph",
    "ResultEnvelope",
    "PlanExecutionError",
    "TERMINAL_STATUSES",
    "NODE_STATUS_PENDING",
    "NODE_STATUS_READY",
    "NODE_STATUS_RUNNING",
    "NODE_STATUS_WAITING",
    "NODE_STATUS_SUCCESS",
    "NODE_STATUS_FAILED",
    "NODE_STATUS_SKIPPED",
    "NODE_STATUS_CANCELLED",
]
