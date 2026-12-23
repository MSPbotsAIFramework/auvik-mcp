"""The one tool that returns configuration text: gated, plain-text note, and the text appears nowhere else."""
import json

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from auvik_mcp import api_client as api
from auvik_mcp.tools import generated, generated_shape, reveal
from auvik_mcp.tools.generated_ops import OPS

BODY = {"data": {"id": "9", "type": "configuration", "attributes": {"backupTime": "t", "isRunning": True, "configuration": "snmp community PRIVATE"}}}


def _app(handler, grant=lambda n: True):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    m = FastMCP("t")
    factory = lambda: api.AuvikClient(api.AuvikCredentials("u", "k"), http)  # noqa: E731
    generated.register(m, factory, check_grant=grant, shape=generated_shape.shape)
    reveal.register(m, factory, check_grant=grant)
    return m


async def _call(m, name, args):
    res = await m.call_tool(name, args)
    return "\n".join(c.text for c in (res[0] if isinstance(res, tuple) else res))


def test_description_and_gate():
    tool = _app(lambda r: httpx.Response(200, json=BODY))._tool_manager.get_tool(reveal.NAME)
    assert tool.description.startswith("Returns a password / secret in plain text")
    assert tool.meta["requiresExplicitGrant"] is True and tool.annotations.readOnlyHint is True
    assert "[not yet tested with a live account]" in tool.description


def test_not_registered_without_grant_check():
    m = FastMCP("t")
    reveal.register(m, lambda: None)
    assert not m._tool_manager.list_tools()


@pytest.mark.asyncio
async def test_text_only_here():
    h = lambda r: httpx.Response(200, json=BODY)  # noqa: E731
    m = _app(h)
    out = json.loads(await _call(m, reveal.NAME, {"id": "9"}))
    assert out["configuration"] == "snmp community PRIVATE" and out["id"] == "9"
    for name in ("auvik_read_single_configuration", "auvik_read_multiple_configurations"):
        args = {"id": "9"} if "single" in name else {}
        assert "PRIVATE" not in await _call(m, name, args)


@pytest.mark.asyncio
async def test_refused_without_grant_and_errors_carry_no_text():
    seen = []
    m = _app(lambda r: seen.append(r) or httpx.Response(200, json=BODY), grant=lambda n: False)
    assert "unauthorized" in await _call(m, reveal.NAME, {"id": "9"}) and not seen
    m = _app(lambda r: httpx.Response(404, json={"message": "nf"}))
    out = await _call(m, reveal.NAME, {"id": "9"})
    assert "not_found" in out and "PRIVATE" not in out


@pytest.mark.asyncio
async def test_long_text_says_it_is_cut():
    body = {"data": {"id": "9", "attributes": {"configuration": "x" * 70_000}}}
    out = json.loads(await _call(_app(lambda r: httpx.Response(200, json=body)), reveal.NAME, {"id": "9"}))
    assert len(out["configuration"]) == reveal.MAX_TEXT and "70000" in out["truncated"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["", " ", ".", "..", "a/b"])
async def test_bad_ids_are_refused_before_any_request(bad):
    seen = []
    out = await _call(_app(lambda r: seen.append(r) or httpx.Response(200, json=BODY)), reveal.NAME, {"id": bad})
    assert "invalid_argument" in out and not seen


@pytest.mark.asyncio
async def test_plain_reads_and_odd_key_spellings_lose_secrets():
    body = {"data": [{"id": "1", "attributes": {"name": "n", "accessToken": "S1", "clientSecret": "S2", "Passwords": "S3",
                                                "configurationText": "S4", "snmpCommunity": "S5", "ok": "fine"}}]}
    m = _app(lambda r: httpx.Response(200, json=body))
    for name in ("auvik_read_multiple_device_info", "auvik_read_multiple_configurations"):
        out = await _call(m, name, {})
        assert "S1" not in out and "S2" not in out and "S3" not in out and "S4" not in out and "S5" not in out and "fine" in out
