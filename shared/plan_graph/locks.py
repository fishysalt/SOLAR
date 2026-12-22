"""FIFO resource locks for plan graph nodes.

Parallel branches are allowed only when they do not interfere.  If two ready
nodes declare the same resource, the later one waits in FIFO order instead of
failing.  Waiting on a resource is not an error and does not trigger Engineer.
"""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple


class _FifoLock:
    def __init__(self) -> None:
        self.locked = False
        self.waiters: deque = deque()

    async def acquire(self) -> None:
        # Fast path
        if not self.locked:
            self.locked = True
            return
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self.waiters.append(fut)
        try:
            await fut
        except BaseException:
            # Cancelled while waiting: remove or mark; release must skip it.
            try:
                if fut in self.waiters:
                    self.waiters.remove(fut)
            except Exception:
                pass
            if not self.locked and self.waiters:
                self.release()
            raise

    def release(self) -> None:
        while self.waiters:
            fut = self.waiters.popleft()
            if not fut.done():
                fut.set_result(True)
                return
        self.locked = False


class FifoResourceManager:
    """Deterministic first-come-first-served resource manager.

    Resources are acquired in sorted order to avoid lock-order deadlocks.
    """

    def __init__(self) -> None:
        self._locks: Dict[str, _FifoLock] = {}
        self._held_by_node: Dict[str, List[str]] = {}
        self.events: List[Dict[str, Any]] = []

    def _lock_for(self, resource: str) -> _FifoLock:
        lock = self._locks.get(resource)
        if lock is None:
            lock = _FifoLock()
            self._locks[resource] = lock
        return lock

    @staticmethod
    def _normalize(resources: Optional[Iterable[str]]) -> List[str]:
        out: List[str] = []
        seen: Set[str] = set()
        for r in resources or []:
            key = str(r or "").strip()
            if key and key not in seen:
                seen.add(key)
                out.append(key)
        return sorted(out)

    async def acquire(self, node_id: str, resources: Optional[Iterable[str]],
                      *, timeout_s: Optional[float] = None,
                      waiter_cb=None) -> List[str]:
        """Acquire all resources with deterministic cleanup on timeout/cancel."""
        keys = self._normalize(resources)
        if not keys:
            return []
        got: List[str] = []
        loop = asyncio.get_running_loop()
        started = loop.time()

        async def _one(key: str) -> None:
            lock = self._lock_for(key)
            if lock.locked:
                self.events.append({
                    "event": "wait_resource", "node_id": node_id,
                    "resource": key, "ts": loop.time(),
                })
                if waiter_cb:
                    try:
                        waiter_cb(node_id, key)
                    except Exception:
                        pass
            await lock.acquire()
            got.append(key)

        try:
            async def _all() -> None:
                for key in keys:
                    await _one(key)

            if timeout_s is not None and timeout_s > 0:
                await asyncio.wait_for(_all(), timeout=float(timeout_s))
            else:
                await _all()
            self._held_by_node[node_id] = list(got)
            if got:
                self.events.append({
                    "event": "acquired", "node_id": node_id,
                    "resources": list(got), "wait_s": round(loop.time() - started, 3),
                })
            return got
        except BaseException:
            for key in reversed(got):
                self._lock_for(key).release()
            raise

    async def acquire_safe(self, node_id: str, resources: Optional[Iterable[str]],
                           *, timeout_s: Optional[float] = None,
                           waiter_cb=None) -> List[str]:
        return await self.acquire(node_id, resources, timeout_s=timeout_s, waiter_cb=waiter_cb)

    def release(self, node_id: str, resources: Optional[Iterable[str]] = None) -> None:
        keys = list(resources) if resources is not None else self._held_by_node.get(node_id, [])
        if resources is None:
            self._held_by_node.pop(node_id, None)
        for key in reversed(list(keys)):
            self._lock_for(key).release()
        if keys:
            self.events.append({"event": "released", "node_id": node_id, "resources": list(keys)})
