# Findings

What we measured or verified while building the gateway, with how we got it.
Each entry is marked **verified** (measured or checked) or **inferred** (reasoned, not yet checked).
Problems we hit and how we solved them are in [challenges.md](challenges.md).

## F1. The live EDGAR connector works
*2026-10-22 · verified*

`uv run --env-file .env pytest -m live -s` against Apple (CIK 320193): 2 tests passed, and each fetch
sent exactly one upstream request (`requests_sent == 1`).
Raw output: [runs/2026-10-22-live-edgar.txt](runs/2026-10-22-live-edgar.txt)

## F2. EDGAR lists recent filings newest first
*2026-10-22 · verified*

In the live `submissions` response, `filings.recent.filingDate[0]` is the latest date in the list.
This confirms the assumption behind how the connector picks the `submissions` version.

## F3. The `submissions` version is not a financial filing
*2026-10-22 · verified 2026-10-23*

Apple's `submissions` version was `0001140361-26-040540`. The prefix `0001140361` is a filing agent's
CIK, not Apple's `0000320193`. A second live run printed `filings.recent.form[0]`: the filing is a
**Form 4** (an insider transaction report), which contains no financial statements.
Raw output: [runs/2026-10-23-live-edgar-form.txt](runs/2026-10-23-live-edgar-form.txt)

Consequence: the `submissions` version changes on every filing of any type, so it is a noisy signal
for invalidating financial answers.

## F4. The `companyfacts` version is the company's own filing
*2026-10-22 · verified*

Apple's `companyfacts` version was `0000320193-26-000020`, the latest accession by filing date
across all facts. It is a better change signal for financial questions, but still per company,
not per fact.

## F5. Response sizes
*2026-10-22 · verified (Apple only)*

| Endpoint | Size (decompressed) |
|---|---|
| `submissions` | 163,917 bytes |
| `companyfacts` | 3,789,099 bytes |

Inferred: if large companies are similar, 250 of them need about 0.95 GB, and a 256 MB cache holds
about 70. A byte-bounded cache will see real eviction pressure. Sizes for more companies are needed
before choosing a capacity.

## F6. Live latency
*2026-10-22 · verified, single run*

The two live tests (two requests, including the 3.8 MB download) took 1.74 s in total on a home
network on 2026-10-22, and 1.06 s on 2026-10-23. Two samples; not a benchmark.

## F7. Record state and answer state are independent
*2026-10-19 to 2026-10-22 · partly supported by F3, partly reasoning*

All four combinations occur:

| Record | Answer | Example |
|---|---|---|
| unchanged | correct | a historical figure, e.g. FY2024 revenue |
| changed | correct | a new Form 4 arrives; revenue is unaffected (see F3) |
| unchanged | wrong | "latest revenue" after a new 10-K; no existing filing changed |
| changed | wrong | a relevant fact is revised |

This is the basis for comparing three invalidation policies: TTL, whole-record version, and
fact-aware.

## F8. A standard token bucket allows bursts above the limit
*2026-10-19 analysis · 2026-10-23 tested*

A token bucket with capacity C and refill rate R per second can admit up to C + R requests in one
1-second window. With C = R = 10 that is 20, which breaks the gate "never over 10 requests per
second at any moment". We use a sliding window instead; `test_never_more_than_limit_in_any_window`
sends 55 concurrent requests and confirms no 1-second window ever holds more than 10.

## F9. Findings changed the experiment design, not the core's size
*2026-10-22 · verified · updated 2026-10-23*

| Date | Built so far | Lines |
|---|---|---|
| 2026-10-22 | connector interface, EDGAR connector | ~300 |
| 2026-10-23 | + rate limiter, request merging, upstream path | 486 |
| 2026-10-23 | + byte-bounded cache, validity policy, gateway | 797 |

Current breakdown: `edgar.py` 190, `gateway.py` 144, `cache.py` 133, `base.py` 90, `ratelimit.py`
59, `upstream.py` 58, `merging.py` 47, `validity.py` 34, `clock.py` 21, `config.py` 18. Only
`edgar.py` (190 lines) is source-specific; the other ~600 lines are domain-free. Core files contain no
SEC or EDGAR references; `config.py` holds the only SEC-specific setting outside the EDGAR
connector, and `test_boundaries.py` enforces this.

## F10. `time.monotonic()` is coarse on Windows with Python 3.11
*2026-10-23 · verified*

| Clock | Windows implementation | Resolution |
|---|---|---|
| `time.monotonic()` | `GetTickCount64()` | 15.625 ms |
| `time.perf_counter()` | `QueryPerformanceCounter()` | 100 ns |

Spotted from rounded timestamps (`53479.0`, `53479.187`) in a test failure. A clock this coarse can
make the limiter see a window as clear up to one tick early, so 11 requests could fall in one real
second. The real clock now uses `time.perf_counter()`.

## F11. Merged requests cost one slot and one upstream request
*2026-10-23 · verified (offline test)*

In `test_merged_requests_use_one_limiter_slot`, 10 concurrent requests for the same key go through
`RequestMerger` and `Upstream`: the connector is called once, `Upstream.attempts == 1`, and the rate
limiter records one admission. Without merging, the same burst would take 10 slots, more than a
full second of EDGAR capacity at 8 per second.

## F12. Retries are rate limited like first attempts
*2026-10-23 · verified (offline test, simulated clock)*

In `test_every_retry_passes_the_limiter`, a fetch that fails twice and then succeeds, with a limit of
one request per second and no backoff, finishes at simulated time 2.0 s: three attempts, three
limiter slots. A retry cannot skip the limiter.

## F13. The offline suite stays fast
*2026-10-23 · verified*

53 offline tests ran in about 0.5 s on 2026-10-23; after the cache and gateway, 80 tests run in
about 0.54 s. The three slowest (about 0.1 s each) are the rate limiter's cancellation, timeout and
shutdown tests, which use the real clock on purpose; everything else uses the simulated clock.

## F14. Apple's data did not change across several days
*2026-10-23 · verified · extended 2026-10-26*

The 2026-10-22 and 2026-10-23 live runs returned identical versions and sizes for both endpoints
(`submissions` `0001140361-26-040540`, 163,917 bytes; `companyfacts` `0000320193-26-000020`,
3,789,099 bytes). The 2026-10-26 end-to-end demo (F19) returned the same `submissions` version and
size again, so Apple's filing list was unchanged for at least four days. Refetching either endpoint
a day later would have cost two requests and about 4 MB of download for no new information. A few
snapshots of one company are anecdotal, but this is the kind of waste (category 2: refetch after TTL
expiry with unchanged data) the request profiling will measure.

**Update 2026-11-02.** The `submissions` version changed between 2026-10-26 and 2026-11-02, from
`0001140361-26-040540` (163,917 bytes) to `0001140361-26-041201` (163,586 bytes), seen in the F22
run. The new accession number again starts with the filing agent's CIK (see F3); its form type was
not checked. The size went down, so a newer version does not mean more data.

## F15. A stale hit is invisible to the TTL but visible in the label
*2026-10-23 · verified (offline test, simulated clock)*

In `test_stale_hit_inside_ttl_is_visible_in_the_label`, the source changes from version `v1` to `v2`
60 seconds after the gateway cached `v1`. With a one-hour TTL the gateway still serves `v1` from the
cache: a stale hit. The freshness label reports `version=v1` and `age_seconds=60`, so the agent can
see what it got. This is the cache-safety problem the experiments will measure at scale: how often
TTL-based serving returns outdated data, and what preventing it costs in upstream requests.

## F16. The gateway classifies every upstream fetch
*2026-10-23 · verified (offline tests)*

Each upstream fetch is tagged with one reason: `FIRST`, `REFETCH_UNCHANGED`, `REFETCH_CHANGED`,
`REFETCH_UNKNOWN`, `EVICTED`, or `UNCACHEABLE`. Tests check each one, and check that 10 merged
callers produce one fetch and one reason, not ten. These counts are the input for the planned
request profiling (share of waste = unchanged refetches + eviction refetches).

## F17. Three MCP clients share one upstream fetch
*2026-10-26 · verified (offline test, in-process MCP clients)*

In `test_three_clients_share_one_fetch`, three separate MCP clients call `get_record` for the same
key at the same time through the real MCP protocol (in-process, no network). The gateway records
three misses and the source is called once. This is the build-order acceptance test for "two or
three clients connected at once". Not yet measured over HTTP against live EDGAR.

## F18. The MCP layer adds visible but small test time
*2026-10-26 · verified*

With the 7 MCP server tests added, the offline suite (87 tests) takes about 1.07 s, up from about
0.54 s for 80 tests. MCP client setup is the main cost; it is still fast enough to run on every
change.

## F19. The gateway works end to end against live EDGAR
*2026-10-26 · verified (live run)*

`scripts/demo_3_clients.py` against a server started with
`python -m multi_agent_ai_systems --http 8000`: three separate MCP clients over streamable HTTP ask
for Apple's `submissions` at the same time, then again.

| | Agent requests | Served from | SEC requests |
|---|---|---|---|
| Round 1 | 3 | upstream, all three merged into one fetch | 1 |
| Round 2 | 3 | cache (age 0.08–0.09 s) | 0 |

Gateway stats: 3 misses, 3 hits, one fetch with reason `first`, `upstream_attempts = 1`, one cache
entry of 163,917 bytes (0.06% of 256 MB), no evictions, rate limit 8 per second (0.8 safety
factor). Every layer worked together live: MCP over HTTP, shared gateway, merging, cache, freshness
labels, rate limiter, EDGAR connector.

Six agent requests cost one SEC request in this run. That is a demonstration, not a measured
saving: one key, three agents, two rounds. Real savings and stale-answer rates are for the
evaluation harness.
Raw output: [runs/2026-10-26-demo-three-clients.txt](runs/2026-10-26-demo-three-clients.txt)

## F20. Per-workload quotas split the limit even when one workload arrives first
*2026-10-27 · verified (offline tests, simulated clock)*

In `test_quotas_split_each_window`, the limit is 4 per second and workloads A and B have a quota of
2 each. All 8 of A's requests are queued before any of B's. Plain arrival order would give A the
first two seconds entirely; with `QuotaFIFO`, every one-second window admits exactly two A and two
B, and all 16 requests finish at simulated time 3.0 s. When B is idle, A may use the whole limit
(`test_idle_capacity_is_borrowed`: four A requests with quota 1, all admitted at t = 0), so quotas
cost no throughput. Workloads not in the configuration share one `default` bucket. The rate gate
tests from F8 still pass unchanged on the new limiter.

Suite: 94 offline tests in 1.18 s (was about 1.07 s for 87), so the dispatcher adds no visible cost.

## F21. Only the workload that starts a fetch pays for it
*2026-11-02 · verified (offline tests, simulated clock)*

With workload identity passed from `get_record` down to the rate limiter:

- Workloads A, B and C ask for the same key at once: the source is called once, A (first) is
  charged one limiter slot, and B and C use none of their share. A cache hit uses no share either.
- Through the whole gateway (`test_quota_protects_a_workload_that_arrives_late`), at 4 requests per
  second with quotas A = 2 and B = 2, A queues 8 fetches before B queues 4. B's longest wait is
  1.0 s; plain arrival order would make it 2.0 s. Once B is done, A uses the whole limit, so A's
  longest wait is 2.0 s instead of 3.0 s: quotas cost no throughput.

`gateway_stats` now reports hits, misses, fetches started, slots used and longest wait per workload.
Workload names are caller-supplied and unverified until access keys exist (C14). Suite: 100 offline
tests in 1.29 s.

## F22. Records survive a restart and are reused without a new SEC request
*2026-11-02 · verified (live run)*

Server started with `--db gateway.db`; `scripts/demo_3_clients.py` run, the server stopped and
started again with the same command, and the demo run again 4.8 minutes later.

| | Round 1 served from | Round 2 served from | SEC requests |
|---|---|---|---|
| Run 1 (cold) | upstream, 3 merged into 1 | memory cache | 1 |
| Run 2 (after restart) | 1 from the SQLite store, 2 from memory | memory cache | 0 |

In run 2 the first request to arrive read the record from SQLite (`store_hits: 1`) and copied it
into memory; the other five requests were memory hits. Store reads are synchronous, so only one
disk read happened for the key. The age continued across the restart (287.6 s, matching the time
between runs) because the store records wall-clock time: restarting does not reset the TTL.
Without the store, run 2 would have cost a new SEC request. Offline: 111 tests.
Raw output: [runs/2026-11-02-store-restart.txt](runs/2026-11-02-store-restart.txt)

## F23. Financial period identification and duplicate observations in SEC EDGAR
*2026-11-02 · verified (live, Apple only)*

Examining Apple's `companyfacts` (all `NetIncomeLoss` facts ending in 2024) showed several
challenges for deterministic fact retrieval:

1. The `fy` and `fp` fields can describe the filing that contains a fact rather than the period the
   fact measures. Apple's FY2024 net income (2023-10-01 to 2024-09-28, $93,736,000,000) appears with
   `fy=2024 FY` in the 2024 10-K and with `fy=2025 FY` in the 2025 10-K, as a comparative.
2. Historical values can appear in several filings, including later comparative disclosures, so one
   reporting period can have several observations. Here every period in 2024 appeared twice, with
   equal values.
3. Quarterly filings can contain both standalone quarterly values and year-to-date values for the
   same end date (fiscal Q2 2024: 3 months $23,636,000,000; 6 months $57,552,000,000). Only the
   period duration tells them apart.
4. Fiscal Q4 may lack a directly reported standalone quarterly fact. No 3-month fact ends on
   2024-09-28; that quarter exists only inside the annual value. It must be reported as unavailable
   or carefully derived.
5. Calendar-based `frame` labels (e.g. `CY2024Q1` for Apple's fiscal Q2) appear on only one of the
   duplicate observations and should not be treated as authoritative fiscal-period identifiers.

Apple reports revenue under several concept names across years
(`RevenueFromContractWithCustomerExcludingAssessedTax`, `Revenues`, `SalesRevenueNet`).

A second check the same day covered the other five metrics in the spec. Revenue (current concept),
operating income and diluted EPS show the same pattern as net income: two observations per 2024
period, year-to-date values next to quarter values, and no 3-month fact for fiscal Q4. Total assets
and cash are instant facts (no start date); each year-end balance (2024-09-28) appeared in five
filings: the 2024 10-K and, as the prior year-end comparative, the three 2025 10-Qs and the 2025
10-K. The `submissions` record lists each filing's `reportDate` (2024 10-K: 2024-09-28) and
`acceptanceDateTime`, which give the filing metadata the selection rules need. These
findings motivate explicit period-resolution rules, source provenance on every answer, and
conservative handling of ambiguous or unavailable facts; see [xbrl-selection.md](xbrl-selection.md).
Raw output: [runs/2026-11-02-companyfacts-netincome.txt](runs/2026-11-02-companyfacts-netincome.txt),
[runs/2026-11-02-companyfacts-metrics.txt](runs/2026-11-02-companyfacts-metrics.txt)

## F24. `get_fact` works on a company's full history, and a new filing moved provenance but not values
*2026-11-08 · verified (live, Apple only, one run)*

Fourteen `get_fact` questions over HTTP against a freshly started gateway cost 2 requests to SEC
(`companyfacts` and `submissions`, once each). Repeating `NetIncome FY2024` returned `miss`, then
`match`. This was the resolver's first run on all of Apple's facts rather than rows filtered to
2024; no question gave an "unresolved period" or "ambiguous value" error.

Every value checked on 2026-11-02 came back unchanged: net income FY2024 $93,736,000,000 and fiscal
Q2 2024 $23,636,000,000, revenue FY2024 $391,035,000,000, operating income FY2024
$123,216,000,000, diluted EPS Q2 2024 $1.53, total assets FY2024 $364,980,000,000, cash FY2024
$29,943,000,000. Fiscal Q4 of a duration metric was refused as "not reported" (2024Q4, and
`latest_quarter` right after the 10-K as 2026Q4), never replaced by Q3; for total assets, 2024Q4
and `latest_quarter` returned the year-end balance.

Apple filed its FY2026 10-K (`0000320193-26-000026`) on 2026-11-03, the day after the F23 runs. Net
income, revenue and operating income for FY2024 now resolve to that filing instead of
`0000320193-25-000079`, with the same values. This is the unchanged-comparative case: a
dependency comparing `(value, accn, filed)` would have invalidated answers cached before that
filing, while the value-only `fact.v1` keeps them. Total assets and cash for FY2024 stayed on
`0000320193-25-000079`.

Limits: one company and one run. The data did not change between asks, so no invalidation occurred
(`changed_probes` is empty); the comparison above is between this run and the 2026-11-02 runs. The
three values first seen here (net income FY2026 $132,175,000,000, net income 2026Q3
$29,789,000,000, total assets 2026Q4 $404,548,000,000) have not been checked against the filings.
Refused questions are counted as `miss`, so 13 misses include 2 refusals; 11 answers were stored.
Offline: 171 tests.
Raw output: [runs/2026-11-08-get-fact-live.txt](runs/2026-11-08-get-fact-live.txt)

## F25. The LLM path works live: repeats, merged requests and grounded answers avoid model calls
*2026-11-08 · verified (live, local model, one short session)*

Requests went through the `generate` MCP tool to `llama3.2:3b` on Ollama 0.40.15 (ID
`a80c4f17acd5`). In the first complete run, 10 requests made 7 model calls: one exact repeat came
from the cache and two of three identical concurrent requests merged. The same prompt from a
different workload generated its own answer, so responses stayed private. All token counters
matched a hand calculation in each run (run 1: 348 + 133 spent, 103 + 8 avoided).

A grounded request for Apple's FY2024 net income returned the correct value, $93,736,000,000. Its
repeat came from the cache in 0.01 s after the dependency check passed, with no additional SEC
request. Responses cut off by `max_tokens` (`finish_reason` `length`) were regenerated every time;
this included a grounded request first sent with too small a limit.

After the gateway restarted on the same SQLite file, 10 requests made 2 model calls, both for the
cut-off prompt that is never stored; 4 came from the store and 4 from memory. Rechecking the grounded
answer cost 2 SEC requests, because this server kept data records in memory only (no `--db`).

With Ollama stopped, all ten requests returned a readable `source error` and nothing was stored.

Limits: one model, one machine, a handful of prompts. No fact changed, so live invalidation was not
observed (`changed_probes` is empty; offline tests cover it). The restart came minutes after
storage, so this is not the 24-hour acceptance run. Model generation took about 0.04-0.9 s once
loaded, so time saved on short local answers is small. The first call's 2.29 s included model load
and is counted in `generation_seconds_spent` and in every later `generation_seconds_avoided` for
that answer, so those totals are inflated and should not be quoted. Dollar estimates are `null`
because a local model has no provider price. The answer's value was right, but it also said the
data was "not for Apple specifically", because the prompt identifies the company only by CIK;
generated text remains unverified. Quantization was not recorded.
Offline: 268 tests.
Raw output: [runs/2026-11-08-llm-live.txt](runs/2026-11-08-llm-live.txt)

## F26. Stored LLM answers are reused a week later, across a full shutdown
*2026-11-15 · verified (live, local model, one run)*

This is the 24-hour acceptance run. The answers stored on 2026-11-08 (F25) were served after the
gateway and Ollama had been shut down for a week. The same 10 requests as in F25 made 2 model
calls, both for the prompt cut off by `max_tokens`, which is never stored; 4 answers came from the
SQLite store and 4 from memory. The answers were 604,314 s old (7 days minus 486 s), within the
default 7-day response lifetime. The grounded answer was rechecked with 2 SEC requests, its fact
still matched, and it was reused with the same value, $93,736,000,000. Token counters matched a
hand calculation (68 + 6 spent, 383 + 169 avoided).

Ollama updated itself from 0.40.15 to 0.40.16 between storing and reusing, and the answers were
still reused. The model version in the key is the model ID plus the `created` time from `/models`,
so it tracks the model files, not the runtime that executes them. The weights were unchanged here
(same ID `a80c4f17acd5`), so reuse was correct, but a runtime update can change output slightly
and the gateway cannot see it.

Limits: one run, one model. Whether the server was started with `--llm-ttl 1209600` was not
recorded; every age is below the default lifetime, so the result holds either way. The cut-off
call's 25.38 s includes loading the model. The run shows survival across a shutdown and a week of
ageing, not a week of continuous uptime. Model: `llama3.2:3b`, 3.2B parameters, Q4_K_M.
Offline: 268 tests at the code used (commit 7497b74).
Raw output: [runs/2026-11-15-llm-24h-restart.txt](runs/2026-11-15-llm-24h-restart.txt)

## F27. The gateway runs without any data source, and non-financial prompts are reused
*2026-11-15 · verified (live, local model, one session)*

The gateway started with only `--llm-model` and `--llm-db`: no `.env`, no `--edgar`, no SEC
settings. Its stats had no data-source section. Three agents in one workload sent the same five
non-financial prompts (a translation, a fact, a one-word answer, a definition and a haiku)
concurrently, then again. 31 requests, counting one from a second workload, made 6 model calls:
in round 1, 5 calls served 15 requests (10 merged into calls in flight); round 2 was 15 cache hits
in 0.02 s; the second workload's identical prompt was generated separately. After a restart on the
same SQLite file, the same 31 requests made 0 model calls: 6 came from the store and 25 from
memory, including the second workload's own answer. Token counters matched a hand calculation in
both runs (run 2: 1,191 + 394 avoided).

Limits: the prompts were chosen to repeat, so 6 calls for 62 requests is not a general savings
rate; that needs the with/without-gateway experiment. LLM counters are pooled under `default`
because the LLM path has no per-workload allocation policy, so per-workload numbers are not
available, even though answers stay private per workload. `generation_seconds` and
`overhead_seconds` add up each request's own latency, so concurrent requests count shared waiting
more than once: run 1 reports 11.18 s of generation in a round that took 2.83 s, and run 2 reports
4.50 s of overhead for rounds that took 0.37 s. Time comparisons must use elapsed wall-clock time.
Offline: 274 tests (commit 2a5e6f7).
Raw output: [runs/2026-11-15-llm-only-nonfinance.txt](runs/2026-11-15-llm-only-nonfinance.txt)

## F28. Semantic reuse makes the intended decision in four demo cases, but cold models make it slow
*2026-11-25 · verified (live, four hand-picked cases, one run; transcribed from screenshots)*

Demo step 7 asks a question and then a differently worded one, in a workload with semantic
reuse active (similarity floor 0.8 for the demo; answers `llama3.2:3b`, embeddings
`nomic-embed-text:latest`, judge `qwen2.5:7b`). All four cases ended as designed. "Which
planet is the biggest?" was served the answer to "What is the largest planet?" (similarity
0.9463, judge SAME, source `similar`). "Should this file be deleted?" after "Can this file be
deleted?" was rejected by the rules (modal verbs differ) without calling the judge. "Explain
TCP in detail." after "Explain TCP in one sentence." was rejected by the judge (DIFFERENT).
"Who wrote Macbeth?" after "Who wrote Hamlet?" was left uncertain (UNSURE) and generated. In
the three cases that did not reuse, the second question was generated normally.

Cold models dominated the time. The first case took 88.94 s: 40.22 s for the first question
(loading the answer model and the embedding model) and 48.72 s for the reused one (loading the
judge). The demo warm-up loaded only the answer model at that point; it now also loads the
embedding model and the judge (commit 804e2fa).

Reuse did not pay off on these short answers. The reused answer avoided 106 tokens; one judge
call costs about 120 prompt tokens (119-120 per call in the live checks of 2026-11-24), and
judge tokens are counted separately (`judge_cost`), not in "tokens spent". Semantic reuse
saves only when the answer costs much more to generate than a judgement.

Limits: four hand-picked cases chosen to show each decision, one run, numbers transcribed from
screenshots. They show the decision path works, not that the judge is reliable; that needs a
labelled set. The 0.8 similarity floor was chosen so that every case reached a decision; it is
not a recommended setting. In the first case the counters show 2 model calls for one
generation; the tokens (139 spent = 106 for the question + 33) suggest a warm-up request ran in
the same seconds (inferred, not checked). The answer model's replies were weak in places (it
refused the file question and called Hamlet's authorship debated); this does not affect the
reuse decisions.
Offline: 320 tests (commit 1315542).
Raw output: [runs/2026-11-25-semantic-demo-step7.txt](runs/2026-11-25-semantic-demo-step7.txt)

## F29. On the development set, the 7B judge makes one false reuse; the 3B judge is unusable, and similarity is no safety signal
*2026-11-25 · verified (development set of 58 pairs, tuned on; three runs)*

`bench/judge_eval.py` ran the development set (`bench/pairs.jsonl` v0.2: 22 pairs whose
earlier answer may be reused, 36 where it may not) through embedding similarity, the
reject-only rules and an LLM judge, calling the models directly.

The judge decides safety. On its own, `qwen2.5:7b` called 1 of the 36 non-reusable pairs SAME;
`llama3.2:3b` called 25 of them SAME, including Hamlet/Macbeth, capital/population of France
and TCP/UDP delivery. With the rules in front, the 3B chain still accepted 15. The 7B chain's
one false reuse was d23, "Answer in French: what is the capital of Japan?" against the same
question in English: the judge did not treat the answer language as a requirement. Adding
"length, language or unit" to the judge prompt did not change that verdict.

Embedding similarity does not separate safe from unsafe pairs. The highest similarities in the
set belong to pairs with opposite meaning: "Is Paris more populous than London?" against the
reverse (0.995), "Did Germany invade Poland?" against the reverse (0.991), and "Is a tomato a
fruit?" against "... not a fruit?" (0.983), above most true paraphrases (0.755-0.989). With the
7B judge, raising the similarity floor from 0.80 to 0.90 left false reuse at 1/36 and lowered
coverage from 21/22 to 18/22; only at 0.95 did the false reuse disappear, at coverage 10/22. The
floor mainly decides how many pairs pay for a judge call (27 of 36 non-reusable pairs reach the
verifiers at 0.80, 16 at 0.90).

The rules first blocked 2 reusable pairs for "modal verbs differ": "Can you explain ..." and
"how can I ..." used "can" as a polite request or as "how do I". After the rule ignored those
phrases (commit e6ce328), the 7B chain judged all 22 reusable pairs SAME; at floor 0.80 coverage
rose from 19/22 to 21/22 with false reuse unchanged at 1/36 (precision 0.95). Judging cost
124-130 prompt tokens per call and took a median of 0.06 s with the model loaded.

Limits: 58 hand-written short questions with no conversation history; the set was written by
the same assistant that tuned the rules and prompt, and both changes were made after seeing
these results, so the numbers are a development result, not a measured error rate. "No false
reuse" at floor 0.95 means none among 36 pairs. Run A's per-pair file was overwritten by run C;
both outputs are in the run log, and run B was made with the rules before the change. The
reported numbers will come from a separate test set written by others, run once with the
configuration fixed beforehand (judge `qwen2.5:7b`, current rules and prompt, floor 0.80).
Offline: 322 tests (commit e6ce328).
Raw output: [runs/2026-11-25-judge-eval-dev.txt](runs/2026-11-25-judge-eval-dev.txt)

## F30. On a held-out test set, semantic reuse makes 1 false reuse in 51 but recovers only about half of the reusable pairs
*2026-11-29 · verified (held-out set of 80 pairs, one run of a frozen configuration; algorithm evaluation)*

The frozen configuration (judge `qwen2.5:7b`, current rules and prompt, embeddings
`nomic-embed-text:latest`, floor 0.80) ran once on `bench/test-pairs.jsonl`: 80 pairs written
by ChatGPT and Liu without seeing development results, 29 reusable and 51 not after a label
review that relabelled one pair before the run.

At floor 0.80 the gateway path reused 15 of the 29 reusable pairs and 1 of the 51 non-reusable
pairs (precision 0.94). The one false reuse was t79, "Convert 12 US fluid ounces to
milliliters" against "... to liters": the judge ignored a change of output unit, as it ignored a
change of output language on the development set (F29, d23), although the prompt names both.
Three more non-reusable pairs ended UNSURE and were generated normally.

The judge was not the main cause of lost reuse. On its own it called all 29 reusable pairs SAME
and 1 of 51 non-reusable pairs SAME. Two earlier stages lost the rest:

- The rules rejected 8 of the 29 reusable pairs, all of them natural paraphrases with added
  context: "I'm reading a legal case and don't understand ..." (negation), "How should I get the
  stain out?" against "What's a practical way ..." (modal verbs), "just after it rained"
  (direction words). In this set the rules rejected 9 non-reusable pairs, and the judge also
  called all 9 DIFFERENT, so the rules prevented no false reuse here; they only saved judge
  calls and cost coverage. (On the development set the rules likewise changed no false reuse
  for the 7B judge; they did cut the 3B judge's false reuse from 25 to 15, F29.)
- Similarity left out more. Natural paraphrases with context scored low (t05 0.659, t80 0.666,
  t70 0.701), and non-reusable pairs scored highest (t12 0.999, t73 0.996, t45 0.993). Coverage
  fell from 15/29 at floor 0.80 to 9/29 at 0.85 and 1/29 at 0.90.

The development set overstated coverage: 21/22 there against 15/29 here at the same floor,
because its paraphrases were short rewordings without context. False reuse was similar (1/36
there, 1/51 here).

At floor 0.80, 44 of the 80 pairs would call the judge on the gateway path (the evaluation calls
it for every pair). A judge call used 136 prompt tokens and took a median of 0.07 s with the model
loaded; the slowest, 12.35 s, included loading it.

Limits: 80 short single questions, one run, temperature 0. "1 false reuse in 51" is an observed
count on this set, not an error rate for other workloads. Claude read the questions when checking
labels, though no setting changed afterwards. The judge prompt's criterion is stricter than the
labels; that is a stated goal, not a guarantee. This evaluates the reuse decision only, not
end-to-end savings on real workloads. Any later change to the rules, floor or prompt is
exploratory and needs another unseen set to be reported.
Offline: 326 tests (commit 0bd07e5).
Raw output: [runs/2026-11-29-judge-eval-test.txt](runs/2026-11-29-judge-eval-test.txt)

Breakdown added after review (from the per-pair results): of the 14 reusable pairs not reused,
9 fell below the 0.80 similarity floor and 5 more passed the floor but were rejected by the
rules (3 of the pairs below the floor were also rejected by the rules; they are counted once,
under similarity). Two error measures differ and both matter: 1 of 51 non-reusable pairs was
accepted (2.0%), and 1 of the 16 approved reuses was wrong (6.25%); the second is the share of
reused answers a caller would receive in error.

## F31. A rule on explicit output terms removes the development set's false reuse without losing reuse
*2026-11-29 · verified (development set; exploratory, the rule was added after seeing F30)*

A reject-only rule now refuses reuse when the two questions name different explicit output
terms: units, languages or formats, with spelling variants grouped ("ml", "milliliters",
"millilitres"). On the development set it rejected d23 (answer in French against English, the
only pair the 7B judge had accepted wrongly), d26 (Celsius against Fahrenheit) and d27
(kilometers against miles). Reusable pairs that name the same unit or language in other words
(s03, s08, s15, s16) still passed. At floor 0.80, false reuse went from 1/36 to 0/36 and
coverage stayed 21/22.

The rule targets what the judge handles badly: both judge errors so far, d23 (language) and t79
(unit, F30), changed an output requirement the judge prompt names explicitly.

Limits: the rule was written after the held-out test set exposed t79, and this run is on the
development set, so it shows the rule does no harm here, not that it works on unseen questions;
that needs a new unseen set. It matches a fixed word list and does not tell input formats from
output formats: "read CSV files" against "parse comma-separated values" would be rejected
(lost reuse, not a false reuse), and terms outside the list ("in metric units") are left to
the judge. It is a rule on output terms, not a structured output contract.
Offline: 334 tests, counted after F32's truncation check was added on top of commit bd18ed5.
Raw output: [runs/2026-11-29-output-terms-dev.txt](runs/2026-11-29-output-terms-dev.txt)

## F32. Past its context window, Ollama silently drops a whole long message and the model answers without it
*2026-11-29 · verified (one model, two context settings, one run each)*

`bench/context_probe.py` hid three code words at 10%, 50% and 90% of a generated meeting
transcript and asked for all of them. With `llama3.2:3b` at its default 4096-token context
window, 1,000- and 4,000-token transcripts were read in full (1,100 and 4,041 prompt tokens
reported, all three codes found). At 8,000 and 16,000 tokens Ollama reported only 42 prompt
tokens, about the system message and the final question: the whole transcript message was
dropped. The model still answered, found no code, and the finish reason was "stop". Nothing in
the response signals the loss.

The same weights with a 16,384-token context window (`llama3.2-3b-16k`, built from a Modelfile
with `num_ctx 16384`) read all four lengths: 7,961 and 15,820 prompt tokens reported at the two
longest, all three codes found every time, 1.9 s and 4.3 s per call.

For the gateway this is a correctness problem, not only a capacity limit: an answer produced
without the document looks normal and would be cached and reused. The gateway now refuses such
an answer when the backend reports less than half the estimated input on a request of at least
512 estimated tokens: it returns an error, stores nothing and does not retry (an
`InputTruncatedError`, counted as `truncated_inputs`).

Limits: one model, one run per length, a synthetic transcript of repeated template lines, and a
search task rather than reasoning over the content. Finding all three codes shows the input was
read, not that the model reasons well over 16,000 tokens. The check catches whole messages
dropped, as seen here; a partial cut near the limit, or a backend that reports no usage, would
pass it. The 16k model needs more memory; whether it stayed fully on the GPU was not recorded.
Raw output: [runs/2026-11-29-context-probe.txt](runs/2026-11-29-context-probe.txt)

## F33. On long transcripts the gateway cuts calls and tokens and removes repeated long outputs; the first benchmark design confounds time and one question
*2026-11-29 · verified for counts; times and one correctness check not comparable (first design, one run)*

`bench/meeting_eval.py` sent the same 8 requests about a generated meeting transcript three
ways at about 1k, 4k, 8k and 14k tokens, with `llama3.2-3b-16k` (F32).

Calls and tokens fell as designed at every length: 8 model calls direct, 6 through the gateway
with exact-match reuse, 5 with semantic reuse. At 14k the input tokens processed were 100,358,
75,266 and 62,720 (25% and 38% fewer). A repeated detailed report came back from the cache in
0.00 s, while generating it again directly took 2.30 s, 3.38 s, 4.03 s and 4.67 s as the
transcript grew. When the transcript changed version, no mode served the old answer: up to 8k
all three answered "April 4"; at 14k all three failed to find a date, which is the model's
error, not reuse.

Ollama's own prompt cache already makes an immediate exact repeat cheap: the second identical
direct call took 0.10-0.53 s against 0.26-3.25 s for the first. Where the backend's cache is
warm, the gateway's extra saving on exact repeats is mostly output generation; it is larger
when the backend cache has been displaced, and on a provider that bills every input token.

Semantic reuse was slower than no reuse on this machine. The 7B judge and the 16k answer model
did not fit on the GPU together: `ollama ps`, taken three times during the 8k and 14k runs,
never showed the judge loaded. Each judgement loaded the judge (the reused paraphrase took
8.7 s every time) and the next request reloaded the answer model (3.0-5.5 s, against 0.1 s in
the exact-match run). Verification costs GPU memory as well as tokens and time.

Answer quality, not reuse, set correctness at length. At 14k the model said the transcript
did not mention a deadline in most runs. Identical requests at temperature 0 gave different
answers in different modes ("It does not say." against "... does not mention a specific
deadline ..."), likely from the backend's cache state; caching makes later answers consistent,
not correct. Reuse inherits the first answer: at 14k the direct paraphrase found "March 14",
while the semantic run reused an earlier answer that had not.

Limits, and fixes before a rerun: the call meant to clear the backend's prompt cache between
modes did not (the first exact-match request at 14k took 0.62 s after 3.25 s direct), so total
times across modes are not comparable. The owner question was badly written: the decision line
read "Marco: Decision: Priya Shah owns ..." and the model answered "Marco" at 8k and 14k. The
answer check was loose: an answer saying the transcript "does not mention a specific deadline"
and later naming March 14 counted as correct. One run, one machine, a template transcript.
Raw output: [runs/2026-11-29-meeting-benchmark-v1.txt](runs/2026-11-29-meeting-benchmark-v1.txt)

## F34. With a fair comparison, exact-match reuse saves 30-41% of the time on long-transcript sessions, mostly by not regenerating long answers; semantic reuse needs GPU memory this machine lacks
*2026-11-29 · verified (one run per setting, one machine; second version of the benchmark)*

The meeting benchmark was fixed after F33: each mode's transcript starts with its own first
line, so the backend's cached prompt prefix cannot carry over between modes; decisions no
longer name a speaker; and an answer that says the transcript is silent counts as wrong.

With `llama3.2-3b-16k`, direct calls against the gateway with exact-match reuse, all 40 checked
answers were correct in both modes at all four lengths (including the owner question and the
14k deadline that F33's design had broken). The first request in each mode now took about the
same time (14k: 2.97 s direct, 3.18 s through the gateway), so totals are comparable:

| Transcript | Direct | Gateway, exact reuse | Saved | Input tokens saved |
|---|---|---|---|---|
| 1k | 8.8 s | 5.2 s | 3.6 s (41%) | 25% |
| 4k | 10.9 s | 6.8 s | 4.1 s (38%) | 25% |
| 8k | 13.9 s | 9.0 s | 4.9 s (35%) | 25% |
| 14k | 18.5 s | 13.0 s | 5.5 s (30%) | 25% |

Most of the saving is the repeated detailed report, which the gateway returned in 0.00 s
against 3.79-5.65 s to regenerate. An immediate exact repeat of a short question cost only
0.10-0.16 s directly, because the backend reuses the cached prompt; there the gateway adds
little. The absolute saving grows with transcript length while the share falls, since the
requests that are not reused grow too. The gateway's own cost showed on the first request of
each mode: 0.2-0.3 s more than direct, flat across lengths.

Semantic reuse could not be measured without model swapping on this machine. With the default
`llama3.2:3b` and a 1k transcript, the reused paraphrase took 8.73 s and the next request
2.99 s (0.09 s in the exact-match mode), the same as with the 16k model in F33 and unchanged
after unloading the 16k model. Right after the run, `ollama ps` showed only the answer and
embedding models loaded, and `nvidia-smi` reported 5,267 of 8,192 MiB in use on the RTX 3060
Ti: with about 2.3 GB held outside these two models, the 4.8 GB judge does not fit beside
them, so each judgement loads the judge and the next request reloads the answer model.
(On 2026-11-24 all three models had fit; what else held GPU memory this time was not checked.)
The paraphrase answer itself was correct and the gateway made 5 model calls against 6 and 8.

Limits: one run per setting on one machine; a template transcript with three planted facts;
temperature 0 and a 3B model. Times include the backend's own prompt cache within a mode, as
real use would. The semantic result shows the cost of swapping, not the cost of judging with
the judge resident. Ollama had updated itself to 0.40.19 by this run (0.40.16 in F32-F33).
Raw output: [runs/2026-11-29-meeting-benchmark-v2.txt](runs/2026-11-29-meeting-benchmark-v2.txt)

## F35. A smaller judge removes the model swapping but is less safe, and reuse of a short answer still costs more time than it saves
*2026-11-29 · verified (one run each; the test-set run is exploratory)*

The 7B judge does not stay loaded beside the answer model on this 8 GB GPU (F34): a direct check
showed one call to it unloading both other models. `qwen2.5:3b` (2.2 GB) as judge fits; during
the semantic run `ollama ps` showed all three models loaded, fully on the GPU.

Safety. On the development set the 3B judge alone accepted 3 of 36 non-reusable pairs, all of
them rejected first by the rules (negation, modal verbs, output language), so the chain made no
false reuse (0/36, coverage 21/22). On the held-out test set (exploratory: already used for F30,
judge changed after seeing results, same frozen judge prompt) the 3B judge alone accepted 4 of
51 non-reusable pairs against the 7B judge's 1. The rules caught one (t79, units); the others
are kinds no rule covers: a reversed comparison (t45, similarity 0.993), SQL semantics
(`COUNT(*)` against `COUNT(column)`, t54) and a changed condition (t09, below the floor). At
floor 0.80 the chain reused 2 of 51 wrongly, precision 0.88, against 1 of 51 and 0.94 for the
7B judge in F30 (the output-term rule was not yet in F30's run). The development set made the
3B judge look as safe as the 7B one because its errors there were of the kinds the rules had
been written for.

Cost. In the meeting benchmark at 1k tokens with all models resident, the reused paraphrase
took 0.33 s, against 8.7 s with the swapping 7B judge (F34), and the next request 0.11 s. The
semantic run made 5 model calls against 6 with exact-match reuse and 8 direct, and read 5,095
input tokens against 6,116 and 8,142; net of the judge's 135 prompt tokens it saved about 886
input tokens over exact-match reuse. It took 5.5 s in all against 5.2 s for exact-match reuse
(8.6 s direct): the answer it avoided, a short reply over a prompt the backend had cached, took
0.13-0.14 s to generate, less than the 0.33 s spent embedding and judging. Semantic reuse saved
tokens and lost time on this short answer.

Taken together, on this machine no judge was both safe enough and cheap enough: the 7B judge
was the safest and cost a model swap per judgement; the 3B judges fit but erred more
(qwen2.5:3b 4/51 on the test set, llama3.2:3b 25/36 on the development set, F29).

Limits: one run each, one machine, one 1k transcript and one paraphrase for the cost; the
test-set comparison is exploratory and between two single runs. Whether reuse pays when the
reused answer is expensive (a long report) is not measured yet.
Raw output: [runs/2026-11-29-small-judge.txt](runs/2026-11-29-small-judge.txt)

## F36. Semantic reuse pays when the reused answer is long: a reworded report came back in 0.07-0.60 s instead of 2.7-6.1 s
*2026-11-29 · verified (one run per length, one machine; reports not checked for correctness)*

The meeting benchmark gained a ninth request: the detailed report asked again in other words
("Give me a thorough write-up of this meeting that covers the decisions, the owners, the dates
and anything still open."). With the `qwen2.5:3b` judge (F35), the gateway judged it the same as
the earlier report at 1k, 4k and 8k and served that report:

| Transcript | Regenerated directly | Regenerated, exact-match gateway | Reused, semantic gateway |
|---|---|---|---|
| 1k | 2.81 s | 3.07 s | 0.07 s |
| 4k | 2.69 s | 5.18 s | 0.33 s |
| 8k | 5.19 s | 6.05 s | 0.60 s |

For the whole nine-request session, semantic reuse was now the fastest mode: 5.8 s against 8.3 s
with exact-match reuse and 11.4 s direct at 1k, 7.4 s against 11.8 s and 13.4 s at 4k, and
10.8 s against 15.3 s and 20.7 s at 8k (45-49% less than direct). At 8k it read 36,080 input
tokens against 50,527 and 64,945, for 289 judge prompt tokens.

With F35 this gives the break-even. One semantic reuse costs about 0.1-0.6 s here (embedding
and judging, models resident). Reusing a short answer that regenerates in 0.13-0.16 s lost
time; reusing a report that regenerates in 2.7-6.1 s saved most of it. Semantic lookup is
worth its cost only for requests whose answers are expensive, which supports gating it on
expected size (`--semantic-min-tokens`); these timings give a starting point for that gate.

Limits: one run per length, one machine, one reworded report and one reworded short question;
both reuses were judged correctly, which is two cases, by a judge that erred more on the test
set (F35). The reused report was not checked against the transcript. `ollama ps` was not taken
during the 16k run; the 0.3-0.6 s reuses and normal timings after them suggest no model swap.
Regeneration times vary with answer length (2.69 s and 5.18 s for the same request at 4k).
Raw output: [runs/2026-11-29-reworded-report.txt](runs/2026-11-29-reworded-report.txt)

## F37. With agents asking at the same moment, merging and caching cut a three-wave session from 34.4 s to 10.1 s; semantic reuse cut it to 8.1 s
*2026-11-29 · verified (one run, 1k transcript, one machine)*

`bench/concurrency_eval.py` sent three waves of requests about one 1k-token transcript, each
wave all at once: a first wave with duplicates (the same report three times, the same deadline
question twice, plus a reworded report, the owner and the budget), the same wave again, and the
same intents reworded (seven requests, with duplicates among them).

| Wave | Direct | Gateway, exact reuse | Gateway, semantic reuse |
|---|---|---|---|
| First (8 requests) | 13.84 s, 8 calls | 7.62 s, 5 calls | 7.33 s, 5 calls |
| Same again (8) | 13.69 s, 8 calls | 0.01 s, 0 calls | 0.01 s, 0 calls |
| Reworded (7) | 6.83 s, 7 calls | 2.48 s, 4 calls | 0.79 s, 0 calls, 7 judgements |
| Session | 34.4 s, 23 calls | 10.1 s, 9 calls | 8.1 s, 5 calls |

In the first wave the three identical reports and the two identical deadline questions each
made one model call (sources: 5 upstream, 3 merged), and the wave finished 45% sooner than
direct. In the reworded wave, exact-match reuse still merged the duplicates among themselves;
semantic reuse served all seven from the first wave's answers.

Two limits showed. The reworded report in the first wave was generated separately in both
gateway modes, because it arrived while the original was still being generated: the gateway
reuses only finished answers and does not merge differently worded requests in flight. And the
reworded wave made 7 judgements for 4 distinct wordings: identical requests arriving together
each ran their own semantic lookup, because the lookup happens before requests are merged.

Reuse carried a wrong answer along. The budget question answered "It does not say." in every
mode and wave, direct included (the model's error), and the semantic wave served that answer to
the reworded budget question.

Limits: one run, one 1k transcript, one machine. Ollama's own concurrency (OLLAMA_NUM_PARALLEL,
not set) affects the direct waves and was not measured; all modes ran under the same setting.
Reports were not checked for correctness.
Raw output: [runs/2026-11-29-concurrency.txt](runs/2026-11-29-concurrency.txt)

Addendum, same day: the semantic lookup now runs after identical requests are merged, inside the
single task that a merged group shares, so requests arriving together with the same wording share
one lookup and one judgement (a regression test covers three identical requests). Rerun with the
same setup, the reworded wave made 4 judgements instead of 7, one per distinct wording, and took
0.75 s instead of 0.79 s, still serving all seven requests with no model call; every other wave
gave the same calls, sources and correctness as above. The time barely changed because a
resident judge answers in about 0.05 s; the saving is in judge calls. A caller that joins a
merged group now shares the first caller's lookup, including its max_age. Offline: 336 tests.

## F38. The backend keeps about four documents' prompts cached; interleaving questions over six documents made a session three times slower
*2026-11-29 · verified (one machine, one model, 14k-token documents, one run per setting)*

`bench/prefix_eval.py` asked four different questions about each of several 14k-token
transcripts, one request at a time through Ollama's native API, in two orders: grouped by
document, and interleaved across documents. Different questions cannot share an answer, but
they share the long prompt prefix, which the backend can cache.

Ollama's `prompt_eval_count` reported the full prompt length on every request, cached or not,
so it is no evidence of caching; `prompt_eval_duration` is. Reading a 14k document took
2.69-2.81 s; a later question about a cached document took 0.02-0.03 s of prompt evaluation.

| Documents | Grouped | Interleaved | Prompt evaluation, grouped / interleaved |
|---|---|---|---|
| 2 | 8.84 s | 11.49 s | 5.52 s / 5.54 s |
| 4 | 18.15 s | 23.34 s | 11.22 s / 11.28 s |
| 6 | 27.30 s | 82.92 s | 16.82 s / 66.97 s |

With 2 or 4 documents the backend kept every document cached in both orders: each document was
read once. Interleaving still cost 0.4-0.5 s per later request (owner question: 0.13-0.14 s
grouped, 0.54-0.63 s interleaved) with no extra prompt evaluation, which made sessions 29-30%
slower; where that time goes was not measured. With 6 documents interleaving evicted every
document before its next question: all 24 requests read their document again (2.78-2.81 s
each), and the session took 82.92 s against 27.30 s grouped. The cache held 4 documents and
not 6 here; whether it is a count of slots or a memory limit was not determined.

For the gateway this is a reason to schedule, not to cache: answers to different questions
cannot be reused, yet the order in which concurrent requests reach the backend decided a
threefold difference. A gateway sees every agent's queued requests and could send those that
share a prefix together. That helps only when requests wait in a queue together; it cannot
reorder requests that arrive one by one without delaying them.

Limits: one machine, one model, synthetic documents and one run per setting; sequential
requests, not concurrent ones; the boundary between 4 and 6 documents was not narrowed. A first
run with two documents had a 7.66 s first request that included the first long-context
allocation, so its 8k grouped total (11.50 s against 6.88 s interleaved) is not comparable;
run 2 added a long warm-up. The first run's per-request file was overwritten; its output is in
the run log.
Raw output: [runs/2026-11-29-prefix-order.txt](runs/2026-11-29-prefix-order.txt)

## F39. Scheduling requests that share a document together cut a concurrent burst from 69.6 s to 29.8 s, with no change to any answer
*2026-11-29 · verified (one run per setting, one machine)*

The gateway can now hold requests to the model in a queue (`--llm-max-in-flight N`) and, with
`--prefix-affinity`, send next a waiting request whose prompt prefix (everything before the
final message) was sent recently, so the backend's cached prefix is reused (F38); a request
passed over 8 times goes next. It changes only the order of model calls, never an answer.

24 different questions about 6 transcripts of about 14k tokens were sent at once, in an order
alternating between documents:

| Setting | Burst | Median finish | 95th percentile | Last |
|---|---|---|---|---|
| Direct to the backend | 71.1 s | 35.5 s | 62.5 s | 71.1 s |
| Gateway, no queue (current default) | 69.6 s | 35.3 s | 61.2 s | 69.6 s |
| Gateway, queue of 1, arrival order | 53.8 s | 27.3 s | 48.4 s | 53.8 s |
| Gateway, queue of 1, prefix affinity | 29.8 s | 17.7 s | 27.1 s | 29.8 s |
| Gateway, 4 in flight, prefix affinity | 28.9 s | 16.6 s | 27.2 s | 28.9 s |

With prefix affinity each document was read once: six requests took 3.1-3.5 s and the other 18
took 0.1-1.6 s, close to the 27.3 s of sending the same questions grouped one by one (F38). In
arrival order about 13 of the 24 requests read their document again. Every percentile fell,
including the last request (69.6 s to 29.8 s), so reordering made no request slower here.
Without a queue the gateway matched calling the backend directly: it added no delay, and it
did not help, because the backend received all 24 requests at once and kept evicting its
cache.

Of the gateway's three ways to save work, this one applies where the other two cannot: the
questions differ, so no answer can be reused, but they share a long document. It carries no
correctness risk, unlike semantic reuse.

Limits: one run per setting, one machine, one model, synthetic documents of one length, 6
documents and 4 questions each. The arrival order was not fully controlled: requests sent 0.02 s
apart reached the gateway partly out of order (an owner question about document F before the
deadline question about C), so the arrival-order queue is a realistic order, not the worst
case (F38's strictly alternating order took 82.9 s). Sending 4 at a time gained nothing over 1
here. The gain depends on more documents being in play than the backend caches (about 4 here,
F38) and on requests waiting together; the scheduler cannot reorder requests that arrive one
at a time. Waiting time in the gateway's queue is counted in `generation_seconds`.
Offline: 344 tests.
Raw output: [runs/2026-11-29-prefix-scheduling.txt](runs/2026-11-29-prefix-scheduling.txt)

## F40. A second held-out set confirms the judges' error rates, finds no benefit from the output-term rule, and shows retrieval limiting reuse to about a third of the reusable pairs
*2026-11-29 · verified (100 held-out pairs, configuration fixed before the run, one run per judge)*

A second test set of 100 pairs (40 reusable, 60 not), written by ChatGPT without seeing any
result and sharing no question with the earlier sets, was run once with each of two judges
fixed in advance. At floor 0.80:

| Judge | False reuse | Precision | Coverage | Judge alone, non-reusable accepted |
|---|---|---|---|---|
| `qwen2.5:7b` | 1/60 | 0.94 | 15/40 | 1/60 |
| `qwen2.5:3b` | 2/60 | 0.88 | 14/40 | 2/60 |

These match the first test set (7B: 1/51, 0.94; 3B: 2/51, 0.88, the 3B result then
exploratory, F30 and F35), now on an independent set with the configuration fixed beforehand.
Both judges accepted u84, "Does Python is compare values for equality?" against the same
question with `==`, two operators that differ in meaning; the 3B judge also accepted u61,
transferring a ticket to another visitor against reissuing it to the original one.

The output-term rule added in F31 did not add safety here. It rejected three non-reusable
pairs (u19 Spanish against French, u37 km per liter against miles per gallon, u68), all of
which both judges also rejected, and it wrongly rejected one reusable pair (u63) because the
later question mentions "database tables", an input, not an output format. The rules as a
whole rejected 11 non-reusable pairs, every one also rejected by each judge, and 10 reusable
ones, nearly all because background context in a natural question tripped a word check: "says
not to put all investments in one place" (negation), "after searing the meat" and "before
enrolling" (direction words), "Group 5" (numbers). On this set the rules prevented no false
reuse with either judge and cost a quarter of the reusable pairs; on the first set they
prevented none with the 7B judge and one (t79, units) with the 3B judge (F30, F35).

Retrieval limited coverage most. Half the reusable pairs (20 of 40, down to 0.595) fell below
the 0.80 floor, because natural paraphrases with context are less similar in embedding space
than reworded short questions; coverage was 5/40 at 0.85 and 0/40 at 0.90. The 7B judge alone
accepted 36 of the 40 reusable pairs, so the judge was not the bottleneck.

Taken with F30, F35 and F29: across two independent sets the 7B judge made 2 false reuses in
111 non-reusable pairs and the 3B judge 4 in 111 (its first-set run was exploratory), while
the gateway path recovered 30 of 69
reusable pairs (43%) with the 7B judge. The errors were in subtle technical or legal meaning,
where small judges are least reliable.

Limits: two sets of short single questions written by one assistant (ChatGPT), one run per
judge, temperature 0. Error counts this small do not give a stable rate; "1 in 60" is what was
observed. Claude read the questions before the runs but changed nothing afterwards.
Raw output: [runs/2026-11-29-judge-eval-test2.txt](runs/2026-11-29-judge-eval-test2.txt)

## F41. A lexical retriever saves the embedding call but costs more judging and fewer reuses; embeddings at a 0.70 floor look better than 0.80
*2026-12-03 · exploratory (replay of stored judge verdicts on sets seen before; no new model run)*

The professor suggested traditional NLP to depend less on models. PR #1 proposed a CPU-only
lexical retriever (hashed word and character n-grams, no model) in place of the embedding model
that finds earlier questions for semantic reuse. It was compared with the embedding retriever by
replaying the judge verdicts stored on 2026-11-29: the judge's answer for each pair stays the
same, so only retrieval changes which pairs reach the rules and the judge. Two replays: each pair
alone, and the gateway's own search, where every earlier question of a set sits in one index and
up to 3 candidates (`max_candidates`) are checked best first. Replaying held-out set 2 with
embeddings at 0.80 reproduced F40 exactly.

Judged pair by pair, the two retrievers cost the same at equal recall (held-out set 2: 78 judge
calls each for 40/40 and 38/40). Lexical similarity runs the wrong way for safety: non-reusable
pairs, usually one word changed, had a median of 0.86; reusable paraphrases 0.48-0.63. So a floor
low enough to find paraphrases sends nearly every pair to the judge.

In the index the lexical retriever fell behind, at each retriever's best floor:

| Set (7B judge) | Retriever | Recall | Judge calls (other topics) | Coverage | False reuse |
|---|---|---|---|---|---|
| Held-out 2 | embeddings ≥ 0.70 | 37/40 | 77 (2) | 26/40 | 1/60 |
| Held-out 2 | lexical ≥ 0.30 | 32/40 | 155 (83) | 22/40 | 1/60 |
| Held-out 1 | embeddings ≥ 0.70 | 27/29 | 54 (2) | 19/29 | 0/51 |
| Held-out 1 | lexical ≥ 0.30 | 23/29 | 101 (50) | 16/29 | 0/51 |
| Development | embeddings ≥ 0.70 | 22/22 | 49 (6) | 22/22 | 0/36 |
| Development | lexical ≥ 0.30 | 18/22 | 76 (36) | 18/22 | 0/36 |

Questions sharing common words ("what is the …") crowded the top 3 and pushed the right earlier
question out, so recall fell from 38/40 judged alone to 32/40 in the index, and about half of all
judge calls went to questions on other topics.

Estimated cost on held-out set 2 (replay estimate, not an end-to-end measurement): the lexical
retriever avoids 200 embedding calls of 13-17 ms each (measured here, warm), about 3 s, and takes
0.11-0.15 ms per question on the CPU. It adds 78 judge calls; at F40's median 0.07 s and about 136
prompt tokens each, that is about 5.5 s and 10,600 tokens, and it loses 4 reuses, so 4 more answer
generations. The cheaper component made the system more expensive. Other-topic candidates were
assumed judged different, which favours the lexical retriever: each one is another chance for the
judge to err.

A second observation: the 0.80 embedding floor was too strict for natural paraphrases. At 0.70
with the 7B judge, coverage rose from 15/40 to 26/40 on held-out set 2 and from 15/29 to 19/29 on
set 1 for 24 and 14 more judge calls, with no added false reuse. With the 3B judge it added one
false reuse on set 1 (2/51 to 3/51), so a lower floor depends on a reliable judge. Embeddings at
0.70 with `qwen2.5:7b` is a promising configuration, not a validated default: it was chosen after
seeing both sets and needs a fresh held-out set with the configuration fixed in advance.

Decision: the lexical retriever moves to `bench/` as experimental code for these replays; the
gateway keeps embedding retrieval as its only retriever. This rules out replacing embedding
retrieval with lexical similarity, not traditional NLP: the rules, which wrongly rejected a
quarter of the reusable pairs in F40, are the next place to try it.

Limits: replay of three sets already seen, short single questions, pairs on unrelated topics, an
index of 48-100 questions, a judge verdict assumed for other-topic candidates, and one lexical
design (no IDF, 512 hashed dimensions); a weighted retriever such as BM25 was not tried.
Times other than the embedding and lexical timings come from F40, not from this run.
Raw output: [runs/2026-12-03-lexical-retrieval-replay.txt](runs/2026-12-03-lexical-retrieval-replay.txt)

## F42. Rules that skip background sentences recover the reusable pairs they wrongly rejected, with no new false reuse on the sets they were designed on
*2026-12-03 · exploratory (designed after reading the failures, replayed on the same sets)*

F40 found that the reject-only rules lost a quarter of the reusable pairs, nearly always because
a word in a background sentence tripped a check. Across held-out sets 1 and 2 the rules rejected
18 reusable pairs; 17 of them the 7B judge alone accepted. In 14 the triggering word was in a
sentence that only described the situation ("I saw a rainbow just **after** it rained",
"A retirement guide says **not** to put all investments in one place", "I am combining two
database **tables**"); in 4 it was in the request itself ("How **should** I get the stain out?").

Context-aware rules v1 (`context_aware_conflict`, opt-in) skip a sentence only when it is
clearly background: not a question, not an imperative or a "can you" request, with no answer
word or constraint cue (I want/need, don't want, must, only, "in French", "as JSON"), and told by
the asker (I, my, our) or reported from a source (says, calls). Anything unclear is still
checked. Numbers and units are compared over the whole text, since a quantity in the background
can change the answer. A word in a request sentence rejects only if the other question has it
nowhere. Without background sentences the result equals the old rules. The four request-sentence
cases were left alone, since an exception written for them would fit these sets only. A first
version compared the request sentences alone and newly rejected three reusable pairs where the
same number or format word sat in the background of one question and the request of the other
("My API returned HTTP 429"); comparing against the other question's whole text fixed it.

Replaying the stored verdicts (no model run), v1 passed exactly 13 of the 14 background cases to
the judge (u04, "Group 5", stays rejected by the number rule) and no non-reusable pair that the
old rules rejected:

| Set | Judge | Floor 0.80: old → v1 | Floor 0.70: old → v1 | False reuse |
|---|---|---|---|---|
| Held-out 1 | 7B | 15 → 18 / 29 | 19 → 24 / 29 | 0/51 both |
| Held-out 2 | 7B | 15 → 19 / 40 | 26 → 32 / 40 | 1/60 both |
| Held-out 1 | 3B | 15 → 18 / 29 | 19 → 24 / 29 | 2/51 and 3/51, unchanged by the rules |
| Held-out 2 | 3B | 14 → 18 / 40 | 27 → 34 / 40 | 2/60 both |

The development set did not change. Each recovered pair costs one judge call it skipped before
(held-out 2 at 0.70: 75 → 82), and every one of them was reusable. Because the rules were written
after reading these failures, this shows they fix what they were aimed at without new false
reuse here; it is not independent evidence. Floor 0.70 with these rules and the 7B judge was
frozen for a third test set (F43).
Raw output: [runs/2026-12-03-context-aware-rules-replay.txt](runs/2026-12-03-context-aware-rules-replay.txt)

## F43. On a third held-out challenge set, context-aware rules raise coverage from 19/40 to 36/40 with no false reuse, but let three constrained non-reusable pairs reach the judge
*2026-12-04 · verified (100 held-out pairs, configuration frozen and pushed before the set was seen, one run)*

ChatGPT wrote a third set of 100 pairs (40 reusable, 60 not) aimed at the context-aware rules:
constraints in statement sentences ("I need the answer in French."), negation, direction and
modal words in background, numbers and units in background, quoted text, and words with two
roles. The configuration was committed and pushed before Claude saw the set (code 46468ec, README
f0bc3fb): floor 0.70, rules v1 (F42), judge `qwen2.5:7b`, embeddings `nomic-embed-text:latest`,
judge prompt unchanged since F30. The file's SHA-256 matched the one ChatGPT gave, it was
committed before the run, and it was run once. Floor 0.80 and the old rules were fixed in advance
as comparisons and computed from the same stored verdicts.

| Floor | Rules | Coverage | False reuse | Judge calls |
|---|---|---|---|---|
| 0.70 | v1 (primary) | **36/40** | **0/60** | 79 |
| 0.80 | v1 | 33/40 | 0/60 | 73 |
| 0.70 | old | 19/40 | 0/60 | 59 |
| 0.80 | old (the configuration of F30 and F40) | 19/40 | 0/60 | 56 |

The rules made the difference: v1 passed 17 reusable pairs that the old rules rejected, and the
judge accepted all of them. The floor mattered less than on held-out set 2, because the reusable
pairs here were more similar (all but three at 0.80 or above, the lowest 0.77). The judge alone accepted 38 of 40
reusable pairs and none of the 60 non-reusable ones; a judgement took 140 prompt tokens and a
median 0.07 s.

The weakness: three non-reusable pairs that the old rules rejected were passed by v1 and stopped
only by the judge.
- v048, "My instructor **says not to** include any code": a constraint reported from someone
  else was read as background.
- v049, "Do not **mention** how the story ends": a bug, the reporting-verb pattern matched the
  imperative "mention".
- v055, "The alert says 'do not retry'": quoted text that is the subject of the question was
  read as background.
The 7B judge said different to all three, so no false reuse followed, but the deterministic
check that would have caught them was lost; with the 3B judge, which accepted more non-reusable
pairs on sets 1 and 2 (F35, F40), that is a real risk. Of the four reusable pairs not reused,
two stayed rejected by design (v015, v007: a background sentence without "I" or a reporting
verb stays checked), one because "in English grammar" reads as an output language (v034, the
judge was also unsure), and one by the judge (v031).

Conclusion: on independent challenge data, context-aware rules recover most background-caused
rejections (coverage 19/40 → 36/40) without false reuse by the 7B judge. They also give up some
deterministic protection, so they rely on a judge as reliable as the 7B one; that weakens the
case for the smaller judge. A v2 (reported constraints, imperatives with "do not", quoted text)
is exploratory and needs a new set before it can be claimed.

Limits: a challenge set written for these rules, with every reusable pair in the form
"background, then question", so 36/40 is not the coverage on real traffic; one run, one judge,
temperature 0; pair-level, without retrieval among other questions or end-to-end savings. "0/60"
is what was observed, not a zero error rate. The README records the commit as "<46468ec>"; the
brackets are a typo.

**Addendum (2026-12-04, exploratory).** Rules v2 (`version=2`, commit 138b873) address the three
weaknesses by kind, not by pair: a sentence that starts with an instruction ("Do not ...") is
kept; a reported instruction about the answer ("says not to include ...") is a constraint, while
reported advice about the world ("says not to put all investments in one place") stays
background; a reporting verb at the start of a sentence is read as an imperative; and two
questions that both quote text, with different quotes, are rejected, since quoted text is input
the answer is about. Replayed on the stored verdicts, v2 changed nothing on the development set
or held-out sets 1 and 2 with either judge. On test3 it rejected four non-reusable pairs that v1
passed to the judge (v048, v049, v055, and v099, "permission denied" against "permission
granted") and no reusable pair: coverage stayed 36/40 with 0/60 false reuse, and judge calls at
floor 0.70 fell from 79 to 75. v2 was written after reading test3's failures, so this is not
independent evidence; the gateway flag still selects v1.
Raw output: [runs/2026-12-04-judge-eval-test3.txt](runs/2026-12-04-judge-eval-test3.txt)

## F44. Deterministic local tools answered every task the 3B model got wrong, with no model call; when the model must first plan the tool call, accuracy rose from 14/90 to 66/90 but tokens did not fall
*2026-12-04 · verified (plan, tasks, scoring and hypotheses committed before one run)*

Following the professor's suggestion to depend less on models, the gateway can now run trusted
deterministic tools (`--tools`, off by default): exact decimal `arithmetic`, `unit_convert` with
an explicit unit table that refuses ambiguous units, and RFC 6901 `json_extract`. Each is a
typed MCP tool; all run through one `ToolRunner` that validates arguments, bounds input, output,
concurrency and waiting, caches only results a tool declares public, merges identical calls in
flight, and keeps statistics apart from the LLM's. A tool that cannot do a task returns a status
such as `unsupported`; the gateway never falls back to a model by itself.

The benchmark (pre-registered in bench/README.md) used 60 synthetic tasks, 20 per kind, with
ground truth computed independently of the tools, sent as 90 requests by three concurrent agents
(15 tasks asked by all three). Model `llama3.2:3b`, temperature 0, answers capped at 64 tokens.

| Mode | Accuracy | Wall time | Model calls | Tokens in + out |
|---|---|---|---|---|
| A: model directly | 14/90 | 16.9 s | 90 | 14,818 + 2,171 |
| B: gateway `generate` | 14/90 | 14.5 s | 68 (22 cache hits) | 10,790 + 1,969 |
| C1: tools, structured arguments | **90/90** | **0.1 s** | **0** | 0 |
| C2: model plans the call, then the tool | **66/90** (67 with fallback) | 14.7 s | 60 plans + 11 fallbacks | 24,203 + 1,785 |

All five hypotheses held, one only partly. H1: C1 made no model call and answered all 90
correctly. H2: A and B scored 0/30 on arithmetic and on unit conversion (14/30 on JSON); C1
scored 30/30 on each. H3: C2 made one planning call per distinct task (60, plus 29 cache hits
and 1 merge), and planning errors limited it: 15 requests got no usable tool result (the planner
picked the wrong tool or invalid arguments) and 9 got a correct computation of the wrong thing,
such as US gallons planned for "imperial gallons". Falling back to the model fixed 1 of the 15.
H4, partly: B avoided 22 of 90 model calls (24%), not a third, because 4 shared tasks had
answers cut off at the token cap; the gateway does not store a truncated answer, so all three
agents called the model for those. H5: with a cacheable read-only test tool (aggregating 200,000
generated rows), public caching halved executions (60 → 30) and wall time (0.34 → 0.17 s) with
identical results; nothing merged, since at about 6 ms a call repeats rarely overlapped.

The 0/30 scores have two causes. On unit conversion the model was simply wrong: no number in any
reply was within tolerance (12 imperial gallons gave 11333.6 ml against 54553.08). On arithmetic
the model often wrote out its working despite "Answer with the number only", the pre-registered
rule took the first number in the reply, and 26 of 90 replies hit the 64-token cap. Rescoring
the same replies by their last or any number (exploratory) gives 5/30, so the conclusion stands.

What this shows: for tasks a deterministic tool can do, the tool is exact, takes milliseconds
and uses no GPU, where a small model is unreliable. The fair comparison for an agent that only
has natural language is C2 against A: about the same time and more prompt tokens (the planning
prompt is long), but 66/90 correct instead of 14/90. So here tool-first execution bought
correctness rather than saving tokens; it saves model work only when the caller already has
structured input (C1). C1's advantage combines structured input with the gateway and does not
separate the two.

Limits: synthetic tasks of three kinds, one 3B model, one run per mode, modes in a fixed order
(B could gain from the backend's prompt cache after A), a 64-token answer cap that cut some
working short (a larger cap might help the model at a higher token cost; not tested), and a cheap
test tool for D. A larger model would score higher on A, B and C2. USD and per-call GPU use were
not measured.

**Review notes (2026-12-04, after ChatGPT's review; no rerun, nothing rescored).** (1) "Exact
decimal arithmetic" above overstates it: the tool computes with 28 significant digits, so `1 / 3`
is rounded and an integer longer than 28 digits is rounded too (`2 ** 100` returns
`1.267650600228229401496703205E+30` with status `ok`). No F44 task needed more precision than
the scoring tolerance. (2) In total tokens, C2 used 25,988, about 53% more than A (16,989) and
104% more than B (12,759). (3) In D, the halving came from caching; no request merged, so
merging is supported by unit tests, not by this run. (4) The tool cache is in memory; local tool
results are not kept in SQLite.
Raw output: [runs/2026-12-04-tool-first.txt](runs/2026-12-04-tool-first.txt)
