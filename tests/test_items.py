"""Tests for Item (Tile) trackers."""

import asyncio
from itertools import repeat

from aiohttp import ClientError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.life360.config_flow import Life360ConfigFlow
from homeassistant.setup import async_setup_component

from .test_init import DOMAIN, cfg_options, cir1, mem1

DEVICES = [
    {"id": "d1", "name": "Bike", "provider": "tile", "category": "BIKE",
     "state": {"battery": "HIGH"}, "typeData": {"authKey": "SECRET", "deviceId": "t1"}},
    {"id": "d2", "name": "Bag", "provider": "tile", "typeData": {}},
]
LOCATIONS = [{"deviceId": "d1", "latitude": 47.5, "longitude": 19.0, "accuracy": 12,
              "lastObserved": "2026-12-26T10:00:00Z"}]


@pytest.mark.parametrize("MockLife360", [{"aid1": {
    "get_circles": repeat([cir1]),
    "get_circle_members": repeat([mem1]),
    "get_circle_member": repeat(mem1),
}}], indirect=True)
async def test_item_trackers(hass, hass_storage, MockLife360, no_item_requests):
    """Items become trackers, keep data through errors, and omit authKey."""

    async def fake(session, auth, path, *args):
        return DEVICES if path == "/v6/devices" else LOCATIONS

    no_item_requests.side_effect = fake
    entry = MockConfigEntry(
        domain=DOMAIN, version=Life360ConfigFlow.VERSION, options=cfg_options(1, verbosity=3)
    )
    entry.add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    # No manual refresh: locations must arrive once the Circles have loaded
    for _ in range(50):
        await asyncio.sleep(0.1)
        await hass.async_block_till_done()
        state = hass.states.get("device_tracker.bike")
        if state and "latitude" in state.attributes:
            break
    items = entry.runtime_data.items_coordinator

    bike = hass.states.get("device_tracker.bike")
    assert bike.attributes["latitude"] == 47.5
    assert bike.attributes["battery"] == "HIGH"
    assert "SECRET" not in str(bike.as_dict())
    assert hass.states.get("device_tracker.bag").state == "unknown"

    no_item_requests.side_effect = ClientError
    await items.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("device_tracker.bike").state == "unavailable"
    assert items.data["d1"].latitude == 47.5
