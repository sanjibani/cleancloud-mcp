"""Async HTTP client for CleanCloud.

Built on industry-leading patterns (encode/httpx, stripe-python, authlib,
boto3):

- **Shared ``httpx.AsyncClient``** with connection pooling and transport-level
  retries for transient network failures.
- **Typed exception hierarchy** with structured fields (``error_code``,
  ``request_id``, ``retry_after``). See ``exceptions.py``.
- **Application-level retry** with exponential backoff + full jitter on 429
  and 5xx responses, honoring the ``Retry-After`` header.

CleanCloud API specifics:
- All endpoints are ``POST https://cleancloudapp.com/api/<name>`` with the
  ``api_token`` and parameters in the JSON body (NOT headers, NOT query).
- Response is always JSON. A non-2xx HTTP status indicates an auth or
  server error; success but empty result (``{}``) indicates no matches.
- Public endpoint catalog: ``addOrder``, ``loginCustomer``, ``getOrderSummary``,
  ``getInvoices``, ``getOrders``, ``getPayments``, ``getBusinessAccounts``,
  ``dates-get``, ``repeat-pickup-get``, ``repeat-pickup-delete``. See
  https://cleancloudapp.com/api for the full list.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import time
from typing import Any
from urllib.parse import urlencode

import httpx
import structlog

from . import __version__
from .exceptions import (
    CleanCloudAPIError,
    CleanCloudAuthError,
    CleanCloudConnectionError,
    CleanCloudError,
    CleanCloudNotFoundError,
    CleanCloudRateLimitError,
)

log = structlog.get_logger(__name__)


# --- Configuration constants -----------------------------------------------

DEFAULT_BASE_URL = "https://cleancloudapp.com"
DEFAULT_TIMEOUT = 30.0
API_PATH_PREFIX = "/api"

# Connection pool sizing — httpx best practice
DEFAULT_MAX_CONNECTIONS = 100
DEFAULT_MAX_KEEPALIVE_CONNECTIONS = 20
DEFAULT_KEEPALIVE_EXPIRY = 30.0

# Application-level retry (orthogonal to transport-level retries)
DEFAULT_MAX_RETRIES = 3
DEFAULT_BASE_RETRY_DELAY = 0.5
DEFAULT_MAX_RETRY_DELAY = 30.0

RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


# --- HTTP status -> exception dispatch ---------------------------------------
#
# Single source of truth for "given an HTTP status code, which typed exception
# do we raise?". Each entry is (matcher, ExceptionClass, message_builder).
# Adding a new status code = one row, no new if/elif branches.
#
# CleanCloud returns:
#   200 OK with body      -> success
#   401/403                -> auth failure (bad api_token, missing scope)
#   404                    -> endpoint not found
#   429                    -> rate limited (rare; mainly burst protection)
#   5xx                    -> upstream issue
# CleanCloud does not consistently return 404 for "no matching record" —
# it returns 200 with an empty body or ``{"error": "..."}`` text.

from collections.abc import Callable  # noqa: E402  (placed here for top-down readability)


def _extract_request_id(response: httpx.Response) -> str | None:
    """Pull the upstream request id from common header locations."""
    rid = (
        response.headers.get("x-request-id")
        or response.headers.get("x-amzn-requestid")
        or response.headers.get("request-id")
    )
    return str(rid) if rid is not None else None


def _safe_json_or_text(response: httpx.Response) -> Any:
    """Parse response body as JSON; fall back to plain text on parse failure."""
    try:
        return response.json()
    except ValueError:
        return response.text


def _parse_retry_after(response: httpx.Response) -> float | None:
    """Parse the ``Retry-After`` header (RFC 7231 §7.1.3) as a float seconds value."""
    with contextlib.suppress(ValueError, TypeError):
        ra_header = response.headers.get("retry-after")
        if ra_header:
            return float(ra_header)
    return None


def _msg_not_found(r: httpx.Response) -> str:
    return f"CleanCloud endpoint not found: {r.url}"


def _msg_auth(r: httpx.Response) -> str:
    return (
        f"CleanCloud rejected the request (HTTP {r.status_code}). "
        "Check CLEANCLOUD_API_TOKEN (Admin > Pickup and Delivery > API) "
        "and ensure the account has API access enabled."
    )


def _msg_rate_limit(_: httpx.Response) -> str:
    return "CleanCloud rate limit hit (HTTP 429). Slow down."


def _msg_server_error(r: httpx.Response) -> str:
    return f"CleanCloud server error (HTTP {r.status_code})"


_STATUS_DISPATCH: list[
    tuple[
        Callable[[int], bool],
        type[CleanCloudError],
        Callable[[httpx.Response], str],
    ]
] = [
    (lambda c: c == 404, CleanCloudNotFoundError, _msg_not_found),
    (lambda c: c in (401, 403), CleanCloudAuthError, _msg_auth),
    (lambda c: c == 429, CleanCloudRateLimitError, _msg_rate_limit),
    (lambda c: 500 <= c < 600, CleanCloudAPIError, _msg_server_error),
]


# --- Internal helpers ------------------------------------------------------


def _retry_delay(attempt: int, retry_after: float | None = None) -> float:
    """Exponential backoff with full jitter, clamped to [0.5, 30] seconds."""
    if retry_after is not None:
        return min(float(retry_after), DEFAULT_MAX_RETRY_DELAY)
    delay = min(DEFAULT_BASE_RETRY_DELAY * (2**attempt), DEFAULT_MAX_RETRY_DELAY)
    return float(delay * random.uniform(0.5, 1.0))  # full jitter


class CleanCloudClient:
    """Async client for CleanCloud's POS API.

    CleanCloud is the leading all-in-one POS + operations platform for
    laundromats, dry cleaners, shoe-repair and alterations businesses
    worldwide (2,500+ customers in 90+ countries). The API is a flat
    set of POST endpoints at ``https://cleancloudapp.com/api/<name>`` with
    the ``api_token`` and any parameters in the JSON body.

    Auth: a single ``api_token`` issued from the dashboard at
    ``Admin > Pickup and Delivery > API``. The token is sent on every
    request as part of the JSON body (NOT a header).
    """

    def __init__(
        self,
        api_token: str | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        api_token = api_token or os.environ.get("CLEANCLOUD_API_TOKEN")

        if not api_token:
            raise CleanCloudAuthError(
                "CleanCloud credentials missing. Set CLEANCLOUD_API_TOKEN "
                "(get it from Admin > Pickup and Delivery > API in your "
                "CleanCloud dashboard).",
            )

        assert api_token is not None
        self._api_token: str = api_token
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_retries = max_retries

        # Build shared httpx.AsyncClient with pooling + transport retries.
        transport = httpx.AsyncHTTPTransport(retries=3)
        limits = httpx.Limits(
            max_connections=DEFAULT_MAX_CONNECTIONS,
            max_keepalive_connections=DEFAULT_MAX_KEEPALIVE_CONNECTIONS,
            keepalive_expiry=DEFAULT_KEEPALIVE_EXPIRY,
        )
        timeout_obj = httpx.Timeout(
            timeout,
            connect=10.0,
            read=timeout,
            write=10.0,
            pool=5.0,
        )
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout_obj,
            limits=limits,
            transport=transport,
            headers={
                "User-Agent": f"cleancloud-mcp/{__version__}",
                "Accept": "application/json",
            },
            follow_redirects=False,
        )

    # --- Context manager ------------------------------------------------------

    async def __aenter__(self) -> CleanCloudClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Flush keepalive connections and release the httpx client."""
        await self._client.aclose()

    # --- Request execution ----------------------------------------------------

    def _build_url(
        self,
        endpoint: str,
        params: dict[str, Any] | None,
    ) -> str:
        """Compose full URL.

        CleanCloud's API is POST-only with parameters in the JSON body, not the
        query string. We still expose an optional ``params`` argument for the
        rare case the caller wants to debug by inspecting the query string.
        """
        if not params:
            return f"{API_PATH_PREFIX}/{endpoint}"
        clean = {k: str(v) for k, v in params.items() if v is not None}
        query = urlencode(clean, doseq=True)
        return f"{API_PATH_PREFIX}/{endpoint}?{query}" if query else f"{API_PATH_PREFIX}/{endpoint}"

    async def _request(
        self,
        endpoint: str,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """Issue a POST request to ``/api/<endpoint>`` with ``api_token`` in body.

        CleanCloud's API is uniformly POST with a JSON body containing the
        api_token plus any caller parameters. Successful responses return a
        JSON object; ``{"error": "..."}`` shapes are surfaced as
        ``CleanCloudAPIError`` so callers don't have to inspect shapes.
        """
        url_path = self._build_url(endpoint, params)
        full_url = f"{self._base_url}{url_path}"

        # api_token is always part of the body — the API does not accept
        # Authorization headers or query-string tokens.
        body: dict[str, Any] = {"api_token": self._api_token}
        if params:
            body.update(params)

        last_exc: CleanCloudError | None = None
        for attempt in range(self._max_retries + 1):
            headers = {"Content-Type": "application/json"}

            log.info("request.start", endpoint=endpoint, attempt=attempt)
            t0 = time.monotonic()
            try:
                response = await self._client.post(full_url, json=body, headers=headers)
            except httpx.HTTPError as exc:
                duration_ms = (time.monotonic() - t0) * 1000
                log.warning(
                    "request.connection_error",
                    endpoint=endpoint,
                    error=str(exc),
                    duration_ms=round(duration_ms, 1),
                )
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise CleanCloudConnectionError(
                    f"Network failure calling CleanCloud POST /{endpoint}: {exc}",
                ) from exc

            duration_ms = (time.monotonic() - t0) * 1000
            log.info(
                "request.end",
                endpoint=endpoint,
                status=response.status_code,
                duration_ms=round(duration_ms, 1),
            )

            if response.status_code in RETRYABLE_STATUS_CODES and attempt < self._max_retries:
                delay = _retry_delay(attempt, _parse_retry_after(response))
                log.warning(
                    "request.retry",
                    endpoint=endpoint,
                    status=response.status_code,
                    attempt=attempt,
                    delay=round(delay, 2),
                )
                await asyncio.sleep(delay)
                continue

            if 200 <= response.status_code < 300:
                text = response.text
                if not text:
                    return None
                try:
                    data = response.json()
                except ValueError:
                    return text
                # CleanCloud returns 200 + {"error": "..."} for some
                # parameter validation failures. Surface them as a typed
                # exception so callers don't have to inspect shapes.
                if isinstance(data, dict) and isinstance(data.get("error"), str):
                    raise CleanCloudAPIError(
                        f"CleanCloud error: {data['error']}",
                        http_status=response.status_code,
                        body=data,
                    )
                return data

            try:
                self._raise_for_status(response)
            except CleanCloudRateLimitError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    delay = _retry_delay(attempt, exc.retry_after)
                    log.warning("request.retry_after_429", delay=round(delay, 2))
                    await asyncio.sleep(delay)
                    continue
                raise
            except (CleanCloudAPIError, CleanCloudAuthError, CleanCloudNotFoundError):
                raise
            except CleanCloudError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise

        assert last_exc is not None
        raise last_exc

    def _raise_for_status(self, response: httpx.Response) -> None:
        """Map a non-2xx response to the most specific typed exception.

        Uses the ``_STATUS_DISPATCH`` table (defined at module level). Adding
        a new status code = one row, no new branches.
        """
        request_id = _extract_request_id(response)
        body = _safe_json_or_text(response)
        retry_after = _parse_retry_after(response)

        for matcher, exc_cls, msg_fn in _STATUS_DISPATCH:
            if matcher(response.status_code):
                if exc_cls is CleanCloudRateLimitError:
                    raise exc_cls(
                        msg_fn(response),
                        http_status=response.status_code,
                        request_id=request_id,
                        body=body,
                        retry_after=retry_after,
                    )
                raise exc_cls(
                    msg_fn(response),
                    http_status=response.status_code,
                    request_id=request_id,
                    body=body,
                )

        # Fallback for any 3xx or other non-2xx we haven't classified.
        raise CleanCloudAPIError(
            f"CleanCloud returned HTTP {response.status_code}",
            http_status=response.status_code,
            request_id=request_id,
            body=body,
        )

    # ----- Resource methods (CleanCloud public endpoints) ---------------------
    #
    # All endpoints POST to /api/<name> with api_token + params in JSON body.
    # See https://cleancloudapp.com/api for the canonical documentation.
    #
    # Endpoint reference (each takes the documented param dict; we surface
    # only the most commonly needed tools — see server.py):
    #
    #   getOrders        -> list orders (filters: status, customerID, since)
    #   getOrderSummary  -> order count + total for store/customer/date range
    #   getInvoices      -> list invoices (filters: customerID, since)
    #   getPayments      -> list payments (filters: customerID, since)
    #   getCustomer      -> single customer by customerID
    #   getBusinessAccounts -> list B2B accounts (lookup names by ID)
    #   dates-get        -> available pickup/delivery slots
    #   repeat-pickup-get  -> list repeat pickups for customer
    #   repeat-pickup-delete -> cancel a repeat pickup
    #   loginCustomer    -> customer login (returns token + customer data)
    #   addOrder         -> create new order

    async def get_orders(
        self,
        *,
        customer_id: str | None = None,
        status: str | None = None,
        since: str | None = None,
        store_id: str | None = None,
    ) -> Any:
        """List orders, optionally filtered.

        Args:
            customer_id: Filter to a specific customer.
            status: Order status filter (e.g. ``"ready"``, ``"in-progress"``,
                ``"completed"``). Status strings are CleanCloud-specific;
                see their dashboard for the canonical list.
            since: ISO date or unix timestamp filter (``"YYYY-MM-DD"`` or
                ``"YYYY-MM-DD HH:MM:SS"``); returns orders since that point.
            store_id: Restrict to a specific store (multi-store accounts).
        """
        params: dict[str, Any] = {
            "customerID": customer_id,
            "status": status,
            "since": since,
            "storeID": store_id,
        }
        return await self._request("getOrders", params)

    async def get_order_summary(
        self,
        *,
        customer_id: str | None = None,
        store_id: str | None = None,
        since: str | None = None,
    ) -> Any:
        """Aggregate order count + total for a customer/store/date range.

        Useful for "how many orders has this customer placed this month?"
        or "what's the weekly revenue at store 3?" without pulling every
        individual order.
        """
        params: dict[str, Any] = {
            "customerID": customer_id,
            "storeID": store_id,
            "since": since,
        }
        return await self._request("getOrderSummary", params)

    async def get_invoices(
        self,
        *,
        customer_id: str | None = None,
        since: str | None = None,
        store_id: str | None = None,
    ) -> Any:
        """List invoices (paid + unpaid)."""
        params: dict[str, Any] = {
            "customerID": customer_id,
            "since": since,
            "storeID": store_id,
        }
        return await self._request("getInvoices", params)

    async def get_payments(
        self,
        *,
        customer_id: str | None = None,
        since: str | None = None,
        store_id: str | None = None,
    ) -> Any:
        """List payments (settled transactions)."""
        params: dict[str, Any] = {
            "customerID": customer_id,
            "since": since,
            "storeID": store_id,
        }
        return await self._request("getPayments", params)

    async def get_customer(self, customer_id: str) -> Any:
        """Look up a single customer by their CleanCloud customer ID.

        Returns the customer record with preferences (starch, detergent,
        shirt presentation, etc.) and contact details.
        """
        if not customer_id:
            raise CleanCloudAPIError("customerID is required for getCustomer")
        return await self._request("getCustomer", {"customerID": customer_id})

    async def get_business_accounts(self) -> Any:
        """List B2B business accounts (corporate clients with net terms).

        Use this to map a business ID returned by getCustomer to its
        readable name.
        """
        return await self._request("getBusinessAccounts")

    async def dates_get(
        self,
        *,
        store_id: str | None = None,
        days: int | None = None,
    ) -> Any:
        """Available pickup/delivery dates and time slots.

        Args:
            store_id: Restrict to a specific store (multi-store accounts).
            days: How many days ahead to fetch (defaults to CleanCloud's
                server-side default).
        """
        params: dict[str, Any] = {"storeID": store_id, "days": days}
        return await self._request("dates-get", params)

    async def repeat_pickup_get(self, customer_id: str) -> Any:
        """List the customer's standing repeat pickups (weekly wash-and-fold)."""
        if not customer_id:
            raise CleanCloudAPIError("customerID is required for repeat-pickup-get")
        return await self._request("repeat-pickup-get", {"customerID": customer_id})

    async def login_customer(
        self,
        *,
        email: str,
        password: str,
    ) -> Any:
        """Customer login (returns session token + customer record).

        Use sparingly — preferred flow is for the customer to log in via
        the CleanCloud web/mobile portal and the token to be passed back.
        """
        return await self._request(
            "loginCustomer",
            {"customerEmail": email, "customerPassword": password},
        )
