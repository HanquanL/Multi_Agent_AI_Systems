# multi_agent_ai_systems

A shared data gateway for many AI agents. Agents reach a rate-limited, changing data source
through one MCP server that merges duplicate requests, shares the rate limit, and labels
every answer with how fresh it is. The first data source is SEC EDGAR.

Status: early development.

## Setup

Requires [uv](https://docs.astral.sh/uv/).

```
uv sync
cp .env.example .env   # then put your name and email in .env
```

## Tests

```
uv run pytest              # offline tests only
uv run pytest -m live      # tests that call the real SEC API
```
## Optional CPU-only NLP retrieval

Semantic Answer Reuse can use model-free lexical candidate retrieval instead of an
embedding model. This is a conservative, opt-in experimental baseline; the LLM
judge still decides whether an answer may be reused.

```
uv run python -m multi_agent_ai_systems --llm-model llama3.2:3b \
  --semantic team-a=shadow --semantic-retriever local-nlp \
  --judge-model qwen2.5:3b --min-similarity 0.8
```

See [docs/local-nlp.md](docs/local-nlp.md) for trade-offs and evaluation.
