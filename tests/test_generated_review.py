# Copyright 2026 MSPbots.ai
# SPDX-License-Identifier: Apache-2.0
"""What the review of the generated reads decided: how many are served, which response keys never leave, what is marked untested."""
import json

from auvik_mcp.tools import explicit, generated
from auvik_mcp.tools.generated_ops import OPS

READS = [op for op in OPS if op["cls"] == "read"]


def test_number_of_served_reads():
    assert len(READS) == 33


def test_dropped_keys_never_leave_at_any_depth(monkeypatch):
    monkeypatch.setattr(generated, "DROP_FIELDS", generated.DROP_FIELDS | {"weblink"})
    for key in sorted(generated.DROP_FIELDS):
        for name in (key, key.upper()):
            out = generated.render({"rows": [{"id": 1, name: "SECRET", "in": {name: {"x": "SECRET"}}}], name: "SECRET"}, frozenset(), True)
            assert json.loads(out) == {"rows": [{"id": 1}]}


def test_untested_tools_say_so():
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("t")
    generated.register(mcp, lambda: None, check_grant=explicit.opened)
    tools = mcp._tool_manager.list_tools()
    assert len(tools) == len(OPS)
    assert all(("not yet tested with a live account" in t.description) is generated.UNTESTED for t in tools)
