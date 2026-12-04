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

## Retrieval replays (exploratory)

`reuse_replay.py` and `index_replay.py` replay the judge verdicts stored by `judge_eval.py` with
another retriever or other rules, calling no judge or answer model. `reuse_replay.py` checks each
pair alone; `index_replay.py` searches all earlier questions of a set in one index, as the gateway
does. `lexical_retriever.py` is the CPU-only retriever from PR #1, kept here for these replays: it
cost more than embeddings (F41), so the gateway does not offer it. The pair sets have been seen
before, so replay results are exploratory.