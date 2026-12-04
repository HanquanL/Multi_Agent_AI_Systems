"""Replay semantic retrieval among many earlier questions, as the gateway searches its index.

The earlier question of every pair ("a") goes into one index. Each later question ("b") is
searched against all of them: the best candidates at or above the floor, up to max_candidates,
go to the rules and then the judge, best first, until one is judged same. The stored judge
verdict covers only a pair's own partner; any other candidate is counted as a judge call and
assumed to be judged different (the pairs are on unrelated topics). Exploratory.

    uv run python bench/index_replay.py bench/results/test2-pairs-qwen2.5_7b-2026-11-29.jsonl
"""

import argparse
import asyncio
import json
import math
import time
from pathlib import Path

from lexical_retriever import LocalNLPEmbedder

from multi_agent_ai_systems.connectors.base import RateLimit
from multi_agent_ai_systems.connectors.openai_compatible import OpenAICompatibleProvider
from multi_agent_ai_systems.llm import ProviderLimits
from multi_agent_ai_systems.semantic import rule_conflict

MAX_CANDIDATES = 3  # the SemanticReuse default


def cosine(a, b) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


async def vectors(embedder, texts: set[str]) -> tuple[dict[str, tuple], float]:
    """Vectors for every text, and the average seconds per text."""
    start = time.perf_counter()
    found = {text: await embedder.embed(text) for text in sorted(texts)}
    return found, (time.perf_counter() - start) / len(texts)


def replay(rows: list[dict], vec: dict[str, tuple], floor: float) -> dict:
    earlier = sorted({r["a"] for r in rows})
    positives = sum(r["direct_answer_reuse"] for r in rows)
    negatives = len(rows) - positives
    found = right = wrong = judge_calls = distractor_calls = 0
    for r in rows:
        scored = sorted(((cosine(vec[r["b"]], vec[a]), a) for a in earlier), reverse=True)
        candidates = [a for score, a in scored if score >= floor][:MAX_CANDIDATES]
        if r["a"] in candidates:
            found += r["direct_answer_reuse"]
        for a in candidates:
            if rule_conflict(r["b"], a) is not None:
                continue
            judge_calls += 1
            if a != r["a"]:
                distractor_calls += 1  # assumed judged different
                continue
            if r["judge"] == "same":
                if r["direct_answer_reuse"]:
                    right += 1
                else:
                    wrong += 1
                break
    reused = right + wrong
    return {
        "recall": f"{found}/{positives}",
        "judge calls": f"{judge_calls} ({distractor_calls} on other topics)",
        "coverage": f"{right}/{positives}",
        "false reuse": f"{wrong}/{negatives}",
        "precision": round(right / reused, 2) if reused else None,
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("results", type=Path, nargs="+", help="files written by judge_eval.py")
    parser.add_argument("--url", default="http://localhost:11434/v1")
    parser.add_argument("--embed-model", default="nomic-embed-text:latest")
    parser.add_argument("--floors", type=float, nargs="+", default=[0.8, 0.7, 0.6, 0.55])
    parser.add_argument("--local-floors", type=float, nargs="+", default=[0.3, 0.4, 0.5])
    args = parser.parse_args()

    limits = ProviderLimits(RateLimit(6000, 60.0))
    neural = OpenAICompatibleProvider(args.url, args.embed_model, limits=limits)
    local = LocalNLPEmbedder()
    try:
        for path in args.results:
            text = path.read_text(encoding="utf-8")
            rows = [json.loads(line) for line in text.splitlines() if line.strip()]
            texts = {r["a"] for r in rows} | {r["b"] for r in rows}
            emb, emb_seconds = await vectors(neural, texts)
            lex, lex_seconds = await vectors(local, texts)
            drift = max(abs(cosine(emb[r["a"]], emb[r["b"]]) - r["similarity"]) for r in rows)
            print(f"\n== {path.name}: {len(rows)} pairs, {len({r['a'] for r in rows})} in the index")
            print(f"   embedding {emb_seconds * 1000:.1f} ms per question, "
                  f"local NLP {lex_seconds * 1000:.2f} ms; "
                  f"largest change from the stored similarity {drift:.4f}")
            for name, vec, floors in (("A embedding", emb, args.floors),
                                      ("B local-nlp", lex, args.local_floors)):
                for floor in floors:
                    cells = "  ".join(f"{k} {v}" for k, v in replay(rows, vec, floor).items())
                    print(f"   {name} >= {floor:<5} {cells}")
    finally:
        await neural.aclose()


if __name__ == "__main__":
    asyncio.run(main())