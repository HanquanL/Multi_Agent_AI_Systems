# Results summary

A digest of the measured results in [findings.md](findings.md) (F1–F44), grouped for the final
report. Every number here comes from a finding; the finding has the method, limits and raw output.
Status: 455 offline tests pass (commit 58021df, both feature branches merged).

## Setup

- **Gateway:** a Python MCP server that sits between AI applications and both data APIs and LLMs.
  Core is domain-free; SEC EDGAR is an optional plugin (`--edgar`).
- **Machine:** Windows 11, NVIDIA RTX 3060 Ti with 8 GB of memory, of which about 1.6–2.3 GB was
  held by other programs during the LLM runs (F34).
- **Models (Ollama 0.40.15 → 0.40.19, it updated itself during the project):** answers
  `llama3.2:3b` (Q4_K_M) and `llama3.2-3b-16k` (the same weights with a 16,384-token context);
  judges `qwen2.5:7b` and `qwen2.5:3b`; embeddings `nomic-embed-text`. All local, no paid API.
- **Data:** live SEC EDGAR (Apple) for the data path; generated meeting transcripts with planted,
  checkable facts for the long-input runs; hand-written question pairs for semantic reuse.

## What the gateway does, and what each part saved

The gateway avoids model work in four ways. Each applies to a different situation.

| Situation | Mechanism | Measured effect | Risk to correctness |
|---|---|---|---|
| Identical requests | Merging in flight, exact-match cache, SQLite store | 3-wave concurrent session: 34.4 s → 10.1 s, 23 → 9 model calls (F37) | No judgement of equivalence, but a wrong or outdated first answer is reused as it is, within its validity rules (F33, F37) |
| Same question, other words | Semantic reuse: embedding retrieval, reject-only rules, LLM judge | Reworded long report: 2.7–6.1 s → 0.07–0.60 s (F36); context-aware rules: coverage 19/40 → 36/40 on a third held-out set (F43) | 1–2 wrong reuses per 60 non-reusable pairs (F40); 0/60 on the third set (F43) |
| Different questions, same document | Prefix-aware scheduling of model calls | 24-request burst over 6 documents: 69.6 s → 29.8 s (F39) | Changes only the order requests reach the model; at temperature 0 no change in answers was seen, but order can affect the backend's cache state and is not proven never to affect output |
| A task a program can do deterministically | Local tools (`--tools`) | 60 tasks sent as 90 requests: all correct in 0.1 s with no model call, where the 3B model got 14/90 (F44) | No model hallucination, but results depend on the arguments, the tool's implementation, its unit table and its bounded precision; a model that plans the call can pick the wrong tool or arguments (F44) |

## 1. Data path (SEC EDGAR)

- **Merging and caching:** three MCP clients asking at once for the same record made one SEC
  request; six agent requests in two rounds cost one (F17, F19). After a restart, records came
  from SQLite with no SEC request, and their age continued across the restart (F22).
- **Rate limiting is exact:** a token bucket can admit 20 requests in a second at a limit of 10;
  the sliding window never exceeded 10 in a 55-request burst (F8). Retries pass the limiter
  (F12). Per-workload quotas protect a late workload (longest wait 2.0 s → 1.0 s) and cost no
  throughput (F20, F21).
- **Record versions are weak change signals:** the filing-list version changes on any filing,
  such as an insider Form 4 (F3), while record state and answer correctness vary independently
  (F7). A TTL hit can serve a stale version; the freshness label shows it (F15).
- **Fact-level dependencies avoid needless invalidation:** 14 financial questions cost 2 SEC
  requests (F24). When Apple filed a new 10-K, FY2024 values moved to the new filing unchanged;
  value-only dependencies kept the cached answers, where provenance-based ones would have dropped
  them (F24). XBRL facts need explicit period rules: duplicates, year-to-date values beside
  quarters, no standalone fiscal Q4 (F23).

## 2. LLM path: exact reuse

- 10 requests made 7 model calls (1 cache hit, 2 merged); grounded answers were reused after a
  dependency check with no extra SEC request (F25).
- Stored answers were reused a week later across a full shutdown (F26). The gateway ran with no
  data source at all: 62 non-financial requests made 6 model calls (F27).
- **Long transcripts (F34):** with exact reuse, a session of 8 requests about one transcript took
  30–41% less time than direct calls (1k: 8.8 → 5.2 s; 14k: 18.5 → 13.0 s) and processed 25%
  fewer input tokens. Most of the saving is not regenerating a long report (3.8–5.7 s → 0.00 s);
  the backend's own prompt cache already makes an immediate repeat of a short question cheap
  (0.10–0.16 s), so the gateway adds little there.
- **Concurrency (F37):** when agents ask at the same moment, merging collapses duplicates: a wave
  of 8 took 13.8 s direct and 7.6 s through the gateway (8 → 5 model calls).

## 3. Semantic reuse: safety

The reuse decision was evaluated on a development set (58 pairs, tuned on) and two held-out sets
written by ChatGPT without seeing results (80 and 100 pairs), each run once with a configuration
fixed beforehand. Results at similarity floor 0.80:

| Set | Judge | False reuse | Precision | Coverage |
|---|---|---|---|---|
| Held-out 1 (F30) | qwen2.5:7b | 1/51 | 0.94 | 15/29 |
| Held-out 1 (F35, exploratory) | qwen2.5:3b | 2/51 | 0.88 | 15/29 |
| Held-out 2 (F40) | qwen2.5:7b | 1/60 | 0.94 | 15/40 |
| Held-out 2 (F40) | qwen2.5:3b | 2/60 | 0.88 | 14/40 |
| Held-out 3, challenge set (F43), floor 0.70, context-aware rules | qwen2.5:7b | 0/60 | 1.00 | 36/40 |
| Held-out 3, same verdicts, floor 0.80, original rules | qwen2.5:7b | 0/60 | 1.00 | 19/40 |
| Development (F29) | llama3.2:3b, judge alone | 25/36 accepted | — | — |

- **The judge decides safety.** The 7B judge made 2 false reuses in 111 non-reusable held-out
  pairs: a change of output unit (milliliters vs liters, before the output-term rule existed) and
  Python `is` vs `==`. The 3B judge also accepted a reversed comparison, SQL `COUNT(*)` vs
  `COUNT(column)` and a ticket transfer vs a reissue. A 3B judge of another family
  (`llama3.2:3b`) accepted 25 of 36 non-reusable development pairs (F29).
- **Similarity is no safety signal:** reversed comparisons and negations scored highest (0.983–
  0.999), above most true paraphrases (F29, F30).
- **Retrieval and rules limit coverage, not the judge:** the 7B judge alone accepted 36 of 40
  reusable pairs (F40). Half of the natural, context-rich paraphrases fell below the 0.80 floor;
  coverage was 0/40 at 0.90 (F40). The reject-only rules rejected a quarter of reusable pairs
  because background sentences tripped word checks ("I don't understand…", "after searing the
  meat"); with the 7B judge they prevented no false reuse on either held-out set (F30, F40).
- **A post-hoc rule did not survive an independent test:** an output-term rule (units, languages,
  formats) removed the development set's false reuse (F31) but added no safety on the second
  held-out set and wrongly rejected one pair, mistaking an input ("database tables") for an output
  format (F40).
- **Development results overstated coverage:** 21/22 on the development set against 15/29 on the
  first held-out set (F30).

## 4. Traditional NLP in semantic reuse (F41–F43)

Following the professor's suggestion to depend less on models, two uses of CPU-only NLP were
tested, by replaying stored judge verdicts and then on a new held-out set.

- **Lexical retrieval instead of embeddings: rejected (F41).** Hashed word and character n-grams
  avoid the embedding call (13–17 ms), but lexical similarity runs the wrong way for safety:
  near-identical non-reusable pairs scored 0.86, reusable paraphrases about 0.5. Searched in an
  index, it sent about twice as many unrelated candidates to the judge (155 vs 77 judge calls on
  held-out set 2) and reused fewer answers (22 vs 26 of 40): about 3 s of embedding saved for
  about 5.5 s of judging and 4 more answer generations (replay estimate). The cheapest component
  did not make the cheapest system. Kept only as experimental code in `bench/`.
- **Context-aware rules: adopted as an option (F42, F43).** The reject-only rules had wrongly
  rejected a quarter of the reusable pairs because words in background sentences ("after
  searing the meat", "says not to put all investments in one place") tripped them. Rules that
  skip sentences that only describe the situation, while still checking numbers, units and
  stated constraints anywhere, recovered those pairs on the sets they were designed on with no
  new false reuse (F42, exploratory). On a third held-out challenge set with the configuration
  frozen and pushed before the set was seen, floor 0.70 + these rules + the 7B judge reached
  36/40 coverage with 0/60 false reuse, against 19/40 with the original rules; all 17 extra
  reuses came from the rules (F43).
- **The cost of that coverage:** three constrained non-reusable pairs ("My instructor says not
  to include any code", "Do not mention how the story ends", a quoted "do not retry") got past
  the rules and were stopped only by the judge (F43). A v2 of the rules catches them and loses no
  reusable pair, but was written after seeing that set (F43 addendum, exploratory). Moving work
  from rules to the judge makes the judge's reliability matter more, which weakens the case for
  the smaller 3B judge.
- **Defaults unchanged:** floor 0.80, original rules; `--context-aware-rules` is opt-in.

## 5. Deterministic local tools (F44)

The gateway can run trusted, deterministic tools without a model (`--tools`, off by default):
decimal arithmetic with bounded precision (28 significant digits), unit conversion with an
explicit table that refuses ambiguous units, and RFC 6901 JSON extraction. Each is a typed MCP
tool running through one `ToolRunner` with argument validation, input, output and concurrency
limits, an in-memory cache for results a tool declares public, merging of identical calls in
flight, and statistics apart from the LLM's. Tool results are not persisted to SQLite. A tool
that cannot do a task says so; the gateway never falls back to a model by itself.
Pre-registered benchmark: 60 distinct tasks (20 per kind), sent as 90 requests by 3 concurrent
agents, 15 tasks being asked by all three:

| Mode | Correct requests | Wall time | Model calls | Tokens in + out (total) |
|---|---|---|---|---|
| Model directly | 14/90 | 16.9 s | 90 | 14,818 + 2,171 (16,989) |
| Gateway `generate` | 14/90 | 14.5 s | 68 | 10,790 + 1,969 (12,759) |
| Tools, structured arguments | 90/90 | 0.1 s | 0 | 0 |
| Model plans the call, then the tool | 66/90 | 14.7 s | 60 plans + 11 fallbacks | 24,203 + 1,785 (25,988) |

- With structured arguments, the tools answered every request with no model call. This is the
  clearest result, and it combines the value of structured input with that of the gateway.
- The model scored 0/30 on arithmetic and on unit conversion under the pre-registered scoring:
  the first number in a reply, with answers capped at 64 tokens. It often wrote out its working
  first, and 26 of 90 replies hit the cap; scoring the same replies by their last or any number
  (exploratory) gives 5/30 on arithmetic and still 0/30 on units. 14/90 describes this prompt,
  cap and rule, not the model's arithmetic in general.
- When the agent has only natural language, tool-first execution bought correctness (66/90 vs
  14/90) at about the same time, but used about 53% more tokens than the model directly and
  about 104% more than the gateway's `generate`: here, planning cost more than the tools saved.
  Falling back to the model after a failed plan raised accuracy only to 67/90. Planning errors
  (wrong tool, wrong arguments such as US for imperial gallons) limited it.
- A cacheable read-only test tool shared by three agents halved executions (60 → 30) and time
  through caching. No request merged in that run; merging is covered by unit tests only.
- The gateway does not store answers cut off at the token limit, so 4 shared tasks were
  generated again by each agent (8 extra calls).
- Bounded precision: `1 / 3` gives 28 significant digits, and an integer longer than 28 digits
  is rounded (`2 ** 100` comes back in exponent form) while the status is still `ok`.

## 6. Semantic reuse: cost

- One reuse costs an embedding plus a judge call: about 130 prompt tokens and 0.05–0.07 s with the
  models loaded (F29, F40), about 0.1–0.6 s for the whole lookup (F35, F36).
- **Break-even:** reusing a short answer that regenerates in 0.13–0.16 s lost time (0.33 s); reusing
  a report that regenerates in 2.7–6.1 s saved most of it (F35, F36). With reports reused, the
  semantic mode was the fastest: 45–49% less time than direct at 1k–8k (F36).
- **Verification needs memory:** on the 8 GB GPU the 7B judge did not fit beside the answer model;
  each judgement swapped models and took 8.7 s (F34). The 3B judge fit (0.33 s) but erred more
  (F35). No judge here was both safe enough and cheap enough.
- Identical requests arriving together now share one lookup: 7 → 4 judgements for 4 distinct
  wordings (F37 addendum).

## 7. Long inputs

- **Silent truncation:** past its 4,096-token context window, Ollama dropped the whole transcript
  message (reporting 42 input tokens) and the model answered with finish reason "stop". The
  gateway now refuses answers whose reported input is under half the estimate (F32). With a
  16,384-token context the model read all planted facts at 16k tokens.
- **Answer quality, not reuse, limited correctness at 14k;** caching makes later answers
  consistent, not correct, and reuse carries a wrong first answer along (F33, F37).

## 8. Shared documents and scheduling

- The backend caches about 4 documents' prompts. Interleaving questions over 2–4 documents cost
  29–30% more time without re-reading them; over 6 documents every request re-read its document,
  82.9 s against 27.3 s grouped (F38).
- **Prefix-aware scheduling** queues model calls and sends those sharing a prompt prefix together.
  On a concurrent burst of 24 different questions over 6 documents: 71.1 s direct, 69.6 s through
  the gateway without a queue, 53.8 s queued in arrival order, **29.8 s with prefix affinity**;
  each document was read once and even the last request finished sooner (69.6 → 29.8 s) (F39).

## Method notes for the report

- Held-out discipline: configurations were recorded before each test-set run and never changed
  after; changes made after seeing a test set are reported as exploratory (bench/README.md).
- Confounds found and controlled: model loading (warm-up before timing, F33–F35); the backend's
  prompt cache carrying over between modes (a distinct first line per mode, F33–F34); first
  long-context allocation (a long warm-up, F38).
- Measurement traps: Ollama's `prompt_eval_count` reports the full prompt even on a cache hit; use
  `prompt_eval_duration` (F38). Summed per-request latencies double-count shared waiting; compare
  wall-clock time (F27).
- Replays: changes to retrieval or rules were first compared by replaying stored judge verdicts,
  calling no model, and checked to reproduce an earlier run exactly (F41, F42). For the third
  held-out set and for F44, the configuration, tasks, scoring and hypotheses were committed and
  pushed before the run (F43, F44).

## Limitations

- One machine, one GPU, small local models, temperature 0; most timings are single runs.
- Workload names are caller-supplied: there is no authentication, so isolation between teams is
  only as good as the callers' honesty.
- Semantic reuse sets are short single questions; long-document reuse was tested on a handful of
  cases (F34–F36).
- No hosted LLM was run; dollar costs are not measured.
- Answers are generated text: the gateway verifies when answers may be shared, not that they are
  right.
- The third held-out set is a challenge set written for the context-aware rules, and the F44
  tasks are synthetic, so neither measures coverage or savings on real traffic (F43, F44).

## Future work

- Semantic reuse: validate the v2 rules and floor 0.70 on a new held-out set, compare the core
  question in retrieval, and test a judge both reliable and small enough to fit beside the
  answer model (F40, F43).
- Tool-first execution: better planning (constrained output, examples) for agents that start
  from natural language, and expensive shared tools (database or document queries) where
  caching and merging matter (F44).
- Merging differently worded requests that are in flight together (F37).
- Scheduling: adaptive estimates of the backend's cache size (F38), fairness across workloads.
- Access keys, a persistent semantic index, a hosted-provider run, packaging.
