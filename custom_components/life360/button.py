"""Life360 Buttons."""

import asyncio
from typing import override

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import ATTRIBUTION, SIGNAL_MEMBERS_CHANGED
from .coordinator import CirclesMembersDataUpdateCoordinator, L360ConfigEntry
from .helpers import MemberID

_RING = ButtonEntityDescription(key="ring_phone", translation_key="ring_phone")
_STOP = ButtonEntityDescription(
    key="stop_ringing_phone", translation_key="stop_ringing_phone"
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: L360ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the button platform."""
    coordinator = entry.runtime_data.coordinator
    entities: dict[MemberID, list[Life360RingButton]] = {}

    async def async_process_data() -> None:
        """Process Members."""
        mids = set(coordinator.data.mem_details)
        cur_mids = set(entities)

        old_entities = [
            entity for mid in cur_mids - mids for entity in entities.pop(mid)
        ]
        await asyncio.gather(
            *(entity.async_remove() for entity in old_entities if entity.enabled)
        )

        for mid in mids - cur_mids:
            entities[mid] = [
                Life360RingButton(coordinator, mid, description)
                for description in (_RING, _STOP)
            ]
            async_add_entities(entities[mid])

    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_MEMBERS_CHANGED, async_process_data)
    )


class Life360RingButton(ButtonEntity):
    """Button to start or stop ringing a Member's phone."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: CirclesMembersDataUpdateCoordinator,
        mid: MemberID,
        description: ButtonEntityDescription,
    ) -> None:
        """Initialize button."""
        self.entity_description = description
        self._coordinator = coordinator
        self._mid = mid
        self._attr_unique_id = f"{mid}-{description.key}"
        self._attr_translation_placeholders = {
            "name": coordinator.data.mem_details[mid].name
        }

    @override
    async def async_press(self) -> None:
        """Start or stop ringing."""
        await self._coordinator.ring_member_phone(
            self._mid, stop=self.entity_description is _STOP
        )
