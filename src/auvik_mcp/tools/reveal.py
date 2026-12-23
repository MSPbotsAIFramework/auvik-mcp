"""The one tool that returns device configuration text, which holds passwords and keys in plain text."""

from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from ..api_client import AuvikClient
from .._json import dump_json_capped
from . import explicit
from ._common import ClientFactory, error_envelope, path_id, run_tool

NAME = "auvik_reveal_configuration_text"
MAX_TEXT = 60_000
DESCRIPTION = (
    "Returns a password / secret in plain text: the full configuration text of one device backup, which can hold local "
    "user password hashes, reversible passwords, SNMP communities and v3 keys, RADIUS/TACACS+ and VPN pre-shared keys, "
    "routing keys, Wi-Fi keys and private keys. Read-only. Use auvik_read_multiple_configurations to find the "
    "configuration ID. Only run it when asked for the configuration text; never copy it into other tools or notes. "
    "(GET /v1/inventory/configuration/{id}) [sensitive data] [not yet tested with a live account]"
)


def _text(doc: Any) -> tuple[str | None, dict]:
    data = doc.get("data") if isinstance(doc, dict) else None
    attrs = data.get("attributes") if isinstance(data, dict) else None
    attrs = attrs if isinstance(attrs, dict) else {}
    text = next((v for k, v in attrs.items() if k.lower() == "configuration"), None)
    meta = {"id": data.get("id") if isinstance(data, dict) else None}
    for k in ("backupTime", "isRunning"):
        if k in attrs:
            meta[k] = attrs[k]
    return (text if isinstance(text, str) else None), meta


def register(mcp: FastMCP, client_factory: ClientFactory, check_grant=None) -> None:
    if check_grant is None:
        return

    async def auvik_reveal_configuration_text(
        id: Annotated[str, Field(description="Configuration backup ID.")],
        tenants: Annotated[str | None, Field(description="Tenant ID the backup belongs to.")] = None,
    ) -> str:
        if check_grant(NAME) is not True:
            return error_envelope("unauthorized", "Explicit grant required", False)

        async def action(client: AuvikClient) -> str:
            if id.strip() in ("", ".", "..") or "/" in id:
                raise ValueError("id must be a single configuration ID")
            params = {"tenants": tenants} if tenants else None
            doc = await client.get(f"/v1/inventory/configuration/{path_id(id)}", params)
            text, meta = _text(doc)
            if text is None:
                return dump_json_capped({**meta, "configuration": None, "note": "This backup has no configuration text."})
            out = {**meta, "configuration": text[:MAX_TEXT]}
            if len(text) > MAX_TEXT:
                out["truncated"] = f"Only the first {MAX_TEXT} of {len(text)} characters are returned."
            return dump_json_capped(out, max_chars=MAX_TEXT + 2_000)

        return await run_tool(NAME, client_factory, action)

    mcp.add_tool(
        auvik_reveal_configuration_text,
        name=NAME,
        description=DESCRIPTION,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True),
        meta={"category": "generated", "tags": ["generated", "restricted_read"], "requiresExplicitGrant": True},
    )
    explicit.install(mcp, [NAME])
