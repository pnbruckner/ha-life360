"""Life360 Buttons."""

import asyncio
from typing import override

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import ATTRIBUTION, SIGNAL_MEMBERS_CHANGED
from .coordinator import CirclesMembersDataUpdateCoordinator, L360ConfigEntry
from .helpers import MemberID


async def async_setup_entry(
    hass: HomeAssistant,
    entry: L360ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the button platform."""
    coordinator = entry.runtime_data.coordinator
    entities: dict[MemberID, Life360RingButton] = {}

    async def async_process_data() -> None:
        """Process Members."""
        mids = set(coordinator.data.mem_details)
        cur_mids = set(entities)

        if del_mids := cur_mids - mids:
            old_entities = [entities.pop(mid) for mid in del_mids]
            await asyncio.gather(
                *(entity.async_remove() for entity in old_entities if entity.enabled)
            )

        if add_mids := mids - cur_mids:
            new_entities = {
                mid: Life360RingButton(coordinator, mid) for mid in add_mids
            }
            entities.update(new_entities)
            async_add_entities(new_entities.values())

    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_MEMBERS_CHANGED, async_process_data)
    )


class Life360RingButton(ButtonEntity):
    """Button to ring a Member's phone."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_translation_key = "ring_phone"

    def __init__(
        self, coordinator: CirclesMembersDataUpdateCoordinator, mid: MemberID
    ) -> None:
        """Initialize button."""
        self._coordinator = coordinator
        self._mid = mid
        self._attr_unique_id = f"{mid}-{self._attr_translation_key}"
        self._attr_translation_placeholders = {
            "name": coordinator.data.mem_details[mid].name
        }

    @override
    async def async_press(self) -> None:
        """Ring phone."""
        await self._coordinator.ring_member_phone(self._mid)
