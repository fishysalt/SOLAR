"""Best-effort MySQL persistence for plan runs, nodes and events.

The runtime also works without a database (in-memory store) so unit tests and
offline executions do not depend on MySQL.  When MySQL is available, every
node lifecycle transition is persisted to give deterministic completion
auditing and restart inspection.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional

from .models import PlanGraph, ResultEnvelope

_ENSURED = set()
_LOCK = threading.Lock()


def _cfg(mysql_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    from shared.config import get_mysql_config
    return dict(mysql_config) if mysql_config else dict(get_mysql_config())


def _connect(cfg: Dict[str, Any]):
    import pymysql
    return pymysql.connect(
        host=cfg.get("host", "localhost"), port=int(cfg.get("port", 3306)),
        user=cfg.get("user", "root"), password=str(cfg.get("password", "")),
        database=cfg.get("database", "solar_ma"), charset="utf8mb4",
        autocommit=True, cursorclass=pymysql.cursors.DictCursor,
    )


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def ensure_plan_tables(mysql_config: Optional[Dict[str, Any]] = None) -> None:
    cfg = _cfg(mysql_config)
    key = (cfg.get("host"), cfg.get("port"), cfg.get("database"))
    with _LOCK:
        if key in _ENSURED:
            return
    conn = _connect(cfg)
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_plan_runs (
                run_id VARCHAR(96) PRIMARY KEY,
                plan_id VARCHAR(96) DEFAULT '',
                root_task_id VARCHAR(160) DEFAULT '',
                task_id VARCHAR(160) DEFAULT '',
                parent_task_id VARCHAR(160) DEFAULT '',
                agent_name VARCHAR(60) DEFAULT '',
                mode VARCHAR(20) DEFAULT 'dag',
                status VARCHAR(40) DEFAULT 'running',
                version INT DEFAULT 1,
                plan_json LONGTEXT,
                state_json LONGTEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                finished_at DATETIME NULL,
                KEY idx_root_task (root_task_id),
                KEY idx_task (task_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_plan_nodes (
                run_id VARCHAR(96) NOT NULL,
                node_id VARCHAR(96) NOT NULL,
                subtask_id VARCHAR(200) DEFAULT '',
                node_type VARCHAR(24) DEFAULT '',
                title VARCHAR(300) DEFAULT '',
                status VARCHAR(30) DEFAULT 'pending',
                depends_json TEXT,
                resources_json TEXT,
                attempts INT DEFAULT 0,
                output_summary TEXT,
                error TEXT,
                error_type VARCHAR(60) DEFAULT '',
                started_at DATETIME NULL,
                finished_at DATETIME NULL,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (run_id, node_id),
                KEY idx_subtask (subtask_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_plan_events (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                run_id VARCHAR(96) NOT NULL,
                node_id VARCHAR(96) DEFAULT '',
                event VARCHAR(60) NOT NULL,
                payload_json LONGTEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                KEY idx_run (run_id),
                KEY idx_node (node_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.close()
    finally:
        conn.close()
    with _LOCK:
        _ENSURED.add(key)


class InMemoryPlanStore:
    """In-memory plan store for tests / DB-unavailable fallback."""

    def __init__(self) -> None:
        self.runs: Dict[str, Dict[str, Any]] = {}
        self.nodes: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self.events: List[Dict[str, Any]] = []

    def create_run(self, run_id: str, plan: PlanGraph, *, agent_name: str = "",
                   root_task_id: str = "", task_id: str = "", parent_task_id: str = "") -> None:
        self.runs[run_id] = {
            "run_id": run_id, "plan_id": plan.plan_id, "version": plan.version,
            "agent_name": agent_name or plan.agent_name, "root_task_id": root_task_id or plan.root_task_id,
            "task_id": task_id or plan.task_id, "parent_task_id": parent_task_id or plan.parent_task_id,
            "status": "running", "plan": plan.to_dict(), "created_at": datetime.now().isoformat(),
        }
        self.nodes[run_id] = {}
        for n in plan.nodes:
            self.nodes[run_id][n.id] = {
                "node_id": n.id, "node_type": n.type, "title": n.title or n.tool or n.agent or n.operation,
                "status": "pending", "attempts": 0, "depends": list(n.depends_on),
                "resources": list(n.resources), "subtask_id": "",
            }

    def upsert_plan(self, run_id: str, plan: PlanGraph) -> None:
        if run_id in self.runs:
            self.runs[run_id]["plan"] = plan.to_dict()
            self.runs[run_id]["version"] = plan.version
        nodes = self.nodes.setdefault(run_id, {})
        for n in plan.nodes:
            nodes.setdefault(n.id, {
                "node_id": n.id, "node_type": n.type,
                "title": n.title or n.tool or n.agent or n.operation,
                "status": "pending", "attempts": 0, "depends": list(n.depends_on),
                "resources": list(n.resources), "subtask_id": "",
            })
            nodes[n.id]["depends"] = list(n.depends_on)
            nodes[n.id]["resources"] = list(n.resources)

    def update_node(self, run_id: str, node_id: str, **fields: Any) -> None:
        row = self.nodes.setdefault(run_id, {}).setdefault(node_id, {"node_id": node_id})
        row.update(fields)

    def append_event(self, run_id: str, node_id: str, event: str, payload: Optional[Dict[str, Any]] = None) -> None:
        self.events.append({"run_id": run_id, "node_id": node_id, "event": event,
                            "payload": payload or {}, "created_at": datetime.now().isoformat()})

    def finish_run(self, run_id: str, status: str, state: Optional[Dict[str, Any]] = None) -> None:
        if run_id in self.runs:
            self.runs[run_id]["status"] = status
            if state is not None:
                self.runs[run_id]["state"] = state
            self.runs[run_id]["finished_at"] = datetime.now().isoformat()

    def update_state(self, run_id: str, state: Dict[str, Any]) -> None:
        if run_id in self.runs:
            self.runs[run_id]["state"] = state

    def load_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        if run_id not in self.runs:
            return None
        return dict(self.runs[run_id])


class MySQLPlanStore:
    """MySQL-backed plan store.  All methods are best-effort and never block runtime."""

    def __init__(self, mysql_config: Optional[Dict[str, Any]] = None) -> None:
        self.cfg = _cfg(mysql_config)
        ensure_plan_tables(self.cfg)

    def _exec(self, sql: str, params: tuple) -> None:
        conn = _connect(self.cfg)
        try:
            cur = conn.cursor()
            cur.execute(sql, params)
            cur.close()
        finally:
            conn.close()

    def create_run(self, run_id: str, plan: PlanGraph, *, agent_name: str = "",
                   root_task_id: str = "", task_id: str = "", parent_task_id: str = "") -> None:
        self._exec(
            """INSERT INTO agent_plan_runs
               (run_id, plan_id, root_task_id, task_id, parent_task_id, agent_name, mode, status, version, plan_json)
               VALUES (%s,%s,%s,%s,%s,%s,%s,'running',%s,%s)
               ON DUPLICATE KEY UPDATE plan_json=VALUES(plan_json), version=VALUES(version),
               status='running', updated_at=NOW()""",
            (run_id, plan.plan_id, root_task_id or plan.root_task_id, task_id or plan.task_id,
             parent_task_id or plan.parent_task_id, agent_name or plan.agent_name,
             plan.mode, plan.version, _dumps(plan.to_dict())),
        )
        for n in plan.nodes:
            self._exec(
                """INSERT INTO agent_plan_nodes
                   (run_id, node_id, node_type, title, status, depends_json, resources_json)
                   VALUES (%s,%s,%s,%s,'pending',%s,%s)
                   ON DUPLICATE KEY UPDATE title=VALUES(title), depends_json=VALUES(depends_json),
                   resources_json=VALUES(resources_json)""",
                (run_id, n.id, n.type, (n.title or n.tool or n.agent or n.operation)[:300],
                 _dumps(n.depends_on), _dumps(n.resources)),
            )

    def upsert_plan(self, run_id: str, plan: PlanGraph) -> None:
        self._exec(
            "UPDATE agent_plan_runs SET plan_json=%s, version=%s, updated_at=NOW() WHERE run_id=%s",
            (_dumps(plan.to_dict()), plan.version, run_id),
        )
        for n in plan.nodes:
            self._exec(
                """INSERT INTO agent_plan_nodes
                   (run_id, node_id, node_type, title, status, depends_json, resources_json)
                   VALUES (%s,%s,%s,%s,'pending',%s,%s)
                   ON DUPLICATE KEY UPDATE title=VALUES(title), depends_json=VALUES(depends_json),
                   resources_json=VALUES(resources_json)""",
                (run_id, n.id, n.type, (n.title or n.tool or n.agent or n.operation)[:300],
                 _dumps(n.depends_on), _dumps(n.resources)),
            )

    def update_node(self, run_id: str, node_id: str, **fields: Any) -> None:
        allowed = {
            "subtask_id", "status", "attempts", "output_summary", "error",
            "error_type", "started_at", "finished_at",
        }
        cols = []
        vals: List[Any] = []
        for k, v in fields.items():
            if k in allowed:
                cols.append(f"{k}=%s")
                vals.append(v)
        if not cols:
            return
        vals.extend([run_id, node_id])
        self._exec(
            f"UPDATE agent_plan_nodes SET {', '.join(cols)}, updated_at=NOW() WHERE run_id=%s AND node_id=%s",
            tuple(vals),
        )

    def append_event(self, run_id: str, node_id: str, event: str, payload: Optional[Dict[str, Any]] = None) -> None:
        self._exec(
            "INSERT INTO agent_plan_events (run_id, node_id, event, payload_json) VALUES (%s,%s,%s,%s)",
            (run_id, node_id or "", event, _dumps(payload or {})),
        )

    def finish_run(self, run_id: str, status: str, state: Optional[Dict[str, Any]] = None) -> None:
        self._exec(
            "UPDATE agent_plan_runs SET status=%s, state_json=%s, finished_at=NOW(), updated_at=NOW() WHERE run_id=%s",
            (status, _dumps(state or {}), run_id),
        )

    def update_state(self, run_id: str, state: Dict[str, Any]) -> None:
        self._exec("UPDATE agent_plan_runs SET state_json=%s, updated_at=NOW() WHERE run_id=%s",
                   (_dumps(state), run_id))

    def load_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        conn = _connect(self.cfg)
        try:
            cur = conn.cursor()
            cur.execute("SELECT * FROM agent_plan_runs WHERE run_id=%s", (run_id,))
            row = cur.fetchone()
            if not row:
                return None
            cur.execute("SELECT * FROM agent_plan_nodes WHERE run_id=%s ORDER BY node_id", (run_id,))
            row["nodes"] = cur.fetchall()
            cur.close()
            return row
        finally:
            conn.close()


class SafePlanStore:
    """Wraps a MySQL store; silently degrades to in-memory on any DB error."""

    def __init__(self, mysql_store: Optional[MySQLPlanStore], fallback: Optional[InMemoryPlanStore] = None,
                 on_error=None) -> None:
        self.mysql = mysql_store
        self.memory = fallback or InMemoryPlanStore()
        self.on_error = on_error
        self.degraded = False

    def _mem(self, method: str, *args, **kwargs):
        return getattr(self.memory, method)(*args, **kwargs)

    def _call(self, method: str, *args, **kwargs):
        if self.mysql is not None and not self.degraded:
            try:
                return getattr(self.mysql, method)(*args, **kwargs)
            except Exception as e:
                self.degraded = True
                if self.on_error:
                    try:
                        self.on_error(e)
                    except Exception:
                        pass
        return self._mem(method, *args, **kwargs)

    def create_run(self, *args, **kwargs):
        self._mem("create_run", *args, **kwargs)
        return self._call("create_run", *args, **kwargs)

    def upsert_plan(self, *args, **kwargs):
        self._mem("upsert_plan", *args, **kwargs)
        return self._call("upsert_plan", *args, **kwargs)

    def update_node(self, *args, **kwargs):
        self._mem("update_node", *args, **kwargs)
        return self._call("update_node", *args, **kwargs)

    def append_event(self, *args, **kwargs):
        self._mem("append_event", *args, **kwargs)
        return self._call("append_event", *args, **kwargs)

    def finish_run(self, *args, **kwargs):
        self._mem("finish_run", *args, **kwargs)
        return self._call("finish_run", *args, **kwargs)

    def update_state(self, *args, **kwargs):
        self._mem("update_state", *args, **kwargs)
        return self._call("update_state", *args, **kwargs)

    def load_run(self, *args, **kwargs):
        if self.mysql is not None and not self.degraded:
            try:
                row = self.mysql.load_run(*args, **kwargs)
                if row is not None:
                    return row
            except Exception:
                self.degraded = True
        return self.memory.load_run(*args, **kwargs)


def get_plan_store(*, persist: Optional[bool] = None,
                   mysql_config: Optional[Dict[str, Any]] = None) -> SafePlanStore:
    """Return a best-effort plan store (MySQL when available, memory fallback)."""
    import os
    if persist is None:
        persist = str(os.getenv("SOLAR_PLAN_GRAPH_PERSIST", "1")).lower() not in ("0", "false", "off", "no")
    mysql_store = None
    if persist:
        try:
            mysql_store = MySQLPlanStore(mysql_config=mysql_config)
        except Exception:
            mysql_store = None
    return SafePlanStore(mysql_store)
