"""Duplicate filtering and the open-positions limit in the webhook flow."""

import os

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("TV_WEBHOOK_SECRET", "test-secret-12345")

from tv_relay.backends import BackendError
from tv_relay.dedupe import Deduper
from tv_relay.server import create_app

PAYLOAD = {
    "secret": "test-secret-12345",
    "strategy": "s1",
    "symbol": "BTCUSDT",
    "side": "buy",
    "size_usd": 500,
}


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class RecordingBackend:
    """Counts submitted orders; optionally reports open symbols or fails."""

    def __init__(self, open_symbols=None, fail=None):
        self.submitted = []
        self._open = open_symbols
        self._fail = fail
        if open_symbols is not None:
            self.open_symbols = self._open_symbols

    async def _open_symbols(self):
        return set(self._open)

    async def submit(self, order):
        self.submitted.append(order)
        if self._fail:
            raise self._fail
        return {"status": "recorded"}


@pytest.fixture
def make_client():
    clients = []

    def _make(backend=None, clock=None, window=60, max_open=0):
        app = create_app()
        client = TestClient(app)
        client.__enter__()
        clients.append(client)
        if backend is not None:
            app.state.backend = backend
        app.state.deduper = Deduper(window, clock or FakeClock())
        app.state.config.max_open_positions = max_open
        return client

    yield _make
    for client in clients:
        client.__exit__(None, None, None)


class TestDeduper:
    def test_remembers_inside_window_and_forgets_after(self):
        clock = FakeClock()
        deduper = Deduper(60, clock)
        assert deduper.seen_recently("a") is False
        deduper.record("a")
        assert deduper.seen_recently("a") is True
        clock.now += 59
        assert deduper.seen_recently("a") is True
        clock.now += 1
        assert deduper.seen_recently("a") is False

    def test_zero_window_disables_it(self):
        deduper = Deduper(0, FakeClock())
        deduper.record("a")
        assert deduper.seen_recently("a") is False


class TestDuplicateAlerts:
    def test_second_delivery_is_ignored_and_not_submitted(self, make_client):
        backend = RecordingBackend()
        client = make_client(backend)
        first = client.post("/webhook", json=PAYLOAD)
        second = client.post("/webhook", json=PAYLOAD)
        assert first.json()["status"] == "accepted"
        assert second.status_code == 200
        assert second.json()["status"] == "duplicate_ignored"
        assert second.json()["client_order_id"] == first.json()["client_order_id"]
        assert len(backend.submitted) == 1

    def test_same_alert_is_accepted_again_after_the_window(self, make_client):
        backend, clock = RecordingBackend(), FakeClock()
        client = make_client(backend, clock)
        client.post("/webhook", json=PAYLOAD)
        clock.now += 61
        assert client.post("/webhook", json=PAYLOAD).json()["status"] == "accepted"
        assert len(backend.submitted) == 2

    def test_different_alerts_are_not_duplicates(self, make_client):
        backend = RecordingBackend()
        client = make_client(backend)
        client.post("/webhook", json=PAYLOAD)
        client.post("/webhook", json={**PAYLOAD, "side": "sell"})
        client.post("/webhook", json={**PAYLOAD, "size_usd": 600})
        assert len(backend.submitted) == 3

    def test_window_zero_lets_every_delivery_through(self, make_client):
        backend = RecordingBackend()
        client = make_client(backend, window=0)
        client.post("/webhook", json=PAYLOAD)
        client.post("/webhook", json=PAYLOAD)
        assert len(backend.submitted) == 2

    def test_filter_rejected_alert_is_not_remembered(self, make_client):
        backend = RecordingBackend()
        client = make_client(backend)
        big = {**PAYLOAD, "size_usd": 99999999}
        assert client.post("/webhook", json=big).json()["status"] == "rejected"
        assert client.post("/webhook", json=big).json()["status"] == "rejected"
        assert backend.submitted == []

    def test_failed_submit_is_not_blindly_retried(self, make_client):
        """After a failed send the order may still have gone through."""
        backend = RecordingBackend(fail=BackendError("Bybit request failed: ReadTimeout"))
        client = make_client(backend)
        assert client.post("/webhook", json=PAYLOAD).status_code == 502
        assert client.post("/webhook", json=PAYLOAD).json()["status"] == "duplicate_ignored"
        assert len(backend.submitted) == 1


class TestBackendErrors:
    def test_backend_error_message_reaches_the_caller(self, make_client):
        client = make_client(RecordingBackend(fail=BackendError("Bybit error 10001: bad qty")))
        response = client.post("/webhook", json=PAYLOAD)
        assert response.status_code == 502
        assert "Bybit error 10001: bad qty" in response.json()["detail"]

    def test_unexpected_error_stays_generic(self, make_client):
        client = make_client(RecordingBackend(fail=RuntimeError("internal detail")))
        response = client.post("/webhook", json=PAYLOAD)
        assert response.status_code == 502
        assert "internal detail" not in response.text


class TestMaxOpenPositions:
    def test_new_symbol_is_rejected_at_the_limit(self, make_client):
        backend = RecordingBackend(open_symbols={"ETHUSDT", "SOLUSDT"})
        client = make_client(backend, max_open=2)
        body = client.post("/webhook", json=PAYLOAD).json()
        assert body["status"] == "rejected"
        assert body["rejected_by"] == "max_open_positions"
        assert backend.submitted == []

    def test_rejected_alert_can_be_sent_again_once_a_slot_frees(self, make_client):
        backend = RecordingBackend(open_symbols={"ETHUSDT", "SOLUSDT"})
        client = make_client(backend, max_open=2)
        client.post("/webhook", json=PAYLOAD)
        backend._open = {"ETHUSDT"}
        assert client.post("/webhook", json=PAYLOAD).json()["status"] == "accepted"

    def test_adding_to_an_open_symbol_is_allowed_at_the_limit(self, make_client):
        backend = RecordingBackend(open_symbols={"BTCUSDT", "ETHUSDT"})
        client = make_client(backend, max_open=2)
        assert client.post("/webhook", json=PAYLOAD).json()["status"] == "accepted"

    def test_below_the_limit_is_allowed(self, make_client):
        backend = RecordingBackend(open_symbols={"ETHUSDT"})
        client = make_client(backend, max_open=2)
        assert client.post("/webhook", json=PAYLOAD).json()["status"] == "accepted"

    def test_zero_means_no_limit_and_positions_are_not_fetched(self, make_client):
        class Exploding(RecordingBackend):
            async def _open_symbols(self):
                raise AssertionError("positions must not be fetched when the limit is off")

        backend = Exploding(open_symbols={"A", "B", "C"})
        client = make_client(backend, max_open=0)
        assert client.post("/webhook", json=PAYLOAD).json()["status"] == "accepted"

    def test_backend_without_positions_is_not_limited(self, make_client):
        backend = RecordingBackend()  # no open_symbols method, like dryrun
        client = make_client(backend, max_open=1)
        assert client.post("/webhook", json=PAYLOAD).json()["status"] == "accepted"

    def test_positions_lookup_failure_sends_no_order(self, make_client):
        class Down(RecordingBackend):
            async def _open_symbols(self):
                raise BackendError("Bybit request failed: ConnectTimeout")

        backend = Down(open_symbols=set())
        client = make_client(backend, max_open=2)
        assert client.post("/webhook", json=PAYLOAD).status_code == 502
        assert backend.submitted == []
        # the alert was never sent, so a retry must not be treated as a duplicate
        assert client.post("/webhook", json=PAYLOAD).status_code == 502
