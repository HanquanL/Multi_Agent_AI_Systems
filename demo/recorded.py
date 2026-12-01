"""Recorded results for the demo's second page, computed from the files in bench/results.
Nothing here calls the gateway or a model."""

import json
import statistics
from pathlib import Path

import pandas as pd

RESULTS = Path(__file__).parent.parent / "bench" / "results"
DATE = "2026-11-29"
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
            {"transcript": f"{r['size'] // 1000}k tokens", "mode": r["mode"], "seconds": round(r["seconds"], 2)}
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