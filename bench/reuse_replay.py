"""Replay stored judge results with other retrievers and rules, without calling any model.

judge_eval.py runs the judge on every pair and stores its verdict, so changing retrieval or
rules only changes which pairs reach the judge and which the rules reject first. The pair sets
have been seen before, so every result here is exploratory.

    uv run python bench/reuse_replay.py bench/results/test2-pairs-qwen2.5_7b-2026-11-29.jsonl
"""

import argparse
import asyncio
import json
import time
from collections.abc import Callable
from pathlib import Path

from lexical_retriever import LocalNLPEmbedder

from multi_agent_ai_systems.semantic import context_aware_conflict, rule_conflict

Rules = Callable[[str, str], str | None]
RULES: dict[str, Rules] = {
    "current rules": rule_conflict,
    "context-aware v1": context_aware_conflict,
    "context-aware v2": lambda q, e: context_aware_conflict(q, e, version=2),
}


def cosine(a, b) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


async def add_local_similarity(rows: list[dict]) -> float:
    """Adds row["local"] to every pair; returns the CPU time per question in seconds."""
    embedder = LocalNLPEmbedder()
    start = time.perf_counter()
    for row in rows:
        row["local"] = cosine(await embedder.embed(row["a"]), await embedder.embed(row["b"]))
    return (time.perf_counter() - start) / (2 * len(rows))


def replay(rows: list[dict], retrieved: Callable[[dict], bool], rules: Rules) -> dict:
    """A pair is reused when it is retrieved, no rule rejects it and the stored judge said same."""
    positives = sum(r["direct_answer_reuse"] for r in rows)
    negatives = len(rows) - positives
    found = right = wrong = judge_calls = 0
    for r in rows:
        if not retrieved(r):
            continue
        found += r["direct_answer_reuse"]
        if rules(r["b"], r["a"]) is not None:
            continue
        judge_calls += 1
        if r["judge"] == "same":
            if r["direct_answer_reuse"]:
                right += 1
            else:
                wrong += 1
    reused = right + wrong
    return {
        "recall": f"{found}/{positives}",
        "judge calls": judge_calls,
        "coverage": f"{right}/{positives}",
        "false reuse": f"{wrong}/{negatives}",
        "precision": round(right / reused, 2) if reused else None,
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("results", type=Path, nargs="+", help="files written by judge_eval.py")
    parser.add_argument("--floors", type=float, nargs="+", default=[0.8, 0.7, 0.6, 0.55])
    parser.add_argument("--local-floors", type=float, nargs="+", default=[0.3, 0.4, 0.5])
    args = parser.parse_args()

    for path in args.results:
        text = path.read_text(encoding="utf-8")
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
        cpu = await add_local_similarity(rows)
        print(f"\n== {path.name}: {len(rows)} pairs")
        print(f"   local NLP: {cpu * 1000:.2f} ms CPU per question, no model call")

        # name -> (is this pair a candidate?, embedding calls per pair)
        configs: dict[str, tuple[Callable[[dict], bool], int]] = {}
        for floor in args.floors:
            configs[f"A embedding >= {floor}"] = (lambda r, f=floor: r["similarity"] >= f, 2)
        for floor in args.local_floors:
            configs[f"B local-nlp >= {floor}"] = (lambda r, f=floor: r["local"] >= f, 0)
        for rules_name, rules in RULES.items():
            print(f"   -- {rules_name}")
            for name, (retrieved, embeds) in configs.items():
                result = replay(rows, retrieved, rules)
                cells = "  ".join(f"{k} {v}" for k, v in result.items())
                print(f"   {name:<26} embedding calls {embeds * len(rows):>3}  {cells}")
        names = list(RULES)
        before, after = RULES[names[-2]], RULES[names[-1]]
        for r in rows:
            old, new = before(r["b"], r["a"]), after(r["b"], r["a"])
            if (old is None) != (new is None):
                kind = "reusable" if r["direct_answer_reuse"] else "NOT reusable"
                print(f"   {names[-1]} changed {r['id']} ({kind}, judge {r['judge']}, "
                      f"similarity {r['similarity']}): {old} -> {new}")


if __name__ == "__main__":
    asyncio.run(main())