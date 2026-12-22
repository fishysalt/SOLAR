"""Async plan graph runtime with deterministic completion and FIFO waiting."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional

from .locks import FifoResourceManager
from .models import (
    PlanGraph, PlanNode, ResultEnvelope, PlanExecutionError, TERMINAL_STATUSES,
    NODE_STATUS_PENDING, NODE_STATUS_READY, NODE_STATUS_RUNNING, NODE_STATUS_WAITING,
    NODE_STATUS_SUCCESS, NODE_STATUS_FAILED, NODE_STATUS_SKIPPED, NODE_STATUS_CANCELLED,
)
from .repair import validate_and_apply_patch
from .store import SafePlanStore, get_plan_store


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class NodeContext:
    def __init__(self, runtime: "PlanRuntime", node: PlanNode,
                 deps: Dict[str, ResultEnvelope], subtask_id: str):
        self.runtime = runtime
        self.plan = runtime.plan
        self.node = node
        self.deps = deps
        self.subtask_id = subtask_id
        self.root_task_id = runtime.root_task_id
        self.task_id = runtime.task_id
        self.parent_task_id = runtime.parent_task_id
        self.agent_name = runtime.agent_name
        self.store = runtime.store

    def dependency_outputs(self) -> Dict[str, Any]:
        return {nid: r.output for nid, r in self.deps.items()}

    def dependency_statuses(self) -> Dict[str, str]:
        return {nid: r.status for nid, r in self.deps.items()}

    def resolve_args(self, value: Any = None) -> Any:
        return resolve_refs(self.node.args if value is None else value, self.deps, self.runtime.results)

    def emit(self, event: str, payload: Optional[Dict[str, Any]] = None) -> None:
        self.runtime._emit(event, self.node.id, payload or {})


def resolve_refs(value: Any, deps: Dict[str, ResultEnvelope],
                 all_results: Optional[Dict[str, ResultEnvelope]] = None) -> Any:
    """Resolve {"$ref": node_id} / {"$ref": node_id, "path": "a.b"} and {{node_id}} strings."""
    results = dict(all_results or {})
    results.update(deps or {})

    def _lookup(node_id: str) -> Any:
        env = results.get(node_id)
        if env is None:
            raise PlanExecutionError(f"unknown reference node: {node_id}", error_type="plan_error")
        return env.output

    def _walk(obj: Any, path: str) -> Any:
        cur = obj
        for part in str(path).split("."):
            if part == "":
                continue
            if isinstance(cur, str):
                import json
                try:
                    cur = json.loads(cur)
                except Exception:
                    raise PlanExecutionError(f"cannot walk path {path} on string", error_type="plan_error")
            if isinstance(cur, dict):
                cur = cur.get(part)
            elif isinstance(cur, (list, tuple)):
                try:
                    cur = cur[int(part)]
                except Exception:
                    raise PlanExecutionError(f"bad reference path: {path}", error_type="plan_error")
            else:
                raise PlanExecutionError(f"cannot walk path {path} on {type(cur).__name__}", error_type="plan_error")
        return cur

    def _rec(obj: Any) -> Any:
        if isinstance(obj, dict):
            if "$ref" in obj and len(obj) <= 3:
                ref = str(obj.get("$ref") or "")
                val = _lookup(ref)
                if obj.get("path"):
                    val = _walk(val, str(obj["path"]))
                return val
            if "$node" in obj and len(obj) <= 3:
                ref = str(obj.get("$node") or "")
                val = _lookup(ref)
                if obj.get("path"):
                    val = _walk(val, str(obj["path"]))
                return val
            return {k: _rec(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [_rec(v) for v in obj]
        if isinstance(obj, tuple):
            return tuple(_rec(v) for v in obj)
        if isinstance(obj, str):
            if "{{" in obj and "}}" in obj:
                def repl(match):
                    ref = match.group(1).strip()
                    path = None
                    if "." in ref:
                        ref, path = ref.split(".", 1)
                    val = _lookup(ref)
                    if path:
                        val = _walk(val, path)
                    return val if isinstance(val, str) else str(val)
                import re
                return re.sub(r"\{\{([^{}]+)\}\}", repl, obj)
        return obj

    return _rec(value)


class PlanRuntime:
    """Execute a PlanGraph.

    ``executors`` maps node.type -> async callable(node, deps, ctx) returning
    ResultEnvelope / dict / value.  The runtime guarantees:
    - dependencies are barriers; terminal statuses (success/failed/skipped/
      cancelled) all unblock dependents;
    - successful nodes advance without any LLM decision;
    - conflicting resources are queued FIFO, waiting is not a failure;
    - node completion is a runtime fact persisted as node status/event;
    - optional plan repair patches are limited to the failed branch by
      ``validate_and_apply_patch``.
    """

    def __init__(self, plan: PlanGraph, executors: Dict[str, Callable[..., Awaitable[Any]]], *,
                 store: Optional[SafePlanStore] = None, run_id: str = "",
                 agent_name: str = "", root_task_id: str = "", task_id: str = "",
                 parent_task_id: str = "", max_concurrency: Optional[int] = None,
                 resource_timeout_s: Optional[float] = None,
                 repair_handler: Optional[Callable[..., Awaitable[Optional[Dict[str, Any]]]]] = None,
                 max_repairs: Optional[int] = None,
                 resource_resolver: Optional[Callable[[PlanNode], List[str]]] = None,
                 on_event: Optional[Callable[[str, str, Dict[str, Any]], None]] = None):
        self.plan = plan
        self.executors = executors
        self.store = store if store is not None else get_plan_store()
        self.run_id = run_id or f"planrun_{uuid.uuid4().hex[:12]}"
        self.agent_name = agent_name or plan.agent_name
        self.root_task_id = root_task_id or plan.root_task_id or task_id or plan.task_id
        self.task_id = task_id or plan.task_id
        self.parent_task_id = parent_task_id or plan.parent_task_id
        if max_concurrency is None:
            try:
                max_concurrency = int(os.getenv("SOLAR_PLAN_MAX_CONCURRENCY", "4") or 4)
            except Exception:
                max_concurrency = 4
        self.max_concurrency = max(1, int(max_concurrency))
        if resource_timeout_s is None:
            try:
                resource_timeout_s = float(os.getenv("SOLAR_PLAN_RESOURCE_TIMEOUT", "0") or 0)
            except Exception:
                resource_timeout_s = 0.0
        self.resource_timeout_s = resource_timeout_s
        self.repair_handler = repair_handler
        if max_repairs is None:
            try:
                max_repairs = int(os.getenv("SOLAR_PLAN_MAX_REPAIRS", "2") or 2)
            except Exception:
                max_repairs = 2
        self.max_repairs = max(0, int(max_repairs))
        self.resource_resolver = resource_resolver
        self.on_event = on_event
        self.locks = FifoResourceManager()
        self.status: Dict[str, str] = {n.id: NODE_STATUS_PENDING for n in plan.nodes}
        self.results: Dict[str, ResultEnvelope] = {}
        self.attempts: Dict[str, int] = {n.id: 0 for n in plan.nodes}
        self.repair_count = 0
        self._repair_log: List[Dict[str, Any]] = []
        self._running: Dict[asyncio.Task, str] = {}
        self._cancelled = False
        self._dependency_failures: set = set()
        self._initialized = False
        self.final_status = "running"
        self.last_state: Dict[str, Any] = {}
        self._repair_attempted: set = set()

    def _emit(self, event: str, node_id: str = "", payload: Optional[Dict[str, Any]] = None) -> None:
        try:
            self.store.append_event(self.run_id, node_id, event, payload or {})
        except Exception:
            pass
        if self.on_event:
            try:
                self.on_event(event, node_id, payload or {})
            except Exception:
                pass

    def _subtask_id(self, node: PlanNode) -> str:
        base = self.task_id or self.root_task_id or "task"
        safe_node = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in str(node.id))
        return f"{base}-{safe_node}"

    def _resolve_resources(self, node: PlanNode) -> List[str]:
        if node.resources:
            return list(node.resources)
        if self.resource_resolver:
            try:
                return list(self.resource_resolver(node) or [])
            except Exception:
                return []
        return []

    def _state_snapshot(self) -> Dict[str, Any]:
        return {
            "run_id": self.run_id,
            "plan_id": self.plan.plan_id,
            "version": self.plan.version,
            "status": self.final_status,
            "nodes": {
                nid: {
                    "status": self.status.get(nid, NODE_STATUS_PENDING),
                    "attempts": self.attempts.get(nid, 0),
                    "subtask_id": self._subtask_id(next((n for n in self.plan.nodes if n.id == nid), PlanNode(id=nid, type="rule"))) if nid in self.status else "",
                    "error": self.results.get(nid).error if nid in self.results else "",
                    "error_type": self.results.get(nid).error_type if nid in self.results else "",
                } for nid in self.status
            },
            "repairs": self.repair_count,
            "repair_log": list(self._repair_log),
        }

    def _sync_state(self) -> None:
        self.last_state = self._state_snapshot()
        try:
            self.store.update_state(self.run_id, self.last_state)
        except Exception:
            pass

    def _set_status(self, node_id: str, status: str, **extra: Any) -> None:
        self.status[node_id] = status
        fields: Dict[str, Any] = {"status": status}
        if extra:
            fields.update(extra)
        try:
            self.store.update_node(self.run_id, node_id, **fields)
        except Exception:
            pass
        self._sync_state()

    def _all_terminal(self) -> bool:
        return all(st in TERMINAL_STATUSES for st in self.status.values())

    def _ready_nodes(self) -> List[PlanNode]:
        node_map = self.plan.node_map()
        ready = []
        for n in self.plan.nodes:
            if self.status.get(n.id) != NODE_STATUS_PENDING:
                continue
            deps = [node_map[d] for d in n.depends_on if d in node_map]
            if all(self.status.get(d.id) in TERMINAL_STATUSES for d in deps):
                ready.append(n)
        return ready

    async def _run_node(self, node: PlanNode) -> ResultEnvelope:
        start = time.time()
        subtask_id = self._subtask_id(node)
        resources = self._resolve_resources(node)
        acquired: List[str] = []
        env: Optional[ResultEnvelope] = None
        attempts_allowed = 1 + max(0, int(node.retry or 0))
        if node.on_failure == "retry" and node.retry <= 0:
            attempts_allowed = 2
        try:
            try:
                await self._acquire_resources(node, resources, subtask_id)
                acquired = self.locks._held_by_node.get(node.id, [])
            except PlanExecutionError as e:
                env = ResultEnvelope.failure(node.id, str(e), error_type=e.error_type,
                                             subtask_id=subtask_id)
                env.elapsed_s = round(time.time() - start, 3)
                self.results[node.id] = env
                self._set_status(node.id, NODE_STATUS_FAILED, subtask_id=subtask_id,
                                 finished_at=_now(), error=env.error[:2000],
                                 error_type=env.error_type)
                self._emit("node_failed", node.id, {
                    "status": env.status, "subtask_id": subtask_id,
                    "error": env.error[:1000], "error_type": env.error_type,
                })
                return env
            self._set_status(node.id, NODE_STATUS_RUNNING, subtask_id=subtask_id,
                             started_at=_now(), attempts=self.attempts.get(node.id, 0) + 1)
            self._emit("node_started", node.id, {"subtask_id": subtask_id, "type": node.type,
                                                 "resources": resources, "attempt": self.attempts.get(node.id, 0) + 1})
            executor = self.executors.get(node.type)
            if executor is None:
                raise PlanExecutionError(f"no executor for node type: {node.type}", error_type="plan_error")
            deps = {d: self.results[d] for d in node.depends_on if d in self.results}
            ctx = NodeContext(self, node, deps, subtask_id)
            for attempt_no in range(1, attempts_allowed + 1):
                self.attempts[node.id] = attempt_no
                try:
                    coro = executor(node, deps, ctx)
                    if node.timeout_s and node.timeout_s > 0:
                        raw = await asyncio.wait_for(coro, timeout=float(node.timeout_s))
                    else:
                        raw = await coro
                    env = ResultEnvelope.from_any(node.id, raw, subtask_id=subtask_id)
                    env.elapsed_s = round(time.time() - start, 3)
                    if env.status == NODE_STATUS_SUCCESS:
                        break
                    # Retryable failure / explicit retry policy
                    retryable = (node.on_failure == "retry" or node.retry > 0)
                    if retryable and attempt_no < attempts_allowed:
                        self._emit("node_retry", node.id, {
                            "attempt": attempt_no, "error": env.error,
                        })
                        await asyncio.sleep(min(2.0, 0.2 * attempt_no))
                        continue
                    break
                except asyncio.TimeoutError:
                    env = ResultEnvelope.failure(node.id, f"node timeout after {node.timeout_s}s",
                                                 error_type="timeout", subtask_id=subtask_id)
                    env.elapsed_s = round(time.time() - start, 3)
                    if attempt_no < attempts_allowed:
                        continue
                    break
                except PlanExecutionError as e:
                    env = ResultEnvelope.failure(node.id, str(e), error_type=e.error_type,
                                                 subtask_id=subtask_id, metadata=e.details)
                    env.elapsed_s = round(time.time() - start, 3)
                    if (e.retryable or node.on_failure == "retry" or node.retry > 0) and attempt_no < attempts_allowed:
                        await asyncio.sleep(min(2.0, 0.2 * attempt_no))
                        continue
                    break
                except asyncio.CancelledError:
                    env = ResultEnvelope.failure(node.id, "node cancelled", error_type="cancelled",
                                                 status=NODE_STATUS_CANCELLED, subtask_id=subtask_id)
                    raise
                except Exception as e:
                    env = ResultEnvelope.failure(node.id, f"{type(e).__name__}: {e}",
                                                 error_type="runtime_error", subtask_id=subtask_id)
                    env.elapsed_s = round(time.time() - start, 3)
                    break
            if env is None:
                env = ResultEnvelope.failure(node.id, "node produced no result", subtask_id=subtask_id,
                                             error_type="runtime_error")
            if not env.subtask_id:
                env.subtask_id = subtask_id
            env.elapsed_s = round(time.time() - start, 3)
            self.results[node.id] = env
            if env.status == NODE_STATUS_SUCCESS:
                self._set_status(node.id, NODE_STATUS_SUCCESS, subtask_id=subtask_id,
                                 finished_at=_now(), output_summary=str(env.output)[:1500])
                self._emit("node_completed", node.id, {
                    "status": env.status, "subtask_id": subtask_id,
                    "output_summary": str(env.output)[:500], "elapsed_s": env.elapsed_s,
                })
            elif env.status == NODE_STATUS_CANCELLED:
                self._set_status(node.id, NODE_STATUS_CANCELLED, subtask_id=subtask_id,
                                 finished_at=_now(), error=env.error,
                                 error_type=env.error_type)
            else:
                self._set_status(node.id, NODE_STATUS_FAILED, subtask_id=subtask_id,
                                 finished_at=_now(), error=env.error[:2000],
                                 error_type=env.error_type)
                self._emit("node_failed", node.id, {
                    "status": env.status, "subtask_id": subtask_id,
                    "error": env.error[:1000], "error_type": env.error_type,
                })
            return env
        finally:
            try:
                self.locks.release(node.id, acquired)
            except Exception:
                pass

    async def _acquire_resources(self, node: PlanNode, resources: List[str], subtask_id: str) -> None:
        if not resources:
            return
        self._set_status(node.id, NODE_STATUS_WAITING, subtask_id=subtask_id)
        self._emit("node_waiting", node.id, {"subtask_id": subtask_id, "resources": resources})

        def _waiter(node_id, resource):
            self._emit("resource_wait", node_id, {"resource": resource})

        try:
            await self.locks.acquire(node.id, resources, timeout_s=self.resource_timeout_s,
                                     waiter_cb=_waiter)
        except asyncio.TimeoutError as e:
            raise PlanExecutionError(
                f"resource wait timeout: {resources}", error_type="resource_timeout",
                retryable=False,
            ) from e

    def _mark_dependency_failure(self, node: PlanNode) -> None:
        failed_deps = [d for d in node.depends_on if self.status.get(d) != NODE_STATUS_SUCCESS]
        err = f"dependency failed: {', '.join(failed_deps)}"
        env = ResultEnvelope.failure(node.id, err, error_type="dependency_failed",
                                     status=NODE_STATUS_FAILED)
        self.results[node.id] = env
        self._set_status(node.id, NODE_STATUS_FAILED, finished_at=_now(), error=err,
                         error_type="dependency_failed")
        self._emit("node_skipped_due_dependency", node.id, {"failed_deps": failed_deps})

    async def _try_repair(self, node: PlanNode, env: ResultEnvelope) -> bool:
        if not self.repair_handler:
            return False
        if self.repair_count >= self.max_repairs:
            return False
        eligible = (node.on_failure == "repair" or env.error_type == "plan_error")
        if not eligible:
            return False
        repair_key = (node.id, self.plan.version, env.error_type, env.error[:200])
        if repair_key in self._repair_attempted:
            return False
        self._repair_attempted.add(repair_key)
        self._emit("plan_repair_requested", node.id, {
            "error": env.error[:1000], "error_type": env.error_type,
            "repair_count": self.repair_count,
        })
        try:
            patch = await self.repair_handler(self, node, env, self.repair_count + 1)
        except Exception as e:
            patch = None
            self._emit("plan_repair_exception", node.id, {"error": str(e)[:1000]})
        if not patch:
            self._emit("plan_repair_rejected", node.id, {"reason": "no patch"})
            return False
        new_plan, err = validate_and_apply_patch(self.plan, node.id, patch)
        if new_plan is None:
            self._emit("plan_repair_rejected", node.id, {"reason": err})
            return False
        old_ids = set(self.status.keys())
        self.plan = new_plan
        self.repair_count += 1
        self._repair_log.append({
            "failed_node": node.id, "version": new_plan.version,
            "patch": patch if isinstance(patch, dict) else {},
        })
        try:
            self.store.upsert_plan(self.run_id, new_plan)
        except Exception:
            pass
        # Add new nodes as pending; keep success/completed nodes; reset failed
        # branch/descendants and any pending dependency-failed nodes.
        new_nodes = {n.id: n for n in new_plan.nodes}
        for nid in list(self.status.keys()):
            if nid not in new_nodes:
                continue
        for nid, n in new_nodes.items():
            if nid not in self.status:
                self.status[nid] = NODE_STATUS_PENDING
                self.attempts[nid] = 0
                try:
                    self.store.update_node(self.run_id, nid, status=NODE_STATUS_PENDING, attempts=0)
                    self.store.append_event(self.run_id, nid, "plan_node_added", {"version": new_plan.version})
                except Exception:
                    pass
            elif nid == node.id or (self.status.get(nid) in (NODE_STATUS_FAILED, NODE_STATUS_SKIPPED)
                                    and nid in self._editable_scope(node.id)):
                self.status[nid] = NODE_STATUS_PENDING
                self.results.pop(nid, None)
                try:
                    self.store.update_node(self.run_id, nid, status=NODE_STATUS_PENDING,
                                           error="", error_type="")
                except Exception:
                    pass
        # New version allows a fresh repair attempt if the patched node fails.
        self._repair_attempted = {k for k in self._repair_attempted if k[1] == self.plan.version}
        self._set_status(node.id, NODE_STATUS_PENDING)
        self.results.pop(node.id, None)
        self._sync_state()
        self._emit("plan_patched", node.id, {
            "version": new_plan.version, "repair_count": self.repair_count,
            "editable_scope": sorted(self._editable_scope(node.id)),
            "plan": new_plan.to_dict(),
        })
        return True

    def _editable_scope(self, failed_node_id: str) -> set:
        from .repair import compute_repair_scope
        return compute_repair_scope(self.plan, failed_node_id)

    async def run(self) -> ResultEnvelope:
        plan = self.plan
        plan.validate()
        self._emit("run_started", "", {"plan_id": plan.plan_id, "version": plan.version,
                                       "agent_name": self.agent_name})
        try:
            self.store.create_run(
                self.run_id, plan, agent_name=self.agent_name,
                root_task_id=self.root_task_id, task_id=self.task_id,
                parent_task_id=self.parent_task_id,
            )
        except Exception:
            pass
        self._sync_state()
        try:
            while True:
                if self._cancelled:
                    break
                # 1) schedule ready nodes
                ready = self._ready_nodes()
                for node in ready:
                    if len(self._running) >= self.max_concurrency:
                        break
                    deps_failed = [d for d in node.depends_on if self.status.get(d) != NODE_STATUS_SUCCESS]
                    if deps_failed and not node.run_on_failure:
                        self._mark_dependency_failure(node)
                        continue
                    self._set_status(node.id, NODE_STATUS_READY)
                    task = asyncio.create_task(self._run_node(node), name=f"plan:{node.id}")
                    self._running[task] = node.id
                # 2) nothing running?
                if not self._running:
                    ready = self._ready_nodes()
                    if ready:
                        continue
                    break
                # 3) wait for first completion
                done, _ = await asyncio.wait(list(self._running.keys()), return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    nid = self._running.pop(task, "")
                    try:
                        await task
                    except asyncio.CancelledError:
                        self._set_status(nid, NODE_STATUS_CANCELLED, error="cancelled")
                    except Exception as e:
                        self._emit("node_task_exception", nid, {"error": str(e)[:1000]})
                        if self.status.get(nid) not in TERMINAL_STATUSES:
                            env = ResultEnvelope.failure(nid, str(e), error_type="runtime_error")
                            self.results[nid] = env
                            self._set_status(nid, NODE_STATUS_FAILED, error=str(e)[:2000],
                                             error_type="runtime_error")
                # 4) repair failed node(s) if eligible
                for nid, st in list(self.status.items()):
                    if st != NODE_STATUS_FAILED:
                        continue
                    node = self.plan.node_map().get(nid)
                    env = self.results.get(nid)
                    if node is None or env is None:
                        continue
                    if await self._try_repair(node, env):
                        # plan may have changed; continue scheduling from scratch
                        break
            # If cancelled by external caller
            if self._cancelled:
                for task in list(self._running.keys()):
                    task.cancel()
                self.final_status = "cancelled"
                final_env = ResultEnvelope.failure(
                    self.plan.final_node, "plan cancelled", error_type="cancelled",
                    status=NODE_STATUS_CANCELLED,
                )
            else:
                final = self.results.get(self.plan.final_node)
                if final is None:
                    # final node may have been skipped/failed due dependency
                    st = self.status.get(self.plan.final_node, NODE_STATUS_FAILED)
                    final_env = ResultEnvelope.failure(
                        self.plan.final_node,
                        f"final node not executed (status={st})",
                        error_type="runtime_error",
                        status=st if st in TERMINAL_STATUSES else NODE_STATUS_FAILED,
                    )
                else:
                    final_env = final
                self.final_status = "success" if final_env.ok else "failed"
            self._emit("run_finished", "", {
                "status": self.final_status, "version": self.plan.version,
                "repairs": self.repair_count,
            })
            self._sync_state()
            try:
                self.store.finish_run(self.run_id, self.final_status, self.last_state)
            except Exception:
                pass
            if final_env.ok:
                final_env.metadata.setdefault("plan_version", self.plan.version)
                final_env.metadata.setdefault("repairs", self.repair_count)
                final_env.metadata.setdefault("node_statuses", dict(self.status))
                final_env.metadata.setdefault("subtask_ids", {
                    n.id: self._subtask_id(n) for n in self.plan.nodes
                })
            return final_env
        except Exception as e:
            self.final_status = "failed"
            self._emit("run_exception", "", {"error": str(e)[:1000]})
            self._sync_state()
            try:
                self.store.finish_run(self.run_id, self.final_status, self.last_state)
            except Exception:
                pass
            return ResultEnvelope.failure(self.plan.final_node, f"plan runtime error: {e}",
                                          error_type="runtime_error")

    def cancel(self) -> None:
        self._cancelled = True
