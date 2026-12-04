"""ToolRunner: validation, limits, caching and merging, apart from any model."""

import asyncio
import threading
import time

from multi_agent_ai_systems.cache import RecordCache
from multi_agent_ai_systems.tools import (
    CacheScope,
    Param,
    Status,
    ToolFailure,
    ToolRegistry,
    ToolRunner,
    ToolSpec,
)


def runner(*specs, **kwargs) -> ToolRunner:
    registry = ToolRegistry()
    for spec in specs:
        registry.register(spec)
    return ToolRunner(registry, **kwargs)


def add(args):
    return args["a"] + args["b"]


ADD = ToolSpec("add", "1", "Adds two numbers.", {"a": Param(float), "b": Param(float)}, add)


class SlowLookup:
    """A cacheable, read-only test tool with a real cost, standing in for an expensive one."""

    def __init__(self, seconds=0.05):
        self.seconds, self.calls = seconds, 0
        self.lock = threading.Lock()

    def __call__(self, args):
        with self.lock:
            self.calls += 1
        time.sleep(self.seconds)
        return {"key": args["key"], "value": len(args["key"])}

    def spec(self, **changes):
        fields = {
            "name": "lookup",
            "version": "1",
            "description": "Reads a value.",
            "params": {"key": Param(str)},
            "func": self,
            "cache": CacheScope.PUBLIC,
            **changes,
        }
        return ToolSpec(**fields)


async def test_a_registered_tool_runs_and_reports_ok():
    result = await runner(ADD).run("add", {"a": 2, "b": 3.5})
    assert (result.status, result.result, result.source) == (Status.OK, 5.5, "computed")


async def test_unknown_tools_and_bad_arguments_are_refused_without_running():
    tools = runner(ADD)
    assert (await tools.run("rm", {})).status is Status.UNKNOWN_TOOL
    for bad in ({"a": 1}, {"a": 1, "b": 2, "c": 3}, {"a": "1", "b": 2}, {"a": True, "b": 2}):
        assert (await tools.run("add", bad)).status is Status.INVALID_ARGUMENTS
    assert tools.stats.tool("add").executions == 0


async def test_a_tool_says_when_it_cannot_do_a_task():
    def refuse(args):
        raise ToolFailure(Status.UNSUPPORTED, "no such unit")

    spec = ToolSpec("refuse", "1", "Refuses.", {}, refuse)
    result = await runner(spec).run("refuse", {})
    assert (result.status, result.message) == (Status.UNSUPPORTED, "no such unit")
    assert result.result is None


async def test_a_crashing_tool_returns_error_without_its_message():
    def crash(args):
        raise RuntimeError("secret detail")

    result = await runner(ToolSpec("crash", "1", "Crashes.", {}, crash)).run("crash", {})
    assert (result.status, result.message) == (Status.ERROR, "RuntimeError")


async def test_input_and_output_limits():
    tools = runner(
        ToolSpec("echo", "1", "Echoes.", {"s": Param(str)}, lambda a: a["s"] * 10,
                 max_input_bytes=100, max_output_bytes=500)
    )
    assert (await tools.run("echo", {"s": "x" * 200})).status is Status.TOO_LARGE
    assert (await tools.run("echo", {"s": "x" * 60})).status is Status.TOO_LARGE  # 600 out
    assert (await tools.run("echo", {"s": "x" * 10})).status is Status.OK


async def test_public_results_are_cached_and_cheap_tools_are_not():
    lookup = SlowLookup(0)
    tools = runner(lookup.spec(), ADD, cache=RecordCache(1_000_000))
    first = await tools.run("lookup", {"key": "abc"})
    second = await tools.run("lookup", {"key": "abc"}, workload="team-b")
    assert (first.source, second.source, lookup.calls) == ("computed", "cache", 1)
    await tools.run("add", {"a": 1, "b": 2})
    await tools.run("add", {"a": 1, "b": 2})
    assert tools.stats.tool("add").executions == 2  # NONE scope: computed every time


async def test_identical_calls_in_flight_share_one_execution():
    lookup = SlowLookup(0.05)
    tools = runner(lookup.spec(), cache=RecordCache(1_000_000))
    results = await asyncio.gather(*(tools.run("lookup", {"key": "k"}) for _ in range(5)))
    assert lookup.calls == 1
    assert sorted(r.source for r in results) == ["computed", "merged", "merged", "merged", "merged"]


async def test_a_new_version_does_not_reuse_old_results():
    lookup = SlowLookup(0)
    cache = RecordCache(1_000_000)
    await runner(lookup.spec(), cache=cache).run("lookup", {"key": "k"})
    await runner(lookup.spec(version="2"), cache=cache).run("lookup", {"key": "k"})
    assert lookup.calls == 2


async def test_a_timed_out_computation_keeps_its_slot_until_it_ends():
    lookup = SlowLookup(0.3)
    tools = runner(lookup.spec(cache=CacheScope.NONE, timeout_seconds=0.05), max_concurrent=1)
    result = await tools.run("lookup", {"key": "k"})
    assert result.status is Status.TIMEOUT
    assert tools.running == 1  # still computing in its thread
    await asyncio.sleep(0.4)
    assert tools.running == 0


async def test_too_many_waiting_calls_get_busy():
    lookup = SlowLookup(0.1)
    tools = runner(lookup.spec(cache=CacheScope.NONE), max_concurrent=1, max_waiting=1)
    results = await asyncio.gather(*(tools.run("lookup", {"key": str(i)}) for i in range(3)))
    assert sorted(r.status.value for r in results) == ["busy", "ok", "ok"]


async def test_statistics_are_kept_per_tool_and_workload():
    tools = runner(ADD)
    await tools.run("add", {"a": 1, "b": 2}, workload="team-a")
    await tools.run("add", {"a": 1}, workload="team-a")
    counts = tools.stats.workload("team-a")
    assert (counts.calls, counts.executions) == (2, 1)
    assert counts.statuses == {"ok": 1, "invalid_arguments": 1}