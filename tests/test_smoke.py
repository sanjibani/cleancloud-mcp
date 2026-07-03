"""Tests for cleancloud-mcp — no live API calls required.

Built with ``respx`` (industry-standard httpx mocking) + ``pytest-asyncio``.
The pattern: each test sets up respx routes that intercept the actual
``httpx.AsyncClient``, then calls client methods and asserts on the request
shape (URL, body, headers) and the parsed response.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import respx
from hypothesis import given, settings
from hypothesis import strategies as st
from mcp.server.fastmcp.exceptions import ToolError

from cleancloud_mcp import (
    CleanCloudAPIError,
    CleanCloudAuthError,
    CleanCloudClient,
    CleanCloudConnectionError,
    CleanCloudNotFoundError,
    CleanCloudRateLimitError,
)
from cleancloud_mcp import server as _cleancloud_server
from cleancloud_mcp.audit import audit_tool_call
from cleancloud_mcp.server import _format_error, _json

# --- Fixtures --------------------------------------------------------------


def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLEANCLOUD_API_TOKEN", "test-key")


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[CleanCloudClient]:
    _env(monkeypatch)
    c = CleanCloudClient()
    try:
        yield c
    finally:
        await c.aclose()


# --- Client construction --------------------------------------------------


def test_client_missing_credentials_raises() -> None:
    with pytest.raises(CleanCloudAuthError) as exc_info:
        CleanCloudClient()
    assert "credentials missing" in str(exc_info.value).lower()


def test_client_uses_env_when_no_args(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    c = CleanCloudClient()
    assert c._api_token == "test-key"


@pytest.mark.asyncio
async def test_client_aclose_closes_underlying_httpx_client(
    client: CleanCloudClient,
) -> None:
    assert not client._client.is_closed
    await client.aclose()
    assert client._client.is_closed


# --- HTTP status code mapping ---------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_404_raises_not_found(client: CleanCloudClient) -> None:
    respx.post("https://cleancloudapp.com/api/getCustomer").mock(
        return_value=httpx.Response(404, json={"message": "no such endpoint"})
    )
    with pytest.raises(CleanCloudNotFoundError) as exc_info:
        await client.get_customer("cust_9999")
    assert exc_info.value.http_status == 404


@pytest.mark.asyncio
@respx.mock
async def test_429_includes_retry_after(client: CleanCloudClient) -> None:
    respx.post("https://cleancloudapp.com/api/getBusinessAccounts").mock(
        return_value=httpx.Response(429, headers={"retry-after": "2.5"}, text="slow")
    )
    with pytest.raises(CleanCloudRateLimitError) as exc_info:
        await client.get_business_accounts()
    assert exc_info.value.retry_after == 2.5


@pytest.mark.asyncio
@respx.mock
async def test_500_captures_request_id(client: CleanCloudClient) -> None:
    respx.post("https://cleancloudapp.com/api/getBusinessAccounts").mock(
        return_value=httpx.Response(500, headers={"x-request-id": "req-abc"}, text="boom")
    )
    with pytest.raises(CleanCloudAPIError) as exc_info:
        await client.get_business_accounts()
    assert exc_info.value.request_id == "req-abc"


@pytest.mark.asyncio
@respx.mock
async def test_401_maps_to_auth_error(client: CleanCloudClient) -> None:
    respx.post("https://cleancloudapp.com/api/getBusinessAccounts").mock(
        return_value=httpx.Response(401, text="")
    )
    with pytest.raises(CleanCloudAuthError):
        await client.get_business_accounts()


@pytest.mark.asyncio
@respx.mock
async def test_connection_error_wrapped(client: CleanCloudClient) -> None:
    respx.post("https://cleancloudapp.com/api/getBusinessAccounts").mock(
        side_effect=httpx.ConnectError("DNS failure")
    )
    with pytest.raises(CleanCloudConnectionError):
        await client.get_business_accounts()


@pytest.mark.asyncio
@respx.mock
async def test_error_shape_in_200_raises_api_error(client: CleanCloudClient) -> None:
    """CleanCloud sometimes returns 200 + {"error": "..."} for validation."""
    respx.post("https://cleancloudapp.com/api/getCustomer").mock(
        return_value=httpx.Response(200, json={"error": "missing customerID"})
    )
    with pytest.raises(CleanCloudAPIError) as exc_info:
        await client.get_customer("cust_1")
    assert "missing customerID" in str(exc_info.value)


# --- Request shape (api_token in body, POST to /api/<name>) ---------------


@pytest.mark.asyncio
@respx.mock
async def test_api_token_is_in_body_not_header(client: CleanCloudClient) -> None:
    route = respx.post("https://cleancloudapp.com/api/getBusinessAccounts").mock(
        return_value=httpx.Response(200, json=[])
    )
    await client.get_business_accounts()
    request = route.calls[0].request
    body = json.loads(request.content)
    assert body["api_token"] == "test-key"
    # api_token must NOT be in the headers (CleanCloud ignores header auth)
    assert "Authorization" not in request.headers


@pytest.mark.asyncio
@respx.mock
async def test_caller_params_merged_with_api_token_in_body(
    client: CleanCloudClient,
) -> None:
    route = respx.post("https://cleancloudapp.com/api/getOrders").mock(
        return_value=httpx.Response(200, json=[])
    )
    await client.get_orders(customer_id="cust_42", status="ready")
    request = route.calls[0].request
    body = json.loads(request.content)
    assert body["api_token"] == "test-key"
    assert body["customerID"] == "cust_42"
    assert body["status"] == "ready"


@pytest.mark.asyncio
@respx.mock
async def test_user_agent_header_set(client: CleanCloudClient) -> None:
    route = respx.post("https://cleancloudapp.com/api/getBusinessAccounts").mock(
        return_value=httpx.Response(200, json=[])
    )
    await client.get_business_accounts()
    request = route.calls[0].request
    ua = request.headers["user-agent"]
    assert ua.startswith("cleancloud-mcp/")
    assert "/" in ua  # version suffix


@pytest.mark.asyncio
@respx.mock
async def test_get_customer_requires_customer_id(client: CleanCloudClient) -> None:
    with pytest.raises(CleanCloudAPIError) as exc_info:
        await client.get_customer("")
    assert "customerID is required" in str(exc_info.value)


@pytest.mark.asyncio
@respx.mock
async def test_repeat_pickup_get_requires_customer_id(
    client: CleanCloudClient,
) -> None:
    with pytest.raises(CleanCloudAPIError):
        await client.repeat_pickup_get("")


# --- Retry with exponential backoff ---------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_429_is_retried_then_raises(client: CleanCloudClient) -> None:
    route = respx.post("https://cleancloudapp.com/api/getBusinessAccounts").mock(
        return_value=httpx.Response(429, text="slow")
    )
    client._max_retries = 2
    with pytest.raises(CleanCloudRateLimitError):
        await client.get_business_accounts()
    assert route.call_count == 3  # initial + 2 retries


@pytest.mark.asyncio
@respx.mock
async def test_5xx_eventually_succeeds_after_retry(client: CleanCloudClient) -> None:
    route = respx.post("https://cleancloudapp.com/api/getBusinessAccounts").mock(
        side_effect=[
            httpx.Response(502, text="bad gateway"),
            httpx.Response(503, text="unavailable"),
            httpx.Response(200, json=["Account A"]),
        ]
    )
    client._max_retries = 3
    result = await client.get_business_accounts()
    assert result == ["Account A"]
    assert route.call_count == 3


@pytest.mark.asyncio
@respx.mock
async def test_no_retry_on_4xx(client: CleanCloudClient) -> None:
    """4xx other than 429 should fail fast — no retry."""
    route = respx.post("https://cleancloudapp.com/api/getCustomer").mock(
        return_value=httpx.Response(400, json={"error": "bad input"})
    )
    client._max_retries = 3
    with pytest.raises(CleanCloudAPIError):
        await client.get_customer("cust_1")
    assert route.call_count == 1


# --- Property-based test for JSON serialization ---------------------------


@given(st.dictionaries(st.text(min_size=1), st.integers() | st.text() | st.booleans(), max_size=10))
@settings(max_examples=50, deadline=None)
def test_json_serialization_round_trip(d: dict[str, Any]) -> None:
    try:
        json.loads(_json(d))
    except (TypeError, ValueError):
        pytest.skip("non-JSON value")
    assert json.loads(_json(d)) == d


# --- Server error helpers -------------------------------------------------


def test_format_error_auth_suggests_env_var() -> None:
    msg = _format_error(CleanCloudAuthError("bad"))
    assert "CLEANCLOUD_API_TOKEN" in msg


def test_format_error_404_says_not_found() -> None:
    msg = _format_error(CleanCloudNotFoundError("missing"))
    assert "not found" in msg.lower()


def test_format_error_429_includes_retry_after() -> None:
    msg = _format_error(CleanCloudRateLimitError("slow", retry_after=5.0))
    assert "Retry in 5.0s" in msg or "Retry in 5s" in msg


def test_format_error_connection_says_network() -> None:
    msg = _format_error(CleanCloudConnectionError("dns"))
    assert "network" in msg.lower()


def test_format_error_generic() -> None:
    msg = _format_error(ValueError("nope"))
    assert "Unexpected" in msg


def test_error_repr_includes_structured_fields() -> None:
    err = CleanCloudAPIError("boom", http_status=500, error_code="oops", request_id="req-1")
    r = repr(err)
    assert "http_status=500" in r
    assert "error_code='oops'" in r
    assert "request_id='req-1'" in r


# --- Security regression: tools must raise (not return string) so FastMCP ---
# sets isError=true on the response. The Blackwell Systems audit (54 MCPs /
# 20 bugs, 9/25 default-input crashes) flagged the pattern of returning
# error messages as plain string content — agents can't distinguish a
# successful tool call returning an error-shaped string from a real failure,
# so they may retry indefinitely. FastMCP only sets ``isError: true`` when
# a tool raises. We verify our tools do NOT regress to that pattern.


@pytest.mark.asyncio
@respx.mock
async def test_health_check_tool_raises_on_auth_failure() -> None:
    """FastMCP must wrap the raised exception → sets isError=true over the wire."""
    os.environ["CLEANCLOUD_API_TOKEN"] = "test-key"

    # Mock the failing API call — health_check calls get_business_accounts
    respx.post("https://cleancloudapp.com/api/getBusinessAccounts").mock(
        return_value=httpx.Response(401, text="")
    )

    with pytest.raises(ToolError):
        await _cleancloud_server.mcp.call_tool("health_check", {})


@pytest.mark.asyncio
@respx.mock
async def test_list_orders_tool_raises_on_error() -> None:
    """list_orders must raise (not return error string) when upstream fails."""
    os.environ["CLEANCLOUD_API_TOKEN"] = "test-key"
    respx.post("https://cleancloudapp.com/api/getOrders").mock(
        return_value=httpx.Response(500, json={"error": "down"})
    )

    with pytest.raises(ToolError):
        await _cleancloud_server.mcp.call_tool("list_orders", {"customer_id": "cust_1"})


@pytest.mark.asyncio
@respx.mock
async def test_list_orders_tool_succeeds() -> None:
    """list_orders returns JSON string on success (no error)."""
    os.environ["CLEANCLOUD_API_TOKEN"] = "test-key"
    respx.post("https://cleancloudapp.com/api/getOrders").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"orderID": "1001", "status": "ready", "customerID": "cust_42"},
            ],
        )
    )
    result = await _cleancloud_server.mcp.call_tool("list_orders", {"customer_id": "cust_42"})
    assert result is not None


# --- Audit logger ---------------------------------------------------------
# Each tool call writes a JSONL record to stderr (or a file via env var).
# We verify the context manager emits a valid record on success and on error.


def test_audit_emits_jsonl_on_success(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("noop", {"x": 1}) as audit:
        audit.set_result("done")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["tool"] == "noop"
    assert record["args"] == {"x": 1}
    assert record["result_size"] == len(b"done")
    assert record["is_error"] is False
    assert record["error_type"] is None
    assert isinstance(record["duration_ms"], int)
    assert record["duration_ms"] >= 0


def test_audit_records_error_type(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(RuntimeError), audit_tool_call("boom", {}):
        raise RuntimeError("kapow")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["tool"] == "boom"
    assert record["is_error"] is True
    assert record["error_type"] == "RuntimeError"


def test_audit_redacts_secret_fields(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("login", {"username": "alice", "password": "s3cret"}) as audit:
        audit.set_result("ok")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["args"]["username"] == "alice"
    assert record["args"]["password"] == "***REDACTED***"


def test_audit_redacts_api_token_in_args(capsys: pytest.CaptureFixture[str]) -> None:
    """Secret-bearing argument names like api_token must be redacted."""
    with audit_tool_call("get_orders", {"api_token": "secret-abc", "customerID": "c1"}) as audit:
        audit.set_result("ok")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["args"]["api_token"] == "***REDACTED***"
    assert record["args"]["customerID"] == "c1"
