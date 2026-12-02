"""Exchange backend implementations for the webhook relay.

Each backend must implement `async submit(order) -> dict`. The dict
is returned to the caller and logged — its shape is backend-specific.

A backend may also implement `async open_symbols() -> set[str]`. If it
does, the relay can enforce MAX_OPEN_POSITIONS against it.

Adding a new backend:
  1. Create a class with `async def submit(self, order: ExchangeOrder) -> dict`
  2. Register it in `get_backend()`

The DryrunBackend is always available and is the safe default for
testing, CI, and initial deployment before an exchange is wired up.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import httpx

from .models import ExchangeOrder, OrderType, Side, TVAlert

if TYPE_CHECKING:
    from .config import Config

logger = logging.getLogger(__name__)


class BackendError(Exception):
    """The exchange refused the order or could not be reached.

    The message is returned to the webhook caller, so it must never
    contain credentials.
    """


# ---------------------------------------------------------------------------
# Order construction
# ---------------------------------------------------------------------------

def alert_to_order(alert: TVAlert) -> ExchangeOrder:
    """Convert a validated TVAlert into an ExchangeOrder.

    The ``client_order_id`` is a deterministic hash of the alert's key
    fields. This means duplicate webhook deliveries (TradingView retries
    on timeout) produce the *same* client_order_id, letting the exchange
    de-duplicate them safely.
    """
    # Canonical payload — sorted keys for determinism
    payload = json.dumps(
        {
            "strategy": alert.strategy,
            "symbol": alert.symbol,
            "side": alert.side,
            "size_usd": str(alert.size_usd),
            "order_type": alert.order_type.value,
        },
        sort_keys=True,
    )
    client_order_id = hashlib.sha256(payload.encode()).hexdigest()[:32]

    return ExchangeOrder(
        symbol=alert.symbol,
        side=Side.BUY if alert.side == "buy" else Side.SELL,
        size_usd=alert.size_usd,
        order_type=alert.order_type,
        strategy=alert.strategy,
        client_order_id=client_order_id,
    )


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------

class DryrunBackend:
    """Safe no-op backend — logs the order, touches no exchange.

    Use this in staging, CI, or when you want to validate the full
    pipeline without risking real funds.

    Logs exactly one INFO line per accepted order, in this format::

        DRYRUN order: <side> <symbol> <order_type> $<size_usd> (strategy=<strategy>, cid=<client_order_id>)

    `client_order_id` is the bare hex string produced by `alert_to_order`
    (see its docstring) — it has no "tv-" prefix.
    """

    async def submit(self, order: ExchangeOrder) -> dict:
        logger.info(
            "DRYRUN order: %s %s %s $%s (strategy=%s, cid=%s)",
            order.side.value,
            order.symbol,
            order.order_type.value,
            order.size_usd,
            order.strategy,
            order.client_order_id,
        )
        return {
            "status": "dryrun",
            "client_order_id": order.client_order_id,
            "symbol": order.symbol,
            "side": order.side.value,
            "size_usd": str(order.size_usd),
            "order_type": order.order_type.value,
        }


class BybitBackend:
    """Bybit v5 backend for USDT perpetuals (category ``linear``).

    Places market orders only. ``size_usd`` is converted to a coin quantity
    at the last traded price and rounded *down* to the instrument's lot
    step, so the order never exceeds the requested size.

    Uses the testnet unless ``testnet=False``. Create the API key with
    trade permission only — never withdrawals.

    Tested against a fake HTTP server (see tests/test_bybit.py). Run it
    against the Bybit testnet before trusting it with real funds.
    """

    MAINNET_URL = "https://api.bybit.com"
    TESTNET_URL = "https://api-testnet.bybit.com"
    RECV_WINDOW = "5000"

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        *,
        testnet: bool = True,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not api_key or not api_secret:
            raise ValueError(
                "EXCHANGE=bybit requires BYBIT_API_KEY and BYBIT_API_SECRET"
            )
        self._key = api_key
        self._secret = api_secret
        self._client = client or httpx.AsyncClient(
            base_url=self.TESTNET_URL if testnet else self.MAINNET_URL,
            timeout=10.0,
        )
        self._lot_cache: dict[str, tuple[Decimal, Decimal]] = {}

    @classmethod
    def sign(cls, secret: str, timestamp: str, api_key: str, payload: str) -> str:
        """Bybit v5 signature: HMAC-SHA256(timestamp + key + recv_window + payload)."""
        message = f"{timestamp}{api_key}{cls.RECV_WINDOW}{payload}"
        return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()

    def _auth_headers(self, payload: str) -> dict[str, str]:
        timestamp = str(int(time.time() * 1000))
        return {
            "X-BAPI-API-KEY": self._key,
            "X-BAPI-TIMESTAMP": timestamp,
            "X-BAPI-RECV-WINDOW": self.RECV_WINDOW,
            "X-BAPI-SIGN": self.sign(self._secret, timestamp, self._key, payload),
            "Content-Type": "application/json",
        }

    async def _request(
        self, method: str, path: str, params: dict, *, signed: bool
    ) -> dict:
        try:
            if method == "GET":
                query = urlencode(params)
                headers = self._auth_headers(query) if signed else {}
                response = await self._client.get(f"{path}?{query}", headers=headers)
            else:
                body = json.dumps(params, separators=(",", ":"))
                response = await self._client.post(
                    path, content=body, headers=self._auth_headers(body)
                )
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPStatusError as e:
            raise BackendError(f"Bybit returned HTTP {e.response.status_code}") from e
        except httpx.HTTPError as e:
            raise BackendError(f"Bybit request failed: {type(e).__name__}") from e
        except ValueError as e:
            raise BackendError("Bybit returned a non-JSON response") from e

        if not isinstance(data, dict) or data.get("retCode") != 0:
            code = data.get("retCode") if isinstance(data, dict) else None
            msg = data.get("retMsg") if isinstance(data, dict) else None
            raise BackendError(f"Bybit error {code}: {msg}")
        result = data.get("result")
        return result if isinstance(result, dict) else {}

    @staticmethod
    def _first(result: dict, what: str, symbol: str) -> dict:
        items = result.get("list") or []
        if not items:
            raise BackendError(f"Bybit has no {what} for {symbol}")
        return items[0]

    async def _lot_rules(self, symbol: str) -> tuple[Decimal, Decimal]:
        """Return (qty_step, min_order_qty) for a symbol, cached."""
        if symbol not in self._lot_cache:
            result = await self._request(
                "GET",
                "/v5/market/instruments-info",
                {"category": "linear", "symbol": symbol},
                signed=False,
            )
            lot = self._first(result, "instrument", symbol).get("lotSizeFilter", {})
            try:
                step = Decimal(str(lot["qtyStep"]))
                minimum = Decimal(str(lot["minOrderQty"]))
            except (KeyError, InvalidOperation) as e:
                raise BackendError(f"Bybit lot rules for {symbol} are unreadable") from e
            if step <= 0:
                raise BackendError(f"Bybit lot step for {symbol} is not positive")
            self._lot_cache[symbol] = (step, minimum)
        return self._lot_cache[symbol]

    async def _last_price(self, symbol: str) -> Decimal:
        result = await self._request(
            "GET",
            "/v5/market/tickers",
            {"category": "linear", "symbol": symbol},
            signed=False,
        )
        ticker = self._first(result, "ticker", symbol)
        try:
            price = Decimal(str(ticker["lastPrice"]))
        except (KeyError, InvalidOperation) as e:
            raise BackendError(f"Bybit price for {symbol} is unreadable") from e
        if price <= 0:
            raise BackendError(f"Bybit price for {symbol} is not positive")
        return price

    async def open_symbols(self) -> set[str]:
        """Symbols with a non-zero USDT-perpetual position."""
        result = await self._request(
            "GET",
            "/v5/position/list",
            {"category": "linear", "settleCoin": "USDT"},
            signed=True,
        )
        symbols: set[str] = set()
        for position in result.get("list") or []:
            try:
                if Decimal(str(position.get("size") or "0")) != 0:
                    symbols.add(position["symbol"])
            except (KeyError, InvalidOperation) as e:
                raise BackendError("Bybit position list is unreadable") from e
        return symbols

    async def submit(self, order: ExchangeOrder) -> dict:
        if order.order_type is not OrderType.MARKET:
            raise NotImplementedError(
                "BybitBackend places market orders only; alerts carry no limit price."
            )
        if order.size_usd == 0:
            # size_usd=0 is the documented "signal-only" mode: nothing to trade.
            return {"status": "signal_only", "client_order_id": order.client_order_id}

        step, minimum = await self._lot_rules(order.symbol)
        price = await self._last_price(order.symbol)
        qty = (order.size_usd / price / step).to_integral_value(ROUND_DOWN) * step
        if qty < minimum:
            raise BackendError(
                f"${order.size_usd} of {order.symbol} is {qty} at {price}, "
                f"below Bybit's minimum order of {minimum}"
            )

        # Bybit rejects a reused orderLinkId, and client_order_id is the same
        # for every identical alert, so a timestamp keeps a legitimate repeat
        # (same signal, later bar) from being refused. Retries inside the
        # dedupe window are dropped by the relay before they get here.
        order_link_id = f"{order.client_order_id[:22]}-{int(time.time())}"
        result = await self._request(
            "POST",
            "/v5/order/create",
            {
                "category": "linear",
                "symbol": order.symbol,
                "side": "Buy" if order.side is Side.BUY else "Sell",
                "orderType": "Market",
                "qty": format(qty.normalize(), "f"),
                "orderLinkId": order_link_id,
            },
            signed=True,
        )
        logger.info(
            "BYBIT order: %s %s qty=%s (~$%s at %s) strategy=%s link=%s",
            order.side.value, order.symbol, qty.normalize(), order.size_usd,
            price, order.strategy, order_link_id,
        )
        return {
            "status": "submitted",
            "exchange": "bybit",
            "client_order_id": order.client_order_id,
            "order_link_id": order_link_id,
            "order_id": result.get("orderId"),
            "symbol": order.symbol,
            "side": order.side.value,
            "qty": format(qty.normalize(), "f"),
            "reference_price": str(price),
        }


class HyperliquidBackend:
    """Hyperliquid DEX backend (stub — implement with hl_exec client).

    Requires:
        HL_PRIVATE_KEY   Wallet private key for signing orders.
        HL_TESTNET       Set to "1" to use testnet (default: mainnet).
    """

    async def submit(self, order: ExchangeOrder) -> dict:
        raise NotImplementedError(
            "HyperliquidBackend.submit() is not yet implemented. "
            "Install hyperliquid-execution-toolkit and wire up ExecutionClient."
        )


def get_backend(
    exchange: str, config: Config | None = None
) -> DryrunBackend | BybitBackend | HyperliquidBackend:
    """Return the backend instance for the given exchange name.

    Args:
        exchange: One of "dryrun", "bybit", "hyperliquid".
        config: Source of exchange credentials. Read from the environment
            if omitted.

    Returns:
        Backend instance.

    Raises:
        ValueError: If the exchange name is not recognised, or the chosen
            backend is missing its credentials.
    """
    match exchange.lower():
        case "dryrun" | "":
            return DryrunBackend()
        case "bybit":
            if config is None:
                from .config import Config

                config = Config()
            return BybitBackend(
                config.bybit_api_key,
                config.bybit_api_secret,
                testnet=config.bybit_testnet,
            )
        case "hyperliquid" | "hl":
            return HyperliquidBackend()
        case _:
            raise ValueError(
                f"Unknown exchange backend: {exchange!r}. "
                "Supported: dryrun, bybit, hyperliquid"
            )
