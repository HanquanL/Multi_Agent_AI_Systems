"""Several agents send requests at the same moment about one meeting transcript. Three waves,
each sent all at once: a first wave with duplicated requests, the same wave again, and the same
intents reworded. Runs direct calls, the gateway with exact-match reuse, and the gateway with
semantic reuse, and reports each wave's wall-clock time, model calls and tokens.

Start the gateway first, with a fresh database:
  Remove-Item meeting.db* -ErrorAction SilentlyContinue
  uv run python -m multi_agent_ai_systems --http 8000 --llm-model llama3.2:3b
      --llm-db meeting.db --semantic semantic-team=active --min-similarity 0.8
      --judge-model qwen2.5:3b
Then:
  uv run python bench/concurrency_eval.py --model llama3.2:3b --sizes 1000
"""

import argparse
import asyncio
import json
import time
from collections import Counter
from datetime import date
from pathlib import Path

from mcp import Client
from meeting_eval import (
    ASK_DEADLINE,
    DEADLINE,
    MODES,
    OWNER,
    REPORT,
    REPORT_REWORDED,
    Step,
    call_direct,
    call_gateway,
    correct,
    flush,
    gateway_totals,
    transcript,
    warm,
)

from multi_agent_ai_systems.connectors.base import RateLimit
from multi_agent_ai_systems.connectors.openai_compatible import OpenAICompatibleProvider
from multi_agent_ai_systems.llm import ProviderLimits

HERE = Path(__file__).parent
OWNER_Q = "Who owns the database migration?"
BUDGET_Q = "What budget was approved for the database migration?"
REPORT_AGAIN = (
    "Please prepare a full report on this meeting with its decisions, owners, dates "
    "and open items."
)
FIRST_WAVE = [
    *(Step("report", f"agent-{i}", 1, REPORT, 1200) for i in range(3)),
    Step("report reworded", "agent-3", 1, REPORT_REWORDED, 1200),
    *(Step("deadline", f"agent-{i}", 1, ASK_DEADLINE, 100, (DEADLINE[1],)) for i in (4, 5)),
    Step("owner", "agent-6", 1, OWNER_Q, 100, (OWNER,)),
    Step("budget", "agent-7", 1, BUDGET_Q, 100, ("48,000",)),
]
WAVES = {
    "first wave": FIRST_WAVE,
    "same again": FIRST_WAVE,
    "reworded": [
        *(Step("report", f"agent-{i}", 1, REPORT_AGAIN, 1200) for i in range(3)),
        *(
            Step("deadline", f"agent-{i}", 1, "When is the database migration due?", 100,
                 (DEADLINE[1],))
            for i in (4, 5)
        ),
        Step("owner", "agent-6", 1, "Which person is responsible for the database migration?",
             100, (OWNER,)),
        Step("budget", "agent-7", 1, "How much money was approved for the database migration?",
             100, ("48,000",)),
    ],
}


async def send_wave(steps, text, workload, provider, client):
    """Send every request of the wave at once; return the wave's wall-clock time and results."""

    async def one(step):
        if workload is None:
            return await call_direct(provider, text, step)
        return await call_gateway(client, workload, text, step)

    start = time.perf_counter()
    results = await asyncio.gather(*(one(step) for step in steps))
    return time.perf_counter() - start, results


async def stats_of(client):
    return gateway_totals((await client.call_tool("gateway_stats", {})).structured_content)


async def run(url, gateway_url, model, sizes, modes):
    provider = OpenAICompatibleProvider(url, model, limits=ProviderLimits(RateLimit(600, 60.0)))
    rows = []
    try:
        async with Client(gateway_url) as client:
            for size in sizes:
                print(f"\n=== transcript about {size} tokens")
                for mode in modes:
                    workload = MODES[mode]
                    text = transcript(size, 1, mode)
                    if mode == "gateway-semantic":
                        await warm(url)
                    await flush(provider)
                    for wave, steps in WAVES.items():
                        before = await stats_of(client)
                        seconds, results = await send_wave(steps, text, workload, provider, client)
                        after = await stats_of(client)
                        if workload is None:
                            spent = Counter(
                                calls=len(results),
                                prompt_tokens_spent=sum(r["prompt_tokens"] for r in results),
                                completion_tokens_spent=sum(
                                    r["completion_tokens"] for r in results
                                ),
                            )
                        else:
                            spent = after - before
                        checks = [correct(s, r["answer"]) for s, r in zip(steps, results, strict=True)]
                        checked = [c for c in checks if c is not None]
                        sources = Counter(r["source"] for r in results)
                        slowest = max(r["seconds"] for r in results)
                        print(
                            f"  {mode:<16} {wave:<11} {len(steps)} requests in {seconds:5.2f} s "
                            f"(slowest {slowest:5.2f} s), model calls {spent['calls']}, tokens "
                            f"{spent['prompt_tokens_spent']} in + "
                            f"{spent['completion_tokens_spent']} out, judge calls "
                            f"{spent['judge_calls']}, correct {sum(checked)}/{len(checked)}  "
                            f"{dict(sources)}"
                        )
                        for step, result, check in zip(steps, results, checks, strict=True):
                            rows.append(
                                {
                                    "size": size,
                                    "mode": mode,
                                    "wave": wave,
                                    "wave_seconds": seconds,
                                    "scenario": step.scenario,
                                    "agent": step.agent,
                                    "correct": check,
                                    **result,
                                }
                            )
    finally:
        await provider.aclose()
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="http://localhost:11434/v1")
    parser.add_argument("--gateway", default="http://127.0.0.1:8000/mcp")
    parser.add_argument("--model", default="llama3.2:3b")
    parser.add_argument("--sizes", type=int, nargs="+", default=[1000])
    parser.add_argument("--modes", nargs="+", choices=list(MODES), default=list(MODES))
    args = parser.parse_args()

    rows = asyncio.run(run(args.url, args.gateway, args.model, args.sizes, args.modes))
    label = "+".join(args.modes)
    name = f"concurrency-{args.model.replace(':', '_')}-{label}-{date.today()}.jsonl"
    out = HERE / "results" / name
    out.parent.mkdir(exist_ok=True)
    out.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    print(f"\nwrote {out}")


if __name__ == "__main__":
    main()