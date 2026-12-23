"""In-process Server-Sent Events (SSE) broadcaster for real-time SiftPane updates."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from app.models import utc_now_iso


class EventBroadcaster:
    """
    Thread-safe pub/sub bus delivering pipeline & worker events to SSE subscribers.

    Uses per-subscriber `(loop, asyncio.Queue)` pairs with `loop.call_soon_threadsafe`
    so sync FastAPI endpoints and `asyncio.to_thread` workers can safely publish
    events without blocking DB or LLM paths.
    """

    def __init__(
        self,
        max_queue_size: int = 256,
        heartbeat_seconds: float = 15.0,
        max_recent: int = 200,
    ) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any] | None]]] = set()
        self._workspace_for_queue = {}
        self._max_queue_size = max(16, max_queue_size)
        self.heartbeat_seconds = max(0.05, float(heartbeat_seconds))
        self.recent_events: list[dict[str, Any]] = []
        self._max_recent = max(50, max_recent)
        self._closed = False

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    @staticmethod
    def _safe_enqueue(
        queue: asyncio.Queue[dict[str, Any] | None],
        payload: dict[str, Any] | None,
    ) -> None:
        try:
            queue.put_nowait(payload)
        except asyncio.QueueFull:
            # Drop oldest message when subscriber falls behind to keep SSE non-blocking
            try:
                queue.get_nowait()
                queue.put_nowait(payload)
            except (asyncio.QueueEmpty, asyncio.QueueFull):
                pass

    def shutdown(self) -> None:
        """Signal all active SSE subscribers to close cleanly."""
        with self._lock:
            self._closed = True
            targets = list(self._subscribers)
        for loop, queue in targets:
            if loop.is_closed():
                continue
            try:
                loop.call_soon_threadsafe(self._safe_enqueue, queue, None)
            except RuntimeError:
                pass

    def publish(
        self,
        event_type: str,
        *,
        event_id: str,
        status: str,
        intent: str | None = None,
        priority: str | None = None,
        workspace_id: str = "default",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Publish an SSE event from any thread."""
        payload: dict[str, Any] = {
            "type": event_type,
            "event_id": event_id,
            "workspace_id": workspace_id,
            "status": status,
            "intent": intent,
            "priority": priority,
            "timestamp": utc_now_iso(),
        }
        if extra:
            payload.update(extra)

        with self._lock:
            self.recent_events.append(payload)
            if len(self.recent_events) > self._max_recent:
                self.recent_events = self.recent_events[-self._max_recent :]
            targets = [(loop, q) for loop, q in self._subscribers
                       if self._workspace_for_queue.get(q) in (None, workspace_id)]

        dead_targets: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any] | None]]] = []
        for loop, queue in targets:
            if loop.is_closed():
                dead_targets.append((loop, queue))
                continue
            try:
                loop.call_soon_threadsafe(self._safe_enqueue, queue, payload)
            except RuntimeError:
                dead_targets.append((loop, queue))

        if dead_targets:
            with self._lock:
                self._subscribers.difference_update(dead_targets)
                for _, queue in dead_targets:
                    self._workspace_for_queue.pop(queue, None)
        return payload

    @asynccontextmanager
    async def subscribe(self) -> AsyncIterator[asyncio.Queue[dict[str, Any] | None]]:
        """Async context manager registering and cleaning up a subscriber queue."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=self._max_queue_size)
        entry = (loop, queue)
        with self._lock:
            self._subscribers.add(entry)
        try:
            yield queue
        finally:
            with self._lock:
                self._subscribers.discard(entry)

    async def sse_stream(
        self,
        *,
        is_disconnected: Any | None = None,
        workspace_id: str | None = "default",
        can_read: Any | None = None,
    ) -> AsyncIterator[str]:
        """Yield SSE wire-formatted event frames scoped by workspace_id and keep-alive heartbeats."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=self._max_queue_size)
        entry = (loop, queue)
        with self._lock:
            self._subscribers.add(entry)
            self._workspace_for_queue[queue] = workspace_id
        try:
            yield ": connected\n\n"
            while not self._closed:
                if is_disconnected is not None and await is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=self.heartbeat_seconds)
                except asyncio.TimeoutError:
                    if is_disconnected is not None and await is_disconnected():
                        break
                    yield ": heartbeat\n\n"
                    continue
                if item is None:
                    break
                if (
                    workspace_id is not None
                    and str(item.get("workspace_id") or "default") != workspace_id
                ):
                    continue
                if can_read is not None and not await asyncio.to_thread(can_read):
                    break
                event_name = str(item.get("type") or "message")
                yield f"event: {event_name}\ndata: {json.dumps(item, ensure_ascii=False)}\n\n"
        except (asyncio.CancelledError, GeneratorExit):
            return
        finally:
            with self._lock:
                self._subscribers.discard(entry)
                self._workspace_for_queue.pop(queue, None)
