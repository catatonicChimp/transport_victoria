"""Realtime Status must reflect network errors, not just HTTP errors.

A dropped connection or DNS failure carries no HTTP status. The watch still
serves scheduled departures, so the diagnostic sensor is the only signal that
realtime is down: it must not stay "ok" on the strength of an earlier success.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import custom_components.transport_victoria.coordinator as coordinator_module
from custom_components.transport_victoria.const import (
    CONF_API_KEY,
    CONF_MODE,
    CONF_STOP_ID,
    DOMAIN,
    FEED_SERVICE_ALERTS,
    FEED_TRIP_UPDATES,
    MODE_METRO,
)
from custom_components.transport_victoria.coordinator import PTVDataUpdateCoordinator
from custom_components.transport_victoria.sensor import PTVDiagnosticsSensor


class _ClientError(Exception):
    """Stands in for aiohttp.ClientError."""


class _ClientResponseError(_ClientError):
    """Stands in for aiohttp.ClientResponseError."""

    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status


class _NoopLimiter:
    async def acquire(self) -> None:
        return None


class _Client:
    """Returns an empty feed, or raises the error set for that feed type."""

    def __init__(self) -> None:
        self.errors: dict[str, Exception] = {}

    async def fetch_feed(self, mode: str, feed_type: str) -> object:
        if feed_type in self.errors:
            raise self.errors[feed_type]
        return SimpleNamespace(entity=[])


@pytest.fixture
def client() -> _Client:
    return _Client()


@pytest.fixture
def coord(client: _Client, monkeypatch: pytest.MonkeyPatch) -> PTVDataUpdateCoordinator:
    # The light env aliases every aiohttp error to Exception, which would send
    # network errors to the HTTP handler. Restore the real class hierarchy.
    monkeypatch.setattr(
        coordinator_module,
        "aiohttp",
        SimpleNamespace(
            ClientError=_ClientError, ClientResponseError=_ClientResponseError
        ),
    )
    entry = SimpleNamespace(
        entry_id="test-entry",
        data={CONF_API_KEY: "k", CONF_MODE: MODE_METRO, CONF_STOP_ID: "S1"},
        options={},
    )
    hass = SimpleNamespace(data={DOMAIN: {"rate_limiter": _NoopLimiter()}})
    coord = PTVDataUpdateCoordinator(hass, entry, 0, Path("unused.db"))
    coord._realtime_enabled = True
    coord._client = client

    # Only the realtime section is under test: pin the capability and schedule.
    async def _ready() -> str:
        return "ready"

    async def _no_departures(*args) -> list:
        return []

    monkeypatch.setattr(coord, "_sync_realtime_client", lambda: None)
    monkeypatch.setattr(coord, "_fetch_schedule_state", _ready)
    monkeypatch.setattr(coord, "_build_direct_departures", _no_departures)
    return coord


def _status(coord: PTVDataUpdateCoordinator) -> str:
    return PTVDiagnosticsSensor(coord, coord._entry).native_value


@pytest.mark.parametrize(
    "failing",
    [
        (FEED_TRIP_UPDATES,),
        (FEED_SERVICE_ALERTS,),
        (FEED_TRIP_UPDATES, FEED_SERVICE_ALERTS),
    ],
)
async def test_network_error_degrades_then_recovers(failing, coord, client) -> None:
    await coord._async_update_data()
    assert _status(coord) == "ok"

    client.errors = {feed: _ClientError("DNS failure") for feed in failing}
    # Polled twice: the state must hold for the whole outage.
    for _ in range(2):
        await coord._async_update_data()
        assert _status(coord) == "degraded"
        assert coord.last_network_error == "DNS failure"
        assert coord.last_http_error is None

    client.errors = {}
    await coord._async_update_data()
    assert _status(coord) == "ok"
    assert coord.last_network_error is None


async def test_network_error_before_any_success_is_offline(coord, client) -> None:
    client.errors = {FEED_TRIP_UPDATES: _ClientError("DNS failure")}
    await coord._async_update_data()
    assert _status(coord) == "offline"


async def test_network_error_without_message_still_degrades(coord, client) -> None:
    await coord._async_update_data()
    client.errors = {FEED_TRIP_UPDATES: _ClientError()}
    await coord._async_update_data()
    assert _status(coord) == "degraded"
    assert coord.last_network_error == "_ClientError"


async def test_network_error_exposed_as_attribute(coord, client) -> None:
    client.errors = {FEED_TRIP_UPDATES: _ClientError("DNS failure")}
    coord.data = await coord._async_update_data()
    attrs = PTVDiagnosticsSensor(coord, coord._entry).extra_state_attributes
    assert attrs["last_network_error"] == "DNS failure"


@pytest.mark.parametrize("error", [_ClientError("DNS failure"), _ClientResponseError(503)])
async def test_disabling_realtime_clears_earlier_error(error, coord, client) -> None:
    await coord._async_update_data()
    client.errors = {FEED_TRIP_UPDATES: error}
    await coord._async_update_data()
    assert _status(coord) == "degraded"

    coord._realtime_enabled = False
    await coord._async_update_data()
    assert _status(coord) == "ok"
    assert coord.last_http_error is None
    assert coord.last_network_error is None
