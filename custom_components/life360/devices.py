"""Life360 devices that are not Members' phones (e.g., Jiobit pet trackers).

These are not Circle Members, so the Member endpoints never return them. They come
from two other endpoints, which the life360 package does not cover:

    GET /v6/devices                    name, provider, category, avatar
    GET /v5/circles/devices/locations  location, battery, Wi-Fi, etc.

Both need CloudEvents style "ce-*" request headers. The second one also needs a
"circleid" header, and supports the same "l360-etag" scheme as the Member endpoints,
so most polls are answered with 304 Not Modified.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import Any, NewType, NoReturn, Self, override
from uuid import uuid4

from life360 import (
    Life360,
    Life360Error,
    LoginError,
    NotModified,
    RateLimited,
    Unauthorized,
)
from life360.const import HOST

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .coordinator import CirclesMembersDataUpdateCoordinator, L360ConfigEntry
from .helpers import AccountID, CircleData, CircleID

_LOGGER = logging.getLogger(__name__)

# Only providers whose data has actually been seen are requested. Tile devices are
# reported to use the same endpoints, but that has not been verified.
PROVIDERS = ("jiobit",)

DEVICES_UPDATE_INTERVAL = timedelta(minutes=2)
_DETAILS_UPDATE_INTERVAL = timedelta(hours=6)
_DETAILS_RETRY_INTERVAL = timedelta(minutes=10)
_RATE_LIMITED_HOLD_OFF = timedelta(minutes=10)
_LOGIN_ERROR_HOLD_OFF = timedelta(minutes=30)

_DEVICES_URL = f"https://{HOST}/v6/devices"
_DEVICES_CE_TYPE = "com.life360.device.devices.v1"
_LOCATIONS_URL = f"https://{HOST}/v5/circles/devices/locations"
_LOCATIONS_CE_TYPE = "com.life360.cloud.platform.devices.locations.v1"

DeviceID = NewType("DeviceID", str)


@dataclass(frozen=True)
class DeviceDetails:
    """Life360 device "static" details."""

    name: str
    provider: str
    category: str | None = None
    entity_picture: str | None = None

    @classmethod
    def from_server(cls, raw_device: Mapping[str, Any]) -> Self:
        """Initialize from device's data from server.

        Only these fields are kept. In particular, typeData (which has the device's
        auth key & SIM ID) is not.
        """
        return cls(
            raw_device.get("name") or "No Name",
            raw_device["provider"],
            raw_device.get("category") or None,
            raw_device.get("avatar") or None,
        )


@dataclass(frozen=True)
class DeviceLocation:
    """Life360 device location data."""

    latitude: float
    longitude: float
    gps_accuracy: float  # meters
    last_seen: datetime | None = None
    battery_charging: bool | None = None
    battery_level: float | None = None
    wifi_on: bool | None = None

    @classmethod
    def from_server(cls, raw_loc: Mapping[str, Any]) -> Self:
        """Initialize from device's location data from server.

        Raises KeyError, TypeError or ValueError if data is missing or malformed.
        """
        last_seen: datetime | None = None
        if last_observed := raw_loc.get("lastObserved"):
            if parsed := dt_util.parse_datetime(last_observed):
                last_seen = dt_util.as_utc(parsed)
        battery_level = raw_loc.get("batteryLevel")
        if battery_level is not None and (battery_level := float(battery_level)) < 0:
            battery_level = None
        return cls(
            float(raw_loc["latitude"]),
            float(raw_loc["longitude"]),
            # Unlike for Members, accuracy is already in meters.
            round(float(raw_loc.get("accuracy") or 0), 1),
            last_seen,
            raw_loc.get("batteryCharging"),
            battery_level,
            raw_loc.get("wifiConnected"),
        )


@dataclass(frozen=True)
class DeviceData:
    """Life360 device data."""

    details: DeviceDetails
    loc: DeviceLocation | None = None


class _HoldOff(Exception):
    """Stop making requests for a while."""


class DevicesDataUpdateCoordinator(DataUpdateCoordinator[dict[DeviceID, DeviceData]]):
    """Devices data update coordinator."""

    config_entry: L360ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: L360ConfigEntry,
        coordinator: CirclesMembersDataUpdateCoordinator,
    ) -> None:
        """Initialize data update coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name="Devices",
            update_interval=DEVICES_UPDATE_INTERVAL,
            always_update=False,
        )
        self.data = {}
        self._coordinator = coordinator
        self._details: dict[DeviceID, DeviceDetails] = {}
        self._details_updated: datetime | None = None
        self._unknown_device_seen = False
        self._locs: dict[CircleID, dict[DeviceID, DeviceLocation]] = {}
        self._hold_off_until: datetime | None = None
        # Stands in for the phone's ID in the ce-source header.
        self._source_id = str(uuid4())
        self._cids = set(coordinator.data.circles)

    @callback
    def circles_updated(self) -> None:
        """Update now, instead of at the next interval, if the Circles have changed."""
        if (cids := set(self._coordinator.data.circles)) == self._cids:
            return
        self._cids = cids
        self._details_updated = None
        self.config_entry.async_create_background_task(
            self.hass, self.async_refresh(), "Get devices"
        )

    @override
    async def _async_update_data(self) -> dict[DeviceID, DeviceData]:
        """Fetch the latest data from the source.

        Never raises. If data cannot be retrieved, the previous data is kept, so the
        entities keep showing the last known location (and when it was seen.)
        """
        now = dt_util.utcnow()
        if self._hold_off_until:
            if now < self._hold_off_until:
                return self.data
            self._hold_off_until = None

        circles = self._coordinator.data.circles
        if not circles:
            # No enabled accounts (or none that can see a Circle.)
            self._details = {}
            self._details_updated = None
            self._locs = {}
            return {}
        try:
            if self._details_update_due(now):
                await self._update_details(circles.values(), now)
            if self._details:
                await self._update_locs(circles)
        except _HoldOff:
            return self.data

        locs: dict[DeviceID, DeviceLocation] = {}
        for circle_locs in self._locs.values():
            for did, loc in circle_locs.items():
                if did not in locs or _newer(loc, locs[did]):
                    locs[did] = loc
        return {
            did: DeviceData(details, locs.get(did))
            for did, details in self._details.items()
        }

    def _details_update_due(self, now: datetime) -> bool:
        """Return if it is time to get the list of devices."""
        if self._details_updated is None:
            return True
        age = now - self._details_updated
        if self._unknown_device_seen and age >= _DETAILS_RETRY_INTERVAL:
            return True
        return age >= _DETAILS_UPDATE_INTERVAL

    async def _update_details(
        self, circles: Iterable[CircleData], now: datetime
    ) -> None:
        """Get the devices each account can see."""
        aids: set[AccountID] = set()
        for circle in circles:
            aids |= circle.aids

        details: dict[DeviceID, DeviceDetails] = {}
        requests = failures = 0
        for aid in aids:
            if not (api := self._coordinator.acct_api(aid)):
                continue
            requests += 1
            raw_devices = await self._get_items(
                api, _DEVICES_URL, _DEVICES_CE_TYPE, raise_not_modified=False
            )
            if raw_devices is None:
                failures += 1
                continue
            for raw_device in raw_devices:
                try:
                    if raw_device["provider"] not in PROVIDERS:
                        continue
                    did = DeviceID(raw_device["id"])
                    details[did] = DeviceDetails.from_server(raw_device)
                except (KeyError, TypeError):
                    _LOGGER.debug("Ignoring device with unexpected data")

        if not requests or failures == requests:
            return
        # Don't drop devices just because one of the accounts could not be queried.
        self._details = (self._details | details) if failures else details
        self._details_updated = now
        self._unknown_device_seen = False

    async def _update_locs(self, circles: Mapping[CircleID, CircleData]) -> None:
        """Get device locations for each Circle."""
        for cid in set(self._locs) - set(circles):
            del self._locs[cid]

        for cid, circle in circles.items():
            for aid in circle.aids:
                if not (api := self._coordinator.acct_api(aid)):
                    continue
                try:
                    raw_locs = await self._get_items(
                        api,
                        _LOCATIONS_URL,
                        _LOCATIONS_CE_TYPE,
                        raise_not_modified=cid in self._locs,
                        headers={"circleid": cid},
                        params=[("providers[]", provider) for provider in PROVIDERS],
                    )
                except NotModified:
                    break
                if raw_locs is None:
                    # Try another account that can see this Circle, if there is one.
                    continue

                circle_locs: dict[DeviceID, DeviceLocation] = {}
                for raw_loc in raw_locs:
                    try:
                        did = DeviceID(raw_loc["deviceId"])
                        if did not in self._details:
                            if raw_loc.get("provider") in PROVIDERS:
                                self._unknown_device_seen = True
                            continue
                        circle_locs[did] = DeviceLocation.from_server(raw_loc)
                    except (KeyError, TypeError, ValueError):
                        _LOGGER.debug("Ignoring device location with unexpected data")
                self._locs[cid] = circle_locs
                break

    async def _get_items(
        self,
        api: Life360,
        url: str,
        ce_type: str,
        *,
        raise_not_modified: bool,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> list[Mapping[str, Any]] | None:
        """Return the items in a reply from the server, or None if request failed.

        Uses the life360 package's (private) request method, to get its retry, ETag,
        error translation & log redaction handling.

        Raises NotModified if raise_not_modified is True and data has not changed.
        Raises _HoldOff if no more requests should be made for now.
        """
        ce_time = dt_util.utcnow().isoformat(timespec="milliseconds")
        ce_headers = {
            "ce-type": ce_type,
            "ce-specversion": "1.0",
            "ce-id": str(uuid4()),
            "ce-time": ce_time.replace("+00:00", "Z"),
            "ce-source": f"/ANDROID/13/Google-Pixel-7/{self._source_id}",
        }
        try:
            reply = await api._request(  # noqa: SLF001
                url,
                raise_not_modified,
                headers=ce_headers | (headers or {}),
                **kwargs,
            )
            items = reply["data"]["items"]
            if not isinstance(items, list):
                raise TypeError
        except NotModified:
            raise
        except RateLimited as exc:
            hold_off = max(
                timedelta(seconds=exc.retry_after or 0), _RATE_LIMITED_HOLD_OFF
            )
            self._hold_off(hold_off, "rate limited")
        except (LoginError, Unauthorized) as exc:
            # Do not disable the account, like is done when a Member request gets
            # this. These endpoints are less well understood, and the account may
            # still work fine for Members.
            self._hold_off(_LOGIN_ERROR_HOLD_OFF, f"not authorized: {exc}")
        except Life360Error as exc:
            _LOGGER.debug("While getting devices data: %s", exc)
            return None
        except (KeyError, TypeError):
            _LOGGER.debug("Unexpected reply while getting devices data")
            return None
        return items

    def _hold_off(self, hold_off: timedelta, reason: str) -> NoReturn:
        """Stop making requests for a while."""
        self._hold_off_until = dt_util.utcnow() + hold_off
        _LOGGER.warning(
            "Getting devices data: %s; will not try again for %i minutes",
            reason,
            hold_off.total_seconds() // 60,
        )
        raise _HoldOff


def _newer(loc: DeviceLocation, other: DeviceLocation) -> bool:
    """Return if loc was seen more recently than other."""
    if loc.last_seen is None:
        return False
    return other.last_seen is None or loc.last_seen > other.last_seen


@callback
def async_setup_device_entities(
    hass: HomeAssistant,
    entry: L360ConfigEntry,
    async_add_entities: AddEntitiesCallback,
    entity_class: Callable[[DevicesDataUpdateCoordinator, DeviceID], Entity],
) -> None:
    """Add & remove a platform's device entities as devices come & go."""
    coordinator = entry.runtime_data.dev_coordinator
    entities: dict[DeviceID, Entity] = {}

    @callback
    def process_devices() -> None:
        """Process devices."""
        dids = set(coordinator.data)
        cur_dids = set(entities)

        for did in cur_dids - dids:
            if (entity := entities.pop(did)).enabled:
                entry.async_create_background_task(
                    hass, entity.async_remove(), "Remove device entity"
                )

        if add_dids := dids - cur_dids:
            new_entities = {did: entity_class(coordinator, did) for did in add_dids}
            entities.update(new_entities)
            async_add_entities(new_entities.values())

    process_devices()
    entry.async_on_unload(coordinator.async_add_listener(process_devices))
