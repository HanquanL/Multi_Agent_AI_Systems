"""CPU-only NLP retrieval: candidate generation is not a reuse decision."""

from fakes import FakeClock, FakeProvider

from multi_agent_ai_systems.__main__ import parse_args
from multi_agent_ai_systems.cache import RecordCache
from multi_agent_ai_systems.inference import InferenceGateway
from multi_agent_ai_systems.llm import GenerationRequest, Message
from multi_agent_ai_systems.local_nlp import LocalNLPEmbedder
from multi_agent_ai_systems.semantic import (
    Judgement,
    ReuseMode,
    RuleVerifier,
    SemanticReuse,
    Verdict,
    VerifierChain,
)
from multi_agent_ai_systems.validity import TTLPolicy

DEADLINE = "What is the database migration deadline?"
REPHRASED = "When is the deadline for database migration?"


class FixedJudge:
    name = "judge"

    def __init__(self):
        self.calls = 0

    async def verify(self, question: str, earlier: str) -> Judgement:
        self.calls += 1
        return Judgement(Verdict.SAME, "test-only", self.name)


def request(question: str) -> GenerationRequest:
    return GenerationRequest((Message("user", question),), max_tokens=50, temperature=0.0)


async def similarity(first: str, second: str) -> float:
    embedder = LocalNLPEmbedder()
    a = await embedder.embed(first)
    b = await embedder.embed(second)
    return sum(x * y for x, y in zip(a, b, strict=True))


async def test_normalization_is_deterministic_and_model_versioned():
    first, second = LocalNLPEmbedder(), LocalNLPEmbedder()
    assert await first.embed("HELLO, world!") == await second.embed("hello world")
    assert await first.model_version() == await second.model_version()
    assert await first.model_version() != await LocalNLPEmbedder(dimensions=256).model_version()
    assert len(await first.embed("question")) == 512


async def test_local_nlp_retrieves_lexically_related_questions():
    assert await similarity(DEADLINE, REPHRASED) >= 0.8
    assert await similarity(DEADLINE, REPHRASED) > await similarity(
        DEADLINE, "How much does the rocket weigh?"
    )


async def test_empty_input_falls_back_instead_of_matching_everything():
    assert set(await LocalNLPEmbedder().embed("!?  ")) == {0.0}


async def test_invalid_dimensions_are_rejected():
    try:
        LocalNLPEmbedder(dimensions=0)
    except ValueError:
        pass
    else:
        raise AssertionError("expected invalid dimensions to fail")


async def test_local_retriever_still_requires_a_positive_verifier():
    provider = FakeProvider()
    gateway = InferenceGateway(
        provider,
        cache=RecordCache(1_000_000),
        policy=TTLPolicy(3600),
        clock=FakeClock(),
        semantic=SemanticReuse(
            LocalNLPEmbedder(),
            RuleVerifier(),
            {"team-a": ReuseMode.ACTIVE},
            min_similarity=0.8,
        ),
    )
    await gateway.generate(request(DEADLINE), workload="team-a")
    result = await gateway.generate(request(REPHRASED), workload="team-a")
    assert result.source == "upstream"
    assert provider.calls == 2


async def test_local_retriever_and_judge_can_reuse_answer_without_embedding_api():
    provider = FakeProvider()
    judge = FixedJudge()
    gateway = InferenceGateway(
        provider,
        cache=RecordCache(1_000_000),
        policy=TTLPolicy(3600),
        clock=FakeClock(),
        semantic=SemanticReuse(
            LocalNLPEmbedder(),
            VerifierChain(RuleVerifier(), judge),
            {"team-a": ReuseMode.ACTIVE},
            min_similarity=0.8,
        ),
    )
    await gateway.generate(request(DEADLINE), workload="team-a")
    result = await gateway.generate(request(REPHRASED), workload="team-a")
    assert result.source == "similar"
    assert provider.calls == 1
    assert judge.calls == 1


async def test_rule_conflict_still_rejects_before_a_positive_judge():
    provider = FakeProvider()
    judge = FixedJudge()
    gateway = InferenceGateway(
        provider,
        cache=RecordCache(1_000_000),
        policy=TTLPolicy(3600),
        clock=FakeClock(),
        semantic=SemanticReuse(
            LocalNLPEmbedder(),
            VerifierChain(RuleVerifier(), judge),
            {"team-a": ReuseMode.ACTIVE},
            min_similarity=0.75,
        ),
    )
    await gateway.generate(request("What is the largest planet?"), workload="team-a")
    result = await gateway.generate(request("What is the smallest planet?"), workload="team-a")
    assert result.source == "upstream"
    assert judge.calls == 0
    assert provider.calls == 2


def test_cli_opt_in_keeps_neural_embedding_as_the_default():
    assert parse_args([]).semantic_retriever == "embedding"
    args = parse_args(["--semantic", "team-a=shadow", "--semantic-retriever", "local-nlp"])
    assert args.semantic_retriever == "local-nlp"
