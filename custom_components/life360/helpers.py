"""Life360 helpers."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import IntEnum
import logging
import ssl
from typing import Any, NewType, Self, cast, override

from aiohttp import ClientSession
from life360 import Life360

from homeassistant.const import (
    CONF_ENABLED,
    CONF_PASSWORD,
    EVENT_HOMEASSISTANT_CLOSE,
    UnitOfLength,
)
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers.aiohttp_client import (
    MAXIMUM_CONNECTIONS,
    MAXIMUM_CONNECTIONS_PER_HOST,
    HomeAssistantTCPConnector,
    _async_get_or_create_resolver,
    async_create_clientsession,
)
from homeassistant.helpers.restore_state import ExtraStoredData
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import DistanceConverter

from .const import (
    COMM_TIMEOUT,
    CONF_ACCOUNTS,
    CONF_AUTHORIZATION,
    CONF_DRIVING_SPEED,
    CONF_MAX_GPS_ACCURACY,
    CONF_SHOW_DRIVING,
    CONF_VERBOSITY,
    DOMAIN,
    SPEED_DIGITS,
    SPEED_FACTOR_MPH,
)

_LOGGER = logging.getLogger(__name__)

# So testing can patch in one place.
LIFE360 = Life360

# Cloudflare rejects a ClientHello whose only ALPN entry is "http/1.1", which is
# what aiohttp's default context advertises. ssl_util.client_context() avoids that,
# but returns a process-wide cached object that httpx/httpcore mutates in place via
# set_alpn_protocols() -- so whether our requests carry ALPN depends on what other
# integrations happen to have run first, and the resulting 403s look intermittent.
# Own the context rather than sharing it. Built at import, which runs in Home
# Assistant's import executor, because loading CA certs is blocking I/O.
_SSL_CONTEXT = ssl.create_default_context()


AccountID = NewType("AccountID", str)
CircleID = NewType("CircleID", str)
MemberID = NewType("MemberID", str)


def get_session(hass: HomeAssistant) -> ClientSession:
    """Get a new ClientSession."""
    session = async_create_clientsession(hass, timeout=COMM_TIMEOUT)

    # Starting in 2026.2, the SSLContext object seems to upset the Life360
    # server, or more likely, Cloudflare. Create a new connector with our own
    # SSLContext object, and use that instead with the ClientSession.
    _LOGGER.debug("Creating new TCPConnector with private SSLContext")
    connector = HomeAssistantTCPConnector(
        ssl=_SSL_CONTEXT,
        limit=MAXIMUM_CONNECTIONS,
        limit_per_host=MAXIMUM_CONNECTIONS_PER_HOST,
        resolver=_async_get_or_create_resolver(hass),
    )
    session._connector = connector  # noqa: SLF001

    async def close_connector(event: Event) -> None:
        """Close connector pool."""
        await connector.close()

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_CLOSE, close_connector)

    return session


@dataclass
class Account:
    """Account info."""

    authorization: str
    password: str | None = None
    enabled: bool = True

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Initialize from a dictionary.

        Raises KeyError if any data is missing.
        """
        return cls(data[CONF_AUTHORIZATION], data[CONF_PASSWORD], data[CONF_ENABLED])


@dataclass
class ConfigOptions:
    """Config entry options."""

    accounts: dict[AccountID, Account] = field(default_factory=dict)
    # CONF_SHOW_DRIVING is actually "driving" for legacy reasons.
    driving: bool = False
    driving_speed: float | None = None
    max_gps_accuracy: float | None = None
    verbosity: int = 0

    def as_dict(self) -> dict[str, Any]:
        """Return a dict representation of the data."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Initialize from a dictionary.

        Raises KeyError if any data is missing.
        """
        accts = cast(dict[str, dict[str, Any]], data[CONF_ACCOUNTS])
        return cls(
            {AccountID(aid): Account.from_dict(acct) for aid, acct in accts.items()},
            data[CONF_SHOW_DRIVING],
            data[CONF_DRIVING_SPEED],
            data[CONF_MAX_GPS_ACCURACY],
            data[CONF_VERBOSITY],
        )


@dataclass
class MemberDetails:
    """Life360 Member "static" details."""

    name: str
    entity_picture: str | None = None

    @classmethod
    def from_dict(cls, restored: Mapping[str, Any]) -> Self:
        """Initialize from a dictionary.

        Raises KeyError if any data is missing.
        """
        return cls(
            restored["name"],
            restored["entity_picture"],
        )

    @classmethod
    def from_server(cls, raw_member: Mapping[str, Any]) -> Self:
        """Initialize from Member's data from server."""
        first = raw_member["firstName"]
        last = raw_member["lastName"]
        if first and last:
            name = f"{first} {last}"
        else:
            name = first or last or "No Name"
        entity_picture = raw_member["avatar"]
        return cls(name, entity_picture)


@dataclass
class LocationDetails:
    """Life360 Member location details."""

    address: str | None
    at_loc_since: datetime
    driving: bool
    gps_accuracy: float  # meters
    last_seen: datetime
    latitude: float
    longitude: float
    place: str | list[str] | None
    speed: float  # mph
    # Optional metadata returned on some accounts/tiers; defaults keep restore
    # state backwards compatible with earlier versions.
    in_transit: bool | None = None
    place_type: str | None = None
    user_activity: str | None = None
    trip_id: str | None = None

    @staticmethod
    def to_datetime(value: Any) -> datetime:
        """Extract value at key and convert to datetime in UTC.

        Raises ValueError if value is not a valid datetime or representation of one.
        """
        if isinstance(value, datetime):
            return dt_util.as_utc(value)
        try:
            parsed_value = dt_util.parse_datetime(value)
        except TypeError:
            raise ValueError from None
        if parsed_value is None:
            raise ValueError
        return dt_util.as_utc(parsed_value)

    @classmethod
    def from_dict(cls, restored: Mapping[str, Any]) -> Self:
        """Initialize from a dictionary.

        Raises KeyError if any data is missing.
        Raises ValueError if any data is malformed.
        """
        return cls(
            restored["address"],
            cls.to_datetime(restored["at_loc_since"]),
            restored["driving"],
            restored["gps_accuracy"],
            cls.to_datetime(restored["last_seen"]),
            restored["latitude"],
            restored["longitude"],
            restored["place"],
            restored["speed"],
            restored.get("in_transit"),
            restored.get("place_type"),
            restored.get("user_activity"),
            restored.get("trip_id"),
        )

    @classmethod
    def from_server(cls, raw_loc: Mapping[str, Any]) -> Self:
        """Initialize from Member's location data from server."""
        address1 = raw_loc["address1"] or None
        address2 = raw_loc["address2"] or None
        if address1 and address2:
            address: str | None = f"{address1}, {address2}"
        else:
            address = address1 or address2

        # Optional fields may be absent or None depending on account tier.
        raw_in_transit = raw_loc.get("inTransit")
        try:
            in_transit: bool | None = (
                bool(int(raw_in_transit)) if raw_in_transit is not None else None
            )
        except (TypeError, ValueError):
            in_transit = None

        return cls(
            address,
            dt_util.utc_from_timestamp(int(raw_loc["since"])),
            bool(int(raw_loc["isDriving"])),
            # Life360 reports accuracy in feet, but Device Tracker expects
            # gps_accuracy in meters.
            round(
                DistanceConverter.convert(
                    float(raw_loc["accuracy"]), UnitOfLength.FEET, UnitOfLength.METERS
                ),
                1,
            ),
            dt_util.utc_from_timestamp(int(raw_loc["timestamp"])),
            float(raw_loc["latitude"]),
            float(raw_loc["longitude"]),
            raw_loc["name"] or None,
            round(max(0, float(raw_loc["speed"]) * SPEED_FACTOR_MPH), SPEED_DIGITS),
            in_transit,
            raw_loc.get("placeType") or None,
            raw_loc.get("userActivity") or None,
            raw_loc.get("tripId") or None,
        )


@dataclass
class LocationData:
    """Life360 Member location data."""

    details: LocationDetails
    battery_charging: bool = False
    battery_level: float | None = None
    wifi_on: bool = False

    @classmethod
    def from_dict(cls, restored: Mapping[str, Any]) -> Self:
        """Initialize from a dictionary.

        Raises KeyError if any data is missing.
        Raises ValueError if any data is malformed.
        """
        return cls(
            LocationDetails.from_dict(restored["details"]),
            restored["battery_charging"],
            restored["battery_level"],
            restored["wifi_on"],
        )

    @classmethod
    def from_server(cls, raw_loc: Mapping[str, Any]) -> Self:
        """Initialize from Member's location data from server."""
        if (battery_level := float(raw_loc["battery"])) < 0:
            battery_level = None
        return cls(
            LocationDetails.from_server(raw_loc),
            bool(int(raw_loc["charge"])),
            battery_level,
            bool(int(raw_loc["wifiState"])),
        )


class NoLocReason(IntEnum):
    """Reason why Member location data is missing."""

    EXPLICIT = 3
    NO_REASON = 2
    NOT_SHARING = 1
    NOT_FOUND = 0
    NOT_SET = -1


@dataclass
class MemberData(ExtraStoredData):
    """Life360 Member data."""

    details: MemberDetails
    loc: LocationData | None = None
    loc_missing: NoLocReason = NoLocReason.NOT_SET
    err_msg: str | None = None

    @override
    def as_dict(self) -> dict[str, Any]:
        """Return a dict representation of the data."""
        return asdict(self)

    @classmethod
    def from_dict(cls, restored: Mapping[str, Any]) -> Self:
        """Initialize from a dictionary.

        Raises KeyError if any data is missing.
        Raises ValueError if any data is malformed.
        """
        if restored_loc := restored["loc"]:
            loc = LocationData.from_dict(restored_loc)
        else:
            loc = None
        return cls(
            MemberDetails.from_dict(restored["details"]),
            loc,
            NoLocReason(restored["loc_missing"]),
            restored["err_msg"],
        )

    @classmethod
    def from_server(cls, raw_member: Mapping[str, Any]) -> Self:
        """Initialize from Member's data from server."""
        details = MemberDetails.from_server(raw_member)

        if not int(raw_member["features"]["shareLocation"]):
            # Member isn't sharing location with this Circle.
            return cls(details, loc_missing=NoLocReason.NOT_SHARING)

        if not (raw_loc := raw_member["location"]):
            if err_msg := raw_member["issues"]["title"]:
                if extended_reason := raw_member["issues"]["dialog"]:
                    err_msg = f"{err_msg}: {extended_reason}"
                loc_missing = NoLocReason.EXPLICIT
            else:
                err_msg = (
                    "The user may have lost connection to Life360. "
                    "See https://www.life360.com/support/"
                )
                loc_missing = NoLocReason.NO_REASON
            return cls(details, loc_missing=loc_missing, err_msg=err_msg)

        return cls(details, LocationData.from_server(raw_loc))

    # Since a Member can exist in more than one Circle, and the data retrieved for the
    # Member might be different in each (e.g., some might not share location info but
    # others do), provide a means to find the "best" data for the Member from a list of
    # data, one from each Circle. Implementing the __lt__ method is all that is needed
    # for the built-in sorted function.
    def __lt__(self, other: MemberData) -> bool:
        """Determine if this member should sort before another."""
        if not self.loc:
            return other.loc is not None or self.loc_missing < other.loc_missing
        if not other.loc:
            return False
        return self.loc.details.last_seen < other.loc.details.last_seen


Members = dict[MemberID, MemberData]


@dataclass
class CircleData:
    """Circle data."""

    name: str
    aids: set[AccountID] = field(default_factory=set, compare=False)
    mids: set[MemberID] = field(default_factory=set)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Initialize from a dictionary."""
        return cls(data["name"], set(data["aids"]), set(data["mids"]))


@dataclass
class CirclesMembersData:
    """Circles & Members data."""

    circles: dict[CircleID, CircleData] = field(default_factory=dict)
    mem_details: dict[MemberID, MemberDetails] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        """Return a dict representation of the data."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Initialize from a dictionary."""
        circles = {
            cid: CircleData.from_dict(circle_data)
            for cid, circle_data in data["circles"].items()
        }
        mem_details = {
            mid: MemberDetails.from_dict(mem_data)
            for mid, mem_data in data["mem_details"].items()
        }
        return cls(circles, mem_details)


class Life360Store:
    """Life360 storage."""

    _loaded_ok: bool = False
    data: CirclesMembersData

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize storage."""
        self._store = Store[dict[str, Any]](hass, 1, DOMAIN)

    @property
    def loaded_ok(self) -> bool:
        """Return if load succeeded."""
        return self._loaded_ok

    @property
    def circles(self) -> dict[CircleID, CircleData]:
        """Return circles."""
        return self.data.circles

    @circles.setter
    def circles(self, circles: dict[CircleID, CircleData]) -> None:
        """Update circles."""
        self.data.circles = circles

    @property
    def mem_details(self) -> dict[MemberID, MemberDetails]:
        """Return Member static details."""
        return self.data.mem_details

    @mem_details.setter
    def mem_details(self, mem_details: dict[MemberID, MemberDetails]) -> None:
        """Update Member static details."""
        self.data.mem_details = mem_details

    async def load(self) -> bool:
        """Load from storage.

        Should be called once, before data is accessed.
        Returns True if store was read ok.
        Initializes data and returns False otherwise.
        Also sets loaded_ok accordingly.
        """
        if store_data := await self._store.async_load():
            self.data = CirclesMembersData.from_dict(store_data)
            self._loaded_ok = True
        else:
            self.data = CirclesMembersData()
        return self._loaded_ok

    async def save(self) -> None:
        """Write to storage."""
        await self._store.async_save(self.data.as_dict())

    async def remove(self) -> None:
        """Remove storage."""
        await self._store.async_remove()
