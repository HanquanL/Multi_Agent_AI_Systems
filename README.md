# multi_agent_ai_systems

A shared gateway between AI agents and the services they all call: data APIs and LLMs. Agents
talk to one [MCP](https://modelcontextprotocol.io) server, which avoids repeated and unnecessary
work for all of them at once, and tells each agent where every answer came from.

The core knows nothing about any domain. SEC EDGAR is included as an optional data plugin, and
the LLM path works with any OpenAI-compatible server (developed with [Ollama](https://ollama.com)).

Status: research prototype, developed as a term project. 455 offline tests. Every claim below
comes from a measured result in [docs/findings.md](docs/findings.md) (F1–F44), summarized in
[docs/results-summary.md](docs/results-summary.md).

## What it does

```
 agent  agent  agent ─── MCP over HTTP ───┐
                                          ▼
                     ┌─────────── shared gateway ───────────┐
                     │ merge identical requests in flight    │
                     │ cache + SQLite store, freshness label │
                     │ semantic reuse (opt-in, verified)     │
                     │ prefix-aware scheduling (opt-in)      │
                     │ deterministic local tools (opt-in)    │
                     │ rate limits and quotas per workload   │
                     │ statistics per workload               │
                     └──────┬──────────────┬─────────────────┘
                            ▼              ▼
                   data APIs (EDGAR)   LLM (OpenAI-compatible)
```

| Situation | What the gateway does | Measured effect |
|---|---|---|
| Agents ask the same thing | Merges requests in flight; reuses stored answers while valid | 3 waves of concurrent requests: 34.4 s → 10.1 s, 23 → 9 model calls (F37) |
| Same question, other words | Finds an earlier question by embedding; reject-only rules and an LLM judge decide whether its answer may be reused | Reworded long report: 2.7–6.1 s → under 0.6 s (F36); 0–2 wrong reuses per 60 non-reusable pairs on held-out sets (F40, F43) |
| Different questions about one document | Queues model calls and sends those that share a prompt prefix together | 24 requests over 6 documents: 69.6 s → 29.8 s, no answer changes (F39) |
| A task a program can do deterministically | Typed local tools: decimal arithmetic (28 significant digits), unit conversion, JSON Pointer | 60 tasks sent as 90 requests: all correct in 0.1 s with no model call, where a 3B model got 14/90 under the benchmark's scoring rule (F44) |
| A shared, rate-limited data API | One limiter for all agents, quotas per workload, fact-level reuse | 14 financial questions cost 2 SEC requests (F24) |

It also refuses to store an answer it knows is bad: one cut off at the token limit, or one where
the model silently dropped a long input that did not fit its context window (F32).

## Requirements

- [uv](https://docs.astral.sh/uv/); it installs Python 3.11 for you.
- For the LLM features: an OpenAI-compatible server. With Ollama:

  ```
  ollama pull llama3.2:3b          # answer model
  ollama pull nomic-embed-text     # embeddings, for --semantic
  ollama pull qwen2.5:7b           # judge, for --semantic (qwen2.5:3b is smaller, less safe)
  ```

  Ollama lists some models with a `:latest` suffix; pass the exact name it lists
  (`nomic-embed-text:latest`).
- For SEC EDGAR: a `.env` file with a descriptive User-Agent, as SEC requires.

## Setup

```
uv sync
cp .env.example .env   # only for --edgar: put your own name and email in SEC_USER_AGENT
```

## Run the gateway

Serve over HTTP so every agent shares one gateway. Over stdio (no `--http`) each agent starts
its own server and nothing is shared. Pick what to serve; any combination works.

```
# LLM only
uv run python -m multi_agent_ai_systems --http 8000 --llm-model llama3.2:3b

# local deterministic tools only (no model, no data source)
uv run python -m multi_agent_ai_systems --http 8000 --tools

# SEC EDGAR data and financial facts
uv run --env-file .env python -m multi_agent_ai_systems --http 8000 --edgar

# everything, keeping answers on disk across restarts
uv run --env-file .env python -m multi_agent_ai_systems --http 8000 --edgar --tools \
    --llm-model llama3.2:3b --db data.db --llm-db llm.db
```

Semantic reuse is opt-in per workload. Start with `shadow`, which only logs what it would reuse:

```
uv run python -m multi_agent_ai_systems --http 8000 --llm-model llama3.2:3b \
    --semantic team-a=shadow --judge-model qwen2.5:7b --min-similarity 0.8
```

Scheduling for many requests about the same long documents:

```
uv run python -m multi_agent_ai_systems --http 8000 --llm-model llama3.2:3b \
    --llm-max-in-flight 1 --prefix-affinity
```

`uv run python -m multi_agent_ai_systems --help` lists every option.

## MCP tools

| Tool | Served with | What it does |
|---|---|---|
| `generate` | `--llm-model` | Text from the shared model. The result's `source` says `upstream`, `merged`, `cache`, `store` or `similar` |
| `arithmetic`, `unit_convert`, `json_extract` | `--tools` | Deterministic local computation: arithmetic to 28 significant digits, conversions to 15. A `status` other than `ok` means the tool could not do it; it never guesses and never calls a model |
| `get_record` | `--edgar` | A raw SEC record (`submissions/<CIK>`, `companyfacts/<CIK>`, filing documents) with a freshness label |
| `get_fact` | `--edgar` | One reported financial value (Revenue, NetIncome, ...) for a period, with the filing it came from |
| `gateway_stats` | always | What was spent and avoided: model calls, tokens, cache hits, judge calls, tool executions, SEC requests, per workload |

Every tool takes an optional `workload` (the team or app the caller belongs to) and `agent_id`.

### Calling it from Python

```python
import asyncio

from mcp import Client


async def main() -> None:
    async with Client("http://127.0.0.1:8000/mcp") as client:
        args = {
            "messages": [{"role": "user", "content": "Name the largest planet. One word."}],
            "max_tokens": 20,
            "workload": "team-a",
            "agent_id": "agent-1",
        }
        answer = (await client.call_tool("generate", args)).structured_content
        print(answer["source"], answer["text"])


asyncio.run(main())
```

## Main options

| Option | Default | Meaning |
|---|---|---|
| `--llm-url` | `http://localhost:11434/v1` | OpenAI-compatible API base URL |
| `--llm-db PATH`, `--db PATH` | memory only | Keep LLM answers / data records in SQLite across restarts |
| `--llm-ttl` | 7 days | How long a generated answer may be reused |
| `--llm-rpm`, `--llm-tpm` | 60, none | Provider limits the gateway keeps to |
| `--semantic NAME=MODE` | `exact` | `exact`, `shadow` or `active`, per workload (repeatable) |
| `--judge-model` | `qwen2.5:7b` | Model that decides whether two questions can share an answer |
| `--min-similarity` | 0.9 | Embedding similarity for a candidate; results are reported at 0.80 (F40) and 0.70 (F43) |
| `--context-aware-rules` | off | Rules ignore sentences that only describe the situation (F43; experimental) |
| `--semantic-show-log` | off | Show recent questions in `gateway_stats` (any client can read them) |
| `--llm-max-in-flight N`, `--prefix-affinity` | off | Queue model calls; send those sharing a prefix together |
| `--tools`, `--tools-max-concurrent`, `--tools-max-waiting` | off, 4, 64 | Local tools and their concurrency limits |
| `--workload NAME=QUOTA`, `--default-quota N` | none | Upstream request quotas per workload |

## Safety notes

- `workload` and `agent_id` are taken on trust: there is no authentication yet. Workloads never
  share LLM answers with each other, but a caller can claim any workload name.
- Semantic reuse can be wrong: the judge made 1–2 false reuses per 60 non-reusable pairs on
  held-out sets (F40). Similarity alone is no evidence (F29). Use `shadow` first.
- Local tools run only registered functions with bounded input and work; there is no code or
  SQL execution. Only results a tool declares public are cached, in memory (not in SQLite).
  Arithmetic has bounded precision: an integer longer than 28 digits, such as `2 ** 100`, is
  rounded while the status is still `ok`.
- Exact reuse and scheduling make no judgement about meaning, but they are not risk-free: a wrong
  or outdated first answer is reused as it is, within its validity rules, and scheduling changes
  the order requests reach the model.
- `generate` returns model output as `answer_kind: "generated"`: the gateway decides when an
  answer may be shared, not whether it is right.

## Demo

A Streamlit dashboard that drives a running gateway through its MCP tools, plus a page of
recorded benchmark results:

```
uv run --env-file .env python -m multi_agent_ai_systems --http 8000 --edgar \
    --llm-model llama3.2:3b --db demo-data.db --llm-db demo-llm.db \
    --semantic semantic-team=active --semantic warm-up=shadow --semantic-show-log \
    --min-similarity 0.8 --judge-model qwen2.5:3b
uv run --group demo streamlit run demo/dashboard.py
```

`uv run python demo/actions.py` runs the same steps in a terminal.

## Tests

```
uv run pytest              # offline tests: no network, no model
uv run pytest -m live      # tests that call the real SEC API (needs .env)
uv run ruff check src tests
```

## Benchmarks

Most scripts in `bench/` need Ollama, and those that compare against the gateway also need it
running; the two replay scripts call no judge or answer model. Results go to `bench/results/`;
each finding names its command and has its raw output in `docs/runs/`.
Configurations for held-out sets were committed before the sets were run (`bench/README.md`).

| Script | Measures | Findings |
|---|---|---|
| `judge_eval.py` | Semantic reuse decisions on labeled question pairs | F29, F30, F40, F43 |
| `reuse_replay.py`, `index_replay.py` | Other retrievers or rules, from stored judge verdicts (no judge call) | F41, F42 |
| `meeting_eval.py` | Long transcripts: direct vs exact vs semantic reuse | F33–F36 |
| `concurrency_eval.py` | Agents asking at the same moment | F37 |
| `prefix_eval.py`, `schedule_eval.py` | Shared documents and prefix-aware scheduling | F38, F39 |
| `context_probe.py` | What the model really reads of a long input (Ollama directly) | F32 |
| `tool_tasks.py`, `tool_eval.py` | Local tools against the model | F44 |

The long-document benchmarks use a 16k-context model: `ollama create llama3.2-3b-16k -f
bench/Modelfile.llama3.2-16k`.

## Layout

```
src/multi_agent_ai_systems/
  __main__.py          command line and wiring
  server.py            MCP tools
  gateway.py           data path: cache, store, merging, rate limit, freshness labels
  inference.py         LLM path: reuse, merging, grounding, truncation guard, accounting
  semantic.py          semantic reuse: rules, judge, index, decisions
  scheduling.py        prefix-aware scheduling of model calls
  tools.py             local tool registry and runner
  builtin_tools.py     arithmetic, unit_convert, json_extract
  connectors/          EDGAR plugin and the OpenAI-compatible LLM client
bench/                 benchmarks, question-pair sets, results
demo/                  Streamlit dashboard
docs/                  findings, results summary, raw run logs, design notes
tests/                 offline tests
```

## Limitations

One machine with an 8 GB GPU, small local models, temperature 0, and mostly single runs. No
hosted LLM was run, so dollar costs are estimates at best. Semantic reuse was evaluated on short
single questions, and the tool benchmark on synthetic tasks. See the limits in each finding.

## License

MIT, see [LICENSE](LICENSE).
