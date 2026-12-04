"""Recorded results for the demo's second page, computed from the files in bench/results.
Nothing here calls the gateway or a model."""

import json
import statistics
from pathlib import Path

import pandas as pd

from multi_agent_ai_systems.semantic import context_aware_conflict, rule_conflict

RESULTS = Path(__file__).parent.parent / "bench" / "results"
DATE = "2026-11-29"
LATER = "2026-12-04"  # F43 and F44
FLOOR = 0.80


def _rows(name: str) -> list[dict]:
    text = (RESULTS / name).read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def scheduling() -> pd.DataFrame:
    """F39: 24 different questions about 6 long documents, sent at once."""
    settings = {
        "direct": "Direct to the model",
        "no-queue": "Gateway, no queue",
        "fifo": "Gateway, queue in arrival order",
        "affinity": "Gateway, prefix affinity",
    }
    data = []
    for label, name in settings.items():
        times = [r["done_after"] for r in _rows(f"schedule-{label}-{DATE}.jsonl")]
        data.append(
            {
                "setting": name,
                "whole burst (s)": round(max(times), 1),
                "median request (s)": round(statistics.median(times), 1),
            }
        )
    return pd.DataFrame(data).set_index("setting")


def concurrency() -> pd.DataFrame:
    """F37: three waves of requests sent at once."""
    name = f"concurrency-llama3.2_3b-direct+gateway-exact+gateway-semantic-{DATE}.jsonl"
    seconds = {(r["wave"], r["mode"]): r["wave_seconds"] for r in _rows(name)}
    frame = pd.DataFrame(
        [{"wave": w, "mode": m, "seconds": round(s, 2)} for (w, m), s in seconds.items()]
    )
    table = frame.pivot(index="wave", columns="mode", values="seconds")
    return table.reindex(["first wave", "same again", "reworded"])


def reworded_report() -> pd.DataFrame:
    """F36: the detailed report asked again in other words."""
    files = [
        f"meeting-llama3.2_3b-direct+gateway-exact+gateway-semantic-{DATE}.jsonl",
        f"meeting-llama3.2-3b-16k_latest-direct+gateway-exact+gateway-semantic-{DATE}.jsonl",
    ]
    rows = [r for f in files for r in _rows(f) if r["scenario"] == "long output paraphrase"]
    frame = pd.DataFrame(
        [
            {
                "transcript": f"{r['size'] // 1000}k tokens",
                "mode": r["mode"],
                "seconds": round(r["seconds"], 2),
            }
            for r in rows
        ]
    )
    return frame.pivot(index="transcript", columns="mode", values="seconds")


def safety() -> pd.DataFrame:
    """F30, F35, F40: reuse decisions on held-out question pairs at the reported floor."""
    runs = [
        ("Held-out set 1", "qwen2.5:7b", f"judge-test-qwen2.5_7b-{DATE}.jsonl"),
        ("Held-out set 1 (exploratory)", "qwen2.5:3b", f"test-pairs-qwen2.5_3b-{DATE}.jsonl"),
        ("Held-out set 2", "qwen2.5:7b", f"test2-pairs-qwen2.5_7b-{DATE}.jsonl"),
        ("Held-out set 2", "qwen2.5:3b", f"test2-pairs-qwen2.5_3b-{DATE}.jsonl"),
    ]
    data = []
    for test_set, judge, name in runs:
        rows = _rows(name)
        reused = [r for r in rows if r["similarity"] >= FLOOR and r["chain"] == "same"]
        wrong = sum(not r["direct_answer_reuse"] for r in reused)
        right = len(reused) - wrong
        negatives = sum(not r["direct_answer_reuse"] for r in rows)
        positives = len(rows) - negatives
        data.append(
            {
                "test set": test_set,
                "judge": judge,
                "false reuse": f"{wrong}/{negatives}",
                "precision": round(right / len(reused), 2) if reused else None,
                "coverage": f"{right}/{positives}",
            }
        )
    return pd.DataFrame(data)


def context_aware_rules() -> pd.DataFrame:
    """F43: the third held-out set, judged once; the four combinations are computed from the
    stored verdicts, as bench/reuse_replay.py does."""
    rows = _rows(f"test3-pairs-qwen2.5_7b-context-aware-{LATER}.jsonl")
    negatives = sum(not r["direct_answer_reuse"] for r in rows)
    positives = len(rows) - negatives
    data = []
    versions = (("original", rule_conflict), ("context-aware", context_aware_conflict))
    for rules_name, rules in versions:
        for floor in (0.80, 0.70):
            right = wrong = judge_calls = 0
            for r in rows:
                if r["similarity"] < floor or rules(r["b"], r["a"]) is not None:
                    continue
                judge_calls += 1
                if r["judge"] == "same":
                    right += r["direct_answer_reuse"]
                    wrong += not r["direct_answer_reuse"]
            data.append(
                {
                    "rules": rules_name,
                    "floor": f"{floor:.2f}",
                    "coverage": f"{right}/{positives}",
                    "false reuse": f"{wrong}/{negatives}",
                    "judge calls": judge_calls,
                }
            )
    return pd.DataFrame(data)


F44_MODES = {
    "A": "A: model directly",
    "B": "B: gateway generate",
    "C1": "C1: tools, structured input",
    "C2": "C2: model plans, tool runs",
}


def _model_calls(mode: str, rows: list[dict]) -> int:
    """Calls that reached the model, read from each request's source."""
    if mode == "A":
        return len(rows)
    if mode == "B":
        return sum(r["source"] == "upstream" for r in rows)
    if mode == "C2":
        plans = sum(r["plan_source"] == "upstream" for r in rows)
        return plans + sum(r.get("fallback_source") == "upstream" for r in rows)
    return 0


def local_tools_summary() -> pd.DataFrame:
    """F44: 90 requests from three agents, per mode."""
    rows = _rows(f"f44-run-{LATER}.jsonl")
    data = []
    for mode, name in F44_MODES.items():
        mine = [r for r in rows if r["mode"] == mode]
        data.append(
            {
                "mode": name,
                "correct": f"{sum(r['correct'] for r in mine)}/{len(mine)}",
                "model calls": _model_calls(mode, mine),
                "median request (s)": round(statistics.median(r["seconds"] for r in mine), 3),
            }
        )
    return pd.DataFrame(data).set_index("mode")


def local_tools_accuracy() -> pd.DataFrame:
    """F44: percent correct per task kind and mode, for a chart."""
    frame = pd.DataFrame(_rows(f"f44-run-{LATER}.jsonl"))
    table = frame.groupby(["mode", "kind"])["correct"].mean().mul(100).round(1).unstack("kind")
    return table.rename(index=F44_MODES)