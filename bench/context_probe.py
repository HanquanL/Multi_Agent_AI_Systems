"""Does the model actually read a long prompt? Hides three codes at the start, middle and end of
a generated meeting transcript and asks the model to list them, at growing lengths. A missing
code, or a reported prompt size far below the expected one, means the backend truncated input.
Calls the model directly, not the gateway.

  uv run python bench/context_probe.py --model llama3.2:3b
  uv run python bench/context_probe.py --model llama3.2-3b-16k
"""

import argparse
import asyncio
import time

from multi_agent_ai_systems.connectors.base import RateLimit
from multi_agent_ai_systems.connectors.openai_compatible import OpenAICompatibleProvider
from multi_agent_ai_systems.llm import GenerationRequest, Message, ProviderLimits

SIZES = (1_000, 4_000, 8_000, 16_000)  # target prompt tokens, at about 4 characters per token
CODES = {"start": "AMBER-4471", "middle": "COBALT-2093", "end": "VIOLET-5528"}
FILLER = [
    "Priya summarized the weekly status of workstream {n} and noted no blockers.",
    "Marco said the test environment for workstream {n} was stable this week.",
    "The group reviewed open tickets for workstream {n} and closed two of them.",
    "Lena asked whether workstream {n} needed more reviewers; nobody objected to the plan.",
]


def transcript(target_tokens: int) -> str:
    lines = []
    n = 0
    while sum(len(line) for line in lines) < target_tokens * 4:
        lines.append(f"[{n:04d}] " + FILLER[n % len(FILLER)].format(n=n % 9))
        n += 1
    for position, fraction in (("start", 0.1), ("middle", 0.5), ("end", 0.9)):
        at = int(len(lines) * fraction)
        lines.insert(at, f"[note] The code word for the {position} of the meeting is {CODES[position]}.")
    return "\n".join(lines)


async def probe(model: str, url: str) -> None:
    provider = OpenAICompatibleProvider(url, model, limits=ProviderLimits(RateLimit(60, 60.0)))
    print(f"model {model}")
    print(f"{'target':>7} {'reported':>9} {'start':>6} {'middle':>7} {'end':>5} {'seconds':>8}  finish")
    try:
        for size in SIZES:
            request = GenerationRequest(
                (
                    Message("system", "Answer only from the meeting transcript below."),
                    Message("user", transcript(size)),
                    Message("user", "List every code word mentioned in the transcript."),
                ),
                max_tokens=60,
            )
            start = time.perf_counter()
            completion = await provider.generate(request)
            seconds = time.perf_counter() - start
            found = {p: code in completion.text for p, code in CODES.items()}
            print(
                f"{size:>7} {completion.prompt_tokens:>9} {str(found['start']):>6} "
                f"{str(found['middle']):>7} {str(found['end']):>5} {seconds:>8.2f}  "
                f"{completion.finish_reason}"
            )
    finally:
        await provider.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default="llama3.2:3b")
    parser.add_argument("--url", default="http://localhost:11434/v1")
    args = parser.parse_args()
    asyncio.run(probe(args.model, args.url))


if __name__ == "__main__":
    main()