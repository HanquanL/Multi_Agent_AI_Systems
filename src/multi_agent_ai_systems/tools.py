"""Deterministic local tools: a registry of trusted functions and one runner that every MCP tool
delegates to. Domain-agnostic: plugins register tools; the runner validates arguments, bounds
the work, shares results where a tool allows it, and keeps statistics apart from the LLM's.

The runner never calls a model and never falls back to one. A tool that cannot do a task says
so, and the caller decides what to do next. Arguments are never logged.
"""

import asyncio
import hashlib
import json
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from multi_agent_ai_systems.allocation import DEFAULT_WORKLOAD
from multi_agent_ai_systems.cache import RecordCache
from multi_agent_ai_systems.clock import Clock, RealClock
from multi_agent_ai_systems.connectors.base import RateLimit, Record
from multi_agent_ai_systems.merging import RequestMerger
from multi_agent_ai_systems.ratelimit import RateLimiter

MAX_TRACKED_WORKLOADS = 1000  # workload names are chosen by callers until access keys exist


class Status(Enum):
    OK = "ok"
    UNKNOWN_TOOL = "unknown_tool"
    INVALID_ARGUMENTS = "invalid_arguments"
    UNSUPPORTED = "unsupported"  # a valid request the tool cannot do; it does not guess
    TOO_LARGE = "too_large"  # input, output or work over the tool's limits
    BUSY = "busy"  # too many calls already waiting
    TIMEOUT = "timeout"
    ERROR = "error"  # a bug in the tool


class CacheScope(Enum):
    NONE = "none"  # never cached (the default)
    PUBLIC = "public"  # depends only on the arguments and public data: shared by everyone
    # No per-workload scope: workload names are not authenticated, so they cannot keep private
    # results apart. A tool over private data stays NONE until access keys exist.


class ToolFailure(Exception):
    """Raised by a tool function for a request it cannot or must not do."""

    def __init__(self, status: Status, message: str):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Param:
    type: type  # str, int, float, bool, dict or list (JSON types)
    description: str = ""
    required: bool = True


@dataclass(frozen=True)
class ToolSpec:
    name: str
    version: str  # change it whenever results may change; it is part of the cache key
    description: str
    params: Mapping[str, Param]
    func: Callable[[dict[str, Any]], Any]  # synchronous, side-effect free, bounded work
    cache: CacheScope = CacheScope.NONE
    data_version: Callable[[dict[str, Any]], str] | None = None  # for data that can change
    max_input_bytes: int = 100_000
    max_output_bytes: int = 100_000
    timeout_seconds: float = 2.0


@dataclass(frozen=True)
class ToolResult:
    status: Status
    tool: str
    version: str
    result: Any = None
    message: str = ""
    source: str = "none"  # computed, cache, merged, or none when it did not run
    seconds: float = 0.0

    def payload(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "tool": self.tool,
            "version": self.version,
            "result": self.result,
            "message": self.message,
            "source": self.source,
            "seconds": round(self.seconds, 6),
        }


class ToolRegistry:
    """The tools this gateway may run. Only registered tools run; nothing is loaded by name."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValueError(f"tool already registered: {spec.name}")
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)


@dataclass
class ToolCounts:
    calls: int = 0
    executions: int = 0  # times a tool function actually ran
    cache_hits: int = 0
    merged: int = 0
    statuses: Counter[str] = field(default_factory=Counter)
    execution_seconds: float = 0.0
    queue_seconds: float = 0.0


@dataclass
class ToolStats:
    by_tool: dict[str, ToolCounts] = field(default_factory=dict)
    by_workload: dict[str, ToolCounts] = field(default_factory=dict)

    def tool(self, name: str) -> ToolCounts:
        return self.by_tool.setdefault(name, ToolCounts())

    def workload(self, name: str) -> ToolCounts:
        if name not in self.by_workload and len(self.by_workload) >= MAX_TRACKED_WORKLOADS:
            name = "other"
        return self.by_workload.setdefault(name, ToolCounts())


def validate(spec: ToolSpec, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """The arguments checked against the tool's parameters, ints accepted as floats. Raises
    ToolFailure(INVALID_ARGUMENTS) for unknown, missing or mistyped arguments."""
    unknown = set(arguments) - set(spec.params)
    if unknown:
        raise ToolFailure(Status.INVALID_ARGUMENTS, f"unknown arguments: {sorted(unknown)}")
    checked: dict[str, Any] = {}
    for name, param in spec.params.items():
        if name not in arguments:
            if param.required:
                raise ToolFailure(Status.INVALID_ARGUMENTS, f"missing argument: {name}")
            continue
        value = arguments[name]
        if param.type is float and isinstance(value, int) and not isinstance(value, bool):
            value = float(value)
        if isinstance(value, bool) and param.type is not bool:
            raise ToolFailure(Status.INVALID_ARGUMENTS, f"{name} must be {param.type.__name__}")
        if not isinstance(value, param.type):
            raise ToolFailure(Status.INVALID_ARGUMENTS, f"{name} must be {param.type.__name__}")
        checked[name] = value
    return checked


def canonical(arguments: Mapping[str, Any]) -> str:
    return json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class ToolRunner:
    """Runs registered tools for every agent. At most max_concurrent tool functions run at once
    and at most max_waiting calls wait for a slot; more get BUSY. A call that times out returns
    TIMEOUT at once, but its computation keeps its slot until it really ends, since a thread
    cannot be stopped: a runaway tool slows the queue instead of piling up hidden work. Bounding
    the work before it starts is each tool's job. PUBLIC results are cached and identical calls
    in flight share one execution."""

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        cache: RecordCache | None = None,
        max_concurrent: int = 4,
        max_waiting: int = 64,
        rate_limit: RateLimit | None = None,
        clock: Clock | None = None,
    ):
        if max_concurrent < 1 or max_waiting < 0:
            raise ValueError("need max_concurrent >= 1 and max_waiting >= 0")
        self.registry = registry
        self.cache = cache
        self.max_concurrent = max_concurrent
        self.max_waiting = max_waiting
        self._clock = clock or RealClock()
        self.limiter = RateLimiter(rate_limit, clock=self._clock) if rate_limit else None
        self._slots = asyncio.Semaphore(max_concurrent)
        self.waiting = 0
        self.running = 0
        self._merger = RequestMerger(self._execute)
        self.stats = ToolStats()

    async def run(
        self,
        name: str,
        arguments: Mapping[str, Any],
        *,
        workload: str = DEFAULT_WORKLOAD,
        agent: str = "anonymous",
    ) -> ToolResult:
        spec = self.registry.get(name)
        if spec is None:
            return ToolResult(Status.UNKNOWN_TOOL, name, "", message=f"no tool named {name}")
        counts = (self.stats.tool(name), self.stats.workload(workload))
        for c in counts:
            c.calls += 1
        result = await self._run(spec, arguments, workload, agent, counts)
        for c in counts:
            c.statuses[result.status.value] += 1
        return result

    async def _run(self, spec, arguments, workload, agent, counts) -> ToolResult:
        try:
            checked = validate(spec, arguments)
            text = canonical(checked)
        except ToolFailure as exc:
            return ToolResult(exc.status, spec.name, spec.version, message=str(exc))
        except (TypeError, ValueError) as exc:  # arguments that are not JSON
            return ToolResult(Status.INVALID_ARGUMENTS, spec.name, spec.version, message=str(exc))
        if len(text.encode()) > spec.max_input_bytes:
            return ToolResult(Status.TOO_LARGE, spec.name, spec.version, message="input too large")
        if spec.cache is not CacheScope.PUBLIC or self.cache is None:
            return await self._execute(None, spec, checked, workload, agent, counts)

        key = self._key(spec, checked, text)
        record = self.cache.get(key)
        if record is not None:
            for c in counts:
                c.cache_hits += 1
            return ToolResult(Status.OK, spec.name, spec.version, record.data, source="cache")
        joining = self._merger.in_flight(key)
        result = await self._merger.get(key, spec, checked, workload, agent, counts)
        if joining:
            for c in counts:
                c.merged += 1
            return ToolResult(**{**result.__dict__, "source": "merged"})
        return result

    def _key(self, spec: ToolSpec, checked: dict[str, Any], text: str) -> str:
        data = spec.data_version(checked) if spec.data_version else "-"
        digest = hashlib.sha256(text.encode()).hexdigest()
        return f"tool/{spec.name}@{spec.version}/{data}/{digest}"

    async def _execute(self, key, spec, checked, workload, agent, counts) -> ToolResult:
        if self.waiting >= self.max_waiting and self.running >= self.max_concurrent:
            return ToolResult(Status.BUSY, spec.name, spec.version, message="too many waiting")
        queued = self._clock.now()
        self.waiting += 1
        try:
            if self.limiter is not None:
                await self.limiter.acquire(workload, agent)
            await self._slots.acquire()
        finally:
            self.waiting -= 1
        self.running += 1
        start = self._clock.now()
        for c in counts:
            c.queue_seconds += start - queued
            c.executions += 1
        work = asyncio.ensure_future(asyncio.to_thread(spec.func, dict(checked)))
        work.add_done_callback(self._release)  # the slot frees only when the work really ends
        try:
            value = await asyncio.wait_for(asyncio.shield(work), spec.timeout_seconds)
        except TimeoutError:
            return self._done(spec, counts, start, Status.TIMEOUT, message="timed out")
        except ToolFailure as exc:
            return self._done(spec, counts, start, exc.status, message=str(exc))
        except Exception as exc:  # a bug in a tool must not take the gateway down
            return self._done(spec, counts, start, Status.ERROR, message=type(exc).__name__)
        try:
            output = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            return self._done(spec, counts, start, Status.ERROR, message="result is not JSON")
        if len(output.encode()) > spec.max_output_bytes:
            return self._done(spec, counts, start, Status.TOO_LARGE, message="output too large")
        if key is not None and self.cache is not None:
            fetched = datetime.now(UTC)
            self.cache.put(Record(key, value, spec.version, len(output.encode()), fetched))
        return self._done(spec, counts, start, Status.OK, result=value)

    def _release(self, _work: asyncio.Future[Any]) -> None:
        self.running -= 1
        self._slots.release()

    def _done(self, spec, counts, start, status, *, result=None, message="") -> ToolResult:
        seconds = self._clock.now() - start
        for c in counts:
            c.execution_seconds += seconds
        return ToolResult(status, spec.name, spec.version, result, message, "computed", seconds)

    async def close(self) -> None:
        await self._merger.close()
        if self.limiter is not None:
            self.limiter.close()