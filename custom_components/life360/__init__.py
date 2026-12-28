"""Life360 integration."""

import asyncio
import logging
from typing import cast

try:
    from life360 import NotFound  # noqa: F401
except ImportError as err:
    raise ImportError(
        "If /config/life360 exists, remove it, restart Home Assistant, and try again"
    ) from err

import voluptuous as vol

from homeassistant.const import CONF_ENTITY_ID, ENTITY_MATCH_ALL, Platform
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.typing import ConfigType

from .const import (
    DOMAIN,
    SERVICE_UPDATE_LOCATION,
    SIGNAL_MEMBERS_CHANGED,
    SIGNAL_UPDATE_LOCATION,
)
from .coordinator import (
    CirclesMembersDataUpdateCoordinator,
    L360ConfigEntry,
    L360Coordinators,
    MemberDataUpdateCoordinator,
)
from .devices import DevicesDataUpdateCoordinator
from .helpers import Life360Store, MemberID

# Needed only if setup or async_setup exists.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_LOGGER = logging.getLogger(__name__)
_PLATFORMS = [Platform.BINARY_SENSOR, Platform.DEVICE_TRACKER, Platform.SENSOR]

_UPDATE_LOCATION_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_ENTITY_ID): vol.Any(
            vol.All(vol.Lower, ENTITY_MATCH_ALL), cv.entity_ids
        )
    }
)


async def async_setup(hass: HomeAssistant, _: ConfigType) -> bool:
    """Set up integration."""

    @callback
    def update_location(call: ServiceCall) -> None:
        """Request Member location update."""
        async_dispatcher_send(hass, SIGNAL_UPDATE_LOCATION, call.data[CONF_ENTITY_ID])

    hass.services.async_register(
        DOMAIN, SERVICE_UPDATE_LOCATION, update_location, _UPDATE_LOCATION_SCHEMA
    )

    return True


async def async_migrate_entry(_: HomeAssistant, entry: L360ConfigEntry) -> bool:
    """Migrate config entry."""
    # Currently, no migration is supported.
    version = str(entry.version)
    minor_version = cast(int | None, getattr(entry, "minor_version", None))
    if minor_version is not None:
        version = f"{version}.{minor_version}"
    _LOGGER.error(
        "Unsupported configuration entry found: %s, version: %s; please remove it",
        entry.title,
        version,
    )
    return False


async def async_setup_entry(hass: HomeAssistant, entry: L360ConfigEntry) -> bool:
    """Set up config entry."""
    store = Life360Store(hass)
    await store.load()

    coordinator = CirclesMembersDataUpdateCoordinator(hass, entry, store)
    await coordinator.async_config_entry_first_refresh()
    mem_coordinator: dict[MemberID, MemberDataUpdateCoordinator] = {}
    dev_coordinator = DevicesDataUpdateCoordinator(hass, entry, coordinator)
    entry.runtime_data = L360Coordinators(coordinator, mem_coordinator, dev_coordinator)

    # TODO: Should this hold a lock to make sure one update finishes before another can
    #       start?
    #       Also, should the coordinator data be "snapshotted" and sent w/ the dispatch
    #       to make sure data used by entities won't change in case the next update
    #       starts before the entities finish updating?
    async def async_process_data() -> None:
        """Process Members."""
        mids = set(coordinator.data.mem_details)
        coros = [
            mem_coordinator.pop(mid).async_shutdown()
            for mid in set(mem_coordinator) - mids
        ]
        for mid in mids - set(mem_coordinator):
            mem_crd = MemberDataUpdateCoordinator(hass, entry, mid)
            mem_coordinator[mid] = mem_crd
            coros.append(mem_crd.async_refresh())
        if coros:
            await asyncio.gather(*coros)
            async_dispatcher_send(hass, SIGNAL_MEMBERS_CHANGED)

    @callback
    def process_data() -> None:
        """Process Members."""
        entry.async_create_background_task(
            hass, async_process_data(), "Process Members"
        )

    # Set up components for our platforms.
    await hass.config_entries.async_forward_entry_setups(entry, _PLATFORMS)

    process_data()
    entry.async_on_unload(coordinator.async_add_listener(process_data))

    # Devices (e.g., pet trackers) are not needed to finish setup, so get them in the
    # background. The platforms add & remove entities as the data changes.
    entry.async_create_background_task(
        hass, dev_coordinator.async_refresh(), "Get devices"
    )
    entry.async_on_unload(
        coordinator.async_add_listener(dev_coordinator.circles_updated)
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: L360ConfigEntry) -> bool:
    """Unload config entry."""
    # The coordinators will eventually be shut down when their listeners stop listening
    # or ultimately when the config entry's "on unload" list is processed (which happens
    # after this method returns.) And any background tasks created by the coordinators
    # will be canceled after the "on unload" processing. But by then, resources those
    # tasks were using may have disappeared. So, shut down the coordinators now to give
    # them a chance to shutdown the background tasks themselves.
    await asyncio.gather(
        entry.runtime_data.coordinator.async_shutdown(),
        entry.runtime_data.dev_coordinator.async_shutdown(),
        *(
            mem_crd.async_shutdown()
            for mem_crd in entry.runtime_data.mem_coordinator.values()
        ),
    )
    # Unload components for our platforms.
    return await hass.config_entries.async_unload_platforms(entry, _PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: L360ConfigEntry) -> bool:
    """Remove config entry."""
    # Don't delete store when removing old version 1 config entry.
    if entry.version < 2:
        return True
    await Life360Store(hass).remove()
    return True
