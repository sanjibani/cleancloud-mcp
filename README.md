# CleanCloud MCP

**The first MCP server for the CleanCloud POS API.** Read orders, customers, invoices, payments, business accounts, and pickup/delivery availability from any laundromat, dry cleaner, shoe-repair or alterations shop running on CleanCloud, straight from Claude or Cursor.

```
You:   "Show me every unpaid invoice older than 30 days."
Claude: *calls list_invoices with since=2026-05-25, returns the list*

You:   "Pull customer 12345's order summary for this month."
Claude: *calls get_order_summary with customer_id=cust_12345, since=2026-06-01*

You:   "What pickup slots are open at store 3 this week?"
Claude: *calls get_pickup_availability with store_id=3, days=7*
```

## Why this exists

CleanCloud is the leading all-in-one POS + operations platform for laundromats, dry cleaners, shoe-repair and alterations businesses — **2,500+ shops in 90+ countries**. Their public REST API at [cleancloudapp.com/api](https://cleancloudapp.com/api) exposes the same surface the staff dashboard uses (orders, customers, invoices, payments, business accounts, pickup slots), but until now no one wrapped it as an MCP.

The first cut is **read-side only** by design — the booking engine, payment capture, and order creation have pricing rules, deposits, and fulfilment workflows that are best driven by the CleanCloud UI (or a write-side companion MCP once sandbox credentials are available).

## Install

```bash
pip install cleancloud-mcp
```

Or from source:

```bash
git clone https://github.com/sanjibani/cleancloud-mcp
cd cleancloud-mcp
pip install -e ".[dev]"
```

## Configure

Get your API token from **Admin → Pickup and Delivery → API** in your CleanCloud dashboard. The token must have API access enabled on the account (default for paid plans).

```bash
export CLEANCLOUD_API_TOKEN="your-api-token-here"
```

Optional overrides:

```bash
# Override the base URL (default: https://cleancloudapp.com)
export CLEANCLOUD_BASE_URL="https://cleancloudapp.com"

# Redirect JSONL audit logs to a file (default: stderr)
export CLEANCLOUD_AUDIT_LOG="/var/log/cleancloud-mcp/audit.jsonl"
```

## Use with Claude Desktop

Add to `~/Library/Application Support/Claude/claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "cleancloud": {
      "command": "cleancloud_mcp",
      "env": {
        "CLEANCLOUD_API_TOKEN": "your-api-token-here"
      }
    }
  }
}
```

## Use with Claude Code

```bash
claude mcp add cleancloud -- cleancloud_mcp --env CLEANCLOUD_API_TOKEN=your-token
```

## Tools

| Tool | What it does |
| --- | --- |
| `health_check` | Verifies the API token is valid (calls `getBusinessAccounts`) |
| `list_orders` | List orders with optional customer/status/store/date filters |
| `get_order_summary` | Aggregate order count + total for a customer/store/date range |
| `list_invoices` | List invoices (paid + unpaid) with optional filters |
| `list_payments` | List settled payments with optional filters |
| `get_customer` | Look up a single customer by their CleanCloud customer ID |
| `get_business_accounts` | List B2B business accounts (corporate clients with net terms) |
| `list_repeat_pickups` | List a customer's standing repeat pickups (weekly wash-and-fold) |
| `get_pickup_availability` | Available pickup/delivery dates and time slots |

## Engineering

Built on the patterns from the [engineering playbook](https://github.com/sanjibani/mcp-vertical-template):

- **Shared `httpx.AsyncClient`** with connection pooling and transport-level retries
- **Typed exception hierarchy** (`CleanCloudAuthError` / `NotFoundError` / `RateLimitError` / `APIError` / `ConnectionError`) with structured fields (`http_status`, `request_id`, `retry_after`)
- **Application-level retry** with exponential backoff + full jitter, honoring `Retry-After`
- **isError-compliance** — every tool raises (never returns an error string), so FastMCP sets `isError=true` on the wire response and agents can distinguish failures from data
- **JSONL audit logging** — one record per tool call to stderr (or a file via `CLEANCLOUD_AUDIT_LOG`), with secret-bearing fields (`api_token`, `password`, etc.) redacted
- **respx** for httpx mocking, **hypothesis** for property-based JSON serialization round-trips
- **ruff** full rule set + **mypy --strict** clean, **31 tests passing**

## Development

```bash
git clone https://github.com/sanjibani/cleancloud-mcp
cd cleancloud-mcp
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest                # 31 tests
ruff check src tests  # lint
ruff format src tests # format
mypy src              # strict types
```

## Saturation note

Saturation check (July 2026) confirmed no existing MCP for CleanCloud:

- **No vendor MCP** — CleanCloud themselves don't ship one
- **No third-party MCP** — no glama / pulse / mcpmarket / awesome-mcp-servers listing for `cleancloud` / `laundry` / `dry cleaning`
- **No Zapier / Composio / Apify / Supergood.ai wrapper** — the platform-integration marketplaces don't bother with niche SMB SaaS like CleanCloud
- **Active SMB community** — `r/smallbusiness`, dry-cleaner owner FB groups, CleanCloud's own user forum

This is the first MCP for the laundry / dry-cleaning / alterations vertical.

## License

MIT — see [LICENSE](LICENSE).

## See also

- [CleanCloud API documentation](https://cleancloudapp.com/api)
- [Model Context Protocol spec](https://modelcontextprotocol.io)
- [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)
- [awesome-mcp-servers](https://github.com/punkpeye/awesome-mcp-servers)
- [Other vertical MCPs in this portfolio](https://github.com/sanjibani?q=-mcp)
- [Custom MCP server engagements](https://sanjibani.github.io/mcp-services/)