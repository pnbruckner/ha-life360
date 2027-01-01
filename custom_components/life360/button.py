"""Life360 phone ringing buttons."""

import asyncio

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import ATTRIBUTION, SIGNAL_MEMBERS_CHANGED
from .coordinator import L360ConfigEntry, MemberDataUpdateCoordinator
from .helpers import MemberID


async def async_setup_entry(
    hass: HomeAssistant,
    entry: L360ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up buttons for the current Life360 members."""
    member_coordinators = entry.runtime_data.mem_coordinator
    buttons: dict[MemberID, tuple[Life360RingButton, Life360RingButton]] = {}

    async def async_process_data() -> None:
        """Add and remove buttons as circle membership changes."""
        member_ids = set(member_coordinators)
        removed = [buttons.pop(mid) for mid in buttons.keys() - member_ids]
        added = []
        for mid in member_ids - buttons.keys():
            coordinator = member_coordinators[mid]
            pair = (
                Life360RingButton(coordinator, mid, stop=False),
                Life360RingButton(coordinator, mid, stop=True),
            )
            buttons[mid] = pair
            added.extend(pair)
        if added:
            async_add_entities(added)
        await asyncio.gather(
            *(
                button.async_remove()
                for pair in removed
                for button in pair
                if button.enabled
            )
        )

    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_MEMBERS_CHANGED, async_process_data)
    )


class Life360RingButton(ButtonEntity):
    """Send a one-shot phone ringing command."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True

    def __init__(
        self, coordinator: MemberDataUpdateCoordinator, mid: MemberID, *, stop: bool
    ) -> None:
        """Initialize a button for one member and one action."""
        self._coordinator = coordinator
        self._stop = stop
        self._attr_translation_key = "stop_phone_ring" if stop else "ring_phone"
        self._attr_unique_id = f"{mid}-{self._attr_translation_key}"
        self._attr_translation_placeholders = {"name": coordinator.data.details.name}
        self._attr_icon = "mdi:bell-off-outline" if stop else "mdi:cellphone-sound"

    async def async_press(self) -> None:
        """Request the selected action from Life360."""
        await self._coordinator.request_phone_ring(stop=self._stop)
