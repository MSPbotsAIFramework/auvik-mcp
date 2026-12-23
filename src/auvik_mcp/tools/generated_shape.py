"""Paging text for generated Auvik list tools: how to fetch the next page, and what to do when a page is cut."""
import json
from typing import Any

from .._jsonapi import next_cursor
from . import generated as G


def shape(op: dict, kw: dict, data: Any) -> str | None:
    if op["method"] != "GET" or not isinstance(data, dict):
        return None
    pages = any(p["py"] == "page_first" for p in op["params"])
    cursor = next_cursor(data)
    rows = data.get("data")
    out = json.loads(G.render(data, frozenset(p["py"] for p in op["params"]), strict=not (G.DROP_STRICT_ONLY and op["cls"] == "read")))
    cut = (out.get("truncated") is True and "partial" in out) or (isinstance(rows, list) and len(rows) > G.MAX_ITEMS)
    notes = []
    if cut and pages:
        notes.append("This page was cut to fit. Repeat the same call with a smaller page_first (for example 25)"
                     + (", keeping the same page_after," if kw.get("page_after") else "") + " to see every row.")
    elif cut:
        notes.append("This answer was cut to fit. Narrow it with the filters.")
    if cursor:
        notes.append(f"More rows exist. For the next page repeat the same call with page_after={cursor}.")
    if notes:
        out["paging"] = " ".join(notes)
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))
