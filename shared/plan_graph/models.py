"""Serializable plan graph IR and result envelopes."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Any, Dict, List, Optional


NODE_STATUS_PENDING = "pending"
NODE_STATUS_READY = "ready"
NODE_STATUS_RUNNING = "running"
NODE_STATUS_WAITING = "waiting"
NODE_STATUS_SUCCESS = "success"
NODE_STATUS_FAILED = "failed"
NODE_STATUS_SKIPPED = "skipped"
NODE_STATUS_CANCELLED = "cancelled"

TERMINAL_STATUSES = {
    NODE_STATUS_SUCCESS,
    NODE_STATUS_FAILED,
    NODE_STATUS_SKIPPED,
    NODE_STATUS_CANCELLED,
}

SUCCESS_STATUSES = {NODE_STATUS_SUCCESS}

ALLOWED_NODE_TYPES = {"subagent", "tool", "llm", "rule", "merge"}
ALLOWED_OPERATIONS = {
    "collect", "all_success", "any_success", "concat", "compare",
    "compare_numbers", "text", "final",
}


class PlanError(Exception):
    """Base plan error."""


class PlanValidationError(PlanError):
    """Raised when a planner returns an invalid plan graph."""


class PlanExecutionError(PlanError):
    """Raised while executing a plan node.

    ``error_type`` distinguishes:
    - ``plan_error``: invalid tool/args/dependency (candidate for plan repair)
    - ``tool_error``: tool execution failure (retry / Engineer self-heal)
    - ``runtime_error``: executor/runtime exception
    """

    def __init__(self, message: str, *, error_type: str = "runtime_error",
                 retryable: bool = False, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.error_type = error_type
        self.retryable = bool(retryable)
        self.details = details or {}


@dataclass
class PlanNode:
    id: str
    type: str
    title: str = ""
    agent: str = ""
    tool: str = ""
    operation: str = ""
    instruction: str = ""
    args: Dict[str, Any] = field(default_factory=dict)
    depends_on: List[str] = field(default_factory=list)
    resources: List[str] = field(default_factory=list)
    run_on_failure: bool = False
    on_failure: str = "fail"           # fail | repair | retry
    retry: int = 0
    timeout_s: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PlanNode":
        if not isinstance(data, dict):
            raise PlanValidationError("plan node must be an object")
        nid = str(data.get("id") or "").strip()
        if not nid:
            raise PlanValidationError("plan node missing id")
        ntype = str(data.get("type") or "").strip().lower()
        if ntype not in ALLOWED_NODE_TYPES:
            raise PlanValidationError(f"node {nid} has unsupported type: {ntype}")
        def _list(key: str) -> List[str]:
            v = data.get(key) or []
            if isinstance(v, str):
                v = [v]
            if not isinstance(v, list):
                raise PlanValidationError(f"node {nid} field {key} must be a list")
            return [str(x).strip() for x in v if str(x).strip()]
        args = data.get("args") or {}
        if not isinstance(args, dict):
            raise PlanValidationError(f"node {nid} args must be an object")
        retry_raw = data.get("retry", 0)
        try:
            retry = max(0, min(5, int(retry_raw or 0)))
        except Exception:
            retry = 0
        # Tool nodes default to one deterministic transient retry when the
        # planner does not specify retry (503/connection blips should not force
        # an LLM decision on the next step).
        if "retry" not in data and ntype == "tool":
            retry = 1
        try:
            timeout_s = max(0.0, float(data.get("timeout_s") or 0.0))
        except Exception:
            timeout_s = 0.0
        on_failure = str(data.get("on_failure") or "fail").strip().lower()
        if on_failure not in ("fail", "repair", "retry", "skip"):
            on_failure = "fail"
        op = str(data.get("operation") or "").strip().lower()
        if op and op not in ALLOWED_OPERATIONS:
            raise PlanValidationError(f"node {nid} unsupported operation: {op}")
        if ntype in ("rule", "merge") and not op:
            op = "collect"
        run_on_failure = bool(data.get("run_on_failure", False))
        # Merge/collect nodes are join barriers by nature: they should still
        # run after a failed branch so a rule or LLM merge can decide based on
        # structured branch statuses.  Set run_on_failure=false explicitly to
        # opt out.
        if "run_on_failure" not in data and (ntype == "merge" or (ntype == "rule" and op == "collect")):
            run_on_failure = True
        return cls(
            id=nid,
            type=ntype,
            title=str(data.get("title") or data.get("name") or "")[:300],
            agent=str(data.get("agent") or "").strip().lower(),
            tool=str(data.get("tool") or data.get("tool_name") or "").strip(),
            operation=op,
            instruction=str(data.get("instruction") or data.get("prompt") or ""),
            args=args,
            depends_on=_list("depends_on") or _list("deps"),
            resources=_list("resources"),
            run_on_failure=run_on_failure,
            on_failure=on_failure,
            retry=retry,
            timeout_s=timeout_s,
            metadata=data.get("metadata") if isinstance(data.get("metadata"), dict) else {},
        )


@dataclass
class PlanGraph:
    plan_id: str
    nodes: List[PlanNode]
    final_node: str = ""
    version: int = 1
    description: str = ""
    agent_name: str = ""
    root_task_id: str = ""
    task_id: str = ""
    parent_task_id: str = ""
    mode: str = "dag"
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "nodes": [n.to_dict() for n in self.nodes],
            "final_node": self.final_node,
            "version": self.version,
            "description": self.description,
            "agent_name": self.agent_name,
            "root_task_id": self.root_task_id,
            "task_id": self.task_id,
            "parent_task_id": self.parent_task_id,
            "mode": self.mode,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PlanGraph":
        if not isinstance(data, dict):
            raise PlanValidationError("plan must be an object")
        raw_nodes = data.get("nodes") or data.get("steps") or []
        if not isinstance(raw_nodes, list) or not raw_nodes:
            raise PlanValidationError("plan must contain a non-empty nodes list")
        nodes = [PlanNode.from_dict(x) for x in raw_nodes]
        plan = cls(
            plan_id=str(data.get("plan_id") or f"plan_{uuid.uuid4().hex[:10]}"),
            nodes=nodes,
            final_node=str(data.get("final_node") or "").strip(),
            version=int(data.get("version") or 1),
            description=str(data.get("description") or ""),
            agent_name=str(data.get("agent_name") or "").strip().lower(),
            root_task_id=str(data.get("root_task_id") or ""),
            task_id=str(data.get("task_id") or ""),
            parent_task_id=str(data.get("parent_task_id") or ""),
            mode=str(data.get("mode") or "dag"),
            created_at=str(data.get("created_at") or datetime.now().isoformat()),
        )
        plan.validate()
        return plan

    def node_map(self) -> Dict[str, PlanNode]:
        return {n.id: n for n in self.nodes}

    def validate(self) -> None:
        if not self.nodes:
            raise PlanValidationError("plan has no nodes")
        ids = [n.id for n in self.nodes]
        if len(ids) != len(set(ids)):
            raise PlanValidationError("duplicate node ids")
        id_set = set(ids)
        if not self.final_node:
            raise PlanValidationError("final_node is required")
        if self.final_node not in id_set:
            raise PlanValidationError(f"final_node not found: {self.final_node}")
        for n in self.nodes:
            for d in n.depends_on:
                if d not in id_set:
                    raise PlanValidationError(f"node {n.id} depends on unknown node {d}")
                if d == n.id:
                    raise PlanValidationError(f"node {n.id} depends on itself")
            if n.type == "subagent" and not n.agent:
                raise PlanValidationError(f"subagent node {n.id} missing agent")
            if n.type == "tool" and not n.tool:
                raise PlanValidationError(f"tool node {n.id} missing tool")
            if n.type == "llm" and not n.instruction:
                raise PlanValidationError(f"llm node {n.id} missing instruction")
            if n.type in ("rule", "merge") and not n.operation:
                raise PlanValidationError(f"rule node {n.id} missing operation")
        # cycle check (Kahn)
        indeg = {nid: 0 for nid in ids}
        children = {nid: [] for nid in ids}
        for n in self.nodes:
            for d in n.depends_on:
                indeg[n.id] += 1
                children[d].append(n.id)
        queue = [nid for nid, d in indeg.items() if d == 0]
        seen = 0
        while queue:
            cur = queue.pop()
            seen += 1
            for ch in children[cur]:
                indeg[ch] -= 1
                if indeg[ch] == 0:
                    queue.append(ch)
        if seen != len(ids):
            raise PlanValidationError("plan contains a dependency cycle")
        # every node should be able to reach final? Not strictly required, but
        # unreachable terminal branches are allowed; final must have a path.

    def final_result_spec(self) -> Dict[str, Any]:
        return {"final_node": self.final_node, "version": self.version}


@dataclass
class ResultEnvelope:
    node_id: str
    status: str
    output: Any = None
    artifacts: List[str] = field(default_factory=list)
    error: str = ""
    error_type: str = ""
    elapsed_s: float = 0.0
    subtask_id: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == NODE_STATUS_SUCCESS

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def success(cls, node_id: str, output: Any = None, *, artifacts: Optional[List[str]] = None,
                subtask_id: str = "", elapsed_s: float = 0.0,
                metadata: Optional[Dict[str, Any]] = None) -> "ResultEnvelope":
        return cls(node_id=node_id, status=NODE_STATUS_SUCCESS, output=output,
                   artifacts=list(artifacts or []), subtask_id=subtask_id,
                   elapsed_s=float(elapsed_s or 0.0), metadata=dict(metadata or {}))

    @classmethod
    def failure(cls, node_id: str, error: str, *, error_type: str = "runtime_error",
                status: str = NODE_STATUS_FAILED, subtask_id: str = "",
                elapsed_s: float = 0.0, metadata: Optional[Dict[str, Any]] = None) -> "ResultEnvelope":
        return cls(node_id=node_id, status=status, error=str(error or "node failed"),
                   error_type=error_type, subtask_id=subtask_id,
                   elapsed_s=float(elapsed_s or 0.0), metadata=dict(metadata or {}))

    @classmethod
    def from_any(cls, node_id: str, value: Any, *, subtask_id: str = "") -> "ResultEnvelope":
        if isinstance(value, cls):
            if not value.node_id:
                value.node_id = node_id
            if not value.subtask_id:
                value.subtask_id = subtask_id
            return value
        if isinstance(value, dict):
            status = str(value.get("status") or NODE_STATUS_SUCCESS).lower()
            if status in ("ok", "completed", "done"):
                status = NODE_STATUS_SUCCESS
            elif status in ("error", "failed", "fail", "terminal_failed"):
                status = NODE_STATUS_FAILED
            if status == NODE_STATUS_SUCCESS:
                return cls.success(node_id, value.get("output", value.get("message", value)),
                                   artifacts=list(value.get("artifacts") or []),
                                   subtask_id=value.get("subtask_id") or subtask_id,
                                   metadata=value.get("metadata") if isinstance(value.get("metadata"), dict) else {})
            return cls.failure(node_id, value.get("error") or value.get("message") or "failed",
                               error_type=str(value.get("error_type") or "node_error"),
                               status=status if status in TERMINAL_STATUSES else NODE_STATUS_FAILED,
                               subtask_id=value.get("subtask_id") or subtask_id)
        if isinstance(value, str) and value.lstrip().startswith("❌"):
            return cls.failure(node_id, value, error_type="tool_error")
        return cls.success(node_id, value, subtask_id=subtask_id)


def json_safe(value: Any, limit: int = 6000) -> Any:
    """Convert arbitrary values into JSON-safe bounded structures."""
    try:
        if isinstance(value, (str, int, float, bool)) or value is None:
            out: Any = value
        elif isinstance(value, (list, tuple)):
            out = [json_safe(v, limit) for v in value[:30]]
        elif isinstance(value, dict):
            out = {str(k)[:80]: json_safe(v, limit) for k, v in list(value.items())[:30]}
        else:
            out = str(value)
        text = json.dumps(out, ensure_ascii=False, default=str)
        if len(text) > limit:
            return text[:limit] + "...(truncated)"
        return out
    except Exception:
        return str(value)[:limit]
