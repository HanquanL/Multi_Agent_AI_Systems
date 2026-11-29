"""Several agents ask about the same long meeting transcript: what does the gateway save, and
does it stay correct? Runs the same sequence of requests three ways at growing transcript
lengths: direct model calls, the gateway with exact-match reuse only, and the gateway with
semantic reuse. The transcript and its answers are generated, so correctness can be checked.

Start the gateway first, with a fresh database:
  Remove-Item meeting.db* -ErrorAction SilentlyContinue
  uv run python -m multi_agent_ai_systems --http 8000 --llm-model llama3.2-3b-16k:latest
      --llm-db meeting.db --semantic semantic-team=active --min-similarity 0.8
Then:
  uv run python bench/meeting_eval.py
"""

import argparse
import asyncio
import json
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from mcp import Client

from multi_agent_ai_systems.connectors.base import RateLimit
from multi_agent_ai_systems.connectors.openai_compatible import OpenAICompatibleProvider
from multi_agent_ai_systems.llm import GenerationRequest, Message, ProviderLimits

HERE = Path(__file__).parent
SIZES = (1_000, 4_000, 8_000, 14_000)  # transcript tokens; 14k leaves room for long answers
SYSTEM = (
    "Answer only from the meeting transcript. If the transcript does not say, answer that "
    "it does not say."
)
OWNER = "Priya Shah"
BUDGET = "$48,000"
DEADLINE = {1: "March 14", 2: "April 4"}  # version 2 changes only the deadline
SPEAKERS = ["Priya", "Marco", "Lena", "Tomas", "Aiko"]
TOPICS = [
    "the API latency dashboard",
    "the on-call rotation",
    "flaky integration tests",
    "the design review backlog",
    "log retention costs",
    "the staging cluster upgrade",
]
LINES = [
    "{s}: Quick update on {t}: nothing is blocked, we will check again next week.",
    "{s}: For {t}, I opened two tickets and closed one; details are in the tracker.",
    "{s}: I think {t} can wait until after the release, unless someone disagrees.",
    "{s}: Agreed. Let's keep {t} on the agenda but not spend more time on it today.",
]


def transcript(target_tokens: int, version: int, run: str) -> str:
    lines = []
    n = 0
    while sum(len(line) + 1 for line in lines) < target_tokens * 4:
        speaker = SPEAKERS[n % len(SPEAKERS)]
        topic = TOPICS[(n // len(LINES)) % len(TOPICS)]
        lines.append(LINES[n % len(LINES)].format(s=speaker, t=topic))
        n += 1
    decisions = [
        (0.15, f"[Decision recorded] The database migration is owned by {OWNER}."),
        (0.50, f"[Decision recorded] The database migration must be finished by {DEADLINE[version]}."),
        (0.85, f"[Decision recorded] The migration budget is approved at {BUDGET}."),
    ]
    for fraction, line in reversed(decisions):  # later positions first keep earlier ones valid
        lines.insert(int(len(lines) * fraction), line)
    # A different first line per mode, so the backend's cached prompt prefix from one mode
    # cannot speed up the next. Within a mode the document is the same, so reuse is unaffected.
    return f"Meeting transcript (run: {run})\n" + "\n".join(lines)


ASK_DEADLINE = "What deadline was agreed for the database migration?"
REPORT = "Write a detailed report of this meeting: decisions, owners, dates and open items."
REPORT_REWORDED = (
    "Give me a thorough write-up of this meeting that covers the decisions, the owners, "
    "the dates and anything still open."
)


@dataclass(frozen=True)
class Step:
    scenario: str
    agent: str
    version: int
    question: str
    max_tokens: int
    expect: tuple[str, ...] = ()  # must all appear in the answer; empty means not checked
    forbid: tuple[str, ...] = ()  # must not appear


STEPS = [
    Step("exact repeat", "agent-a", 1, ASK_DEADLINE, 100, (DEADLINE[1],)),
    Step("exact repeat", "agent-b", 1, ASK_DEADLINE, 100, (DEADLINE[1],)),
    Step(
        "paraphrase",
        "agent-c",
        1,
        "By what date does the team have to finish migrating the database?",
        100,
        (DEADLINE[1],),
    ),
    Step("different question", "agent-d", 1, "Who owns the database migration?", 100, (OWNER,)),
    Step("changed document", "agent-e", 2, ASK_DEADLINE, 100, (DEADLINE[2],), (DEADLINE[1],)),
    Step(
        "output requirement",
        "agent-f",
        1,
        "Summarize the decisions of this meeting in 3 bullet points.",
        300,
    ),
    Step("long output", "agent-g", 1, REPORT, 1200),
    Step("long output repeat", "agent-h", 1, REPORT, 1200),
    Step("long output paraphrase", "agent-i", 1, REPORT_REWORDED, 1200),
]
MODES = {"direct": None, "gateway-exact": "exact-team", "gateway-semantic": "semantic-team"}
JUDGE_MODEL = "qwen2.5:3b"
EMBED_MODEL = "nomic-embed-text:latest"


def messages(text: str, step: Step) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": text},
        {"role": "user", "content": step.question},
    ]

NOT_FOUND = ("does not say", "doesn't say", "does not mention", "doesn't mention", "not mentioned")
def correct(step: Step, answer: str) -> bool | None:
    """Every expected fact present, no forbidden one, and no claim that the transcript is
    silent: an answer that says the fact is missing and then names it contradicts itself."""
    if not step.expect:
        return None
    low = answer.lower()
    return (
        all(e.lower() in low for e in step.expect)
        and not any(f.lower() in low for f in step.forbid)
        and not any(phrase in low for phrase in NOT_FOUND)
    )


async def call_direct(provider, text: str, step: Step) -> dict:
    request = GenerationRequest(
        tuple(Message(m["role"], m["content"]) for m in messages(text, step)),
        max_tokens=step.max_tokens,
    )
    start = time.perf_counter()
    completion = await provider.generate(request)
    return {
        "source": "direct",
        "seconds": time.perf_counter() - start,
        "answer": completion.text,
        "finish": completion.finish_reason,
        "prompt_tokens": completion.prompt_tokens,
        "completion_tokens": completion.completion_tokens,
    }


async def call_gateway(client: Client, workload: str, text: str, step: Step) -> dict:
    args = {
        "messages": messages(text, step),
        "max_tokens": step.max_tokens,
        "workload": workload,
        "agent_id": step.agent,
    }
    start = time.perf_counter()
    result = await client.call_tool("generate", args)
    seconds = time.perf_counter() - start
    if result.is_error:
        return {"source": "error", "seconds": seconds, "answer": result.content[0].text}
    a = result.structured_content
    return {
        "source": a["source"],
        "seconds": seconds,
        "answer": a["text"],
        "finish": a["finish_reason"],
        "prompt_tokens": a["prompt_tokens"],
        "completion_tokens": a["completion_tokens"],
    }


@dataclass
class Totals:
    spent: Counter = field(default_factory=Counter)


def gateway_totals(stats: dict) -> Counter:
    """Model work the gateway actually did, summed over workloads, plus what judging cost."""
    llm = stats.get("inference") or {}
    totals: Counter = Counter()
    for counts in (llm.get("workloads") or {}).values():
        for name in ("calls", "prompt_tokens_spent", "completion_tokens_spent"):
            totals[name] += counts[name]
    judge = (llm.get("semantic") or {}).get("judge_cost") or {}
    totals["judge_calls"] = judge.get("calls", 0)
    totals["judge_prompt_tokens"] = judge.get("prompt_tokens", 0)
    return totals


async def flush(provider) -> None:
    """A short call that loads the answer model, so loading it is not counted in the mode."""
    request = GenerationRequest((Message("user", "Say OK."),), max_tokens=5)
    await provider.generate(request)

async def warm(url: str) -> None:
    """Load the judge and embedding models before the semantic run, so their loading time
    is not counted. If the GPU cannot hold every model, the backend will still swap them
    during the run; that cost is real and stays in the measurement."""
    limits = ProviderLimits(RateLimit(600, 60.0))
    judge = OpenAICompatibleProvider(url, JUDGE_MODEL, limits=limits)
    embedder = OpenAICompatibleProvider(url, EMBED_MODEL, limits=limits)
    try:
        await judge.generate(GenerationRequest((Message("user", "Say OK."),), max_tokens=5))
        await embedder.embed("warm up")
    finally:
        await judge.aclose()
        await embedder.aclose()


async def run(url: str, gateway_url: str, model: str, sizes, modes) -> list[dict]:
    provider = OpenAICompatibleProvider(url, model, limits=ProviderLimits(RateLimit(600, 60.0)))
    rows = []
    try:
        async with Client(gateway_url) as client:
            for size in sizes:
                print(f"\n=== transcript about {size} tokens")
                for mode in modes:
                    workload = MODES[mode]
                    docs = {v: transcript(size, v, mode) for v in (1, 2)}
                    if mode == "gateway-semantic":
                        await warm(url)
                    await flush(provider)
                    before = gateway_totals(
                        (await client.call_tool("gateway_stats", {})).structured_content
                    )
                    start = time.perf_counter()
                    mode_rows = []
                    for step in STEPS:
                        text = docs[step.version]
                        if workload is None:
                            result = await call_direct(provider, text, step)
                        else:
                            result = await call_gateway(client, workload, text, step)
                        row = {
                            "size": size,
                            "mode": mode,
                            "scenario": step.scenario,
                            "agent": step.agent,
                            "correct": correct(step, result["answer"]),
                            **result,
                        }
                        mode_rows.append(row)
                        print(
                            f"  {mode:<16} {step.scenario:<19} {row['source']:<9} "
                            f"{row['seconds']:7.2f}s  correct {row['correct']}"
                        )
                    elapsed = time.perf_counter() - start
                    after = gateway_totals(
                        (await client.call_tool("gateway_stats", {})).structured_content
                    )
                    if workload is None:
                        spent = Counter(
                            calls=len(mode_rows),
                            prompt_tokens_spent=sum(r["prompt_tokens"] for r in mode_rows),
                            completion_tokens_spent=sum(
                                r["completion_tokens"] for r in mode_rows
                            ),
                        )
                    else:
                        spent = after - before
                    checked = [r["correct"] for r in mode_rows if r["correct"] is not None]
                    print(
                        f"  {mode} total: {elapsed:.1f} s, model calls {spent['calls']}, "
                        f"tokens {spent['prompt_tokens_spent']} in + "
                        f"{spent['completion_tokens_spent']} out, judge calls "
                        f"{spent['judge_calls']} ({spent['judge_prompt_tokens']} tokens), "
                        f"correct {sum(checked)}/{len(checked)}"
                    )
                    rows.extend(mode_rows)
    finally:
        await provider.aclose()
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="http://localhost:11434/v1")
    parser.add_argument("--gateway", default="http://127.0.0.1:8000/mcp")
    parser.add_argument("--model", default="llama3.2-3b-16k")
    parser.add_argument("--sizes", type=int, nargs="+", default=list(SIZES))
    parser.add_argument("--modes", nargs="+", choices=list(MODES), default=list(MODES))
    args = parser.parse_args()

    rows = asyncio.run(run(args.url, args.gateway, args.model, args.sizes, args.modes))
    label = "+".join(args.modes)
    name = f"meeting-{args.model.replace(':', '_')}-{label}-{date.today()}.jsonl"
    out = HERE / "results" / name
    out.parent.mkdir(exist_ok=True)
    out.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    print(f"\nwrote {out}")


if __name__ == "__main__":
    main()