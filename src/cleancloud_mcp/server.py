"""cleancloud-mcp MCP server.

Exposes CleanCloud's public POS API as MCP tools so Claude / Cursor /
any MCP client can read order, customer, invoice, payment and pickup-slot
data from any laundromat, dry cleaner or alterations shop running on
CleanCloud.

Quick start:
    pip install -e .
    export CLEANCLOUD_API_TOKEN=...
    cleancloud_mcp
"""

from __future__ import annotations

import json
import sys
from typing import Any

import structlog
from mcp.server.fastmcp import FastMCP

from .audit import audit_tool_call
from .client import CleanCloudClient
from .exceptions import (
    CleanCloudAPIError,
    CleanCloudAuthError,
    CleanCloudConnectionError,
    CleanCloudError,
    CleanCloudNotFoundError,
    CleanCloudRateLimitError,
)

log = structlog.get_logger(__name__)


def _format_error(e: Exception) -> str:
    """Render any CleanCloud error as a human-readable MCP tool response."""
    if isinstance(e, CleanCloudAuthError):
        return (
            "Authentication failed against CleanCloud. "
            "Check CLEANCLOUD_API_TOKEN (Admin > Pickup and Delivery > API "
            f"in your CleanCloud dashboard). Details: {e}"
        )
    if isinstance(e, CleanCloudNotFoundError):
        return f"Resource not found: {e}"
    if isinstance(e, CleanCloudRateLimitError):
        wait = f" Retry in {e.retry_after}s." if e.retry_after else ""
        return f"CleanCloud rate limit hit.{wait} Slow down."
    if isinstance(e, CleanCloudConnectionError):
        return f"Network failure talking to CleanCloud: {e}"
    if isinstance(e, CleanCloudAPIError):
        request_id = f" (request_id: {e.request_id})" if e.request_id else ""
        return f"CleanCloud API error (HTTP {e.http_status}){request_id}: {e}"
    if isinstance(e, CleanCloudError):
        return f"CleanCloud error: {e}"
    return f"Unexpected error: {e!r}"


def _json(data: Any) -> str:
    return json.dumps(data, indent=2, default=str, ensure_ascii=False)


mcp = FastMCP(
    "cleancloud-mcp",
    instructions=(
        "Tools for CleanCloud — the all-in-one POS and operations "
        "platform for laundromats, dry cleaners, shoe-repair and "
        "alterations businesses (2,500+ shops in 90+ countries). "
        "Read orders, customers, invoices, payments, business accounts, "
        "and pickup/delivery availability from any CleanCloud account. "
        "Auth: a single CLEANCLOUD_API_TOKEN from Admin > Pickup and "
        "Delivery > API in the CleanCloud dashboard. All endpoints POST "
        "to https://cleancloudapp.com/api/<name> with the api_token in "
        "the JSON body. Read-side only by default — no write operations "
        "are exposed here."
    ),
)


def _client() -> CleanCloudClient:
    return CleanCloudClient()


# --- Diagnostic ------------------------------------------------------------


@mcp.tool()
async def health_check() -> str:
    """Verify the CleanCloud API token is valid.

    Run this first if any other tool fails with an auth error. A
    successful response means your CLEANCLOUD_API_TOKEN is recognized
    by the upstream API; an auth failure means the token is missing,
    revoked, or the account does not have API access enabled.
    """
    with audit_tool_call("health_check", {}) as audit:
        try:
            # getBusinessAccounts is the lightest read endpoint and
            # works on every CleanCloud account with API access.
            data = await _client().get_business_accounts()
            out: Any = {
                "status": "ok",
                "business_account_count": len(data) if isinstance(data, list) else None,
            }
            audit.set_result(out)
            return _json(out)
        except CleanCloudError:
            # Re-raise so FastMCP sets isError=true on the wire response.
            # Returning the error string (OLD pattern) makes the agent
            # retry indefinitely because it can't tell the tool failed.
            raise


# --- Orders ---------------------------------------------------------------


@mcp.tool()
async def list_orders(
    customer_id: str | None = None,
    status: str | None = None,
    since: str | None = None,
    store_id: str | None = None,
) -> str:
    """List orders from CleanCloud, optionally filtered.

    Use when: "show me all of Sarah's orders this month" or "what orders
    are still in progress at store 3?".

    Args:
        customer_id: Filter to a specific CleanCloud customer ID.
        status: Order status filter (e.g. "ready", "in-progress",
            "completed").
        since: ISO date "YYYY-MM-DD" or "YYYY-MM-DD HH:MM:SS" — only
            orders since this timestamp are returned.
        store_id: Restrict to a specific store (multi-store accounts).

    Example: customer_id="cust_12345", status="ready", since="2026-06-01".
    """
    args = {
        "customer_id": customer_id,
        "status": status,
        "since": since,
        "store_id": store_id,
    }
    with audit_tool_call("list_orders", args) as audit:
        try:
            data = await _client().get_orders(
                customer_id=customer_id,
                status=status,
                since=since,
                store_id=store_id,
            )
            audit.set_result(data)
            return _json(data)
        except CleanCloudError:
            raise


@mcp.tool()
async def get_order_summary(
    customer_id: str | None = None,
    store_id: str | None = None,
    since: str | None = None,
) -> str:
    """Aggregate order count + total for a customer/store/date range.

    Use when: "how many orders has this customer placed this month?"
    or "what's the weekly revenue at store 3?" — without pulling every
    individual order.

    Args:
        customer_id: Filter to a specific customer.
        store_id: Restrict to a specific store.
        since: ISO date filter ("YYYY-MM-DD" or "YYYY-MM-DD HH:MM:SS").
    """
    args = {"customer_id": customer_id, "store_id": store_id, "since": since}
    with audit_tool_call("get_order_summary", args) as audit:
        try:
            data = await _client().get_order_summary(
                customer_id=customer_id, store_id=store_id, since=since
            )
            audit.set_result(data)
            return _json(data)
        except CleanCloudError:
            raise


# --- Invoices + Payments --------------------------------------------------


@mcp.tool()
async def list_invoices(
    customer_id: str | None = None,
    since: str | None = None,
    store_id: str | None = None,
) -> str:
    """List invoices (paid + unpaid) from CleanCloud.

    Use when: "what does customer 12345 owe us?" or "show unpaid invoices
    older than 30 days".

    Args:
        customer_id: Filter to a specific customer.
        since: ISO date filter — only invoices since this timestamp.
        store_id: Restrict to a specific store.
    """
    args = {"customer_id": customer_id, "since": since, "store_id": store_id}
    with audit_tool_call("list_invoices", args) as audit:
        try:
            data = await _client().get_invoices(
                customer_id=customer_id, since=since, store_id=store_id
            )
            audit.set_result(data)
            return _json(data)
        except CleanCloudError:
            raise


@mcp.tool()
async def list_payments(
    customer_id: str | None = None,
    since: str | None = None,
    store_id: str | None = None,
) -> str:
    """List payments (settled transactions) from CleanCloud.

    Use when: "what has customer 12345 paid so far this month?" or
    "pull last week's cash deposits for store 3 reconciliation".

    Args:
        customer_id: Filter to a specific customer.
        since: ISO date filter — only payments since this timestamp.
        store_id: Restrict to a specific store.
    """
    args = {"customer_id": customer_id, "since": since, "store_id": store_id}
    with audit_tool_call("list_payments", args) as audit:
        try:
            data = await _client().get_payments(
                customer_id=customer_id, since=since, store_id=store_id
            )
            audit.set_result(data)
            return _json(data)
        except CleanCloudError:
            raise


# --- Customers ------------------------------------------------------------


@mcp.tool()
async def get_customer(customer_id: str) -> str:
    """Look up a single customer by their CleanCloud customer ID.

    Returns the customer record with preferences (starch level, detergent
    type/scent, shirt presentation, fabric softener, wash temperatures,
    birthday, address) and contact details.

    Args:
        customer_id: The CleanCloud customer ID (the value returned as
            "customerID" in other endpoints).

    Example: customer_id="cust_12345".
    """
    args = {"customer_id": customer_id}
    with audit_tool_call("get_customer", args) as audit:
        try:
            data = await _client().get_customer(customer_id)
            audit.set_result(data)
            return _json(data)
        except CleanCloudError:
            raise


@mcp.tool()
async def get_business_accounts() -> str:
    """List B2B business accounts (corporate clients with net terms).

    Use when: "what corporate accounts do we have?" — maps the business
    ID returned by getCustomer to its readable name.
    """
    with audit_tool_call("get_business_accounts", {}) as audit:
        try:
            data = await _client().get_business_accounts()
            audit.set_result(data)
            return _json(data)
        except CleanCloudError:
            raise


@mcp.tool()
async def list_repeat_pickups(customer_id: str) -> str:
    """List a customer's standing repeat pickups (weekly wash-and-fold).

    Use when: "what recurring pickups does customer 12345 have?".

    Args:
        customer_id: The CleanCloud customer ID.
    """
    args = {"customer_id": customer_id}
    with audit_tool_call("list_repeat_pickups", args) as audit:
        try:
            data = await _client().repeat_pickup_get(customer_id)
            audit.set_result(data)
            return _json(data)
        except CleanCloudError:
            raise


# --- Pickup / delivery availability --------------------------------------


@mcp.tool()
async def get_pickup_availability(
    store_id: str | None = None,
    days: int | None = None,
) -> str:
    """Available pickup/delivery dates and time slots from CleanCloud.

    Use when: "what slots are open tomorrow for store 3?" or "give me the
    next 7 days of pickup availability".

    Args:
        store_id: Restrict to a specific store (multi-store accounts).
        days: How many days ahead to fetch (defaults to CleanCloud's
            server-side default).
    """
    args = {"store_id": store_id, "days": days}
    with audit_tool_call("get_pickup_availability", args) as audit:
        try:
            data = await _client().dates_get(store_id=store_id, days=days)
            audit.set_result(data)
            return _json(data)
        except CleanCloudError:
            raise


def main() -> None:
    try:
        mcp.run()
    except CleanCloudAuthError as e:
        log.error("server.auth_failed_on_start", error=str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
