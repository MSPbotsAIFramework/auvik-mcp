"""Independent re-verification of b26bc67 against dd9c637 (differential, same fake upstream) plus checks of the new tools."""
import json
import subprocess
import sys
import tarfile
import io

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from auvik_mcp import api_client as api
from auvik_mcp.tools import generated as G
from auvik_mcp.tools import generated_shape
from auvik_mcp.tools.generated_ops import OPS

REPO = __file__.rsplit("/tests/", 1)[0]
OLD = "dd9c637"
ALL = ("read", "restricted_read", "write", "high_risk")
DISMISS = "auvik_alert_dismiss_single"

HARNESS = r'''
import asyncio, json, sys
src, outp = sys.argv[1], sys.argv[2]
sys.path.insert(0, src)
import httpx
from auvik_mcp import server, api_client as api
async def nosleep(_): return None
api.asyncio.sleep = nosleep
SC = {}
cur = {"resp": None, "n": 0}
async def send(client, request, **kw):
    cur["n"] += 1
    r = cur["resp"]
    if isinstance(r, Exception): raise r
    return r(request) if callable(r) else r
httpx.AsyncClient.send = send
def mk(code, **kw): return httpx.Response(code, **kw)
BIG = {"data": [{"id": str(i), "type": "device", "attributes": {"name": "d%d" % i, "x": "y" * 50}} for i in range(70)],
       "links": {"next": "https://auvik.example/v1/x?page%5Bafter%5D=CUR1", "self": "https://a/b"}, "meta": {"totalPages": 3}}
SMALL = {"data": [{"id": "1", "type": "device", "attributes": {"name": "a", "token": "TOPSECRET", "n": {"credentials": {"u": "x"}, "password": "pw"}, "empty": ""}}],
         "links": {"next": "https://auvik.example/v1/x?page%5Bafter%5D=CUR2"}}
LAST = {"data": [{"id": "1", "type": "device", "attributes": {"name": "a"}}], "links": {"self": "https://a/b"}}
RESP = {
 "big": lambda: mk(200, json=BIG), "small": lambda: mk(200, json=SMALL), "last": lambda: mk(200, json=LAST),
 "204": lambda: mk(204), "429": lambda: mk(429, json={"message": "slow"}, headers={"Retry-After": "1"}),
 "500": lambda: mk(500, json={"message": "boom"}), "404": lambda: mk(404, json={"message": "nf"}),
 "html": lambda: mk(200, text="<html>hi</html>", headers={"content-type": "text/html"}),
 "empty200": lambda: mk(200, content=b""), "timeout": lambda: httpx.ReadTimeout("t"),
}
def args_for(t):
    sch = t.parameters; out = {}
    for k in sch.get("required", []):
        p = sch["properties"][k]; ty = p.get("type")
        if "enum" in p: out[k] = p["enum"][0]
        elif ty == "integer": out[k] = 1
        elif ty == "array": out[k] = ["1"]
        elif ty == "object": out[k] = {"data": {"type": "x"}}
        elif ty == "boolean": out[k] = True
        else: out[k] = "1"
    return out
async def main():
    server.get_client_from_context = lambda: api.AuvikClient(api.AuvikCredentials("u", "k"))
    app = server.create_mcp_server(check_grant=lambda n: True)
    tools = app._tool_manager.list_tools()
    lt = await app.list_tools()
    res = {"list": json.dumps([t.model_dump(mode="json", by_alias=True) for t in lt], sort_keys=True), "calls": {}}
    for t in sorted(tools, key=lambda t: t.name):
        a = args_for(t)
        for sc, f in RESP.items():
            cur["n"] = 0
            cur["resp"] = (lambda f=f: (lambda req: f()))() if sc != "timeout" else (lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("t", request=req)))
            try:
                r = await app.call_tool(t.name, a)
                c = r[0] if isinstance(r, tuple) else r
                txt = "\n".join(x.text for x in c)
            except Exception as e:
                txt = "EXC " + type(e).__name__ + str(e)[:200]
            res["calls"][f"{t.name}|{sc}"] = [cur["n"], txt]
    # hand-written write tools with POST via raw
    for sc, f in RESP.items():
        cur["n"] = 0; cur["resp"] = (lambda f=f: (lambda req: f()))() if sc != "timeout" else (lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("t", request=req)))
        r = await app.call_tool("auvik_raw_request", {"path": "/v1/x", "method": "POST", "body": {"a": 1}})
        c = r[0] if isinstance(r, tuple) else r
        res["calls"][f"RAWPOST|{sc}"] = [cur["n"], "\n".join(x.text for x in c)]
    json.dump(res, open(outp, "w"), indent=1, sort_keys=True)
asyncio.run(main())

'''


def _run(src, out):
    r = subprocess.run([sys.executable, "-I", str(out) + ".py", str(src), str(out)], capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stderr[-2000:]
    return json.load(open(out))


@pytest.fixture(scope="module")
def both(tmp_path_factory):
    d = tmp_path_factory.mktemp("rv")
    try:
        tar = subprocess.run(["git", "-C", REPO, "archive", OLD, "src"], capture_output=True, check=True).stdout
    except Exception:
        pytest.skip("dd9c637 not available")
    old_dir = d / "old"
    old_dir.mkdir()
    tarfile.open(fileobj=io.BytesIO(tar)).extractall(old_dir)
    res = {}
    for name, src in (("old", old_dir / "src"), ("new", REPO + "/src")):
        out = d / f"{name}.json"
        open(str(out) + ".py", "w").write(HARNESS)
        res[name] = _run(src, out)
    # compare only the tools the old commit had; the new ones are covered by their own tests
    old_names = {t["name"] for t in json.loads(res["old"]["list"])}
    new_list = [t for t in json.loads(res["new"]["list"]) if t["name"] in old_names]
    res["new"]["list"] = json.dumps(new_list, sort_keys=True)
    res["new"]["calls"] = {k: v for k, v in res["new"]["calls"].items() if k.split("|")[0] in old_names or k.startswith("RAWPOST")}
    return res


def test_tools_list_byte_identical(both):
    assert both["old"]["list"] == both["new"]["list"]


SCEN = ["big", "small", "last", "204", "429", "500", "404", "html", "empty200", "timeout"]


@pytest.mark.parametrize("sc", SCEN)
def test_every_served_tool_returns_what_head_returned(both, sc):
    o, n = both["old"]["calls"], both["new"]["calls"]
    assert o.keys() == n.keys()
    def norm(v):  # the shared template adds a paging note and words an empty read answer differently
        t = v[1]
        try:
            d = json.loads(t)
        except ValueError:
            return v
        if isinstance(d, dict):
            d.pop("paging", None)
            for row in d.get("data", []) if isinstance(d.get("data"), list) else []:
                a = row.get("attributes") if isinstance(row, dict) else None
                if isinstance(a, dict):
                    for k in ("token", "credentials", "password"):
                        a.pop(k, None)
                    if isinstance(a.get("n"), dict):
                        a.pop("n")
            if isinstance(d.get("data"), list):
                d["data"] = [x for x in d["data"] if not (isinstance(x, dict) and "_truncated" in x)]
            if d.get("empty") is True:
                d = {"ok": True}
        return [v[0], json.dumps(d, sort_keys=True)]

    bad = [k for k in o if k.endswith("|" + sc) and norm(o[k]) != norm(n[k]) and not (k.split("|")[0] in ("RAWPOST", "auvik_alerts_dismiss") and sc == "429")]
    assert not bad, f"{len(bad)} differ, e.g. {bad[0]}: OLD {o[bad[0]][1][-300:]} NEW {n[bad[0]][1][-300:]}"


def test_handwritten_write_429_only_new_wording(both):
    o, n = both["old"]["calls"], both["new"]["calls"]
    e = json.loads(n["RAWPOST|429"][1])["error"]
    assert e["retryable"] is True and "Not carried out" in e["message"]
    k = "auvik_alerts_dismiss|429"
    e = json.loads(n[k][1])["error"]
    assert e["retryable"] is True and "Not carried out" in e["message"] and n[k][0] == 1
    # every other handwritten write outcome is unchanged
    for sc in SCEN:
        for k in ("RAWPOST|" + sc, "auvik_alerts_dismiss|" + sc):
            if sc != "429":
                assert o[k] == n[k], k


# ---- new (unserved) tools ----

def _mcp(handler, grant=lambda n: True, served=ALL):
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


def test_every_class_is_served():
    assert G.SERVED == ("read", "restricted_read", "write", "high_risk")
    from auvik_mcp import server
    s = server.create_mcp_server(check_grant=lambda n: True)
    names = {t.name for t in s._tool_manager.list_tools()}
    assert {o["name"] for o in OPS} <= names


@pytest.mark.asyncio
async def test_all_new_tools_gated_and_no_confirm():
    seen = []
    m = _mcp(lambda r: seen.append(r) or httpx.Response(200, json={}), grant=lambda n: False)
    for o in OPS:
        if o["cls"] == "read":
            continue
        t = [x for x in m._tool_manager.list_tools() if x.name == o["name"]][0]
        assert t.meta["requiresExplicitGrant"] is True
        assert "confirm" not in t.parameters["properties"]
        assert "not yet tested with a live account" in t.description
        args = {p["py"]: (p["enum"][0] if p.get("enum") else "1") for p in o["params"] if p["req"]}
        assert "unauthorized" in await call(m, o["name"], args)
    assert not seen


@pytest.mark.asyncio
@pytest.mark.parametrize("sc", ["html", "text200", "bad-json", "empty", "null", 301, 302, 307, 308, 500, 502, 503, 504, 408, "timeout", "readerror", "proto"])
async def test_dismiss_unknown_outcome_once(sc):
    seen = []

    def h(r):
        seen.append(r)
        if sc == "html":
            return httpx.Response(200, text="<html>login</html>", headers={"content-type": "text/html"})
        if sc == "text200":
            return httpx.Response(200, text="OK")
        if sc == "bad-json":
            return httpx.Response(200, text="{oops", headers={"content-type": "application/json"})
        if sc == "empty":
            return httpx.Response(200)
        if sc == "null":
            return httpx.Response(200, content=b"null")
        if sc == "timeout":
            raise httpx.ReadTimeout("x", request=r)
        if sc == "readerror":
            raise httpx.ReadError("x", request=r)
        if sc == "proto":
            raise httpx.RemoteProtocolError("x", request=r)
        if isinstance(sc, int) and sc < 400:
            return httpx.Response(sc, headers={"Location": "https://evil.example/"})
        return httpx.Response(sc, json={"message": "m"})

    e = json.loads(await call(_mcp(h), DISMISS, {"id": "1"}))["error"]
    assert len(seen) == 1
    assert e["retryable"] is False
    assert "may already have been carried out" in e["message"] and "do not run it again" in e["message"]


@pytest.mark.asyncio
async def test_dismiss_success_forms():
    out = await call(_mcp(lambda r: httpx.Response(204)), DISMISS, {"id": "1"})
    assert "error" not in json.loads(out)
    out = await call(_mcp(lambda r: httpx.Response(200, json={"data": {"id": "1"}})), DISMISS, {"id": "1"})
    assert "error" not in json.loads(out)


@pytest.mark.asyncio
async def test_dismiss_429_retryable_single_request_even_with_json_html_or_empty_body():
    for resp in (httpx.Response(429, json={"errors": [{"detail": "x"}]}, headers={"Retry-After": "1"}),
                 httpx.Response(429, text="<html>slow</html>"), httpx.Response(429)):
        seen = []
        m = _mcp(lambda r, resp=resp: seen.append(r) or resp)
        e = json.loads(await call(m, DISMISS, {"id": "1"}))["error"]
        assert len(seen) == 1 and e["retryable"] is True and e["code"] == "rate_limited"
        assert "Not carried out" in e["message"] and "may already" not in e["message"]


@pytest.mark.asyncio
async def test_dismiss_4xx_shows_vendor_reason_not_retryable():
    for st in (400, 403, 404, 409, 422):
        e = json.loads(await call(_mcp(lambda r, st=st: httpx.Response(st, json={"errors": [{"detail": "REASONXYZ"}]})), DISMISS, {"id": "1"}))["error"]
        assert "REASONXYZ" in e["message"] and e["retryable"] is False and "may already" not in e["message"]


@pytest.mark.asyncio
async def test_dismiss_uses_post_one_request_path_and_no_body_flags():
    seen = []
    out = await call(_mcp(lambda r: seen.append(r) or httpx.Response(204)), DISMISS, {"id": "a/b?x"})
    assert len(seen) <= 1, out  # either refused locally or one request with the id encoded
    for r in seen:
        assert r.method == "POST" and r.url.query == b"" and r.url.path.count("/") == 4
    seen.clear()
    await call(_mcp(lambda r: seen.append(r) or httpx.Response(204)), DISMISS, {"id": "123"})
    assert len(seen) == 1 and seen[0].method == "POST" and seen[0].url.path == "/v1/alert/dismiss/123"


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args", [("auvik_read_multiple_configurations", {}), ("auvik_read_single_configuration", {"id": "1"})])
async def test_config_text_withheld_in_all_shapes(name, args):
    secret = "ENABLE SECRET 5 $1$SNMPSECRET"
    rows = [{"id": str(i), "type": "deviceConfiguration",
             "attributes": {"backupTime": "t", "Configuration": secret, "nested": {"configuration": secret, "x": [{"configuration": secret}]}}}
            for i in range(80)]
    body = {"data": rows if name.endswith("configurations") else rows[0], "included": [{"attributes": {"configuration": secret}}],
            "meta": {"configuration": secret}}
    out = await call(_mcp(lambda r: httpx.Response(200, json=body)), name, args)
    assert "SNMPSECRET" not in out
    out = await call(_mcp(lambda r: httpx.Response(200, json={"data": rows[:2]})), name, args)
    assert "SNMPSECRET" not in out


@pytest.mark.asyncio
async def test_config_filters_cannot_carry_text():
    names = {p["py"] for o in OPS if o["name"] == "auvik_read_multiple_configurations" for p in o["params"]}
    assert not [n for n in names if "config" in n or "text" in n or "contains" in n or n in ("fields", "sort", "include")]


@pytest.mark.asyncio
async def test_restricted_tools_never_return_dropped_keys_with_error_bodies():
    # an error answer from a restricted read must not echo the dropped text either
    out = await call(_mcp(lambda r: httpx.Response(400, json={"errors": [{"detail": "x"}], "configuration": "LEAKME"})),
                     "auvik_read_single_configuration", {"id": "1"})
    assert "LEAKME" not in out
