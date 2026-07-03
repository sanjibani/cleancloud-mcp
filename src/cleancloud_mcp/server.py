"""cleancloud_mcp MCP server.

Exposes Cleancloud's API as MCP tools so Claude / Cursor / any MCP client
can read and write resources.

Quick start:
    pip install -e .
    export CLEANCLOUD_API_KEY=...
    cleancloud_mcp
"""
from __future__ import annotations

import json
import sys
from typing import Any

import structlog
from mcp.server.fastmcp import FastMCP

from .client import CleancloudClient
from .exceptions import (
    CleancloudAPIError,
    CleancloudAuthError,
    CleancloudConnectionError,
    CleancloudError,
    CleancloudNotFoundError,
    CleancloudRateLimitError,
)

log = structlog.get_logger(__name__)


def _format_error(e: Exception) -> str:
    """Render any Cleancloud error as a human-readable MCP tool response."""
    if isinstance(e, CleancloudAuthError):
        return (
            "Authentication failed against Cleancloud. "
            f"Check CLEANCLOUD_API_KEY. Details: {e}"
        )
    if isinstance(e, CleancloudNotFoundError):
        return f"Resource not found: {e}"
    if isinstance(e, CleancloudRateLimitError):
        wait = f" Retry in {e.retry_after}s." if e.retry_after else ""
        return f"Cleancloud rate limit hit.{wait} Slow down."
    if isinstance(e, CleancloudConnectionError):
        return f"Network failure talking to Cleancloud: {e}"
    if isinstance(e, CleancloudAPIError):
        request_id = f" (request_id: {e.request_id})" if e.request_id else ""
        return f"Cleancloud API error (HTTP {e.http_status}){request_id}: {e}"
    if isinstance(e, CleancloudError):
        return f"Cleancloud error: {e}"
    return f"Unexpected error: {e!r}"


def _json(data: Any) -> str:
    return json.dumps(data, indent=2, default=str, ensure_ascii=False)


mcp = FastMCP(
    "cleancloud_mcp",
    instructions=(
        "Tools for Cleancloud — <one-line description>. "
        "Read and create <resources>. "
        "<Auth description>."
    ),
)


def _client() -> CleancloudClient:
    return CleancloudClient()


# --- Diagnostic ------------------------------------------------------------


@mcp.tool()
async def health_check() -> str:
    """Verify credentials work. If this fails, all other tools will too."""
    try:
        # Call the simplest list/read endpoint — replace with your own.
        await _client()._request("GET", "/")
        return _json({"status": "ok"})
    except CleancloudError:
        # Re-raise so FastMCP sets isError=true on the wire response.
        # Returning the error string (OLD pattern) makes the agent
        # retry indefinitely because it can't tell the tool failed.
        raise


# --- Tool stubs (replace with your real endpoints) -------------------------
#
# Tool pattern (see server.py in practicepanther-mcp for ~25 worked examples):
_TOOL_PATTERN = """
@mcp.tool()
async def list_<resources>(...) -> str:
    \"\"\"<one-line>. <when to use>. <example>.\"\"\"
    try:
        return _json(await _client().list_<resources>(...))
    except CleancloudError as e:
        return _format_error(e)
"""
# Remove the example above; it's documentation for you, not a tool to register.
del _TOOL_PATTERN
#


def main() -> None:
    try:
        mcp.run()
    except CleancloudAuthError as e:
        log.error("server.auth_failed_on_start", error=str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
