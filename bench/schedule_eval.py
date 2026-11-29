"""Many agents ask different questions about several long documents at the same moment, in an
order that alternates between documents (the worst order in F38). Measures how long the burst
takes, either directly against the backend or through the gateway, whose scheduling is fixed
when it starts. Restart the gateway with a fresh database for each setting:

  uv run python -m multi_agent_ai_systems --http 8000 --llm-model llama3.2-3b-16k:latest
      --llm-db sched.db [--llm-max-in-flight 1 [--prefix-affinity]]
  uv run python bench/schedule_eval.py --label <name of the setting>
  uv run python bench/schedule_eval.py --label direct --direct
"""

import argparse
import asyncio
import json
import statistics
import time
from datetime import date
from pathlib import Path

import httpx
from mcp import Client
from meeting_eval import SYSTEM, transcript
from prefix_eval import QUESTIONS, ask

from multi_agent_ai_systems.connectors.base import RateLimit
from multi_agent_ai_systems.connectors.openai_compatible import OpenAICompatibleProvider
from multi_agent_ai_systems.llm import GenerationRequest, Message, ProviderLimits

HERE = Path(__file__).parent
WORKLOAD = "schedule-team"


def messages(document: str, question: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": document},
        {"role": "user", "content": question},
    ]


async def warm(ollama: str, model: str, size: int) -> None:
    """Load the model and allocate its long context before timing (F38's first-request cost)."""
    async with httpx.AsyncClient(timeout=600) as client:
        await ask(client, ollama, model, "Hello.", "Say OK.")
        await ask(client, ollama, model, transcript(size, 1, "warm-up"), "Say OK.")


async def scheduler_stats(client: Client) -> dict:
    stats = (await client.call_tool("gateway_stats", {})).structured_content
    return (stats.get("inference") or {}).get("scheduler") or {}


async def burst(args, docs, order) -> tuple[float, list[dict]]:
    """Send every request at once, in the given arrival order; return the burst's wall-clock
    time and, per request, how long after the start it finished."""
    start = time.perf_counter()

    async def finish(result: dict, doc: str, name: str) -> dict:
        return {"doc": doc, "question": name, "done_after": time.perf_counter() - start, **result}

    if args.direct:
        provider = OpenAICompatibleProvider(
            args.url, args.model, limits=ProviderLimits(RateLimit(600, 60.0))
        )

        async def one(doc, name):
            request = GenerationRequest(
                tuple(Message(m["role"], m["content"]) for m in messages(docs[doc], QUESTIONS[name])),
                max_tokens=150,
            )
            completion = await provider.generate(request)
            return await finish({"source": "direct", "answer": completion.text}, doc, name)

        try:
            tasks = []
            for doc, name in order:
                tasks.append(asyncio.create_task(one(doc, name)))
                await asyncio.sleep(0.02)  # keep the arrival order
            rows = await asyncio.gather(*tasks)
        finally:
            await provider.aclose()
        return time.perf_counter() - start, list(rows)

    async with Client(args.gateway) as client:
        before = await scheduler_stats(client)

        async def one(doc, name):
            arguments = {
                "messages": messages(docs[doc], QUESTIONS[name]),
                "max_tokens": 150,
                "workload": WORKLOAD,
                "agent_id": f"agent-{doc}-{name}",
            }
            result = await client.call_tool("generate", arguments)
            if result.is_error:
                return await finish({"source": "error", "answer": result.content[0].text}, doc, name)
            a = result.structured_content
            return await finish({"source": a["source"], "answer": a["text"]}, doc, name)

        tasks = []
        for doc, name in order:
            tasks.append(asyncio.create_task(one(doc, name)))
            await asyncio.sleep(0.02)  # keep the arrival order
        rows = await asyncio.gather(*tasks)
        seconds = time.perf_counter() - start
        after = await scheduler_stats(client)
    for name in ("queued", "reordered", "max_queue"):
        if name in after:
            print(f"  scheduler {name}: {after[name] - before.get(name, 0) if name != 'max_queue' else after[name]}")
    return seconds, list(rows)


async def run(args) -> list[dict]:
    documents = [chr(ord("A") + i) for i in range(args.docs)]
    docs = {d: transcript(args.size, 1, f"doc {d} ({args.label})") for d in documents}
    order = [(doc, name) for name in QUESTIONS for doc in documents]  # interleaved arrival
    await warm(args.ollama, args.model, args.size)
    seconds, rows = await burst(args, docs, order)
    times = sorted(r["done_after"] for r in rows)
    errors = sum(r["source"] == "error" for r in rows)
    print(
        f"{args.label}: {len(rows)} requests about {args.docs} documents in {seconds:.2f} s; "
        f"finished after median {statistics.median(times):.2f} s, "
        f"95th percentile {times[int(0.95 * (len(times) - 1))]:.2f} s, "
        f"last {times[-1]:.2f} s; errors {errors}"
    )
    return [{"label": args.label, "size": args.size, **r} for r in rows]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--label", required=True, help="name of the setting, used in the results")
    parser.add_argument("--direct", action="store_true", help="call the backend, not the gateway")
    parser.add_argument("--docs", type=int, default=6)
    parser.add_argument("--size", type=int, default=14_000)
    parser.add_argument("--model", default="llama3.2-3b-16k:latest")
    parser.add_argument("--url", default="http://localhost:11434/v1")
    parser.add_argument("--ollama", default="http://localhost:11434")
    parser.add_argument("--gateway", default="http://127.0.0.1:8000/mcp")
    args = parser.parse_args()

    rows = asyncio.run(run(args))
    out = HERE / "results" / f"schedule-{args.label}-{date.today()}.jsonl"
    out.parent.mkdir(exist_ok=True)
    out.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    print(f"wrote {out}")


if __name__ == "__main__":
    main()