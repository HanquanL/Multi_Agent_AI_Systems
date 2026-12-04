"""Local tools over MCP: typed schemas, structured statuses, and statistics apart from the LLM."""

from mcp import Client

from multi_agent_ai_systems.__main__ import build, parse_args


async def test_local_tools_answer_over_mcp_and_are_counted(monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    server = build(parse_args(["--tools"]))
    async with Client(server) as client:
        listed = {tool.name: tool for tool in (await client.list_tools()).tools}
        convert_args = set(listed["unit_convert"].input_schema["properties"])
        ok = await client.call_tool("arithmetic", {"expression": "6 * 7", "workload": "team-a"})
        refused = await client.call_tool(
            "unit_convert", {"value": 1, "from_unit": "gal", "to_unit": "l"}
        )
        stats = (await client.call_tool("gateway_stats", {})).structured_content

    assert {"value", "from_unit", "to_unit"} <= convert_args
    assert not ok.is_error and not refused.is_error  # a refusal is an answer, not an error
    assert (ok.structured_content["status"], ok.structured_content["result"]) == (
        "ok", {"value": "42"}
    )
    assert refused.structured_content["status"] == "unsupported"
    assert refused.structured_content["result"] is None
    assert stats["tools"]["by_tool"]["arithmetic"]["executions"] == 1
    assert stats["tools"]["workloads"]["team-a"]["statuses"] == {"ok": 1}
    assert stats["inference"] is None  # no model configured, none called