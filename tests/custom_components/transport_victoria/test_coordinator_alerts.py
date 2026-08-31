"""Watch coordinator handling of unavailable service-alerts feeds.

The realtime client flags an alerts feed as ``unavailable`` when the portal does
not publish it for the mode (V/Line) or the key lacks the portal product (bus,
and regional-bus via the shared bus feed). For a watch that is an expected
state: it must not log a warning on every poll, nor report the realtime status
as degraded while trip updates are healthy. Genuine failures must still do both.

These tests drive the real client against a fake HTTP session.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.transport_victoria.const import (
    CONF_API_KEY,
    CONF_MODE,
    CONF_STOP_ID,
    DOMAIN,
    MODE_BUS,
    MODE_METRO,
    MODE_REGIONAL_BUS,
    MODE_VLINE,
)
from custom_components.transport_victoria.coordinator import PTVDataUpdateCoordinator
from custom_components.transport_victoria.realtime.client import (
    PTVRealtimeClient,
    invalidate_cache,
)
from custom_components.transport_victoria.sensor import PTVDiagnosticsSensor

from tests.realtime_fixtures import load_bytes

COORDINATOR_LOGGER = "custom_components.transport_victoria.coordinator"
CLIENT_LOGGER = "custom_components.transport_victoria.realtime.client"


class _NoopLimiter:
    async def acquire(self, key=None) -> None:
        return None


class _Response:
    headers: dict[str, str] = {}

    def __init__(self, status: int) -> None:
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def read(self) -> bytes:
        return load_bytes("header_tick_0")


class _Session:
    """Serves trip updates with a 200 and service alerts with a set status."""

    def __init__(self, alerts_status: int) -> None:
        self.alerts_status = alerts_status
        self.alert_calls = 0

    def get(self, url: str, **kwargs) -> _Response:
        if url.endswith("/service-alerts"):
            self.alert_calls += 1
            return _Response(self.alerts_status)
        return _Response(200)


@pytest.fixture(autouse=True)
def _reset_client_state():
    invalidate_cache()
    yield
    invalidate_cache()


def _coordinator(
    mode: str, session: _Session, monkeypatch: pytest.MonkeyPatch
) -> PTVDataUpdateCoordinator:
    entry = SimpleNamespace(
        entry_id="test-entry",
        data={CONF_API_KEY: "k", CONF_MODE: mode, CONF_STOP_ID: "S1"},
        options={},
    )
    hass = SimpleNamespace(data={DOMAIN: {"rate_limiter": _NoopLimiter()}})
    coord = PTVDataUpdateCoordinator(hass, entry, 0, Path("unused.db"))
    coord._realtime_enabled = True
    coord._client = PTVRealtimeClient("k", session, rate_limiter=_NoopLimiter())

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


def _warnings(caplog: pytest.LogCaptureFixture, logger: str) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == logger and r.levelno >= logging.WARNING
    ]


@pytest.mark.parametrize(
    ("mode", "client_hints", "requests"),
    [
        (MODE_BUS, 1, 2),  # re-probed each poll, hinted once
        (MODE_REGIONAL_BUS, 1, 2),  # resolves to the bus feed
        (MODE_VLINE, 0, 0),  # never published, never requested
    ],
)
async def test_unavailable_alerts_are_not_a_failure(
    mode, client_hints, requests, monkeypatch, caplog
) -> None:
    session = _Session(alerts_status=403)
    coord = _coordinator(mode, session, monkeypatch)

    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            data = await coord._async_update_data()

    assert data.alerts == []
    assert coord.last_http_error is None
    assert _status(coord) == "ok"
    assert _warnings(caplog, COORDINATOR_LOGGER) == []
    assert len(_warnings(caplog, CLIENT_LOGGER)) == client_hints
    assert session.alert_calls == requests


async def test_bus_alerts_recover_once_product_enabled(monkeypatch) -> None:
    session = _Session(alerts_status=403)
    coord = _coordinator(MODE_BUS, session, monkeypatch)

    await coord._async_update_data()
    assert coord.last_alerts_fetch_at is None

    session.alerts_status = 200
    await coord._async_update_data()
    assert coord.last_alerts_fetch_at is not None


@pytest.mark.parametrize("status", [403, 500])
async def test_genuine_alerts_failure_still_degrades(
    status, monkeypatch, caplog
) -> None:
    coord = _coordinator(MODE_METRO, _Session(alerts_status=status), monkeypatch)

    with caplog.at_level(logging.WARNING):
        await coord._async_update_data()

    assert coord.last_http_error == status
    assert _status(coord) == "degraded"
    assert _warnings(caplog, COORDINATOR_LOGGER) == [f"Alerts fetch failed ({status})"]
