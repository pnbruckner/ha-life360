"""Life360 Items (Tile trackers).

The life360 library doesn't cover these endpoints, so they're called directly.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import logging
from typing import Any
from uuid import uuid4

from aiohttp import ClientError, ClientSession

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .const import DOMAIN
from .coordinator import L360ConfigEntry

_LOGGER = logging.getLogger(__name__)

_BASE = "https://api-cloudfront.life360.com"
_USER_AGENT = "com.life360.android.safetymapd/KOKO/23.50.0 android/13"
_DEVICES_CE_TYPE = "com.life360.device.devices.v1"
_LOCATIONS_CE_TYPE = "com.life360.cloud.platform.devices.locations.v1"
ITEMS_UPDATE_INTERVAL = timedelta(minutes=5)


@dataclass(frozen=True)
class ItemData:
    """One Item. Only the fields listed here are kept (never the Tile authKey)."""

    name: str
    category: str | None = None
    battery: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    accuracy: float = 0
    last_seen: str | None = None


async def _get(
    session: ClientSession,
    authorization: str,
    path: str,
    ce_type: str,
    circle_id: str | None = None,
    params: list[tuple[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Send a GET request and return data.items."""
    device_id = str(uuid4())
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    headers = {
        "accept": "application/json",
        "authorization": authorization,
        "cache-control": "no-cache",
        "user-agent": _USER_AGENT,
        "ce-type": ce_type,
        "ce-specversion": "1.0",
        "ce-id": str(uuid4()),
        "ce-time": now.replace("+00:00", "Z"),
        "ce-source": f"/ANDROID/13/Google-Pixel-7/{device_id}",
    }
    if circle_id:
        headers["circleid"] = circle_id
    async with session.get(_BASE + path, headers=headers, params=params) as resp:
        resp.raise_for_status()
        return (await resp.json())["data"]["items"]


_ERRORS = (ClientError, TimeoutError, ValueError, KeyError, TypeError)


class ItemsDataUpdateCoordinator(DataUpdateCoordinator[dict[str, ItemData]]):
    """Fetch Items for all accounts."""

    def __init__(self, hass: HomeAssistant, entry: L360ConfigEntry) -> None:
        """Initialize."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} items",
            update_interval=ITEMS_UPDATE_INTERVAL,
        )
        self.data = {}
        self._circle_ids: set[str] | None = None

    @callback
    def circles_updated(self) -> None:
        """Refresh at startup and whenever the set of Circles changes."""
        circle_ids = set(self.config_entry.runtime_data.coordinator.data.circles)
        if circle_ids != self._circle_ids:
            self._circle_ids = circle_ids
            self.config_entry.async_create_background_task(
                self.hass, self.async_refresh(), "Get Items"
            )

    async def _async_update_data(self) -> dict[str, ItemData]:
        """Fetch Items and their locations."""
        coordinator = self.config_entry.runtime_data.coordinator
        items: dict[str, ItemData] = {}
        accounts = coordinator.account_sessions()
        succeeded = failed = 0

        for aid, session, authorization in accounts:
            try:
                devices = await _get(
                    session, authorization, "/v6/devices", _DEVICES_CE_TYPE
                )
                found: dict[str, ItemData] = {}
                aliases: dict[str, str] = {}
                for dev in devices:
                    if dev.get("provider") != "tile":
                        continue
                    # Start from the previous data so a location isn't lost
                    found[dev["id"]] = replace(
                        self.data.get(dev["id"]) or ItemData(dev["name"]),
                        name=dev["name"],
                        category=dev.get("category"),
                        battery=(dev.get("state") or {}).get("battery"),
                    )
                    # Locations may be keyed by the Tile's own ID
                    if tile_id := (dev.get("typeData") or {}).get("deviceId"):
                        aliases[tile_id] = dev["id"]
            except _ERRORS as err:
                failed += 1
                _LOGGER.debug("Could not get Items: %s", type(err).__name__)
                continue
            succeeded += 1
            items.update(found)
            if not found:
                continue

            for cid, circle in coordinator.data.circles.items():
                if aid not in circle.aids:
                    continue
                try:
                    locations = await _get(
                        session,
                        authorization,
                        "/v5/circles/devices/locations",
                        _LOCATIONS_CE_TYPE,
                        cid,
                        [("providers[]", "tile")],
                    )
                    for loc in locations:
                        key = aliases.get(loc["deviceId"], loc["deviceId"])
                        if not (item := items.get(key)):
                            continue
                        items[key] = replace(
                            item,
                            latitude=float(loc["latitude"]),
                            longitude=float(loc["longitude"]),
                            accuracy=float(loc.get("accuracy") or 0),
                            last_seen=loc.get("lastObserved"),
                        )
                except _ERRORS as err:
                    _LOGGER.debug(
                        "Could not get Item locations: %s", type(err).__name__
                    )

        if failed and not succeeded:
            raise UpdateFailed("Could not get Items from Life360")
        # Don't drop Items just because one account's request failed
        return {**self.data, **items} if failed else items
