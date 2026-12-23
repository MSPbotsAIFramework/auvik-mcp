"""The prepared write and restricted-read generated tools obey the shared rules (not served yet: SERVED stays reads only)."""
import json

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from auvik_mcp import api_client as api
from auvik_mcp.tools import generated as G
from auvik_mcp.tools import generated_shape
from auvik_mcp.tools.generated_ops import OPS

ALL = ("read", "restricted_read", "write", "high_risk")
WRITES = [o for o in OPS if o["cls"] in ("write", "high_risk")]
RESTRICTED = [o for o in OPS if o["cls"] == "restricted_read"]
DISMISS = "auvik_alert_dismiss_single"
UNKNOWN = "may already have been carried out"


def _app(handler):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    mcp = FastMCP("t")
    G.register(mcp, lambda: api.AuvikClient(api.AuvikCredentials("u", "k"), http), check_grant=lambda n: True,
               shape=generated_shape.shape, served=ALL)
    return mcp


async def call(mcp, name, args):
    res = await mcp.call_tool(name, args)
    content = res[0] if isinstance(res, tuple) else res
    return "\n".join(c.text for c in content)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    async def fast(_):
        return None

    monkeypatch.setattr(api.asyncio, "sleep", fast)


def _err(text):
    return json.loads(text)["error"]


def test_served_is_still_reads_only():
    assert G.SERVED == ("read",)
    assert len(WRITES) == 1 and not [o for o in OPS if o["method"] == "DELETE"]
    assert len(RESTRICTED) == 14


@pytest.mark.parametrize("op", WRITES)
def test_description_and_no_confirm(op):
    mcp = _app(lambda r: httpx.Response(200, json={}))
    tool = mcp._tool_manager.get_tool(op["name"])
    assert "confirm" not in tool.parameters["properties"]
    for word in ("dismissed", "not recoverable"):
        assert word in tool.description
    assert "[not yet tested with a live account]" in tool.description
    assert tool.annotations.readOnlyHint is False and tool.meta["requiresExplicitGrant"] is True


@pytest.mark.asyncio
async def test_write_is_sent_once_with_the_spec_path():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"data": {"id": "5"}})

    out = await call(_app(handler), DISMISS, {"id": "5"})
    assert [(r.method, r.url.path) for r in seen] == [("POST", "/v1/alert/dismiss/5")]
    assert "error" not in json.loads(out)


@pytest.mark.asyncio
async def test_no_content_204_is_done_but_an_empty_200_is_not_a_confirmation():
    assert json.loads(await call(_app(lambda r: httpx.Response(204)), DISMISS, {"id": "5"})) == {"no_content": True}
    err = _err(await call(_app(lambda r: httpx.Response(200)), DISMISS, {"id": "5"}))
    assert UNKNOWN in err["message"] and err["retryable"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 502, 503, 504, 408, 301, 302, 307, 308])
async def test_unclear_outcome_is_said_and_never_resent(status):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(status, headers={"Location": "https://evil.example/x", "Retry-After": "1"})

    err = _err(await call(_app(handler), DISMISS, {"id": "5"}))
    assert len(seen) == 1 and seen[0].url.host != "evil.example"
    assert UNKNOWN in err["message"] and "do not run it again" in err["message"] and err["retryable"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [httpx.ReadTimeout, httpx.WriteTimeout, httpx.ReadError, httpx.RemoteProtocolError])
async def test_timeout_or_disconnect_is_unknown(exc):
    seen = []

    def handler(request):
        seen.append(request)
        raise exc("x", request=request)

    err = _err(await call(_app(handler), DISMISS, {"id": "5"}))
    assert len(seen) == 1 and UNKNOWN in err["message"] and err["retryable"] is False


@pytest.mark.asyncio
async def test_connect_failure_says_not_sent():
    def handler(request):
        raise httpx.ConnectError("x", request=request)

    err = _err(await call(_app(handler), DISMISS, {"id": "5"}))
    assert "was not sent" in err["message"] and UNKNOWN not in err["message"]


@pytest.mark.asyncio
async def test_429_is_not_executed_and_retryable():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(429, json={"errors": [{"detail": "slow down"}]}, headers={"Retry-After": "1"})

    err = _err(await call(_app(handler), DISMISS, {"id": "5"}))
    assert len(seen) == 1 and err["retryable"] is True and err["code"] == "rate_limited"
    assert "Not carried out" in err["message"] and "send it again" in err["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,code", [(400, "invalid_argument"), (401, "unauthorized"), (403, "unauthorized"),
                                         (404, "not_found"), (409, "conflict"), (422, "invalid_argument")])
async def test_other_4xx_gives_the_vendor_reason(status, code):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(status, json={"errors": [{"detail": "alert 5 is unknown to this tenant"}]})

    err = _err(await call(_app(handler), DISMISS, {"id": "5"}))
    assert len(seen) == 1 and err["code"] == code and err["http_status"] == status
    assert "alert 5 is unknown to this tenant" in err["message"] and UNKNOWN not in err["message"]
    assert err["retryable"] is False


@pytest.mark.asyncio
async def test_path_id_cannot_escape():
    seen = []
    out = await call(_app(lambda r: seen.append(r) or httpx.Response(200, json={})), DISMISS, {"id": "../x"})
    assert "invalid_argument" in out and not seen


def test_no_two_step_write_exists():
    assert [o["name"] for o in WRITES] == [DISMISS]  # a single call: there is no first step to report


@pytest.mark.parametrize("op", RESTRICTED)
def test_restricted_tool_is_gated_untested_and_read_only(op):
    mcp = _app(lambda r: httpx.Response(200, json={}))
    tool = mcp._tool_manager.get_tool(op["name"])
    assert tool.meta["requiresExplicitGrant"] is True
    assert "[not yet tested with a live account]" in tool.description and "[sensitive data]" in tool.description
    assert tool.annotations.readOnlyHint is True


def test_restricted_reads_are_not_registered_by_default():
    mcp = FastMCP("t")
    G.register(mcp, lambda: None, check_grant=lambda n: True)
    names = {t.name for t in mcp._tool_manager.list_tools()}
    assert names.isdisjoint({o["name"] for o in WRITES + RESTRICTED}) and names


@pytest.mark.parametrize("name", ["auvik_read_multiple_asmapp_info", "auvik_read_multiple_asmsecurity_log_info"])
def test_include_cannot_ask_for_withheld_records(name):
    op = next(o for o in OPS if o["name"] == name)
    allowed = next(p for p in op["params"] if p["py"] == "include")["enum"]
    assert not {"all", "users", "contracts", "accessData"} & set(allowed)


def test_withheld_keys_are_dropped_at_any_depth():
    doc = {"data": [{"id": "1", "attributes": {"backupTime": "t", "configuration": "enable secret 5 x"},
                     "included": [{"attributes": {"accessData": "a", "Contracts": "c", "apiKey": "k"}}]}]}
    out = G.render(doc, True)
    for leak in ("enable secret", "accessData", '"a"', "Contracts", "apiKey"):
        assert leak not in out
    assert "backupTime" in out


@pytest.mark.asyncio
async def test_withheld_configuration_text_is_not_returned_by_the_tool():
    body = {"data": [{"id": "1", "type": "configuration", "attributes": {"backupTime": "t", "configuration": "snmp community PRIVATE"}}]}
    out = await call(_app(lambda r: httpx.Response(200, json=body)), "auvik_read_single_configuration", {"id": "1"})
    assert "PRIVATE" not in out and "backupTime" in out


@pytest.mark.asyncio
async def test_next_page_is_explained():
    body = {"data": [{"id": "1"}], "links": {"next": "https://x/v1/inventory/entity/note?page[after]=CUR&page[first]=1"}}
    out = json.loads(await call(_app(lambda r: httpx.Response(200, json=body)), "auvik_read_multiple_entity_note", {"page_first": 1}))
    assert "page_after=CUR" in out["paging"] and out["data"] == [{"id": "1"}]


@pytest.mark.asyncio
async def test_cut_page_says_how_to_continue():
    body = {"data": [{"id": str(i)} for i in range(120)], "links": {"next": "https://x/y?page[after]=C2"}}
    out = json.loads(await call(_app(lambda r: httpx.Response(200, json=body)), "auvik_read_multiple_entity_note", {}))
    assert "smaller page_first" in out["paging"] and "page_after=C2" in out["paging"]
    big = {"data": [{"id": str(i), "t": "x" * 500} for i in range(60)]}
    out = json.loads(await call(_app(lambda r: httpx.Response(200, json=big)), "auvik_read_multiple_entity_note", {}))
    assert out.get("truncated") is True and "smaller page_first" in out["paging"]
    out = json.loads(await call(_app(lambda r: httpx.Response(200, json={"data": [{"t": "x" * 590}] * 50})),
                                "auvik_read_client_usage", {"filter_from_date": "a", "filter_thru_date": "b"}))
    assert "Narrow it with the filters" in out["paging"]
