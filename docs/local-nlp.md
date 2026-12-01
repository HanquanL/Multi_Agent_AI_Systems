# CPU-only local NLP retrieval (experimental)

This is an opt-in alternative to the neural embedding-based candidate retrieval
stage of Semantic Answer Reuse. It does not replace the existing LLM judge or
Answer Model, and it does not change the existing default behavior.

## Why

The gateway normally makes one embedding API call per eligible new question (including
questions with no cached answer). On small local GPUs, keeping an additional embedding
model resident may add memory pressure and model-switching overhead.

The local retriever uses no model and no additional Python dependencies. It converts
the question into a normalized bag of word unigrams and character 3-/4-grams, hashed into
a fixed-length vector, and compares candidates via the existing cosine index.

This is lexical retrieval, not true semantic understanding. It can detect minor
rewording and word-order changes but may miss synonyms, translation, or paraphrases
that use different vocabulary.

## Run it

Keep all existing features and substitute the local retriever:

    uv run python -m multi_agent_ai_systems \
      --llm-model llama3.2:3b \
      --semantic team-a=shadow \
      --semantic-retriever local-nlp \
      --judge-model qwen2.5:3b \
      --min-similarity 0.8

Use team-a=shadow first: the gateway measures potential reuse but always
generates a new answer. After comparing results and verifying safety, change to
team-a=active if appropriate. The CLI default is still
--semantic-retriever embedding, using --embed-model nomic-embed-text:latest.

The current Judge and Answer models still run through the configured LLM API.
This feature removes embedding model calls only, not all LLM inference.
Without --semantic, no retriever is used.

## Safety

- Existing workload, model, context, scope, TTL and cache-validity checks remain in force.
- Local NLP scores only determine which questions are candidates.
- The reject-only rules can rule out a candidate, but cannot approve one.
- Only an explicit SAME from the configured Judge may authorize serving an earlier
  answer in active mode. UNSURE and errors generate fresh answers.
- The feature is opt-in, and the neural embedding path is unchanged.
- Fingerprints are computed locally; questions still travel to the configured
  Judge if a candidate is considered. Consult the existing privacy settings.

## How to evaluate

Compare the default embedding retriever against local NLP with otherwise identical
settings, corpus, Judge, Answer model, context, and workload.

Report at least:

1. Candidate recall among known reusable pairs, and false-reuse count among negative pairs.
2. Judge calls and Answer Model calls, with verified semantic hits (not just lexical matches).
3. Total wall time, memory, CPU use, and if applicable GPU model switching.
4. Overall cost: saved embedding work minus additional Judge and Answer work.

gateway_stats now exposes semantic.retriever to identify the configuration.
The existing development/held-out datasets have already informed earlier changes:
tests on them are exploratory, not a new independent held-out result.
Prepare a fresh unseen evaluation set before making generalization claims.

## Future work

Add local structured extraction and deterministic MCP tools for reliably parseable
tasks (dates, quantities, SQL queries). Those can avoid some Answer Model calls too;
this first increment targets only Semantic Reuse candidate retrieval.
