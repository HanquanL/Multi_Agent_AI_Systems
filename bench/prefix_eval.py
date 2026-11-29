"""Different questions about the same long documents: does the order of requests decide how
much of each document the backend must read again? Sends the same requests in two orders,
grouped by document and interleaved between documents, through Ollama's native API, which
reports how many prompt tokens it evaluated and how long that took. If the backend reuses a
cached prompt prefix, grouped requests about one document should evaluate far fewer tokens.

  uv run python bench/prefix_eval.py --model llama3.2-3b-16k:latest --sizes 8000
"""

import argparse
import asyncio
import json
import time
from datetime import date
from pathlib import Path

import httpx

from meeting_eval import ASK_DEADLINE, SYSTEM, transcript

HERE = Path(__file__).parent
QUESTIONS = {
    "deadline": ASK_DEADLINE,
    "owner": "Who owns the database migration?",
    "budget": "What budget was approved for the database migration?",
    "summary": "Summarize the decisions of this meeting in 3 bullet points.",
}


async def ask(client, url, model, document, question):
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": document},
            {"role": "user", "content": question},
        ],
        "stream": False,
        "options": {"temperature": 0, "num_predict": 150},
    }
    start = time.perf_counter()
    response = await client.post(f"{url}/api/chat", json=body)
    response.raise_for_status()
    data = response.json()
    return {
        "seconds": time.perf_counter() - start,
        "prompt_eval_count": data.get("prompt_eval_count"),
        "prompt_eval_seconds": data.get("prompt_eval_duration", 0) / 1e9,
        "eval_count": data.get("eval_count"),
        "load_seconds": data.get("load_duration", 0) / 1e9,
        "answer": data["message"]["content"],
    }

def orders(documents: list[str]) -> dict[str, list[tuple[str, str]]]:
    return {
        "grouped": [(doc, q) for doc in documents for q in QUESTIONS],
        "interleaved": [(doc, q) for q in QUESTIONS for doc in documents],
    }

async def run(url, model, sizes, doc_counts):
    rows = []
    async with httpx.AsyncClient(timeout=600) as client:
        await ask(client, url, model, "Hello.", "Say OK.")  # load the model before timing
        # One long request first: the first long prompt also allocates memory for the context.
        await ask(client, url, model, transcript(max(sizes), 1, "warm-up"), "Say OK.")
        for size in sizes:
            for count in doc_counts:
                documents = [chr(ord("A") + i) for i in range(count)]
                print(f"\n=== {count} documents of about {size} tokens")
                for order, requests in orders(documents).items():
                # Each order gets its own documents, so nothing cached by one order helps the next.
                    docs = {d: transcript(size, 1, f"doc {d} ({order}, {count})") for d in documents}
                    totals = {"seconds": 0.0, "prompt_eval_count": 0, "prompt_eval_seconds": 0.0}
                    for doc, name in requests:
                        result = await ask(client, url, model, docs[doc], QUESTIONS[name])
                        for key in totals:
                            totals[key] += result[key] or 0
                        rows.append({"size": size, "order": order, "doc": doc, "question": name, **result})
                        print(
                            f"  {order:<12} doc {doc} {name:<8} {result['seconds']:6.2f} s, "
                            f"prompt evaluated {result['prompt_eval_count']:>6} tokens in "
                            f"{result['prompt_eval_seconds']:5.2f} s"
                        )
                    print(
                        f"  {order} total: {totals['seconds']:.2f} s, prompt evaluated "
                        f"{totals['prompt_eval_count']} tokens in {totals['prompt_eval_seconds']:.2f} s"
                    )
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="http://localhost:11434")
    parser.add_argument("--model", default="llama3.2-3b-16k:latest")
    parser.add_argument("--sizes", type=int, nargs="+", default=[8000])
    parser.add_argument("--docs", type=int, nargs="+", default=[2, 4, 6])
    args = parser.parse_args()

    rows = asyncio.run(run(args.url, args.model, args.sizes, args.docs))
    name = f"prefix-{args.model.replace(':', '_')}-{date.today()}.jsonl"
    out = HERE / "results" / name
    out.parent.mkdir(exist_ok=True)
    out.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    print(f"\nwrote {out}")


if __name__ == "__main__":
    main()