"""BybitBackend against a fake HTTP server — no network, no real orders."""

import json
import os
from decimal import Decimal

import httpx
import pytest

os.environ.setdefault("TV_WEBHOOK_SECRET", "test-secret-12345")

from tv_relay.backends import BackendError, BybitBackend, alert_to_order, get_backend
from tv_relay.config import Config
from tv_relay.models import OrderType, TVAlert


def make_order(**overrides):
    defaults = dict(
        secret="test-secret-12345",
        strategy="s1",
        symbol="BTCUSDT",
        side="buy",
        size_usd=Decimal("100"),
        order_type=OrderType.MARKET,
    )
    defaults.update(overrides)
    return alert_to_order(TVAlert(**defaults))


def ok(result):
    return httpx.Response(200, json={"retCode": 0, "retMsg": "OK", "result": result})


class FakeBybit:
    """Answers the four endpoints the backend uses and records every request."""

    def __init__(self, price="50000", step="0.001", minimum="0.001", positions=None):
        self.price = price
        self.step = step
        self.minimum = minimum
        self.positions = positions or []
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/v5/market/instruments-info":
            return ok({"list": [{"lotSizeFilter": {
                "qtyStep": self.step, "minOrderQty": self.minimum}}]})
        if path == "/v5/market/tickers":
            return ok({"list": [{"lastPrice": self.price}]})
        if path == "/v5/position/list":
            return ok({"list": self.positions})
        if path == "/v5/order/create":
            return ok({"orderId": "abc-1"})
        return httpx.Response(404)

    def orders(self) -> list[dict]:
        return [json.loads(r.content) for r in self.requests
                if r.url.path == "/v5/order/create"]

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]


def backend_for(handler) -> BybitBackend:
    client = httpx.AsyncClient(base_url="https://fake", transport=httpx.MockTransport(handler))
    return BybitBackend("key", "sec", client=client)


class TestSubmit:
    async def test_market_order_is_sized_from_usd_and_price(self):
        fake = FakeBybit(price="50000", step="0.001")
        response = await backend_for(fake).submit(make_order(size_usd=Decimal("100")))

        (order,) = fake.orders()
        assert order["category"] == "linear"
        assert order["symbol"] == "BTCUSDT"
        assert order["side"] == "Buy"
        assert order["orderType"] == "Market"
        assert order["qty"] == "0.002"  # 100 / 50000
        assert response["status"] == "submitted"
        assert response["order_id"] == "abc-1"
        assert response["qty"] == "0.002"

    async def test_sell_side(self):
        fake = FakeBybit()
        await backend_for(fake).submit(make_order(side="sell"))
        assert fake.orders()[0]["side"] == "Sell"

    async def test_qty_rounds_down_never_up(self):
        # 100 / 30000 = 0.003333... -> 0.003, not 0.004
        fake = FakeBybit(price="30000", step="0.001")
        await backend_for(fake).submit(make_order(size_usd=Decimal("100")))
        assert fake.orders()[0]["qty"] == "0.003"

    async def test_whole_number_step_has_no_exponent(self):
        # 1000 / 0.5 = 2000 with step 10 -> "2000", not "2E+3"
        fake = FakeBybit(price="0.5", step="10", minimum="10")
        await backend_for(fake).submit(make_order(symbol="DOGEUSDT", size_usd=Decimal("1000")))
        assert fake.orders()[0]["qty"] == "2000"

    async def test_below_minimum_is_refused_and_no_order_sent(self):
        fake = FakeBybit(price="50000", step="0.001", minimum="0.001")
        with pytest.raises(BackendError, match="below Bybit's minimum"):
            await backend_for(fake).submit(make_order(size_usd=Decimal("10")))
        assert fake.orders() == []

    async def test_order_request_is_signed(self):
        fake = FakeBybit()
        await backend_for(fake).submit(make_order())
        request = next(r for r in fake.requests if r.url.path == "/v5/order/create")
        body = request.content.decode()
        timestamp = request.headers["X-BAPI-TIMESTAMP"]
        assert request.headers["X-BAPI-API-KEY"] == "key"
        assert request.headers["X-BAPI-SIGN"] == BybitBackend.sign("sec", timestamp, "key", body)

    async def test_order_link_id_is_traceable_and_within_bybit_limit(self):
        fake = FakeBybit()
        order = make_order()
        response = await backend_for(fake).submit(order)
        link = fake.orders()[0]["orderLinkId"]
        assert link.startswith(order.client_order_id[:22] + "-")
        assert len(link) <= 36
        assert response["order_link_id"] == link

    async def test_signal_only_alert_sends_nothing(self):
        fake = FakeBybit()
        response = await backend_for(fake).submit(make_order(size_usd=Decimal("0")))
        assert response["status"] == "signal_only"
        assert fake.requests == []

    async def test_limit_orders_are_not_implemented(self):
        fake = FakeBybit()
        with pytest.raises(NotImplementedError):
            await backend_for(fake).submit(make_order(order_type=OrderType.LIMIT))
        assert fake.requests == []

    async def test_lot_rules_are_fetched_once_per_symbol(self):
        fake = FakeBybit()
        backend = backend_for(fake)
        await backend.submit(make_order())
        await backend.submit(make_order(strategy="s2"))
        assert fake.paths().count("/v5/market/instruments-info") == 1
        assert fake.paths().count("/v5/market/tickers") == 2


class TestOpenSymbols:
    async def test_returns_only_non_zero_positions(self):
        fake = FakeBybit(positions=[
            {"symbol": "BTCUSDT", "side": "Buy", "size": "0.01"},
            {"symbol": "ETHUSDT", "side": "Sell", "size": "0.5"},
            {"symbol": "SOLUSDT", "side": "", "size": "0"},
        ])
        assert await backend_for(fake).open_symbols() == {"BTCUSDT", "ETHUSDT"}

    async def test_request_is_signed_over_the_query_string(self):
        fake = FakeBybit()
        await backend_for(fake).open_symbols()
        (request,) = fake.requests
        query = request.url.query.decode()
        assert query == "category=linear&settleCoin=USDT"
        assert request.headers["X-BAPI-SIGN"] == BybitBackend.sign(
            "sec", request.headers["X-BAPI-TIMESTAMP"], "key", query)


class TestErrors:
    @pytest.mark.parametrize("response", [
        httpx.Response(200, json={"retCode": 10001, "retMsg": "params error"}),
        httpx.Response(500, text="oops"),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=["unexpected"]),
    ])
    async def test_bad_responses_become_backend_error(self, response):
        with pytest.raises(BackendError):
            await backend_for(lambda request: response).submit(make_order())

    async def test_network_failure_becomes_backend_error(self):
        def handler(request):
            raise httpx.ConnectTimeout("timed out")

        with pytest.raises(BackendError):
            await backend_for(handler).submit(make_order())

    @pytest.mark.parametrize("result", [
        {"list": []},
        {"list": [{"lotSizeFilter": {}}]},
        {"list": [{"lotSizeFilter": {"qtyStep": "0", "minOrderQty": "0.001"}}]},
    ])
    async def test_unusable_lot_rules_become_backend_error(self, result):
        with pytest.raises(BackendError):
            await backend_for(lambda request: ok(result)).submit(make_order())

    async def test_error_message_never_contains_credentials(self):
        backend = backend_for(lambda request: httpx.Response(
            200, json={"retCode": 10003, "retMsg": "API key is invalid"}))
        with pytest.raises(BackendError) as excinfo:
            await backend.submit(make_order())
        assert "sec" not in str(excinfo.value).replace("secret", "")
        assert "key is invalid" in str(excinfo.value)


class TestConstruction:
    def test_keys_are_required(self):
        with pytest.raises(ValueError, match="BYBIT_API_KEY"):
            BybitBackend("", "")

    def test_defaults_to_testnet(self):
        backend = BybitBackend("key", "sec")
        assert str(backend._client.base_url).startswith("https://api-testnet.bybit.com")

    def test_mainnet_only_when_asked(self):
        backend = BybitBackend("key", "sec", testnet=False)
        assert str(backend._client.base_url).startswith("https://api.bybit.com")

    def test_get_backend_builds_bybit_from_config(self, monkeypatch):
        monkeypatch.setenv("BYBIT_API_KEY", "key")
        monkeypatch.setenv("BYBIT_API_SECRET", "sec")
        monkeypatch.delenv("BYBIT_TESTNET", raising=False)
        config = Config()
        assert config.bybit_testnet is True
        assert isinstance(get_backend("bybit", config), BybitBackend)

    def test_get_backend_without_keys_fails_fast(self, monkeypatch):
        monkeypatch.delenv("BYBIT_API_KEY", raising=False)
        monkeypatch.delenv("BYBIT_API_SECRET", raising=False)
        with pytest.raises(ValueError):
            get_backend("bybit")

    @pytest.mark.parametrize("value,expected", [
        ("1", True), ("true", True), ("", True),
        ("0", False), ("false", False), ("off", False),
    ])
    def test_testnet_flag_parsing(self, monkeypatch, value, expected):
        monkeypatch.setenv("BYBIT_TESTNET", value)
        assert Config().bybit_testnet is expected
