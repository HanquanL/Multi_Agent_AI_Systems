"""Offline candidate-retrieval diagnostic for the CPU-only NLP option.

This does NOT call a judge or an answer model and does NOT measure safe reuse.
It only measures how many labeled question pairs survive lexical retrieval
and the existing reject-only rules.

    uv run python bench/local_nlp_eval.py --pairs bench/pairs.jsonl --threshold 0.8
"""

import argparse
import asyncio
import json
from pathlib import Path

from multi_agent_ai_systems.local_nlp import LocalNLPEmbedder
from multi_agent_ai_systems.semantic import RuleVerifier, Verdict


async def evaluate(path: Path, threshold: float) -> dict[str, int]:
    embedder = LocalNLPEmbedder()
    rules = RuleVerifier()
    counts = {
        "reusable": 0,
        "not_reusable": 0,
        "reusable_retrieved": 0,
        "not_reusable_retrieved": 0,
        "reusable_after_rules": 0,
        "not_reusable_after_rules": 0,
    }
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        pair = json.loads(line)
        reusable = pair["direct_answer_reuse"]
        prefix = "reusable" if reusable else "not_reusable"
        counts[prefix] += 1
        a = await embedder.embed(pair["a"])
        b = await embedder.embed(pair["b"])
        score = sum(x * y for x, y in zip(a, b, strict=True))
        if score < threshold:
            continue
        counts[f"{prefix}_retrieved"] += 1
        verdict = await rules.verify(pair["b"], pair["a"])
        if verdict.verdict is not Verdict.DIFFERENT:
            counts[f"{prefix}_after_rules"] += 1
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs", type=Path, default=Path("bench/pairs.jsonl"))
    parser.add_argument("--threshold", type=float, default=0.8)
    args = parser.parse_args()
    if not 0 <= args.threshold <= 1:
        parser.error("--threshold must be in [0, 1]")
    result = asyncio.run(evaluate(args.pairs, args.threshold))
    print(json.dumps(result, indent=2))
    print("Candidate counts only: a positive LLM Judge verdict is still required for reuse.")


if __name__ == "__main__":
    main()
