"""Built-in tools: correct results, exact refusals, and bounded work on hostile input."""

import json

import pytest

from multi_agent_ai_systems.builtin_tools import register_builtin
from multi_agent_ai_systems.tools import Status, ToolRegistry, ToolRunner


@pytest.fixture
def tools():
    registry = ToolRegistry()
    register_builtin(registry)
    return ToolRunner(registry)


async def value(tools, name, **args):
    result = await tools.run(name, args)
    assert result.status is Status.OK, result.message
    return result.result["value"]


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("2 + 3 * 4", "14"), ("(17.5 * 4) - 3 ** 2", "61"), ("0.1 + 0.2", "0.3"),
        ("7 // 2", "3"), ("-7 // 2", "-4"), ("-7 % 3", "2"), ("2 ** -2", "0.25"),
        ("10 / 4", "2.5"), ("-(3 - 5)", "2"), ("(" * 30 + "1" + ")" * 30, "1"),
    ],
)
async def test_arithmetic_is_exact(tools, expression, expected):
    assert await value(tools, "arithmetic", expression=expression) == expected


@pytest.mark.parametrize(
    ("expression", "status"),
    [
        ("__import__('os').system('echo hi')", Status.UNSUPPORTED),
        ("(1).__class__", Status.UNSUPPORTED),
        ("x + 1", Status.UNSUPPORTED),
        ("abs(-1)", Status.UNSUPPORTED),
        ("[1, 2]", Status.UNSUPPORTED),
        ("'a' * 3", Status.UNSUPPORTED),
        ("True + 1", Status.UNSUPPORTED),
        ("1 +", Status.INVALID_ARGUMENTS),
        ("9 ** 9 ** 9", Status.TOO_LARGE),
        ("10 ** 100 ** 2", Status.TOO_LARGE),
        ("(10 ** 99) ** 99", Status.TOO_LARGE),
        ("2 ** 0.5", Status.UNSUPPORTED),
        ("1 / 0", Status.UNSUPPORTED),
        ("5 % 0", Status.UNSUPPORTED),
        ("1" * 31, Status.TOO_LARGE),
        ("(1+" * 25 + "1" + ")" * 25, Status.TOO_LARGE),
        ("+".join(["1"] * 60), Status.TOO_LARGE),
        ("1" + "+1" * 150, Status.TOO_LARGE),
    ],
)
async def test_arithmetic_refuses_without_running_unbounded_work(tools, expression, status):
    result = await tools.run("arithmetic", {"expression": expression})
    assert result.status is status, result.message
    assert result.seconds < 0.5


@pytest.mark.parametrize(
    ("amount", "source", "target", "expected"),
    [
        (10, "km", "mi", "6.21371192237334"), (1, "us_gal", "l", "3.785411784"),
        (1, "imp_gal", "l", "4.54609"), (100, "C", "F", "212"), (32, "F", "C", "0"),
        (0, "K", "C", "-273.15"), (1, "KiB", "B", "1024"), (1, "KB", "B", "1000"),
        (2.5, "s", "ms", "2500"), (1, "pound", "g", "453.59237"),
    ],
)
async def test_unit_conversion(tools, amount, source, target, expected):
    got = await value(tools, "unit_convert", value=amount, from_unit=source, to_unit=target)
    assert got == expected


@pytest.mark.parametrize(
    ("source", "target"),
    [("gal", "l"), ("ton", "kg"), ("km", "kg"), ("C", "m"), ("furlong", "m"), ("year", "s"), 
    ("b", "B"),],
)
async def test_unit_conversion_refuses_what_it_cannot_do_exactly(tools, source, target):
    result = await tools.run("unit_convert", {"value": 1, "from_unit": source, "to_unit": target})
    assert result.status is Status.UNSUPPORTED


async def test_unit_conversion_refuses_impossible_and_huge_values(tools):
    cold = await tools.run("unit_convert", {"value": -500, "from_unit": "C", "to_unit": "K"})
    huge = await tools.run("unit_convert", {"value": 1e20, "from_unit": "m", "to_unit": "km"})
    assert (cold.status, huge.status) == (Status.UNSUPPORTED, Status.TOO_LARGE)


DOC = json.dumps({"a/b": 1, "m~n": 2, "items": [{"price": 9.5}, {"price": 3}], "": 0})


@pytest.mark.parametrize(
    ("pointer", "expected"),
    [
        ("", json.loads(DOC)), ("/items/1/price", 3), ("/a~1b", 1), ("/m~0n", 2), ("/", 0),
        ("/items/0", {"price": 9.5}),
    ],
)
async def test_json_pointer_follows_rfc_6901(tools, pointer, expected):
    assert await value(tools, "json_extract", document=DOC, pointer=pointer) == expected


@pytest.mark.parametrize(
    ("pointer", "status"),
    [
        ("items", Status.INVALID_ARGUMENTS), ("/a~2b", Status.INVALID_ARGUMENTS),
        ("/missing", Status.UNSUPPORTED), ("/items/2", Status.UNSUPPORTED),
        ("/items/-", Status.UNSUPPORTED), ("/items/01", Status.UNSUPPORTED),
        ("/items/0/price/x", Status.UNSUPPORTED),
    ],
)
async def test_json_pointer_refuses_bad_or_missing_paths(tools, pointer, status):
    result = await tools.run("json_extract", {"document": DOC, "pointer": pointer})
    assert result.status is status


async def test_json_extract_bounds_documents_and_output(tools):
    deep = "[" * 100_000 + "]" * 100_000
    not_json = await tools.run("json_extract", {"document": "{", "pointer": ""})
    too_deep = await tools.run("json_extract", {"document": deep, "pointer": ""})
    big = json.dumps({"x": "a" * 200_000})
    too_big = await tools.run("json_extract", {"document": big, "pointer": "/x"})
    assert not_json.status is Status.INVALID_ARGUMENTS
    assert too_deep.status is Status.TOO_LARGE
    assert too_big.status is Status.TOO_LARGE