"""Semantic reuse: find an earlier answer to a differently worded question and judge whether it
may be served. Domain-agnostic.

Similarity only proposes candidates. Rules can only reject. Only a verifier may call two
questions the same, and the gateway's reuse policy, not the index or a verifier, makes the
final call. Anything uncertain falls back to a normal model call.
"""

import math
import re
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Protocol

from multi_agent_ai_systems.connectors.base import SourceError
from multi_agent_ai_systems.llm import GenerationRequest, InferenceProvider, Message, request_key

_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_WORD = re.compile(r"[a-z0-9]+(?:'[a-z]+)?")
_NEGATIONS = frozenset(
    "not no never none nobody nothing neither nor without cannot can't don't doesn't didn't "
    "isn't aren't wasn't weren't won't wouldn't shouldn't couldn't hasn't haven't".split()
)
_MODALS = frozenset("can could may might must shall should will would ought".split())
_DIRECTIONS = [  # questions must agree on whether they use a word from each group
    frozenset("largest biggest greatest most maximum highest max longest".split()),
    frozenset("smallest least minimum lowest min fewest shortest".split()),
    frozenset("before earlier".split()),
    frozenset("after later".split()),
    frozenset("increase rise grow gain".split()),
    frozenset("decrease fall drop shrink decline loss".split()),
    frozenset("best".split()),
    frozenset("worst".split()),
    frozenset("first".split()),
    frozenset("last".split()),
]
_OUTPUT_TERMS = {  # explicit output requirements: an answer in one cannot serve the other
    "milliliter": "ml milliliter milliliters millilitre millilitres",
    "liter": "l liter liters litre litres",
    "ounce": "oz ounce ounces",
    "pound": "lb lbs pound pounds",
    "gram": "g gram grams",
    "kilogram": "kg kilogram kilograms",
    "meter": "m meter meters metre metres",
    "kilometer": "km kilometer kilometers kilometre kilometres",
    "mile": "mi mile miles",
    "foot": "ft foot feet",
    "inch": "in. inch inches",
    "celsius": "celsius",
    "fahrenheit": "fahrenheit",
    "kelvin": "kelvin",
    "english": "english",
    "french": "french",
    "spanish": "spanish",
    "german": "german",
    "italian": "italian",
    "portuguese": "portuguese",
    "chinese": "chinese mandarin",
    "japanese": "japanese",
    "korean": "korean",
    "russian": "russian",
    "arabic": "arabic",
    "json": "json",
    "csv": "csv",
    "yaml": "yaml",
    "xml": "xml",
    "markdown": "markdown",
    "table": "table tables",
}
_OUTPUT_FORMS = {form: name for name, forms in _OUTPUT_TERMS.items() for form in forms.split()}

def comparison_scope(
    request: GenerationRequest,
    *,
    scope: str,
    provider: str,
    model: str,
    model_version: str,
    context: Sequence[str] = (),
) -> str | None:
    """Two requests may share an answer only if everything except the final user question is
    equal: workload, model and version, settings, earlier messages and context. None when the
    request cannot take part: it is not reusable, or it does not end with a user question."""
    if not request.reusable or request.messages[-1].role != "user":
        return None
    blank = replace(request, messages=(*request.messages[:-1], Message("user", "")))
    key = request_key(
        blank,
        scope=scope,
        provider=provider,
        model=model,
        model_version=model_version,
        context=context,
    )
    return "scope/" + key.removeprefix("llm/")


class Verdict(Enum):
    SAME = "same"
    DIFFERENT = "different"
    UNSURE = "unsure"


@dataclass(frozen=True)
class Judgement:
    verdict: Verdict
    reason: str
    by: str  # which verifier decided


class Verifier(Protocol):
    async def verify(self, question: str, earlier: str) -> Judgement: ...


def _output_terms(text: str) -> set[str]:
    return {_OUTPUT_FORMS[word] for word in _words(text) if word in _OUTPUT_FORMS}

_REQUEST_PHRASES = re.compile(r"\b(?:can|could|would|will) you\b|\bhow can\b")

def _words(text: str) -> set[str]:
    return set(_WORD.findall(text.lower().replace("\u2019", "'")))

def _modal_words(text: str) -> set[str]:
    """Modal verbs that change what is asked. 'Can you explain' is a polite request and
    'how can I' asks how, like 'how do I'; neither counts."""
    lowered = text.lower().replace("\u2019", "'")
    return _words(_REQUEST_PHRASES.sub(" ", lowered)) & _MODALS

def rule_conflict(question: str, earlier: str) -> str | None:
    """A reason the two questions cannot need the same answer, or None if no rule fires.
    None is not evidence that they are the same."""
    if sorted(_NUMBER.findall(question)) != sorted(_NUMBER.findall(earlier)):
        return "numbers differ"
    new, old = _words(question), _words(earlier)
    if new & _NEGATIONS != old & _NEGATIONS:
        return "negation differs"
    if _modal_words(question) != _modal_words(earlier):
        return "modal verbs differ"
    if any(bool(new & group) != bool(old & group) for group in _DIRECTIONS):
        return "direction words differ"
    if _output_terms(question) != _output_terms(earlier):
        return "output requirements differ"
    return None

_SENTENCE_END = re.compile(r"(?<=[.?!])\s+")
_IMPERATIVES = frozenset(
    "answer calculate compare convert define describe estimate explain give include keep list "
    "name outline please provide reply respond show summarize summarise tell translate use "
    "write".split()
)
_ANSWER_WORDS = frozenset(
    "answer explanation format output reply response result results summary translation".split()
)
_UNIT_NAMES = frozenset(
    "milliliter liter ounce pound gram kilogram meter kilometer mile foot inch celsius "
    "fahrenheit kelvin".split()
)
_LANGUAGES_AND_FORMATS = "|".join(
    sorted(re.escape(form) for form, name in _OUTPUT_FORMS.items() if name not in _UNIT_NAMES)
)
_CONSTRAINT = re.compile(  # a sentence that puts a requirement on the answer
    r"^(?:i|we)(?: only| just| really)? (?:want|need|prefer|care|would like)\b"
    r"|^(?:i|we) (?:do not|don't) (?:want|need)\b"
    r"|\b(?:must|only|has to|have to|needs to be|should be)\b"
    rf"|\b(?:in|into|as|to) (?:a |an )?(?:{_LANGUAGES_AND_FORMATS})\b"
)
_NARRATOR = re.compile(r"^(?:i|i'm|i've|i'd|my|we|we're|we've|our)\b")
_REPORTING = re.compile(
    r"\b(?:says?|said|calls?|called|mentions?|describes?|lists?|shows?|asks?|wants?|"
    r"requires?|recommends?|states?)\b"
)
_DIRECTIVE_START = frozenset("do don't never always".split())
_ANSWER_VERBS = (
    "add answer avoid cite explain give include keep limit list mention omit respond show "
    "use write"
)
_REPORTED_DIRECTIVE = re.compile(rf"\b(?:not )?to (?:{'|'.join(_ANSWER_VERBS.split())})\b")
_QUOTED = re.compile(r"(?<!\w)'([^']+?)'(?!\w)|\"([^\"]+)\"|\u201c([^\u201d]+)\u201d")

_REASONS = {
    "negation": "negation differs",
    "modal": "modal verbs differ",
    "direction": "direction words differ",
    "output": "output requirements differ",
}


def _quoted(text: str) -> list[str]:
    """Quoted passages, lowercased. Apostrophes inside words (don't, banks') are not quotes."""
    return sorted("".join(groups).strip().lower() for groups in _QUOTED.findall(text))

def _is_background(sentence: str, version: int = 1) -> bool:
    """True only for a sentence that clearly just describes the situation: not a question, a
    request or a constraint on the answer, and told by the asker or reported from a source.
    Anything unclear is not background, so its words keep counting. Version 2 also keeps
    sentences that start with an instruction ("Do not ...") and reported instructions about
    the answer ("says not to include ..."), and does not read a sentence-initial verb such as
    "Mention" as a report."""
    lowered = sentence.lower().replace("\u2019", "'").strip()
    words = _WORD.findall(lowered)
    if not words or lowered.endswith("?") or words[0] in _IMPERATIVES:
        return False
    if version >= 2 and (words[0] in _DIRECTIVE_START or _REPORTED_DIRECTIVE.search(lowered)):
        return False
    if _REQUEST_PHRASES.search(lowered) or _ANSWER_WORDS & set(words):
        return False
    if _CONSTRAINT.search(lowered):
        return False
    reported = _REPORTING.search(lowered)
    if version >= 2 and reported is not None and reported.start() == 0:
        reported = None  # a sentence that starts with the verb is an instruction, not a report
    return bool(_NARRATOR.match(lowered) or reported)


def checked_text(text: str, version: int = 1) -> str:
    """The text without its background sentences, or all of it if every sentence is background."""
    sentences = [s for s in _SENTENCE_END.split(text.strip()) if s]
    kept = [s for s in sentences if not _is_background(s, version)]
    return " ".join(kept) if kept else text


def _labels(text: str) -> set[str]:
    """What the word rules compare, as labels: each negation and modal word, each direction
    group used, and each output language or format. Units are compared separately."""
    words = _words(text)
    labels = {f"negation:{word}" for word in words & _NEGATIONS}
    labels |= {f"modal:{word}" for word in _modal_words(text)}
    labels |= {f"direction:{i}" for i, group in enumerate(_DIRECTIONS) if words & group}
    labels |= {f"output:{term}" for term in _output_terms(text) - _UNIT_NAMES}
    return labels


def context_aware_conflict(question: str, earlier: str, *, version: int = 1) -> str | None:
    """Rejects when a sentence that may say what is asked has a negation, modal, direction word
    or output requirement that the other question has nowhere. Background sentences add no
    requirement, but a word in them still matches the other question's request. Numbers and
    units are compared over the whole text, since a quantity in the background can change the
    answer. Version 2 also rejects when both questions quote text and the quotes differ: quoted
    text is input the answer is about. With no background sentences and no quotes this is
    exactly rule_conflict. None is not evidence that the questions are the same."""
    if sorted(_NUMBER.findall(question)) != sorted(_NUMBER.findall(earlier)):
        return "numbers differ"
    if _output_terms(question) & _UNIT_NAMES != _output_terms(earlier) & _UNIT_NAMES:
        return "units differ"
    if version >= 2:
        new, old = _quoted(question), _quoted(earlier)
        if new and old and new != old:
            return "quoted text differs"
    unmatched = (_labels(checked_text(question, version)) - _labels(earlier)) | (
        _labels(checked_text(earlier, version)) - _labels(question)
    )
    for kind, reason in _REASONS.items():
        if any(label.startswith(f"{kind}:") for label in unmatched):
            return reason
    return None

class RuleVerifier:
    """Fast rejection. Never says SAME: passing the rules proves nothing. context_aware skips
    sentences that only describe the situation (experimental, off by default)."""

    name = "rules"

    def __init__(self, *, context_aware: bool = False, version: int = 1):
        if context_aware:
            self.conflict = lambda q, e: context_aware_conflict(q, e, version=version)
        else:
            self.conflict = rule_conflict

    async def verify(self, question: str, earlier: str) -> Judgement:
        reason = self.conflict(question, earlier)
        if reason is not None:
            return Judgement(Verdict.DIFFERENT, reason, self.name)
        return Judgement(Verdict.UNSURE, "no rule conflict", self.name)

class Embedder(Protocol):
    """Turns a question into a vector. model_version names the embedding model, so vectors from
    different models are never compared."""

    async def model_version(self) -> str: ...

    async def embed(self, text: str) -> tuple[float, ...]: ...


JUDGE_INSTRUCTIONS = (
    "You decide whether two questions can share one answer. Reply SAME only if every correct, "
    "complete answer to question A is also a correct, complete answer to question B, and the "
    "reverse. Reply DIFFERENT if they ask for different information, or about different things, "
    "times, quantities or conditions, or want the answer in a different form, length, "
    "language or unit. Reply UNSURE "
    "otherwise. Reply with exactly one word: SAME, DIFFERENT or UNSURE."
)


class LLMJudge:
    """Asks a model whether two questions need the same answer. Its SAME is evidence, not proof;
    shadow mode measures how often it is wrong. A failure or an unclear reply is UNSURE."""

    name = "llm-judge"

    def __init__(self, provider: InferenceProvider, *, max_tokens: int = 3):
        self.provider = provider
        self.max_tokens = max_tokens
        self.calls = 0  # what judging itself costs, to subtract from what reuse saves
        self.prompt_tokens = 0
        self.completion_tokens = 0

    async def verify(self, question: str, earlier: str) -> Judgement:
        request = GenerationRequest(
            (
                Message("system", JUDGE_INSTRUCTIONS),
                Message("user", f"Question A: {earlier}\nQuestion B: {question}"),
            ),
            max_tokens=self.max_tokens,
            temperature=0.0,
        )
        self.calls += 1
        try:
            completion = await self.provider.generate(request)
        except SourceError as exc:
            return Judgement(Verdict.UNSURE, f"judge unavailable: {exc}", self.name)
        self.prompt_tokens += completion.prompt_tokens
        self.completion_tokens += completion.completion_tokens
        # The whole reply must be one of the three words; "SAME, but ..." is not a SAME.
        reply = completion.text.strip().strip(".!\"'").strip().upper()
        verdict = {"SAME": Verdict.SAME, "DIFFERENT": Verdict.DIFFERENT}.get(reply, Verdict.UNSURE)
        return Judgement(verdict, f"judge replied {completion.text.strip()[:40]!r}", self.name)


class VerifierChain:
    """Runs verifiers in order. The first DIFFERENT ends the chain; otherwise the last verifier
    decides. A chain with no verifier that can say SAME never verifies anything."""

    def __init__(self, *verifiers: Verifier):
        self.verifiers = verifiers

    async def verify(self, question: str, earlier: str) -> Judgement:
        judgement = Judgement(Verdict.UNSURE, "no verifier", "none")
        for verifier in self.verifiers:
            judgement = await verifier.verify(question, earlier)
            if judgement.verdict is Verdict.DIFFERENT:
                break
        return judgement


@dataclass(frozen=True)
class IndexEntry:
    key: str  # the response cache key; the answer itself stays in the cache
    scope: str  # from comparison_scope
    question: str  # the final user question, kept in memory only
    vector: tuple[float, ...]
    embedder: str  # embedding model and version; vectors from different ones never mix


@dataclass(frozen=True)
class Candidate:
    key: str
    question: str
    similarity: float


def _norm(vector: Sequence[float]) -> float:
    return math.sqrt(sum(x * x for x in vector))


class MemoryIndex:
    """Earlier questions, in memory only. Oldest entries are dropped beyond max_entries. Callers
    must check that a candidate's key is still in the response cache before using it."""

    def __init__(self, max_entries: int = 10_000):
        self.max_entries = max_entries
        self._entries: dict[str, tuple[IndexEntry, float]] = {}# key -> (entry, norm), oldest first

    def __len__(self) -> int:
        return len(self._entries)

    def add(self, entry: IndexEntry) -> None:
        self._entries.pop(entry.key, None)
        self._entries[entry.key] = (entry, _norm(entry.vector))
        while len(self._entries) > self.max_entries:
            del self._entries[next(iter(self._entries))]

    def remove(self, key: str) -> None:
        self._entries.pop(key, None)

    def search(
        self,
        scope: str,
        vector: Sequence[float],
        embedder: str,
        *,
        limit: int | None = 3,
        min_similarity: float = 0.9,
    ) -> list[Candidate]:
        norm = _norm(vector)
        if norm == 0:
            return []
        found = []
        for entry, entry_norm in self._entries.values():
            if (
                entry.scope != scope
                or entry.embedder != embedder
                or entry_norm == 0
                or len(entry.vector) != len(vector)
            ):
                continue
            dot = sum(a * b for a, b in zip(vector, entry.vector, strict=True))
            similarity = dot / (norm * entry_norm)
            if similarity >= min_similarity:
                found.append(Candidate(entry.key, entry.question, similarity))
        found.sort(key=lambda candidate: candidate.similarity, reverse=True)
        return found if limit is None else found[:limit]


class Decision(Enum):
    NO_CANDIDATE = "no_candidate"  # nothing similar enough was found
    REJECTED = "rejected"  # every candidate was judged different
    UNCERTAIN = "uncertain"  # no candidate was judged the same
    VERIFIED = "verified"  # a candidate was judged the same


@dataclass(frozen=True)
class ReuseDecision:
    decision: Decision
    candidate: Candidate | None = None  # the verified one, or the best one examined
    judgement: Judgement | None = None


async def decide(
    question: str, candidates: Sequence[Candidate], verifier: Verifier
) -> ReuseDecision:
    """Check candidates best first. The first judged SAME is VERIFIED. Otherwise REJECTED if
    every candidate was DIFFERENT, else UNCERTAIN, reported with the best candidate."""
    if not candidates:
        return ReuseDecision(Decision.NO_CANDIDATE)
    best: tuple[Candidate, Judgement] | None = None
    all_different = True
    for candidate in candidates:
        judgement = await verifier.verify(question, candidate.question)
        if judgement.verdict is Verdict.SAME:
            return ReuseDecision(Decision.VERIFIED, candidate, judgement)
        best = best or (candidate, judgement)
        all_different = all_different and judgement.verdict is Verdict.DIFFERENT
    decision = Decision.REJECTED if all_different else Decision.UNCERTAIN
    return ReuseDecision(decision, *best)

class ReuseMode(Enum):
    EXACT = "exact"  # only identical requests share answers (the default)
    SHADOW = "shadow"  # look for similar questions and log the decision, but never serve
    ACTIVE = "active"  # serve a similar question's answer when a verifier says SAME


@dataclass
class SemanticReuse:
    """How the gateway may reuse answers to differently worded questions. Workloads not listed
    in modes stay EXACT, and pay nothing for this feature."""

    embedder: Embedder
    verifier: Verifier
    modes: dict[str, ReuseMode]
    index: MemoryIndex = field(default_factory=MemoryIndex)
    min_similarity: float = 0.9
    max_candidates: int = 3  # still-servable candidates passed to the verifier, best first
    max_question_chars: int = 2000  # longer questions skip semantic reuse
    min_tokens: int = 0  # skip semantic lookup for requests too small for reuse to pay off
    show_log: bool = False  # keep question and answer text in the decision log and show it
    log: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=1000))

    def mode(self, workload: str) -> ReuseMode:
        return self.modes.get(workload, ReuseMode.EXACT)