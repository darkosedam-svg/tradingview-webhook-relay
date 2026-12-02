# tradingview-webhook-relay

[![CI](https://github.com/darkosedam-svg/tradingview-webhook-relay/actions/workflows/ci.yml/badge.svg)](https://github.com/darkosedam-svg/tradingview-webhook-relay/actions/workflows/ci.yml)

FastAPI relay that receives TradingView alerts and routes them through
configurable risk filters to an exchange backend. Two backends work today:
a dryrun logger (the default) and Bybit USDT perpetuals. The Bybit backend
is tested against a fake server only, and the Hyperliquid backend is a stub.
See "Backend status" below before you point real money at this.

Built for traders who run TradingView strategies and want a relay they
control instead of trusting random Discord bots or paying $50/month for a
black-box copy-trade service.

## Features

- ✅ FastAPI server
- ✅ Shared-secret authentication, compared in constant time (`hmac.compare_digest`) — not HMAC-signed request bodies, just a secret field the alert must match
- ✅ Pluggable risk filter pipeline (size cap, symbol allowlist, strategy allowlist, trading hours)
- ✅ Deterministic client order IDs — the ID is a SHA-256 hash of the alert's strategy/symbol/side/size/order_type, so a duplicate webhook delivery (TV retry) produces the same ID
- ✅ Duplicate filter — the relay itself drops a repeat of the same alert inside `DEDUPE_WINDOW_SECONDS` (default 60), so a TV retry cannot place a second order
- ✅ Optional open-positions limit (`MAX_OPEN_POSITIONS`) on backends that can report positions (Bybit)
- ✅ Dryrun mode (default) — logs the order and returns a fake response; no exchange is called
- ✅ Bybit backend — market orders on USDT perpetuals, sized from `size_usd`; testnet by default
- ⚠️ Hyperliquid backend is a stub — `HyperliquidBackend.submit()` raises `NotImplementedError` today

## Backend status

| Backend | Status |
|---|---|
| `dryrun` | Works. Validates the alert, runs risk filters, logs and returns the constructed order. No exchange call. |
| `bybit` | Works against a fake Bybit server in the test suite (request shape, signing, sizing, error handling). **Not yet run against Bybit itself** — try it on the testnet first. Market orders on USDT perpetuals only. |
| `hyperliquid` | Not implemented. Selecting `EXCHANGE=hyperliquid` gets you a 501 on every webhook until `HyperliquidBackend.submit()` is wired up to `hyperliquid-execution-toolkit` (which itself is early-stage — see that repo). |

## Install

Not on PyPI yet. Install from GitHub:

```bash
pip install "git+https://github.com/darkosedam-svg/tradingview-webhook-relay.git"
```

Or from source:

```bash
git clone https://github.com/darkosedam-svg/tradingview-webhook-relay
cd tradingview-webhook-relay
pip install -e .[dev]
```

## Quick start

### 1. Set up your environment

```bash
export TV_WEBHOOK_SECRET=$(openssl rand -hex 32)
echo "Save this secret: $TV_WEBHOOK_SECRET"

# Optional but recommended
export MAX_POSITION_SIZE_USD=5000
export ALLOWED_SYMBOLS=BTCUSDT,ETHUSDT,SOLUSDT
export ALLOWED_STRATEGIES=btc-momentum-v1,eth-mean-reversion

# Start in dryrun mode (no real orders)
export EXCHANGE=dryrun
```

### 2. Run the relay

```bash
tv-relay --port 8080
```

Or programmatically:

```python
import logging
import uvicorn
from tv_relay.server import app

logging.basicConfig(level=logging.INFO)  # `tv-relay` does this for you; you must do it yourself here
uvicorn.run(app, host="0.0.0.0", port=8080)
```

### 3. Configure your TradingView alert

In TradingView, set the alert's webhook URL to:

```
https://your-server.com/webhook
```

Set the alert message to JSON:

```json
{
  "secret": "YOUR_TV_WEBHOOK_SECRET_HERE",
  "strategy": "btc-momentum-v1",
  "symbol": "BTCUSDT",
  "side": "{{strategy.order.action}}",
  "size_usd": 1000,
  "order_type": "market",
  "stop_loss_pct": 0.02,
  "take_profit_pct": 0.05
}
```

TV will substitute `{{strategy.order.action}}` with `buy` or `sell` automatically. Other [TV alert variables](https://www.tradingview.com/support/solutions/43000531021) work in any field.

Note: `stop_loss_pct` and `take_profit_pct` above are accepted (the model allows extra fields) but currently **ignored** — there is no SL/TP logic in the relay or the dryrun backend yet. Include them in your alert if you want, but don't rely on them doing anything.

### 4. Test the flow

```bash
curl -X POST http://localhost:8080/webhook \
  -H "Content-Type: application/json" \
  -d '{
    "secret": "YOUR_SECRET",
    "strategy": "test",
    "symbol": "BTCUSDT",
    "side": "buy",
    "size_usd": 100
  }'
```

`tv-relay` configures INFO-level logging on startup, so you should see this
in the relay logs (real output, from running the exact command above with
the exact payload above):

```
INFO tv_relay.backends: DRYRUN order: buy BTCUSDT market $100 (strategy=test, cid=4ac05f69d10a52273aa07202e451de3c)
INFO tv_relay.server: Alert accepted: buy BTCUSDT $100 strategy=test cid=4ac05f69d10a52273aa07202e451de3c
```

`cid` is the first 32 hex characters of a SHA-256 hash of the order's
strategy/symbol/side/size/order_type — a bare hex string, not prefixed with
`tv-`.

In dryrun mode no real order is sent — only logged.

Send the same alert again within 60 seconds and the relay answers
`{"status": "duplicate_ignored", ...}` without submitting anything.

### 5. Switch to Bybit (testnet first)

Create an API key on [testnet.bybit.com](https://testnet.bybit.com) with
**trade permission only** — never withdrawals — then:

```bash
export EXCHANGE=bybit
export BYBIT_API_KEY=...
export BYBIT_API_SECRET=...
# BYBIT_TESTNET defaults to 1 (testnet). Set it to 0 only for real funds.
export MAX_OPEN_POSITIONS=2   # optional
```

How the Bybit backend behaves:

- **Market orders only.** An alert with `"order_type": "limit"` gets a 501, because alerts carry no limit price.
- **Sizing.** `size_usd` is divided by the last traded price and rounded *down* to the instrument's lot step, so an order never exceeds the size you asked for. If the result is below Bybit's minimum order, the alert fails with a 502 that says so.
- **`size_usd: 0`** stays signal-only: nothing is sent.
- **Leverage and margin mode** are whatever your Bybit account is set to; the relay does not change them.
- **No stop-loss or take-profit** is attached (see the note above).
- **A failed order is not retried.** If Bybit times out, the relay cannot know whether the order went through. It returns a 502 and treats a repeat of that alert inside the dedupe window as a duplicate, so a retry cannot double the position. Check the exchange before re-sending.

## Configuration reference

All config is loaded from environment variables.

| Variable | Required | Default | Description |
|---|---|---|---|
| `TV_WEBHOOK_SECRET` | ✅ | — | Shared secret matched against alert payload |
| `EXCHANGE` | | `dryrun` | Backend: `dryrun`, `bybit`, `hyperliquid` (stub) |
| `MAX_POSITION_SIZE_USD` | | `10000` | Reject alerts above this size |
| `MAX_DAILY_LOSS_USD` | | `1000` | Daily loss circuit breaker (planned) |
| `ALLOWED_SYMBOLS` | | (all) | Comma-separated symbol allowlist |
| `ALLOWED_STRATEGIES` | | (all) | Comma-separated strategy allowlist |
| `ALLOWED_HOURS_UTC_START` | | `0` | Trading window start hour (UTC) |
| `ALLOWED_HOURS_UTC_END` | | `24` | Trading window end hour (UTC) |
| `DEDUPE_WINDOW_SECONDS` | | `60` | Ignore a repeat of the same alert inside this window; `0` disables |
| `MAX_OPEN_POSITIONS` | | `0` (no limit) | Reject an alert for a new symbol once this many symbols are open. Enforced on `bybit` only; `dryrun` has no positions |
| `BYBIT_API_KEY` | with `bybit` | — | Bybit API key (trade permission only) |
| `BYBIT_API_SECRET` | with `bybit` | — | Bybit API secret |
| `BYBIT_TESTNET` | | `1` | `1` = testnet. Set to `0` to trade real funds |

## Security notes

**1. The secret matters.** This is a shared secret compared with `hmac.compare_digest` (constant-time, to avoid timing attacks) — it is not a signed payload, so anyone who has the secret can fire alerts. Generate it with `openssl rand -hex 32`. Don't commit it to git.

**2. Use HTTPS in production.** Webhook URLs go through TradingView's servers; HTTP traffic is observable.

**3. Use a strict symbol/strategy allowlist.** Even if the secret leaks, the attacker can only fire alerts for whitelisted symbols/strategies.

**4. Set a reasonable size cap.** The size cap is your last line of defense. A misconfigured TV alert (or a compromised secret) trying to fire $1M orders will hit the cap and reject.

**5. Run in dryrun for at least 48 hours, then on the Bybit testnet.** Watch the logs. Make sure every alert routes the way you expect before `BYBIT_TESTNET=0`.

**6. Use a trade-only API key.** Never give the relay a key that can withdraw.

**7. Run a single process.** The duplicate filter keeps its memory in the process: it resets on restart and is not shared between workers, so `--workers 2` would let a duplicate through.

## Adding a new exchange backend

Implement the `ExchangeBackend` protocol:

```python
from tv_relay.models import ExchangeOrder

class MyExchangeBackend:
    async def submit(self, order: ExchangeOrder) -> dict:
        # Convert order to your exchange's format
        # Submit via your exchange's API
        # Return the response
        ...
```

Then register it in `get_backend` in `tv_relay/backends.py`. Raise
`BackendError` for anything the exchange refuses — its message is returned
to the webhook caller, so keep credentials out of it. If the backend also
implements `async def open_symbols(self) -> set[str]`, the relay enforces
`MAX_OPEN_POSITIONS` against it. `BybitBackend` is a worked example.

## Adding a new risk filter

Filters are functions:

```python
from tv_relay.config import Config
from tv_relay.models import RiskCheckResult, TVAlert

def filter_my_check(alert: TVAlert, config: Config) -> RiskCheckResult:
    if some_condition_we_dont_like(alert):
        return RiskCheckResult(
            accepted=False,
            reason="explanation for the user",
            rejected_by="my_check",
        )
    return RiskCheckResult(accepted=True)
```

Add it to `DEFAULT_FILTERS` in `tv_relay/filters.py` (or pass a custom list to `run_filters`).

## Testing

```bash
pytest tests/
```

83 tests should pass. None of them contacts a real exchange. The test suite covers:

- TV alert validation (Pydantic models)
- Each filter in isolation
- The full filter pipeline
- Order ID determinism (idempotency on TV retries)
- Authentication
- End-to-end webhook flow
- The dryrun backend's log line
- The `tv-relay` CLI's argument parsing and entry point
- The Bybit backend against a fake HTTP server: order shape, request signing, USD-to-quantity sizing and rounding, minimum-order refusal, error handling
- The duplicate filter and the open-positions limit in the webhook flow

## What this library is NOT

- ❌ Not a strategy. Bring your own TradingView Pine script.
- ❌ Not a backtesting tool.
- ❌ Not a copy-trading service. Run it on YOUR server with YOUR API keys.
- ❌ Not a guarantee of profit. Even with risk filters, algorithmic trading involves substantial loss risk.

## Related projects

- [`hyperliquid-execution-toolkit`](https://github.com/darkosedam-svg/hyperliquid-execution-toolkit) — the execution layer this relay is meant to route orders through when `EXCHANGE=hyperliquid`; note that both the relay's Hyperliquid backend and much of that toolkit's client are still unimplemented (Bybit is the working live backend for now)
- [`ict-smc-detector`](https://github.com/darkosedam-svg/ict-smc-detector) — pattern detection for ICT/SMC concepts on OHLCV data

## Hire me

I build and harden trading infrastructure: execution engines, exchange connectors, backtesting pipelines, and alert/webhook relays. Available for custom work and ongoing retainers around trading-infrastructure, execution, and backtesting engineering.

Contact: jessuskrist84@gmail.com

## License

MIT.

## Author

Darko Vlahovic — independent algo-trading systems engineer.

- 🌐 [github.com/darkosedam-svg](https://github.com/darkosedam-svg)
- ✉️ [Email](mailto:jessuskrist84@gmail.com)

Available for paid work — custom strategy implementation, backend integration, full TV-to-exchange systems.
