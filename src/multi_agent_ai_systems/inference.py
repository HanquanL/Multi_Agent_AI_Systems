"""The gateway's LLM path: reuse a generated response instead of paying for it again.

generate() serves an exact-match stored response when its lifetime allows, otherwise makes one
merged, rate-limited provider call. Only reusable requests are cached or merged. Responses are
private to the workload that asked. Generated text is unverified, whoever reuses it.
"""

import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Protocol

from multi_agent_ai_systems.allocation import DEFAULT_WORKLOAD, AllocationPolicy
from multi_agent_ai_systems.answers import DependencyChecker, Outcome
from multi_agent_ai_systems.cache import RecordCache
from multi_agent_ai_systems.clock import Clock, RealClock
from multi_agent_ai_systems.connectors.base import (
    Mutability,
    Record,
    SourceError,
    ThrottledError,
)
from multi_agent_ai_systems.dependencies import (
    Dependency,
    dependency_from_json,
    dependency_to_json,
)
from multi_agent_ai_systems.llm import (
    Completion,
    GenerationRequest,
    InferenceProvider,
    Message,
    ModelPrice,
    estimate_prompt_tokens,
    estimate_tokens,
    request_key,
)
from multi_agent_ai_systems.merging import RequestMerger
from multi_agent_ai_systems.ratelimit import RateLimiter
from multi_agent_ai_systems.scheduling import PrefixScheduler, prefix_key
from multi_agent_ai_systems.semantic import (
    Decision,
    IndexEntry,
    ReuseDecision,
    ReuseMode,
    SemanticReuse,
    comparison_scope,
    decide,
)
from multi_agent_ai_systems.store import SQLiteRecordStore
from multi_agent_ai_systems.validity import Validity, ValidityPolicy


@dataclass(frozen=True)
class Generation:
    text: str
    prompt_tokens: int
    completion_tokens: int
    finish_reason: str
    model: str
    model_version: str
    source: str  # "cache" (memory), "store" (disk), "merged" or "upstream"
    age_seconds: float  # how long the response has been stored; 0 if just generated
    answer_kind: str = "generated"  # unverified, unlike an answer computed from source data
    similar_to: str | None = None  # the earlier question whose answer was reused
    similarity: float | None = None


class ContextError(Exception):
    """A context specification is invalid or could not be resolved. No LLM call was made."""

class InputTruncatedError(SourceError):
    """The backend reported far fewer input tokens than the request holds, so it probably
    dropped part of the prompt; Ollama does this silently past its context window. The answer
    was produced without the dropped input, so it is neither returned nor stored."""


TRUNCATION_MIN_TOKENS = 512  # shorter requests are not checked; the estimate is too rough
TRUNCATION_RATIO = 0.5  # reported input below half the estimate counts as truncated
MAX_TRACKED_WORKLOADS = 1000  # workload names are chosen by callers until access keys exist

@dataclass(frozen=True)
class Grounding:
    text: str  # added to the prompt as a system message
    dependencies: tuple[Dependency, ...]  # what that text relied on


class ContextSource(Protocol):
    """A plugin that resolves context specifications into prompt text the gateway can check
    later. Raises ContextError for specifications it cannot answer."""

    checker: DependencyChecker

    def normalize(self, spec: str) -> str:
        """The canonical form of spec, without fetching anything."""
        ...

    async def ground(
        self,
        specs: Sequence[str],
        *,
        max_age: float | None = None,
        workload: str = DEFAULT_WORKLOAD,
        agent: str = "anonymous",
    ) -> Grounding: ...

@dataclass
class InferenceCounts:
    cache_hits: int = 0
    semantic_hits: int = 0  # answers reused from a differently worded, verified question
    # Savings from semantic hits are estimates: the new wording was never sent to the model.
    semantic_prompt_tokens_avoided_est: int = 0  # from the new request's length
    semantic_completion_tokens_avoided_est: int = 0  # the reused answer's length
    semantic_generation_seconds_avoided_est: float = 0.0  # the reused answer's generation time
    store_hits: int = 0
    merged: int = 0  # joined a generation already in flight
    misses: int = 0  # looked in the cache and had to go on
    calls: int = 0  # generations this workload started; joiners are not charged
    prompt_tokens_spent: int = 0
    completion_tokens_spent: int = 0
    prompt_tokens_avoided: int = 0
    completion_tokens_avoided: int = 0
    generation_seconds_spent: float = 0.0
    generation_seconds_avoided: float = 0.0
    overhead_seconds: float = 0.0  # delay the gateway added: lookups, queueing, backoff
    invalidated: int = 0  # stored responses dropped because a dependency changed


@dataclass
class InferenceStats:
    by_workload: dict[str, InferenceCounts] = field(default_factory=dict)  # per workload name
    changed_probes: Counter[str] = field(default_factory=Counter)  # by probe name
    semantic: Counter[str] = field(default_factory=Counter)  # semantic reuse decisions
    truncated_inputs: int = 0  # calls whose input the backend visibly cut short

    def workload(self, name: str) -> InferenceCounts:
        """Counters for one workload, by the name the caller gave. Past MAX_TRACKED_WORKLOADS
        distinct names, new names share the counters of "other"."""
        if name not in self.by_workload and len(self.by_workload) >= MAX_TRACKED_WORKLOADS:
            name = "other"
        return self.by_workload.setdefault(name, InferenceCounts())


@dataclass
class _Ticket:
    """Tells a caller whether its own call started the generation."""

    started: bool = False

@dataclass
class _Semantic:
    """What a semantic lookup found: an entry to index the new answer under, the decision
    log, and an answer to serve when one was verified in active mode."""

    entry: IndexEntry | None = None
    log: dict[str, Any] | None = None
    served: tuple[Record, float, ReuseDecision] | None = None

class LimitedProvider(InferenceProvider):
    """A provider whose every call first passes its own request and token limits. For models
    the gateway calls on its own behalf, such as the semantic judge and the embedding model,
    which would otherwise bypass the limits the provider declares. If the same model also
    answers requests, the two limiters do not share one account limit."""

    def __init__(
        self,
        provider: InferenceProvider,
        *,
        safety_factor: float = 1.0,
        clock: Clock | None = None,
        workload: str = "gateway",
    ):
        self.inner = provider
        self.name = provider.name
        self.model = provider.model
        self.limits = provider.limits
        self.workload = workload
        self.limiter = RateLimiter(provider.limits.requests, safety_factor=safety_factor, clock=clock)
        tokens = provider.limits.tokens
        self.token_limiter = (
            RateLimiter(tokens, safety_factor=safety_factor, clock=clock) if tokens else None
        )

    async def model_version(self) -> str:
        return await self.inner.model_version()

    async def generate(self, request: GenerationRequest) -> Completion:
        if self.token_limiter is not None:
            await self.token_limiter.acquire(self.workload, cost=estimate_tokens(request))
        await self.limiter.acquire(self.workload)
        return await self.inner.generate(request)

    async def embed(self, text: str) -> tuple[float, ...]:
        await self.limiter.acquire(self.workload)
        return await self.inner.embed(text)

    def close(self) -> None:
        self.limiter.close()
        if self.token_limiter is not None:
            self.token_limiter.close()
            
class InferenceGateway:
    def __init__(
        self,
        provider: InferenceProvider,
        *,
        cache: RecordCache,
        policy: ValidityPolicy,
        safety_factor: float = 1.0,
        max_attempts: int = 1,
        backoff_seconds: float = 1.0,
        allocation: AllocationPolicy | None = None,
        store: SQLiteRecordStore | None = None,
        clock: Clock | None = None,
        context_source: ContextSource | None = None,
        price: ModelPrice | None = None,
        semantic: SemanticReuse | None = None,
        scheduler: PrefixScheduler | None = None,
    ):
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        self._clock = clock or RealClock()
        self.provider = provider
        self.cache = cache
        self.store = store #None: memory only
        self.policy = policy  # the response lifetime, separate from the data records' TTL
        self.max_attempts = max_attempts
        self.backoff_seconds = backoff_seconds
        self.limiter = RateLimiter(
            provider.limits.requests,
            safety_factor=safety_factor,
            clock=self._clock,
            policy=allocation,
        )
        tokens = provider.limits.tokens
        self.token_limiter = (  # a window of tokens; None if the provider sets no such limit
            RateLimiter(tokens, safety_factor=safety_factor, clock=self._clock)
            if tokens is not None
            else None
        )
        self._merger = RequestMerger(self._generate_and_store)
        self._stored_at: dict[str, float] = {}  # gateway-clock time each response was stored
        self.attempts = 0
        self.stats = InferenceStats()
        self.context_source = context_source
        self.price = price  # published prices; None for a local model with no provider bill
        self.semantic = semantic  # None: exact-match reuse only
        self.scheduler = scheduler  # None: requests go to the backend as soon as admitted

    async def generate(
        self,
        request: GenerationRequest,
        *,
        context: Sequence[str] = (),
        max_age: float | None = None,
        data_max_age: float | None = None,
        workload: str = DEFAULT_WORKLOAD,
        agent: str = "anonymous",
    ) -> Generation:
        """context lists specifications the context source resolves and adds to the prompt;
        the response is reused only while what they resolved to still holds. max_age limits
        the stored response's age, data_max_age the age of the records it is checked against.
        workload decides who may reuse this response and whose share of the limits a call
        uses. Cache hits and joining a call in flight use no provider limits."""
        start = self._clock.now()
        counts = self._counts(workload)
        specs = self._normalize(context)
        version = await self.provider.model_version()

        if not request.reusable:
            grounded, _ = await self._ground(request, specs, data_max_age, workload, agent)
            completion, seconds = await self._call(grounded, workload, agent)
            data = _data(completion, seconds)
            _spend(counts, data)
            self._add_overhead(counts, start, seconds)
            return self._generation(data, version, "upstream", 0.0)

        key = request_key(
            request,
            scope=workload,  # the raw name: sharing a quota bucket must not share answers
            provider=self.provider.name,
            model=self.provider.model,
            model_version=version,
            context=specs,  # the specifications, not their values
        )
        found = self._find(key, max_age)
        if found is not None and await self._still_valid(
            key, found[0], counts, data_max_age, workload, agent
        ):
            record, age, source = found
            counts.cache_hits += 1
            if source == "store":
                counts.store_hits += 1
            _avoid(counts, record.data)
            self._add_overhead(counts, start, 0.0)
            return self._generation(record.data, version, source, age)

        # Merge first, then look for a similar question: identical requests arriving together
        # share one lookup and one judgement, not one each.
        ticket = _Ticket()
        record, reuse = await self._merger.get(
            key, ticket, request, specs, max_age, data_max_age, workload, agent, version
        )
        if reuse.served is not None:  # every caller that gets the reused answer avoided a call
            _, age, decision = reuse.served
            counts.semantic_hits += 1
            counts.semantic_prompt_tokens_avoided_est += estimate_prompt_tokens(request)
            counts.semantic_completion_tokens_avoided_est += record.data["completion_tokens"]
            counts.semantic_generation_seconds_avoided_est += record.data["generation_seconds"]
            self._add_overhead(counts, start, 0.0)
            generation = self._generation(record.data, version, "similar", age)
            return replace(
                generation,
                similar_to=decision.candidate.question if self.semantic.show_log else None,
                similarity=round(decision.candidate.similarity, 4),
            )

        counts.misses += 1
        if ticket.started:
            self._add_overhead(counts, start, record.data["generation_seconds"])
            return self._generation(record.data, version, "upstream", 0.0)
        counts.merged += 1
        _avoid(counts, record.data)
        return self._generation(record.data, version, "merged", 0.0)

    async def close(self) -> None:
        await self._merger.close()
        self.limiter.close()
        if self.token_limiter is not None:
            self.token_limiter.close()

    async def _generate_and_store(
        self,
        key: str,
        ticket: _Ticket,
        request: GenerationRequest,
        specs: tuple[str, ...],
        max_age: float | None,
        data_max_age: float | None,
        workload: str,
        agent: str,
        version: str,
    ) ->tuple[Record, _Semantic]:
        """Runs once per key among requests that arrive together, charged to the workload that
        started it: first the semantic lookup, then, if nothing was served, one generation.
        Callers who join share the starter's lookup, including its max_age."""
        ticket.started = True
        reuse = await self._semantic_lookup(
            key, request, specs, version, max_age, data_max_age, workload, agent
        )
        if reuse.served is not None:
            record, age, _ = reuse.served
            self._alias(key, record, age)
            return record, reuse
        grounded, dependencies = await self._ground(
            request, specs, data_max_age, workload, agent
        )
        completion, seconds = await self._call(grounded, workload, agent)
        data = _data(completion, seconds)
        _spend(self._counts(workload), data)
        if dependencies:
            data["dependencies"] = [dependency_to_json(d) for d in dependencies]
        record = Record(
            key=key,
            data=data,
            version=version,
            size_bytes=len(json.dumps(data).encode()),
            fetched_at=datetime.now(UTC),
        )
        # A response cut off by max_tokens is returned but never reused.
        if completion.finish_reason == "stop":
            stored = self.store.put(record) if self.store is not None else False
            if self.cache.put(record):
                self._stored_at[key] = self._clock.now()
                stored = True
            if stored and reuse.entry is not None and self.semantic is not None:
                self.semantic.index.add(reuse.entry)  # only answers that can be served are indexed
        if reuse.log is not None and self.semantic.show_log:
            reuse.log["generated_answer"] = record.data["text"]
        return record, reuse

    def _normalize(self, context: Sequence[str]) -> tuple[str, ...]:
        if not context:
            return ()
        if self.context_source is None:
            raise ValueError("this gateway has no context source")
        return tuple(self.context_source.normalize(spec) for spec in context)

    async def _ground(
        self,
        request: GenerationRequest,
        specs: tuple[str, ...],
        data_max_age: float | None,
        workload: str,
        agent: str,
    ) -> tuple[GenerationRequest, tuple[Dependency, ...]]:
        """Add what the specifications resolve to as a system message, first in the prompt."""
        if not specs:
            return request, ()
        grounding = await self.context_source.ground(
            specs, max_age=data_max_age, workload=workload, agent=agent
        )
        messages = (Message("system", grounding.text), *request.messages)
        return replace(request, messages=messages), grounding.dependencies

    async def _semantic_lookup(
        self,
        key: str,
        request: GenerationRequest,
        specs: tuple[str, ...],
        version: str,
        max_age: float | None,
        data_max_age: float | None,
        workload: str,
        agent: str,
    ) -> _Semantic:
        """Look for a differently worded earlier question. Serves nothing unless the workload is
        in active mode, a verifier said SAME and the answer is still valid. Any failure means
        a normal model call."""
        semantic = self.semantic
        if semantic is None or semantic.mode(workload) is ReuseMode.EXACT:
            return _Semantic()
        mode = semantic.mode(workload)
        scope = comparison_scope(
            request,
            scope=workload,
            provider=self.provider.name,
            model=self.provider.model,
            model_version=version,
            context=specs,
        )
        question = request.messages[-1].content
        if (
            scope is None
            or len(question) > semantic.max_question_chars
            or estimate_tokens(request) < semantic.min_tokens
        ):
            return _Semantic()
        try:
            embedder = await semantic.embedder.model_version()
            vector = await semantic.embedder.embed(question)
        except SourceError:
            self.stats.semantic["embedding_failed"] += 1
            return _Semantic()
        entry = IndexEntry(key, scope, question, vector, embedder)

        live = {}  # up to max_candidates whose answers this caller can still be served
        for candidate in semantic.index.search(
            scope, vector, embedder, min_similarity=semantic.min_similarity, limit=None
        ):
            if len(live) == semantic.max_candidates:
                break
            found = self._find(candidate.key, max_age)
            if found is not None:
                live[candidate.key] = (candidate, found)
            elif self._gone(candidate.key):
                semantic.index.remove(candidate.key)  # its answer was evicted or invalidated
        decision = await decide(question, [c for c, _ in live.values()], semantic.verifier)

        outcome = decision.decision.value
        served = None
        reused = None
        if decision.decision is Decision.VERIFIED:
            # Shadow mode applies the same admission checks as active mode, so a stale answer
            # is never counted as a reuse opportunity.
            record, age, _ = live[decision.candidate.key][1]
            counts = self._counts(workload)
            if await self._still_valid(
                decision.candidate.key, record, counts, data_max_age, workload, agent
            ):
                reused = record.data["text"]
                if mode is ReuseMode.ACTIVE:
                    served = (record, age, decision)
            else:
                outcome = "verified_invalid"
        self.stats.semantic[outcome] += 1

        log: dict[str, Any] = {
            "workload": workload,
            "mode": mode.value,
            "decision": outcome,
            "served": served is not None,
        }
        if decision.candidate is not None:
            log["similarity"] = round(decision.candidate.similarity, 4)
        if decision.judgement is not None:
            log["verdict"] = decision.judgement.verdict.value
            log["by"] = decision.judgement.by
            log["reason"] = decision.judgement.reason
        if semantic.show_log:  # question and answer text only when the operator asked for it
            log["question"] = question
            if decision.candidate is not None:
                log["candidate"] = decision.candidate.question
            if reused is not None:
                log["reused_answer"] = reused
        semantic.log.append(log)
        return _Semantic(entry, log, served)

    def _alias(self, key: str, record: Record, age: float) -> None:
        """Keep a verified answer under the new question's key too, so the same wording is an
        exact hit next time and is not judged again. Memory only, with the original's age, so
        the copy never outlives the answer it copies; it keeps its dependencies."""
        if self.cache.put(replace(record, key=key)):
            self._stored_at[key] = self._clock.now() - age

    def _gone(self, key: str) -> bool:
        """The answer is no longer stored anywhere, as opposed to too old for this caller."""
        return self.cache.get(key) is None and (
            self.store is None or self.store.get(key) is None
        )

    async def _still_valid(
        self,
        key: str,
        record: Record,
        counts: InferenceCounts,
        data_max_age: float | None,
        workload: str,
        agent: str,
    ) -> bool:
        """A response with dependencies is reused only if every probe still matches."""
        items = record.data.get("dependencies")
        if not items:
            return True
        check = await self.context_source.checker.check(
            [dependency_from_json(item) for item in items],
            max_age=data_max_age,
            workload=workload,
            agent=agent,
        )
        if check.outcome is Outcome.MATCH:
            return True
        if check.outcome is Outcome.CHANGED:
            counts.invalidated += 1
            for probe in check.changed:
                self.stats.changed_probes[probe.partition(":")[0]] += 1
        if check.outcome is Outcome.CHANGED or check.permanent:
            self.cache.remove(key)
            if self.store is not None:
                self.store.remove(key)
            if self.semantic is not None:
                self.semantic.index.remove(key)
        return False
    
    def _find(self, key: str, max_age: float | None) -> tuple[Record, float, str] | None:
        """A stored response that may still be served: (record, age, where it was)."""
        record = self.cache.get(key)
        if record is not None:
            age = self._clock.now() - self._stored_at[key]
            return (record, age, "cache") if self._servable(record, age, max_age) else None
        if self.store is None:
            return None
        stored = self.store.get(key)
        if stored is None or not self._servable(stored.record, stored.age_seconds, max_age):
            return None
        if self.cache.put(stored.record):  # keeps its age, so a restart cannot extend its life
            self._stored_at[key] = self._clock.now() - stored.age_seconds
        return stored.record, stored.age_seconds, "store"

    def _servable(self, record: Record, age: float, max_age: float | None) -> bool:
        verdict = self.policy.check(record, age, Mutability.OVERWRITTEN)
        return verdict is Validity.VALID and (max_age is None or age <= max_age)

    async def _call(
        self, request: GenerationRequest, workload: str, agent: str
    ) -> tuple[Completion, float]:
        """Every attempt waits for the provider's limiter. Returns the completion and how
        long the successful attempt took."""
        attempt = 0
        while True:
            attempt += 1
            if self.token_limiter is not None:
                await self.token_limiter.acquire(
                    workload, agent, cost=estimate_tokens(request)
                )
            await self.limiter.acquire(workload, agent)
            self.attempts += 1
            start = self._clock.now()
            try:
                if self.scheduler is None:
                    completion = await self.provider.generate(request)
                else:
                    key = prefix_key(self.provider.model, request)
                    async with self.scheduler.slot(key):
                        completion = await self.provider.generate(request)
            except SourceError as exc:
                if attempt >= self.max_attempts:
                    raise
                await self._clock.sleep(self._retry_delay(exc))
                continue
            self._check_input(request, completion)
            return completion, self._clock.now() - start

    def _check_input(self, request: GenerationRequest, completion: Completion) -> None:
        expected = estimate_prompt_tokens(request)
        if (
            expected >= TRUNCATION_MIN_TOKENS
            and completion.prompt_tokens < expected * TRUNCATION_RATIO
        ):
            self.stats.truncated_inputs += 1
            raise InputTruncatedError(
                f"the model reported {completion.prompt_tokens} input tokens for a request of "
                f"about {expected}; its context window probably dropped part of the prompt"
            )

    def _retry_delay(self, exc: SourceError) -> float:
        if isinstance(exc, ThrottledError) and exc.retry_after is not None:
            return exc.retry_after
        return self.backoff_seconds

    def _counts(self, workload: str) -> InferenceCounts:
        return self.stats.workload(workload)

    def _add_overhead(self, counts: InferenceCounts, start: float, generation: float) -> None:
        counts.overhead_seconds += self._clock.now() - start - generation

    def _generation(
        self, data: dict[str, Any], version: str, source: str, age: float
    ) -> Generation:
        return Generation(
            text=data["text"],
            prompt_tokens=data["prompt_tokens"],
            completion_tokens=data["completion_tokens"],
            finish_reason=data["finish_reason"],
            model=self.provider.model,
            model_version=version,
            source=source,
            age_seconds=age,
        )


def _data(completion: Completion, seconds: float) -> dict[str, Any]:
    return {
        "text": completion.text,
        "prompt_tokens": completion.prompt_tokens,
        "completion_tokens": completion.completion_tokens,
        "finish_reason": completion.finish_reason,
        "generation_seconds": seconds,
    }


def _spend(counts: InferenceCounts, data: dict[str, Any]) -> None:
    counts.calls += 1
    counts.prompt_tokens_spent += data["prompt_tokens"]
    counts.completion_tokens_spent += data["completion_tokens"]
    counts.generation_seconds_spent += data["generation_seconds"]


def _avoid(counts: InferenceCounts, data: dict[str, Any]) -> None:
    counts.prompt_tokens_avoided += data["prompt_tokens"]
    counts.completion_tokens_avoided += data["completion_tokens"]
    counts.generation_seconds_avoided += data["generation_seconds"]