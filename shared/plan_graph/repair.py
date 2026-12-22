"""Plan-graph patch validation for Engineer local repair.

Engineer may inspect the plan from the root task creation down to the failed
branch node, but it may only modify that branch's failed node and its
single-line descendants.  Final/merge nodes, other branches and parent-plan
contracts are immutable.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional, Set, Tuple

from .models import PlanGraph, PlanNode, PlanValidationError


def _descendants(plan: PlanGraph, root: str) -> Set[str]:
    children = {n.id: [] for n in plan.nodes}
    for n in plan.nodes:
        for d in n.depends_on:
            if d in children:
                children[d].append(n.id)
    out: Set[str] = set()
    stack = [root]
    while stack:
        cur = stack.pop()
        for ch in children.get(cur, []):
            if ch not in out:
                out.add(ch)
                stack.append(ch)
    return out


def compute_repair_scope(plan: PlanGraph, failed_node_id: str) -> Set[str]:
    """Nodes Engineer is allowed to replace/add for this failed branch."""
    node_map = plan.node_map()
    if failed_node_id not in node_map:
        return set()
    desc = _descendants(plan, failed_node_id)
    scope: Set[str] = {failed_node_id}
    for nid in desc:
        n = node_map[nid]
        # Do not touch final or merge/join contract nodes or nodes with multiple
        # parents (they belong to the parent/merge layer).
        if nid == plan.final_node:
            continue
        if n.type in ("merge",) or len(n.depends_on) != 1:
            continue
        scope.add(nid)
    return scope


def validate_and_apply_patch(plan: PlanGraph, failed_node_id: str,
                             patch: Dict[str, Any]) -> Tuple[Optional[PlanGraph], str]:
    """Validate an Engineer plan patch and return a new plan version.

    Accepted patch forms:
      {"replace_nodes": [{...}], "add_nodes": [{...}], "description": "..."}
    or {"nodes": [{...}]} where existing node ids are replacements (only inside
    scope) and new ids are additions.  Removing nodes or changing final_node /
    final merge contract is rejected.
    """
    if not isinstance(patch, dict):
        return None, "plan patch must be an object"
    if patch.get("final_node") and str(patch.get("final_node")) != plan.final_node:
        return None, "final_node is immutable; Engineer cannot change merge contract"
    if patch.get("remove_nodes"):
        return None, "removing plan nodes is not allowed"
    scope = compute_repair_scope(plan, failed_node_id)
    node_map = plan.node_map()
    raw_replace = list(patch.get("replace_nodes") or [])
    raw_add = list(patch.get("add_nodes") or [])
    if patch.get("nodes"):
        for raw in list(patch.get("nodes") or []):
            nid = str((raw or {}).get("id") or "") if isinstance(raw, dict) else ""
            if nid in node_map:
                raw_replace.append(raw)
            else:
                raw_add.append(raw)
    if not raw_replace and not raw_add:
        return None, "plan patch contains no nodes"
    modified: Dict[str, PlanNode] = {}
    added: Dict[str, PlanNode] = {}
    try:
        for raw in raw_replace:
            n = PlanNode.from_dict(raw)
            if n.id not in node_map:
                return None, f"replace node not found: {n.id}"
            if n.id not in scope:
                return None, f"node {n.id} is outside the failed branch or is a merge/final contract node"
            if n.id == plan.final_node:
                return None, "final node is immutable"
            if n.agent != node_map[n.id].agent and node_map[n.id].type == "subagent":
                return None, f"node {n.id} cannot change its owning agent"
            modified[n.id] = n
        for raw in raw_add:
            n = PlanNode.from_dict(raw)
            if n.id in node_map:
                return None, f"add node id already exists: {n.id}"
            if n.id in added:
                return None, f"duplicate added node id: {n.id}"
            added[n.id] = n
    except PlanValidationError as e:
        return None, f"invalid patch node: {e}"
    if plan.final_node not in node_map:
        return None, "plan final node missing"
    # Build candidate plan
    new_nodes: List[PlanNode] = []
    for n in plan.nodes:
        new_nodes.append(modified.get(n.id, n))
    new_nodes.extend(added.values())
    candidate = copy.deepcopy(plan)
    candidate.nodes = new_nodes
    candidate.version = int(plan.version or 1) + 1
    try:
        candidate.validate()
    except PlanValidationError as e:
        return None, f"patched plan invalid: {e}"
    # Verify final node contract itself untouched and other branches untouched
    new_map = candidate.node_map()
    old_final = node_map.get(plan.final_node)
    new_final = new_map.get(plan.final_node)
    if old_final is None or new_final is None:
        return None, "final node lost"
    if old_final.to_dict() != new_final.to_dict():
        return None, "final/merge node contract must remain unchanged"
    for nid, old in node_map.items():
        if nid in scope or nid in added:
            continue
        if nid not in new_map or new_map[nid].to_dict() != old.to_dict():
            return None, f"node {nid} is outside repair scope and must remain unchanged"
    # New nodes may only depend on upstream nodes or nodes in scope/additions.
    allowed_refs = (set(node_map.keys()) - _descendants(plan, failed_node_id) - {failed_node_id}) | scope | set(added.keys())
    for nid, n in added.items():
        for d in n.depends_on:
            if d not in allowed_refs:
                return None, f"added node {nid} depends on out-of-scope node {d}"
    # Existing modified nodes may not suddenly depend on unrelated branches.
    for nid, n in modified.items():
        for d in n.depends_on:
            if d not in allowed_refs:
                return None, f"modified node {nid} depends on out-of-scope node {d}"
    candidate.description = f"{plan.description} [repair v{candidate.version}]".strip()
    return candidate, ""


def plan_repair_context(plan: PlanGraph, failed_node_id: str,
                        error: str, *, dependency_results: Optional[Dict[str, Any]] = None,
                        max_chars: int = 6000) -> Dict[str, Any]:
    """Build a bounded read context for Engineer: root-to-branch lineage."""
    node_map = plan.node_map()
    failed = node_map.get(failed_node_id)
    scope = compute_repair_scope(plan, failed_node_id)
    # Include ancestors (read-only context), failed node & scoped descendants.
    ancestors: Set[str] = set()
    if failed:
        stack = list(failed.depends_on)
        while stack:
            cur = stack.pop()
            if cur in ancestors or cur not in node_map:
                continue
            ancestors.add(cur)
            stack.extend(node_map[cur].depends_on)
    keep = ancestors | scope | {plan.final_node}
    nodes = []
    for n in plan.nodes:
        if n.id not in keep:
            continue
        nodes.append({
            "id": n.id, "type": n.type, "title": n.title,
            "agent": n.agent, "tool": n.tool, "operation": n.operation,
            "instruction": (n.instruction or "")[:500],
            "depends_on": list(n.depends_on),
            "resources": list(n.resources),
            "run_on_failure": bool(n.run_on_failure),
            "scope": "editable" if n.id in scope else "read_only",
        })
    ctx = {
        "plan_id": plan.plan_id,
        "version": plan.version,
        "agent_name": plan.agent_name,
        "root_task_id": plan.root_task_id,
        "task_id": plan.task_id,
        "parent_task_id": plan.parent_task_id,
        "final_node": plan.final_node,
        "failed_node_id": failed_node_id,
        "editable_node_ids": sorted(scope),
        "immutable_node_ids": sorted(set(node_map.keys()) - scope),
        "nodes": nodes,
        "error": str(error)[:2500],
        "dependency_results": dependency_results or {},
    }
    import json
    raw = json.dumps(ctx, ensure_ascii=False, default=str)
    if len(raw) > max_chars:
        ctx["nodes"] = ctx["nodes"][:20]
        ctx["dependency_results"] = {}
        ctx["truncated"] = True
    return ctx
