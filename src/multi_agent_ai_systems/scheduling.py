"""Backend scheduling: limit how many requests reach the model at once and, among those
waiting, prefer the ones whose prompt starts like a recently sent one, so the backend can
reuse its cached prompt prefix (F38). Domain-agnostic. It changes order, never answers.
"""

import asyncio
import hashlib
import json
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from multi_agent_ai_systems.llm import GenerationRequest


def prefix_key(model: str, request: GenerationRequest) -> str | None:
    """A key for everything before the final message: what the backend may have cached.
    None when nothing comes before it."""
    if len(request.messages) < 2:
        return None
    body = [model, [[m.role, m.content] for m in request.messages[:-1]]]
    return hashlib.sha256(json.dumps(body, ensure_ascii=False).encode()).hexdigest()


@dataclass
class _Waiter:
    prefix: str | None
    granted: asyncio.Future[None]
    skips: int = 0  # times a later request was sent ahead of this one


@dataclass
class SchedulerStats:
    dispatched: int = 0
    queued: int = 0  # requests that had to wait for a slot
    reordered: int = 0  # requests sent ahead of an older waiting one
    max_queue: int = 0


class PrefixScheduler:
    """At most max_in_flight requests reach the backend at once. When a slot frees, the next
    request is the oldest waiting one whose prefix was sent most recently (affinity), else the
    oldest. A waiting request passed over max_skips times goes next, so none waits forever.
    remember is how many recent prefixes to favour: about how many the backend keeps cached."""

    def __init__(
        self,
        max_in_flight: int,
        *,
        affinity: bool = True,
        remember: int = 4,
        max_skips: int = 8,
    ):
        if max_in_flight < 1:
            raise ValueError("max_in_flight must be at least 1")
        self.max_in_flight = max_in_flight
        self.affinity = affinity
        self.remember = remember
        self.max_skips = max_skips
        self.in_flight = 0
        self.stats = SchedulerStats()
        self._waiting: list[_Waiter] = []
        self._recent: OrderedDict[str, None] = OrderedDict()  # oldest first

    @property
    def waiting(self) -> int:
        return len(self._waiting)

    @asynccontextmanager
    async def slot(self, prefix: str | None) -> AsyncIterator[None]:
        await self._acquire(prefix)
        try:
            yield
        finally:
            self.in_flight -= 1
            self._dispatch()

    async def _acquire(self, prefix: str | None) -> None:
        if self.in_flight < self.max_in_flight and not self._waiting:
            self._start(prefix)
            return
        waiter = _Waiter(prefix, asyncio.get_running_loop().create_future())
        self._waiting.append(waiter)
        self.stats.queued += 1
        self.stats.max_queue = max(self.stats.max_queue, len(self._waiting))
        try:
            await waiter.granted
        except asyncio.CancelledError:
            if waiter.granted.done() and not waiter.granted.cancelled():
                self.in_flight -= 1  # granted just as it was cancelled: give the slot back
                self._dispatch()
            else:
                self._waiting.remove(waiter)
            raise

    def _start(self, prefix: str | None) -> None:
        self.in_flight += 1
        self.stats.dispatched += 1
        if prefix is not None:
            self._recent.pop(prefix, None)
            self._recent[prefix] = None
            while len(self._recent) > self.remember:
                self._recent.popitem(last=False)

    def _dispatch(self) -> None:
        while self._waiting and self.in_flight < self.max_in_flight:
            index = self._choose()
            waiter = self._waiting.pop(index)
            for earlier in self._waiting[:index]:
                earlier.skips += 1
            if index:
                self.stats.reordered += 1
            self._start(waiter.prefix)
            waiter.granted.set_result(None)

    def _choose(self) -> int:
        if not self.affinity or self._waiting[0].skips >= self.max_skips:
            return 0
        for prefix in reversed(self._recent):  # the most recently sent prefix first
            for index, waiter in enumerate(self._waiting):
                if waiter.prefix == prefix:
                    return index
        return 0