"""Test Life360 devices (e.g., pet trackers.)

The replies below have the same shape as real ones, but all values are made up.
"""

from collections.abc import Callable
from datetime import timedelta
from itertools import repeat
from typing import Any
from unittest.mock import MagicMock

from custom_components.life360.config_flow import Life360ConfigFlow
from custom_components.life360.const import ATTRIBUTION, DOMAIN
from custom_components.life360.devices import DEVICES_UPDATE_INTERVAL
from freezegun.api import FrozenDateTimeFactory
from life360 import LoginError, NotModified, RateLimited
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from homeassistant.const import STATE_HOME, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from .test_init import cfg_options, cir1, mem1  # noqa: TID251

DID = "dr01234567-89ab-cdef-0123-456789abcdef"
TRACKER = "device_tracker.life360_rex"
BATTERY = "sensor.life360_rex_battery_level"
DEVICES_PATH = "/v6/devices"
LOCATIONS_PATH = "/v5/circles/devices/locations"


def raw_device(provider: str = "jiobit", did: str = DID) -> dict[str, Any]:
    """Return an item from a /v6/devices reply."""
    return {
        "id": did,
        "owners": [
            {
                "created": "2025-11-20T01:02:03.000Z",
                "userId": "u1",
                "integrationId": "i1",
            }
        ],
        "modified": "2026-09-01T01:02:03.000Z",
        "type": "tracker",
        "name": "Rex",
        "provider": provider,
        "typeData": {
            "manufacturer": "Jiobit",
            "hardwareModel": "Model",
            "productCode": "LASSEN1",
            "firmwareVersion": "1.2.3",
            "deviceId": "0123456789abcdef",
            "authKey": "SECRET-AUTH-KEY",
            "iccid": "SECRET-ICCID",
            "lfid": "SECRET-LFID",
        },
        "activationState": "activated",
        "category": "PET",
        "avatar": "https://example.com/rex.png",
    }


def raw_loc(**changes: Any) -> dict[str, Any]:
    """Return an item from a /v5/circles/devices/locations reply."""
    return {
        "deviceId": DID,
        "latitude": 32.87336,
        "longitude": -117.22743,
        "accuracy": 38.099998474121,
        "lastObserved": "2026-12-27T18:55:00.000Z",
        "batteryLevel": 42,
        "batteryCharging": False,
        "wifiConnected": True,
        "speed": -1,
        "updated": "2026-12-27T18:56:30.000Z",
        "state": {
            "powerSaving": {"time": "2026-12-27T18:55:00.000Z", "enabled": False},
            "online": {"time": "2026-12-27T18:56:30.000Z", "connected": False},
            "wifi": {
                "time": "2026-12-27T18:55:00.000Z",
                "connected": True,
                "ssid": "x",
            },
        },
        "owners": [{"userId": "u1"}],
        "provider": "jiobit",
        "type": "tracker",
    } | changes


class Server:
    """Stand in for the Life360 server's device endpoints."""

    def __init__(self) -> None:
        """Initialize."""
        self.devices: list[dict[str, Any]] | Exception = [raw_device()]
        self.locs: list[dict[str, Any]] | Exception = [raw_loc()]
        self.calls: list[tuple[str, bool, dict[str, Any]]] = []

    def paths(self) -> list[str]:
        """Return the paths requested since the last time this was called."""
        paths = [url.partition(".com")[2] for url, _, _ in self.calls]
        self.calls.clear()
        return paths

    async def request(
        self, url: str, raise_not_modified: bool, **kwargs: Any
    ) -> dict[str, Any]:
        """Stand in for Life360._request."""
        self.calls.append((url, raise_not_modified, kwargs))
        result = self.devices if url.endswith(DEVICES_PATH) else self.locs
        if isinstance(result, Exception):
            raise result
        return {"data": {"items": result}}


@pytest.fixture
def server(MockLife360: MagicMock) -> Server:
    """Make each mocked Life360 instance answer device requests."""
    server = Server()
    new_api: Callable[..., Any] = MockLife360.side_effect

    def new_api_w_devices(*args: Any, **kwargs: Any) -> Any:
        api = new_api(*args, **kwargs)
        api._request.side_effect = server.request  # noqa: SLF001
        return api

    MockLife360.side_effect = new_api_w_devices
    return server


async def setup(hass: HomeAssistant) -> MockConfigEntry:
    """Set up integration with one account."""
    hass.config.latitude = 32.87336
    hass.config.longitude = -117.22743
    assert await async_setup_component(hass, "zone", {})
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=Life360ConfigFlow.VERSION,
        options=cfg_options(1, verbosity=3),
    )
    entry.add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


async def next_update(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    after: timedelta | None = None,
) -> None:
    """Move time forward to the next devices update."""
    freezer.tick(after or DEVICES_UPDATE_INTERVAL + timedelta(seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


ONE_CIRCLE = {
    "aid1": {
        "get_circles": repeat([cir1]),
        "get_circle_members": repeat([mem1]),
        "get_circle_member": repeat(mem1),
    }
}


@pytest.mark.parametrize("MockLife360", [ONE_CIRCLE], indirect=True)
async def test_pet_tracker(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, server: Server
) -> None:
    """Test that a pet tracker gets a device tracker & a battery sensor."""
    await setup(hass)

    # One request for each endpoint, with the headers they need.
    (dev_url, _, dev_kwargs), (loc_url, loc_not_mod, loc_kwargs) = server.calls
    assert dev_url.endswith(DEVICES_PATH)
    assert loc_url.endswith(LOCATIONS_PATH)
    assert not loc_not_mod
    for kwargs, ce_type in (
        (dev_kwargs, "com.life360.device.devices.v1"),
        (loc_kwargs, "com.life360.cloud.platform.devices.locations.v1"),
    ):
        headers = kwargs["headers"]
        assert headers["ce-type"] == ce_type
        assert headers["ce-specversion"] == "1.0"
        assert headers["ce-id"]
        assert headers["ce-time"].endswith("Z")
        assert headers["ce-source"].startswith("/ANDROID/")
    assert loc_kwargs["headers"]["circleid"] == cir1["id"]
    assert loc_kwargs["params"] == [("providers[]", "jiobit")]

    state = hass.states.get(TRACKER)
    assert state
    assert state.state == STATE_HOME
    attrs = state.attributes
    assert attrs["friendly_name"] == "Life360 Rex"
    assert attrs["entity_picture"] == "https://example.com/rex.png"
    assert attrs["attribution"] == ATTRIBUTION
    assert attrs["latitude"] == 32.87336
    assert attrs["longitude"] == -117.22743
    assert attrs["gps_accuracy"] == 38.1
    assert attrs["battery_level"] == 42
    assert attrs["battery_charging"] is False
    assert attrs["wifi_on"] is True
    assert attrs["category"] == "PET"
    assert attrs["provider"] == "jiobit"
    assert dt_util.as_utc(attrs["last_seen"]) == dt_util.parse_datetime(
        "2026-12-27T18:55:00Z"
    )

    state = hass.states.get(BATTERY)
    assert state
    assert state.state == "42.0"
    assert state.attributes["friendly_name"] == "Life360 Rex battery level"
    assert state.attributes["unit_of_measurement"] == "%"

    # None of the device's secrets end up in a state.
    assert "SECRET" not in str([s.as_dict() for s in hass.states.async_all()])

    # The Member entities are not affected.
    assert hass.states.get("binary_sensor.life360_online_aid1").state == STATE_ON
    assert hass.states.get("device_tracker.life360_first1_last1")


@pytest.mark.parametrize("MockLife360", [ONE_CIRCLE], indirect=True)
async def test_updates(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, server: Server
) -> None:
    """Test updates, including when data has not changed or cannot be retrieved."""
    await setup(hass)
    assert server.paths() == [DEVICES_PATH, LOCATIONS_PATH]

    # New location: only the locations are requested, and ETag is now used.
    server.locs = [raw_loc(latitude=40.0, batteryLevel=41)]
    await next_update(hass, freezer)
    assert [
        (url.partition(".com")[2], not_mod) for url, not_mod, _ in server.calls
    ] == [(LOCATIONS_PATH, True)]
    server.calls.clear()
    assert hass.states.get(TRACKER).state == "not_home"
    assert hass.states.get(TRACKER).attributes["latitude"] == 40.0
    assert hass.states.get(BATTERY).state == "41.0"

    # Not modified, or a server error: keep what we have.
    for exc in (NotModified(), LoginError("forbidden")):
        server.locs = exc
        await next_update(hass, freezer)
        assert hass.states.get(TRACKER).attributes["latitude"] == 40.0
        assert hass.states.get(BATTERY).state == "41.0"
    assert server.paths() == [LOCATIONS_PATH, LOCATIONS_PATH]

    # After a login error, no requests are made for a while, and the account is not
    # disabled.
    server.locs = [raw_loc(batteryLevel=40)]
    await next_update(hass, freezer)
    assert server.paths() == []
    assert hass.states.get("binary_sensor.life360_online_aid1").state == STATE_ON
    await next_update(hass, freezer, timedelta(minutes=31))
    assert server.paths() == [LOCATIONS_PATH]
    assert hass.states.get(BATTERY).state == "40.0"

    # Same when rate limited, for at least as long as the server asked for.
    server.locs = RateLimited("too many requests", 3600)
    await next_update(hass, freezer)
    assert server.paths() == [LOCATIONS_PATH]
    server.locs = [raw_loc(batteryLevel=39)]
    await next_update(hass, freezer, timedelta(minutes=45))
    assert server.paths() == []
    assert hass.states.get(BATTERY).state == "40.0"
    await next_update(hass, freezer, timedelta(minutes=20))
    assert server.paths() == [LOCATIONS_PATH]
    assert hass.states.get(BATTERY).state == "39.0"

    # No battery level or location.
    server.locs = [raw_loc(batteryLevel=-1)]
    await next_update(hass, freezer)
    assert hass.states.get(BATTERY).state == STATE_UNKNOWN
    server.locs = []
    await next_update(hass, freezer)
    assert hass.states.get(TRACKER).state == STATE_UNKNOWN
    assert hass.states.get(BATTERY).state == STATE_UNKNOWN


@pytest.mark.parametrize("MockLife360", [ONE_CIRCLE], indirect=True)
async def test_devices_come_and_go(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, server: Server
) -> None:
    """Test that only supported devices get entities, and removed ones lose them."""
    server.devices = [raw_device("tile", "tile1"), raw_device("life360", "phone1")]
    server.locs = [raw_loc(deviceId="phone1", provider="life360", type="phone")]
    await setup(hass)
    # No supported devices, so no need to ask for locations.
    assert server.paths() == [DEVICES_PATH]
    assert not hass.states.get(TRACKER)
    assert not hass.states.get(BATTERY)

    # A pet tracker is added to the account. It is found at the next devices update.
    server.devices = [raw_device()]
    server.locs = [raw_loc()]
    await next_update(hass, freezer, timedelta(hours=6, seconds=1))
    assert server.paths() == [DEVICES_PATH, LOCATIONS_PATH]
    assert hass.states.get(TRACKER).state == STATE_HOME
    assert hass.states.get(BATTERY).state == "42.0"

    # The devices list cannot be retrieved: keep the device.
    server.devices = LoginError("forbidden")
    await next_update(hass, freezer, timedelta(hours=6, seconds=1))
    assert hass.states.get(TRACKER).state == STATE_HOME

    # And then it is removed from the account. Like for Members, the entities are
    # removed, but stay in the entity registry.
    server.devices = []
    await next_update(hass, freezer, timedelta(hours=6, seconds=1))
    for entity_id in (TRACKER, BATTERY):
        state = hass.states.get(entity_id)
        assert state.state == STATE_UNAVAILABLE
        assert state.attributes["restored"]


@pytest.mark.parametrize("MockLife360", [ONE_CIRCLE], indirect=True)
async def test_unload(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, server: Server
) -> None:
    """Test that no more requests are made once the config entry is unloaded."""
    entry = await setup(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    server.calls.clear()
    await next_update(hass, freezer)
    assert server.paths() == []
