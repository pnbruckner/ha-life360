"""Test Life360 ring buttons' coordinator method."""

import asyncio
from itertools import repeat
from types import SimpleNamespace
from unittest.mock import MagicMock

from custom_components.life360.config_flow import Life360ConfigFlow
from custom_components.life360.const import DOMAIN
from custom_components.life360.coordinator import CirclesMembersDataUpdateCoordinator
from custom_components.life360.helpers import CircleData, MemberDetails
from life360 import CommError, Life360Error, LoginError, NotFound, RateLimited
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component

from .test_init import cfg_options, cir1, mem1  # noqa: TID251


def _coordinator(aids: list[str]) -> SimpleNamespace:
    """Return minimal stand-in for coordinator."""
    return SimpleNamespace(
        data=SimpleNamespace(
            mem_details={"mid": MemberDetails("Anna")},
            circles={"cid": CircleData("Home", dict.fromkeys(aids), {"mid"})},
        ),
        mem_circles={"mid": {"cid"}},
        _acct_data={
            aid: SimpleNamespace(session=None, api=MagicMock(), failed=asyncio.Event())
            for aid in aids
        },
    )


def _requests(mock: MagicMock) -> list:
    return [
        call.args
        for api in mock.apis
        for call in api.send_circle_member_request.mock_calls
    ]


async def _ring(crd: SimpleNamespace, **kwargs) -> None:
    await CirclesMembersDataUpdateCoordinator.ring_member_phone(crd, "mid", **kwargs)


@pytest.mark.parametrize(
    ("stop", "kind"), [(False, "findPhone"), (True, "findPhoneCancel")]
)
async def test_request(MockLife360: MagicMock, stop: bool, kind: str) -> None:
    """Test one request of correct type is sent, without library retries."""
    await _ring(_coordinator(["a", "b"]), stop=stop)
    assert _requests(MockLife360) == [("cid", "mid", {"type": kind})]
    assert MockLife360.mock_calls[0].args[1] == 0


async def test_largest_circle_first(MockLife360: MagicMock) -> None:
    """Test largest Circle is used when Member is in more than one."""
    crd = _coordinator(["a"])
    crd.data.circles["big"] = CircleData("Family", {"a"}, {"mid", "mid2"})
    crd.mem_circles["mid"] = ["cid", "big"]
    await _ring(crd)
    assert _requests(MockLife360) == [("big", "mid", {"type": "findPhone"})]


@pytest.mark.parametrize(
    ("exc", "attempts", "raises"),
    [
        (CommError("x", 500), 1, True),
        (RateLimited("x", 60), 1, True),
        (LoginError("x"), 2, True),
        (NotFound("x"), 2, True),
        (Life360Error("not json"), 1, False),
    ],
)
async def test_errors(MockLife360: MagicMock, exc, attempts: int, raises: bool) -> None:
    """Test only definite refusals move on to next account."""
    new_api = MockLife360.side_effect

    def failing_api(*args, **kwargs):
        api = new_api(*args, **kwargs)
        api.send_circle_member_request.side_effect = exc
        return api

    MockLife360.side_effect = failing_api
    if raises:
        with pytest.raises(HomeAssistantError, match="Anna"):
            await _ring(_coordinator(["a", "b"]))
    else:
        await _ring(_coordinator(["a", "b"]))
    assert len(_requests(MockLife360)) == attempts


@pytest.mark.parametrize(
    "MockLife360",
    [
        {
            "aid1": {
                "get_circles": repeat([cir1]),
                "get_circle_members": repeat([mem1]),
                "get_circle_member": repeat(mem1),
            }
        }
    ],
    indirect=True,
)
async def test_buttons(hass: HomeAssistant, MockLife360: MagicMock) -> None:
    """Test buttons are created, send nothing by themselves, and work when pressed."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=Life360ConfigFlow.VERSION,
        options=cfg_options(1, verbosity=3),
    )
    entry.add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    await asyncio.sleep(0.1)
    await hass.async_block_till_done()

    assert _requests(MockLife360) == []
    for entity_id, kind in (
        ("button.life360_first1_last1_ring_phone", "findPhone"),
        ("button.life360_first1_last1_stop_ringing_phone", "findPhoneCancel"),
    ):
        assert hass.states.get(entity_id)
        await hass.services.async_call(
            "button", "press", {"entity_id": entity_id}, blocking=True
        )
        assert _requests(MockLife360)[-1] == ("cid1", "mid1", {"type": kind})
    assert len(_requests(MockLife360)) == 2
