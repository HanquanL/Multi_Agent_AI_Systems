# Semantic reuse benchmark

`judge_eval.py` measures how well candidate retrieval (embedding similarity) and verification
(reject-only rules, then an LLM judge) separate question pairs whose answer can be reused from
pairs whose answer cannot. It calls the models directly, not the gateway.

    uv run python bench/judge_eval.py --judge-model qwen2.5:7b

## Labels

- `equivalent_intent`: both questions ask for the same thing.
- `direct_answer_reuse`: the truth used for scoring. It means an existing valid answer may
  satisfy both requests under the same model, context, generation parameters and reuse
  policy. It does not require independently generated answers to be textually identical, so
  open-ended requests (s14) and questions that rely on a convention (s05) can still be true.
- `relation`:
  - `same_intent`: reusable.
  - `different_intent`: not reusable.
  - `different_intent_same_answer`: the answers happen to match but the questions differ (d01);
    reuse would be right by accident, so it counts as a false reuse.
  - `convertible_output`: the same value in another unit (d26, d27); the value could be
    converted, not reused as is.
  - `shared_rule`: different inputs to one rule (d10); the rule could be shared, not the answer.

## Sets

- `pairs.jsonl` (v0.2, 58 pairs) is the development set. Thresholds and the judge prompt may be
  tuned on it, so results on it are not evidence of how the system performs elsewhere.
- A separate test set, written without looking at development results, is used once for the
  reported numbers. Its configuration (models, judge prompt, similarity floor) is recorded
  before it is run and is not changed afterwards.

## What these sets do not cover

They hold single short questions. Conversation history, generation parameters, workloads and
context specifications must be identical before two requests are compared at all; the
gateway's own tests cover that. Long inputs and outputs need their own benchmark: questions
longer than `max_question_chars` skip semantic matching (a size guard), which says nothing about
context windows, truncation or the cost of long requests. Requests with side effects are out
of scope; the gateway only generates text.

## Reporting

Report coverage, false reuse and precision at each similarity floor, with the number of pairs.
No false reuse on n negative pairs means none was observed in this set, not a zero error rate.

## Frozen configuration for the test set

Recorded on 2026-11-29, before the first run.

- Test set: `test-pairs.jsonl`, 80 pairs (29 reusable, 51 not), written by ChatGPT and Liu
  without seeing development results. Claude checked its format and labels and has read the
  questions; no setting was changed after that.
- Label review before the first run: t03 relabelled to not reusable (troubleshooting versus
  definition); t05 kept reusable with a note (borderline). No label is changed after the run.
- Code: commit 0bd07e5 (gateway code unchanged since c4a6f5e). Embedding model
  `nomic-embed-text:latest`; judge `qwen2.5:7b`; rules and judge prompt as in that commit.
  Reported numbers use the similarity floor 0.80.
- The judge prompt asks for a stricter criterion than the `direct_answer_reuse` label ("every
  correct, complete answer to A is also one to B, and the reverse"). It was set before the
  test set was seen and is kept. It states a conservative goal; it is not a guarantee, since
  the judge can still apply it wrongly, so only the measured results describe false reuse.
- The test set is run once with this configuration. Any later run with another configuration
  is exploratory and reported separately.
- This evaluates the reuse decision on single short questions (algorithm evaluation). It does
  not measure what the gateway saves on real workloads (system evaluation).

## Frozen configuration for the second test set

Recorded on 2026-11-29, before the first run.

- Test set: `test2-pairs.jsonl`, 100 pairs (40 reusable, 60 not), written by ChatGPT without
  seeing any benchmark result. No pair repeats a question from `pairs.jsonl` or
  `test-pairs.jsonl`. Claude checked its format and labels and has read the questions; no label
  and no setting was changed after that.
- Code: commit be39526. Embedding model `nomic-embed-text:latest`; rules as in that commit,
  including the output-term rule added after the first test set (F31); judge prompt unchanged
  since the first test set (F30). Reported numbers use the similarity floor 0.80.
- Two judges, both fixed before the run and both reported: `qwen2.5:7b` and `qwen2.5:3b`.
- Purpose: an independent check of the changes made after the first test set (the output-term
  rule, F31; the smaller judge, F35). Each judge is run once with this configuration; any later
  run with another configuration is exploratory.
- This evaluates the reuse decision on single short questions, not end-to-end savings.

## Frozen configuration for the third test set

Recorded on 2026-12-03, before the test set was shared with Claude or run.

- Test set: `test3-pairs.jsonl`, 100 pairs (40 reusable, 60 not), written by ChatGPT as a
  challenge set for the context-aware rules: constraints in statement sentences, negation,
  direction and modal words in background, numbers and units in background, quoted text, and
  words that play different roles. It is not a sample of real traffic. SHA-256:
  `7aaecbf9524adcda98be93bef6fa5365f5cabb601fef86fe2dd71fa2855878e7`.
- Code: commit <46468ec>. Primary configuration: similarity floor 0.70, rules
  `context-aware v1` (`RuleVerifier(context_aware=True)`), judge `qwen2.5:7b`, judge prompt
  unchanged since the first test set, judge temperature 0 and at most 3 output tokens.
- Models on Ollama 0.40.19: `qwen2.5:7b` (ID 845dbda0ea48, Q4_K_M, 7.6B) and
  `nomic-embed-text:latest` (ID 0a109f422b47). Manifest SHA-256:
  `156bcbf71df68f7a6581fb4ab306ed921b8114d82b6eaeab5c0442785ea9b4c3` and
  `8688dbc0926c1dfdc1b8b7489034e1fedb06f6ac66472dd2d7f0ed6d7d23ba29`.
- Run once:
  `uv run python bench/judge_eval.py --pairs bench/test3-pairs.jsonl --judge-model qwen2.5:7b --context-aware-rules`.
  The judge is called on every pair and its verdict is stored, so the comparisons are computed
  offline from that one file with `reuse_replay.py --floors 0.7 0.8`, with no further judge call:
  floor 0.80 and the legacy rules (`rule_conflict`), in all four combinations.
- Reported for each combination: coverage, false reuse, precision and judge calls.
- No rule, threshold, prompt or label is changed because of test3 results. Any later run with
  another configuration is exploratory and reported separately.
- Scope: a pair-level evaluation of the reuse decision. Each pair is judged alone; it does not
  measure retrieval in an index with other questions (`max_candidates` does not apply) or what
  the gateway saves end to end.

## Retrieval replays (exploratory)

`reuse_replay.py` and `index_replay.py` replay the judge verdicts stored by `judge_eval.py` with
another retriever or other rules, calling no judge or answer model. `reuse_replay.py` checks each
pair alone; `index_replay.py` searches all earlier questions of a set in one index, as the gateway
does. `lexical_retriever.py` is the CPU-only retriever from PR #1, kept here for these replays: it
cost more than embeddings (F41), so the gateway does not offer it. The pair sets have been seen
before, so replay results are exploratory.

## F44 plan: deterministic local tools (recorded before any run)

Question: when a task can be done exactly by a local tool, how much model work does the gateway
avoid, at what accuracy, latency and CPU cost, and does that still hold when a model must first
turn the request into a tool call?

- Tasks: `tool-tasks.jsonl`, written by `tool_tasks.py` (seed 44): 60 tasks, 20 each of
  arithmetic, unit conversion and JSON extraction. Each has a natural-language prompt and a
  structured tool call. Ground truth is computed by the benchmark itself, independently of the
  gateway's tools: exact fractions for arithmetic, a separate unit table, direct reads of the
  generated JSON. 15 tasks are asked by all three agents and 45 by one each: 90 requests, a
  third repeated. Agents run concurrently.
- Modes: A, the model directly (`llama3.2:3b`, temperature 0); B, the same prompts through the
  gateway's `generate` (one shared workload, so repeats are reused); C1, the typed MCP tools with
  the structured arguments, with no model; C2, the gateway's `generate` asked with the fixed
  `PLANNER` prompt to output a tool call, then the tool. For json_extract the planner gives only
  the pointer; the agent attaches the document it already holds. C2 is reported both without
  fallback (a failed plan counts as wrong) and with fallback to B's answer (counting that call).
- D, shared execution: a cacheable read-only test tool (aggregating a generated 200,000-row
  dataset), called by three agents concurrently with about half the requests repeated, run
  with PUBLIC caching and with NONE.
- Scoring: a numeric answer is the first number in the reply (commas removed); it is correct if
  it is within 0.00005 + 1e-9 x |truth| of the truth, which accepts rounding to 4 decimal places
  as the prompt asks. A text answer is correct if it equals the truth after removing surrounding
  whitespace, quotes and a final period. A tool status other than ok is wrong.
- Measured: accuracy per kind; wall-clock time per mode; answer-model and planning-model calls;
  prompt and completion tokens; tool executions, statuses, cache hits and merges; tool execution
  time and CPU time of the benchmark process for D. USD is not measured (no paid API); GPU and
  memory are not measured per call.
- Hypotheses: H1, C1 makes no model call. Its accuracy is measured, not assumed. H2, A and B are
  less accurate than C1 on arithmetic and unit conversion. H3, C2 needs about one planning call
  per distinct task; its accuracy is limited by planning errors. H4, B avoids model calls only on
  repeated requests, about a third. H5, in D, caching and merging cut executions to about the
  number of distinct requests and reduce wall time.
- Each mode is run once, after a warm-up. Results are reported as they are. The task set,
  prompts and scoring rule above are not changed after the first run; anything changed later is
  exploratory.
- Limits fixed in advance: synthetic tasks of three kinds; one machine, one 3B model; C1
  measures the value of already-structured input together with the gateway, and does not
  separate the two.
