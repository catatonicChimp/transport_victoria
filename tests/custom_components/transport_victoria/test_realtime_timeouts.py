"""Realtime request timeouts must behave like any other network error.

aiohttp raises a bare ``TimeoutError`` when ``ClientTimeout(total=...)`` expires.
That is not an ``aiohttp.ClientError``, so unconverted it escapes the callers'
network-error handlers, and one stalled request makes a whole watch unavailable
even though its scheduled departures are fine.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import custom_components.transport_victoria.config_flow as config_flow_module
import custom_components.transport_victoria.coordinator as coordinator_module
import custom_components.transport_victoria.realtime.client as client_module
from custom_components.transport_victoria.binary_sensor import (
    PTVDisruptionBinarySensor,
)
from custom_components.transport_victoria.const import (
    CONF_API_KEY,
    CONF_MODE,
    CONF_STOP_ID,
    DOMAIN,
    FEED_SERVICE_ALERTS,
    FEED_TRIP_UPDATES,
    MODE_METRO,
    MODE_VLINE,
)
from custom_components.transport_victoria.coordinator import PTVDataUpdateCoordinator
from custom_components.transport_victoria.realtime.client import (
    PTVRealtimeClient,
    feed_failed,
    feed_last_failure,
    invalidate_cache,
)

from tests.realtime_fixtures import load_bytes


class _ClientError(Exception):
    """Mirrors aiohttp.ClientError."""


class _ClientResponseError(_ClientError):
    """Mirrors aiohttp.ClientResponseError."""


class _ServerTimeoutError(_ClientError, TimeoutError):
    """Mirrors aiohttp.ServerTimeoutError: both a ClientError and a TimeoutError."""


class _NoopLimiter:
    async def acquire(self, key=None) -> None:
        return None


class _Response:
    """Times out on connect or while reading the body, or succeeds."""

    status = 200
    headers: dict[str, str] = {}

    def __init__(self, stall: str | None) -> None:
        self._stall = stall

    async def __aenter__(self):
        if self._stall == "connect":
            raise TimeoutError
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self) -> None:
        return None

    async def read(self) -> bytes:
        if self._stall == "body":
            raise TimeoutError
        return load_bytes("header_tick_0")


class _Session:
    def __init__(self, stall: str, feeds: tuple[str, ...]) -> None:
        self._stall = stall
        self._feeds = feeds

    def get(self, url: str, **kwargs) -> _Response:
        stalled = url.rsplit("/", 1)[1] in self._feeds
        return _Response(self._stall if stalled else None)


@pytest.fixture(autouse=True)
def _reset_client_state():
    invalidate_cache()
    yield
    invalidate_cache()


@pytest.fixture(autouse=True)
def _real_aiohttp_hierarchy(monkeypatch: pytest.MonkeyPatch) -> None:
    # The light env aliases aiohttp's errors to Exception, so its handlers would
    # catch a bare TimeoutError that the real ones miss.
    fake = SimpleNamespace(
        ClientError=_ClientError,
        ClientResponseError=_ClientResponseError,
        ServerTimeoutError=_ServerTimeoutError,
        ClientTimeout=lambda total: None,
    )
    for module in (client_module, coordinator_module, config_flow_module):
        monkeypatch.setattr(module, "aiohttp", fake)


def _watch(monkeypatch, feeds):
    entry = SimpleNamespace(
        entry_id="test-entry",
        data={CONF_API_KEY: "k", CONF_MODE: MODE_METRO, CONF_STOP_ID: "S1"},
        options={},
    )
    hass = SimpleNamespace(data={DOMAIN: {"rate_limiter": _NoopLimiter()}})
    coord = PTVDataUpdateCoordinator(hass, entry, 0, Path("unused.db"))
    coord._realtime_enabled = True
    coord._client = PTVRealtimeClient(
        "k", _Session("connect", feeds), rate_limiter=_NoopLimiter()
    )
    departure = SimpleNamespace(total_journey_minutes=5)

    async def _ready() -> str:
        return "ready"

    async def _departures(*args) -> list:
        return [departure]

    monkeypatch.setattr(coord, "_sync_realtime_client", lambda: None)
    monkeypatch.setattr(coord, "_fetch_schedule_state", _ready)
    monkeypatch.setattr(coord, "_build_direct_departures", _departures)
    return coord, departure


@pytest.mark.parametrize("stall", ["connect", "body"])
async def test_fetch_timeout_is_a_recorded_client_error(stall) -> None:
    client = PTVRealtimeClient(
        "k", _Session(stall, (FEED_TRIP_UPDATES,)), rate_limiter=_NoopLimiter()
    )
    with pytest.raises(_ClientError, match="metro/trip-updates"):
        await client.fetch_feed(MODE_METRO, FEED_TRIP_UPDATES)
    assert feed_last_failure(MODE_METRO, FEED_TRIP_UPDATES) is not None


@pytest.mark.parametrize("stall", ["connect", "body"])
async def test_key_validation_timeout_reports_cannot_connect(stall, monkeypatch) -> None:
    session = _Session(stall, (FEED_TRIP_UPDATES,))
    monkeypatch.setattr(
        config_flow_module, "async_get_clientsession", lambda hass: session
    )
    errors = await config_flow_module._validate_api_key(None, "k")
    assert errors == {"base": "cannot_connect"}


@pytest.mark.parametrize(
    "feeds",
    [
        (FEED_TRIP_UPDATES,),
        (FEED_SERVICE_ALERTS,),
        (FEED_TRIP_UPDATES, FEED_SERVICE_ALERTS),
    ],
)
async def test_watch_keeps_scheduled_departures_on_timeout(feeds, monkeypatch) -> None:
    coord, departure = _watch(monkeypatch, feeds)
    data = await coord._async_update_data()
    assert data.departures == [departure]


async def _poll(coord, feeds: tuple[str, ...]) -> None:
    """Poll once with ``feeds`` timing out, bypassing the cache (not the state)."""
    client_module._FEED_CACHE.clear()
    coord._client = PTVRealtimeClient(
        "k", _Session("connect", feeds), rate_limiter=_NoopLimiter()
    )
    coord.data = await coord._async_update_data()


async def test_disruption_is_unavailable_while_alerts_time_out(monkeypatch) -> None:
    coord, _ = _watch(monkeypatch, ())
    # The light env's CoordinatorEntity stub has no ``available``.
    monkeypatch.setattr(
        PTVDisruptionBinarySensor.__mro__[1], "available", True, raising=False
    )
    sensor = PTVDisruptionBinarySensor(coord, coord._entry)

    await _poll(coord, ())
    assert sensor.available is True
    await _poll(coord, (FEED_SERVICE_ALERTS,))
    assert sensor.available is False
    # Only the alerts feed matters to this sensor.
    await _poll(coord, (FEED_TRIP_UPDATES,))
    assert sensor.available is True


async def test_unavailable_feed_is_not_reported_as_failed() -> None:
    client = PTVRealtimeClient("k", _Session("connect", ()), rate_limiter=_NoopLimiter())
    with pytest.raises(client_module.FeedError):
        await client.fetch_feed(MODE_VLINE, FEED_SERVICE_ALERTS)
    assert feed_failed(MODE_VLINE, FEED_SERVICE_ALERTS) is False
