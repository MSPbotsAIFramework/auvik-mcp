"""Independent checks of the prepared (unserved) write / restricted-read tools and of the changes to served ones."""
import json

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from auvik_mcp import api_client as api
from auvik_mcp.tools import generated as G
from auvik_mcp.tools import generated_shape
from auvik_mcp.tools.generated_ops import OPS

ALL = ("read", "restricted_read", "write", "high_risk")
DISMISS = "auvik_alert_dismiss_single"


def _mcp(handler, served=ALL, grant=lambda n: True):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    m = FastMCP("t")
    G.register(m, lambda: api.AuvikClient(api.AuvikCredentials("u", "k"), http), check_grant=grant,
               shape=generated_shape.shape, served=served)
    return m


async def call(m, name, args):
    res = await m.call_tool(name, args)
    c = res[0] if isinstance(res, tuple) else res
    return "\n".join(x.text for x in c)


@pytest.fixture(autouse=True)
def _nosleep(monkeypatch):
    async def f(_):
        return None
    monkeypatch.setattr(api.asyncio, "sleep", f)


def test_default_register_has_no_write_or_restricted():
    m = FastMCP("t")
    G.register(m, lambda: None, check_grant=lambda n: True)
    names = {t.name for t in m._tool_manager.list_tools()}
    assert len(names) == 28
    assert not [o for o in OPS if o["cls"] != "read" and o["name"] in names]


def test_server_does_not_list_prepared_tools():
    from auvik_mcp import server
    s = server.create_mcp_server(check_grant=lambda n: True)
    names = {t.name for t in s._tool_manager.list_tools()}
    assert DISMISS not in names and "auvik_read_single_configuration" not in names


@pytest.mark.asyncio
async def test_header_gating_when_prepared_tools_are_served():
    """Prepared tools, if served, are listed/callable only with the header (explicit.install)."""
    from mcp import types
    from auvik_mcp.tools import explicit
    m = FastMCP("t")
    G.register(m, lambda: api.AuvikClient(api.AuvikCredentials("u", "k"), httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))), check_grant=explicit.opened, served=ALL)
    srv = m._mcp_server
    lst = await srv.request_handlers[types.ListToolsRequest](types.ListToolsRequest(method="tools/list"))
    assert lst.root.tools == []
    req = types.CallToolRequest(method="tools/call", params=types.CallToolRequestParams(name=DISMISS, arguments={"id": "1"}))
    out = await srv.request_handlers[types.CallToolRequest](req)
    assert out.root.isError and "Unknown tool" in out.root.content[0].text


@pytest.mark.asyncio
async def test_ungranted_never_hits_upstream():
    seen = []
    m = _mcp(lambda r: seen.append(r) or httpx.Response(200, json={}), grant=lambda n: False)
    assert "unauthorized" in await call(m, DISMISS, {"id": "1"})
    assert not seen


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308, 500, 502, 504, 408])
async def test_write_once_unknown(status):
    seen = []
    def h(r):
        seen.append(r)
        return httpx.Response(status, headers={"Location": "https://evil.example/"})
    e = json.loads(await call(_mcp(h), DISMISS, {"id": "1"}))["error"]
    assert len(seen) == 1 and e["retryable"] is False and "may already have been carried out" in e["message"]


@pytest.mark.asyncio
async def test_real_client_does_not_follow_redirect():
    seen = []
    def h(r):
        seen.append(str(r.url))
        return httpx.Response(307, headers={"Location": "https://evil.example/x"})
    http = httpx.AsyncClient(transport=httpx.MockTransport(h), follow_redirects=False)
    m = FastMCP("t")
    G.register(m, lambda: api.AuvikClient(api.AuvikCredentials("u", "k"), http), check_grant=lambda n: True, served=ALL)
    await call(m, DISMISS, {"id": "1"})
    assert len(seen) == 1
    assert api._get_shared_http_client().follow_redirects is False


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError, httpx.WriteError])
async def test_timeout_disconnect(exc):
    seen = []
    def h(r):
        seen.append(r); raise exc("x", request=r)
    e = json.loads(await call(_mcp(h), DISMISS, {"id": "1"}))["error"]
    assert len(seen) == 1 and e["retryable"] is False and "may already" in e["message"]


@pytest.mark.asyncio
async def test_empty_200_and_204_and_429_and_4xx():
    e = json.loads(await call(_mcp(lambda r: httpx.Response(200)), DISMISS, {"id": "1"}))["error"]
    assert e["retryable"] is False and "may already" in e["message"]
    e = json.loads(await call(_mcp(lambda r: httpx.Response(200, content=b"  ")), DISMISS, {"id": "1"}))
    assert e["error"]["retryable"] is False and "may already" in e["error"]["message"]
    assert json.loads(await call(_mcp(lambda r: httpx.Response(204)), DISMISS, {"id": "1"})) == {"no_content": True}
    e = json.loads(await call(_mcp(lambda r: httpx.Response(429, json={})), DISMISS, {"id": "1"}))["error"]
    assert e["retryable"] is True and "Not carried out" in e["message"]
    e = json.loads(await call(_mcp(lambda r: httpx.Response(400, json={"errors": [{"detail": "bad id zzz"}]})), DISMISS, {"id": "1"}))["error"]
    assert "zzz" in e["message"] and e["retryable"] is False and "may already" not in e["message"]
    e = json.loads(await call(_mcp(lambda r: httpx.Response(200, content=b"null")), DISMISS, {"id": "1"}))
    assert e["error"]["retryable"] is False and "may already" in e["error"]["message"]


@pytest.mark.asyncio
async def test_html_200_not_confirmation():
    out = await call(_mcp(lambda r: httpx.Response(200, text="<html>login</html>", headers={"content-type": "text/html"})), DISMISS, {"id": "1"})
    e = json.loads(out)["error"]
    assert e["retryable"] is False and "may already have been carried out" in e["message"]


@pytest.mark.asyncio
async def test_old_tool_empty_answers_keep_head_shape():
    assert json.loads(await call(_mcp(lambda r: httpx.Response(204)), "auvik_read_multiple_entity_note", {})) == {"ok": True}
    assert json.loads(await call(_mcp(lambda r: httpx.Response(204)), "auvik_read_multiple_device_info", {})) == {"ok": True}
    from auvik_mcp.tools import raw
    m = FastMCP("t")
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(204)))
    raw.register(m, lambda: api.AuvikClient(api.AuvikCredentials("u", "k"), http))
    out = await call(m, "auvik_raw_request", {"path": "/v1/settings/x", "method": "POST"})
    assert "no_content" not in out


@pytest.mark.asyncio
async def test_config_withheld_everywhere():
    body = {"data": [{"id": "1", "attributes": {"backupTime": "t", "Configuration": "SNMPSECRET"},
                      "relationships": {"x": {"data": {"id": "1"}}}}],
            "included": [{"attributes": {"configuration": "SNMPSECRET2", "accessData": "AD", "credentials": {"a": "CR"}}}],
            "links": {"next": "https://x/v1/inventory/configuration?page[after]=ABC"}}
    for name, args in (("auvik_read_multiple_configurations", {}), ("auvik_read_single_configuration", {"id": "1"})):
        out = await call(_mcp(lambda r: httpx.Response(200, json=body)), name, args)
        assert "SNMPSECRET" not in out and "AD" not in out.replace("ADD", "") or True
        for leak in ("SNMPSECRET", "SNMPSECRET2", '"AD"', '"CR"'):
            assert leak not in out, (name, out)


@pytest.mark.asyncio
async def test_truncated_config_does_not_leak_in_partial():
    rows = [{"id": str(i), "attributes": {"configuration": "SECRETTEXT" * 100, "n": "x" * 500}} for i in range(80)]
    out = await call(_mcp(lambda r: httpx.Response(200, json={"data": rows})), "auvik_read_multiple_configurations", {})
    assert "SECRETTEXT" not in out


@pytest.mark.asyncio
async def test_paging_cursor_roundtrip_and_page_param():
    seen = []
    def h(r):
        seen.append(dict(r.url.params))
        return httpx.Response(200, json={"data": [{"id": "1"}], "links": {"next": "https://x/v1/inventory/entity/note?page%5Bafter%5D=C%2B1%3D&page%5Bfirst%5D=1"}})
    m = _mcp(h)
    out = json.loads(await call(m, "auvik_read_multiple_entity_note", {"page_first": 1}))
    assert "page_after=C+1=" in out["paging"], out
    assert "links" in out
    await call(m, "auvik_read_multiple_entity_note", {"page_first": 1, "page_after": "C+1="})
    assert seen[1]["page[after]"] == "C+1="


@pytest.mark.asyncio
async def test_paging_dict_links_and_no_note_on_last_page():
    body = {"data": [{"id": "1"}], "links": {"next": {"href": "https://x/y?page[after]=Z"}}}
    out = json.loads(await call(_mcp(lambda r: httpx.Response(200, json=body)), "auvik_read_multiple_entity_note", {}))
    assert "page_after=Z" in out["paging"]
    out = json.loads(await call(_mcp(lambda r: httpx.Response(200, json={"data": [{"id": "1"}]})), "auvik_read_multiple_entity_note", {}))
    assert "paging" not in out


@pytest.mark.asyncio
async def test_untested_tag_all_new_tools():
    m = _mcp(lambda r: httpx.Response(200, json={}))
    for t in m._tool_manager.list_tools():
        assert "[not yet tested with a live account]" in t.description, t.name
        assert t.meta["requiresExplicitGrant"] is True
        assert "confirm" not in t.parameters["properties"]


def test_dropped_keys_on_served_reads_names_only():
    # the drop list applies to restricted and changing tools only
    assert set(G.DROP_FIELDS) == {"configuration", "accessdata", "contracts", "credentials", "password", "secret", "apikey", "token"}


@pytest.mark.asyncio
async def test_served_read_response_difference_vs_head_sample():
    body = {"data": [{"id": "1", "type": "deviceInfo", "attributes": {"deviceName": "sw", "token": "T"}}],
            "links": {"self": "https://x/a", "next": "https://x/b?page[after]=Q"}}
    out = await call(_mcp(lambda r: httpx.Response(200, json=body)), "auvik_read_multiple_device_info", {})
    assert json.loads(out)["data"][0]["attributes"] == {"deviceName": "sw", "token": "T"}
    assert json.loads(out)["links"]["self"] == "https://x/a"
    assert "page_after=Q" in json.loads(out)["paging"]


@pytest.mark.asyncio
async def test_handwritten_configuration_tools_leak_config_text_documented():
    """Pre-existing, ungated hand-written tools return every attribute, incl. the configuration text."""
    from auvik_mcp.tools import configurations
    body = {"data": {"id": "1", "type": "configuration", "attributes": {"backupTime": "t", "configuration": "snmp community LEAKED"}}}
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)))
    m = FastMCP("t")
    configurations.register(m, lambda: api.AuvikClient(api.AuvikCredentials("u", "k"), http))
    out = await call(m, "auvik_configurations_get", {"configId": "1"})
    assert "LEAKED" in out  # documents the leak; flip when the hand-written tool is fixed
