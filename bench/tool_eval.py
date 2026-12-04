"""F44: deterministic local tools against the model, as pre-registered in bench/README.md.

Start a fresh gateway with the model and the tools (memory only, so nothing is reused from an
earlier run; a high request limit, since the model is local):
    uv run python -m multi_agent_ai_systems --http 8000 --llm-model llama3.2:3b \
        --tools --llm-rpm 6000
Then:
    uv run python bench/tool_eval.py
Modes: A model directly, B gateway generate, C1 typed tools with structured arguments, C2 model
plans a tool call then the tool runs, D shared execution of a cacheable test tool in-process.
"""

import argparse
import asyncio
import json
import random
import re
import statistics
import time
from collections import Counter
from datetime import date
from fractions import Fraction
from pathlib import Path

from mcp import Client
from tool_tasks import PLANNER, SEED

from multi_agent_ai_systems.cache import RecordCache
from multi_agent_ai_systems.connectors.base import RateLimit
from multi_agent_ai_systems.connectors.openai_compatible import OpenAICompatibleProvider
from multi_agent_ai_systems.llm import GenerationRequest, Message, ProviderLimits
from multi_agent_ai_systems.tools import (
    CacheScope,
    Param,
    Status,
    ToolFailure,
    ToolRegistry,
    ToolRunner,
    ToolSpec,
)

HERE = Path(__file__).parent
ANSWER_TOKENS = 64
PLAN_TOKENS = 160
ANSWERS, TOOL_CALLS = "f44-answers", "f44-tools"
PLANNER_WL, FALLBACK = "f44-planner", "f44-fallback"
TOOLS = {"arithmetic", "unit_convert", "json_extract"}
NUMBER = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")
LLM_FIELDS = ("calls", "cache_hits", "merged", "prompt_tokens_spent", "completion_tokens_spent")


def correct(expected: dict, reply) -> bool:
    """The pre-registered scoring rule (bench/README.md, F44 plan)."""
    if reply is None:
        return False
    text = str(reply)
    if "number" in expected:
        found = NUMBER.search(text.replace(",", ""))
        if found is None:
            return False
        truth = Fraction(expected["number"])
        return abs(Fraction(found.group()) - truth) <= Fraction(5, 10**5) + abs(truth) / 10**9
    return text.strip().strip("'\"").rstrip(".").strip("'\"") == expected["text"]


def schedule(tasks: list[dict]) -> dict[str, list[dict]]:
    """Each agent's requests in its own fixed random order."""
    by_agent: dict[str, list[dict]] = {}
    for task in tasks:
        for agent in task["agents"]:
            by_agent.setdefault(agent, []).append(task)
    for n, agent in enumerate(sorted(by_agent)):
        random.Random(SEED + n).shuffle(by_agent[agent])
    return by_agent


async def run_agents(by_agent: dict[str, list[dict]], call) -> tuple[list[dict], float]:
    """Agents run at the same time; each sends its requests one after another."""

    async def agent_loop(agent: str, tasks: list[dict]) -> list[dict]:
        rows = []
        for task in tasks:
            start = time.perf_counter()
            row = await call(agent, task)
            row.update(agent=agent, id=task["id"], kind=task["kind"])
            row["seconds"] = time.perf_counter() - start
            if "correct" not in row:
                row["correct"] = correct(task["expected"], row.get("reply"))
            rows.append(row)
        return rows

    start = time.perf_counter()
    results = await asyncio.gather(*(agent_loop(a, t) for a, t in by_agent.items()))
    return [row for rows in results for row in rows], time.perf_counter() - start


# --- talking to the gateway -----------------------------------------------------------------


async def gateway_stats(client: Client) -> dict:
    return (await client.call_tool("gateway_stats", {})).structured_content


def llm_counts(stats: dict, workload: str) -> Counter:
    counts = ((stats.get("inference") or {}).get("workloads") or {}).get(workload) or {}
    return Counter({name: counts.get(name, 0) for name in LLM_FIELDS})


def all_model_calls(stats: dict) -> int:
    workloads = (stats.get("inference") or {}).get("workloads") or {}
    return sum(counts["calls"] for counts in workloads.values())


def tool_counts(stats: dict, workload: str) -> Counter:
    counts = ((stats.get("tools") or {}).get("workloads") or {}).get(workload) or {}
    found = Counter({k: counts.get(k, 0) for k in ("calls", "executions", "cache_hits", "merged")})
    found.update({f"status {s}": n for s, n in (counts.get("statuses") or {}).items()})
    return found


async def generate(client, prompt, *, workload, agent, max_tokens, system=None):
    messages = [{"role": "system", "content": system}] if system else []
    messages.append({"role": "user", "content": prompt})
    args = {"messages": messages, "max_tokens": max_tokens, "workload": workload, "agent_id": agent}
    result = await client.call_tool("generate", args)
    if result.is_error:
        return None, "error"
    return result.structured_content["text"], result.structured_content["source"]


async def run_tool(client, tool, arguments, *, workload, agent):
    result = await client.call_tool(tool, {**arguments, "workload": workload, "agent_id": agent})
    if result.is_error:  # arguments the MCP schema refused, e.g. a string for a number
        return "error", None
    payload = result.structured_content
    value = payload["result"]["value"] if payload["status"] == "ok" else None
    return payload["status"], value


def parse_plan(reply: str | None, task: dict) -> tuple[str, dict] | None:
    """The planner's tool call, or None if it is not one. For json_extract the agent attaches
    the document it already holds; the planner gives only the pointer."""
    if not reply or "{" not in reply or "}" not in reply:
        return None
    try:
        plan = json.loads(reply[reply.index("{") : reply.rindex("}") + 1])
    except ValueError:
        return None
    if not isinstance(plan, dict) or plan.get("tool") not in TOOLS:
        return None
    arguments = plan.get("arguments")
    if not isinstance(arguments, dict):
        return None
    if plan["tool"] == "json_extract":
        document = task["arguments"].get("document")
        if document is None or not isinstance(arguments.get("pointer"), str):
            return None
        arguments = {"document": document, "pointer": arguments["pointer"]}
    return plan["tool"], arguments


# --- modes A, B, C1, C2 ---------------------------------------------------------------------


async def mode_a(by_agent, provider):
    async def call(agent, task):
        request = GenerationRequest((Message("user", task["prompt"]),), max_tokens=ANSWER_TOKENS)
        completion = await provider.generate(request)
        return {
            "reply": completion.text,
            "prompt_tokens": completion.prompt_tokens,
            "completion_tokens": completion.completion_tokens,
        }

    rows, seconds = await run_agents(by_agent, call)
    extra = {
        "model calls": len(rows),
        "tokens": f"{sum(r['prompt_tokens'] for r in rows)} in + "
        f"{sum(r['completion_tokens'] for r in rows)} out",
    }
    return rows, seconds, extra


async def mode_b(by_agent, client):
    async def call(agent, task):
        reply, source = await generate(
            client, task["prompt"], workload=ANSWERS, agent=agent, max_tokens=ANSWER_TOKENS
        )
        return {"reply": reply, "source": source}

    before = await gateway_stats(client)
    rows, seconds = await run_agents(by_agent, call)
    spent = llm_counts(await gateway_stats(client), ANSWERS) - llm_counts(before, ANSWERS)
    sources = dict(Counter(r["source"] for r in rows))
    return rows, seconds, {"gateway LLM": dict(spent), "sources": sources}


async def mode_c1(by_agent, client):
    async def call(agent, task):
        status, value = await run_tool(
            client, task["tool"], task["arguments"], workload=TOOL_CALLS, agent=agent
        )
        return {"reply": value, "status": status}

    before = await gateway_stats(client)
    rows, seconds = await run_agents(by_agent, call)
    after = await gateway_stats(client)
    return rows, seconds, {
        "model calls during C1": all_model_calls(after) - all_model_calls(before),
        "tools": dict(tool_counts(after, TOOL_CALLS) - tool_counts(before, TOOL_CALLS)),
    }


async def mode_c2(by_agent, client):
    async def call(agent, task):
        plan_reply, plan_source = await generate(
            client, task["prompt"], workload=PLANNER_WL, agent=agent,
            max_tokens=PLAN_TOKENS, system=PLANNER,
        )
        plan = parse_plan(plan_reply, task)
        if plan is None:
            status, value = "plan_failed", None
        else:
            status, value = await run_tool(client, *plan, workload=PLANNER_WL, agent=agent)
        ok = status == "ok" and correct(task["expected"], value)
        row = {
            "plan_source": plan_source,
            "planned_tool": plan[0] if plan else None,
            "status": status,
            "reply": value,
            "correct": ok,
            "correct_with_fallback": ok,
        }
        if status != "ok":  # the agent sees the failure and asks the model instead
            reply, source = await generate(
                client, task["prompt"], workload=FALLBACK, agent=agent, max_tokens=ANSWER_TOKENS
            )
            row.update(fallback_source=source, fallback_reply=reply)
            row["correct_with_fallback"] = correct(task["expected"], reply)
        return row

    before = await gateway_stats(client)
    rows, seconds = await run_agents(by_agent, call)
    after = await gateway_stats(client)
    fixed = sum(r["correct_with_fallback"] for r in rows)
    return rows, seconds, {
        "accuracy with fallback": f"{fixed}/{len(rows)}",
        "planning LLM": dict(llm_counts(after, PLANNER_WL) - llm_counts(before, PLANNER_WL)),
        "fallback LLM": dict(llm_counts(after, FALLBACK) - llm_counts(before, FALLBACK)),
        "plan statuses": dict(Counter(r["status"] for r in rows)),
        "tools": dict(tool_counts(after, PLANNER_WL) - tool_counts(before, PLANNER_WL)),
    }


# --- mode D: shared execution of a cacheable read-only tool, in-process ---------------------


def make_dataset(rows: int = 200_000) -> list[tuple[str, int]]:
    rng = random.Random(SEED)
    return [(f"cat{rng.randrange(50):02d}", rng.randint(1, 1000)) for _ in range(rows)]


def aggregate(data):
    def run(args):
        values = [amount for category, amount in data if category == args["category"]]
        if not values:
            raise ToolFailure(Status.UNSUPPORTED, "no such category")
        stat = args["stat"]
        if stat == "sum":
            return {"value": sum(values)}
        if stat == "count":
            return {"value": len(values)}
        if stat == "mean":
            return {"value": str(Fraction(sum(values), len(values)))}
        raise ToolFailure(Status.INVALID_ARGUMENTS, "stat must be sum, count or mean")

    return run


async def mode_d_once(scope: CacheScope, data, requests_by_agent):
    spec = ToolSpec(
        "aggregate", "1", "Aggregates the test dataset.",
        {"category": Param(str), "stat": Param(str)}, aggregate(data), cache=scope,
        timeout_seconds=30.0,
    )
    registry = ToolRegistry()
    registry.register(spec)
    runner = ToolRunner(registry, cache=RecordCache(16_000_000))

    async def agent_loop(agent, requests):
        return [
            (args, await runner.run("aggregate", args, workload="f44-d", agent=agent))
            for args in requests
        ]

    cpu, start = time.process_time(), time.perf_counter()
    results = await asyncio.gather(*(agent_loop(a, r) for a, r in requests_by_agent.items()))
    wall, cpu = time.perf_counter() - start, time.process_time() - cpu
    await runner.close()
    counts = runner.stats.tool("aggregate")
    values = {json.dumps(args, sort_keys=True): res.result for rs in results for args, res in rs}
    return {
        "wall seconds": round(wall, 3),
        "cpu seconds": round(cpu, 3),
        "calls": counts.calls,
        "executions": counts.executions,
        "cache hits": counts.cache_hits,
        "merged": counts.merged,
        "statuses": dict(counts.statuses),
    }, values


async def mode_d():
    data = make_dataset()
    combos = [{"category": f"cat{c:02d}", "stat": s} for c in range(10)
              for s in ("sum", "count", "mean")]  # 30 distinct requests
    requests = combos * 2  # each asked twice: half the 60 requests repeat an earlier one
    random.Random(SEED).shuffle(requests)
    by_agent = {f"agent-{n + 1}": requests[n * 20 : (n + 1) * 20] for n in range(3)}
    shared, shared_values = await mode_d_once(CacheScope.PUBLIC, data, by_agent)
    alone, alone_values = await mode_d_once(CacheScope.NONE, data, by_agent)
    return {"PUBLIC (cache and merging)": shared, "NONE": alone,
            "same results": shared_values == alone_values}


# --- running and reporting ------------------------------------------------------------------


def report(mode: str, rows: list[dict], seconds: float, extra: dict) -> None:
    kinds = sorted({r["kind"] for r in rows})
    per_kind = ", ".join(
        f"{k} {sum(r['correct'] for r in rows if r['kind'] == k)}/"
        f"{sum(r['kind'] == k for r in rows)}" for k in kinds
    )
    times = [r["seconds"] for r in rows]
    print(
        f"\n== {mode}: accuracy {sum(r['correct'] for r in rows)}/{len(rows)} ({per_kind}); "
        f"wall {seconds:.1f} s, median request {statistics.median(times):.3f} s"
    )
    for name, value in extra.items():
        print(f"   {name}: {value}")


async def main_async(args) -> None:
    lines = (HERE / "tool-tasks.jsonl").read_text("utf-8").splitlines()
    tasks = [json.loads(line) for line in lines]
    by_agent = schedule(tasks)
    limits = ProviderLimits(RateLimit(6000, 60.0))
    provider = OpenAICompatibleProvider(args.url, args.model, limits=limits)
    rows: list[dict] = []
    try:
        async with Client(args.gateway) as client:
            stats = await gateway_stats(client)
            llm = stats.get("inference") or {}
            if llm.get("model") != args.model or stats.get("tools") is None:
                raise SystemExit(f"start the gateway with --llm-model {args.model} --tools")
            if all_model_calls(stats):
                print("warning: the gateway already called the model; restart it for a clean run")
            warm = GenerationRequest((Message("user", "Say OK."),), max_tokens=5)
            await provider.generate(warm)  # load the model before anything is timed
            await generate(client, "Say OK.", workload="f44-warmup", agent="warmup", max_tokens=5)
            modes = {
                "A": lambda: mode_a(by_agent, provider),
                "B": lambda: mode_b(by_agent, client),
                "C1": lambda: mode_c1(by_agent, client),
                "C2": lambda: mode_c2(by_agent, client),
            }
            for mode in [m for m in args.modes if m in modes]:
                mode_rows, seconds, extra = await modes[mode]()
                report(mode, mode_rows, seconds, extra)
                rows += [{"mode": mode, **r} for r in mode_rows]
    finally:
        await provider.aclose()
    if "D" in args.modes:
        print("\n== D: shared execution of a cacheable test tool (in-process)")
        for name, value in (await mode_d()).items():
            print(f"   {name}: {value}")
    out = HERE / "results" / f"f44-{args.label}-{date.today()}.jsonl"
    out.parent.mkdir(exist_ok=True)
    out.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    print(f"\nwrote {out}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--gateway", default="http://127.0.0.1:8000/mcp")
    parser.add_argument("--url", default="http://localhost:11434/v1")
    parser.add_argument("--model", default="llama3.2:3b")
    parser.add_argument("--modes", nargs="+", default=["A", "B", "C1", "C2", "D"])
    parser.add_argument("--label", default="run")
    asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    main()