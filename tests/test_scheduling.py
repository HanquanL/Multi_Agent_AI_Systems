"""Prefix-aware scheduling: order of requests to the backend, never their answers."""

import asyncio

import pytest
from fakes import FakeClock, FakeProvider

from multi_agent_ai_systems.cache import RecordCache
from multi_agent_ai_systems.inference import InferenceGateway
from multi_agent_ai_systems.llm import GenerationRequest, Message
from multi_agent_ai_systems.scheduling import PrefixScheduler, prefix_key
from multi_agent_ai_systems.validity import TTLPolicy


def about(document, question):
    return GenerationRequest((Message("user", document), Message("user", question)), max_tokens=20)


async def until(condition):
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never became true")


async def order_of(scheduler, queued, first="A"):
    """Hold one request in flight, queue the others in the given order, then release."""
    order = []
    release = asyncio.Event()

    async def job(name, prefix):
        async with scheduler.slot(prefix):
            order.append(name)
            if name == "first":
                await release.wait()

    tasks = [asyncio.create_task(job("first", first))]
    await until(lambda: order == ["first"])
    for name, prefix in queued:
        tasks.append(asyncio.create_task(job(name, prefix)))
        await asyncio.sleep(0)
    await until(lambda: scheduler.waiting == len(queued))
    release.set()
    await asyncio.gather(*tasks)
    return order


def test_prefix_key_covers_everything_before_the_question():
    assert prefix_key("m", about("doc A", "q1")) == prefix_key("m", about("doc A", "q2"))
    assert prefix_key("m", about("doc A", "q1")) != prefix_key("m", about("doc B", "q1"))
    assert prefix_key("m", about("doc A", "q1")) != prefix_key("other", about("doc A", "q1"))
    single = GenerationRequest((Message("user", "q"),), max_tokens=20)
    assert prefix_key("m", single) is None


async def test_affinity_sends_requests_with_a_recent_prefix_first():
    queued = [("b1", "B"), ("a2", "A"), ("b2", "B")]
    order = await order_of(PrefixScheduler(1), queued)
    assert order == ["first", "a2", "b1", "b2"]


async def test_without_affinity_the_queue_is_first_in_first_out():
    queued = [("b1", "B"), ("a2", "A"), ("b2", "B")]
    order = await order_of(PrefixScheduler(1, affinity=False), queued)
    assert order == ["first", "b1", "a2", "b2"]


async def test_a_request_passed_over_too_often_goes_next():
    queued = [("b1", "B"), ("a2", "A"), ("a3", "A")]
    order = await order_of(PrefixScheduler(1, max_skips=1), queued)
    assert order == ["first", "a2", "b1", "a3"]


async def test_never_more_than_max_in_flight():
    scheduler = PrefixScheduler(2)
    active = peak = 0

    async def job():
        nonlocal active, peak
        async with scheduler.slot(None):
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            active -= 1

    await asyncio.gather(*(job() for _ in range(6)))
    assert peak == 2
    assert scheduler.in_flight == 0


async def test_a_cancelled_waiter_gives_up_its_place():
    scheduler = PrefixScheduler(1)
    order = []
    release = asyncio.Event()

    async def job(name):
        async with scheduler.slot(None):
            order.append(name)
            if name == "first":
                await release.wait()

    first = asyncio.create_task(job("first"))
    await until(lambda: order == ["first"])
    gone = asyncio.create_task(job("gone"))
    last = asyncio.create_task(job("last"))
    await until(lambda: scheduler.waiting == 2)
    gone.cancel()
    await until(lambda: scheduler.waiting == 1)
    release.set()
    await asyncio.gather(first, last)
    assert order == ["first", "last"]
    assert scheduler.in_flight == 0


def test_max_in_flight_must_be_positive():
    with pytest.raises(ValueError):
        PrefixScheduler(0)


async def test_the_gateway_sends_requests_about_one_document_together():
    provider = FakeProvider()
    provider.gate = asyncio.Event()  # holds every call until opened
    llm = InferenceGateway(
        provider,
        cache=RecordCache(1_000_000),
        policy=TTLPolicy(3600),
        clock=FakeClock(),
        scheduler=PrefixScheduler(1),
    )
    tasks = [asyncio.create_task(llm.generate(about("doc A", "q1")))]
    await until(lambda: provider.calls == 1)
    for document, question in (("doc B", "q1"), ("doc A", "q2")):
        tasks.append(asyncio.create_task(llm.generate(about(document, question))))
        await asyncio.sleep(0)
    await until(lambda: llm.scheduler.waiting == 2)
    provider.gate.set()
    await asyncio.gather(*tasks)

    documents = [request.messages[0].content for request in provider.requests]
    assert documents == ["doc A", "doc A", "doc B"]
    assert llm.scheduler.stats.reordered == 1