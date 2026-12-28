"""Test Life360 button.py module."""

import asyncio
from itertools import repeat
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientConnectionError
from custom_components.life360.config_flow import Life360ConfigFlow
from custom_components.life360.const import DOMAIN
from custom_components.life360.coordinator import CirclesMembersDataUpdateCoordinator
from custom_components.life360.helpers import CircleData, MemberDetails
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component

from .test_init import cfg_options, cir1, mem1  # noqa: TID251


def _session(status: int = 200, text: str = "{}") -> MagicMock:
    """Return mock session whose post method gives specified response."""
    session = MagicMock()
    session.post.return_value.__aenter__.return_value = SimpleNamespace(
        ok=status < 400, status=status, text=AsyncMock(return_value=text)
    )
    return session


def _coordinator(session: MagicMock, aids: tuple[str, ...] = ("a",)) -> SimpleNamespace:
    """Return minimal stand-in for coordinator."""
    return SimpleNamespace(
        data=SimpleNamespace(
            mem_details={"mid": MemberDetails("Anna")},
            circles={"cid": CircleData("Home", set(aids), {"mid"})},
        ),
        mem_circles={"mid": {"cid"}},
        _acct_data={
            aid: SimpleNamespace(
                session=session,
                api=SimpleNamespace(authorization="Bearer x"),
                failed=asyncio.Event(),
            )
            for aid in aids
        },
    )


async def _ring(crd: SimpleNamespace) -> None:
    await CirclesMembersDataUpdateCoordinator.ring_member_phone(crd, "mid")


def _assert_one_ring(session: MagicMock, cid: str, mid: str) -> None:
    """Check that exactly one correct request was made."""
    session.post.assert_called_once()
    call = session.post.call_args
    assert call.args[0].endswith(f"/v3/circles/{cid}/members/{mid}/request")
    assert call.kwargs["data"] == {"type": "findPhone"}


async def test_request() -> None:
    """Test only one request is sent, even with more than one account."""
    session = _session()
    await _ring(_coordinator(session, ("a", "b")))
    _assert_one_ring(session, "cid", "mid")


async def test_largest_circle_first() -> None:
    """Test largest Circle is used when Member is in more than one."""
    session = _session()
    crd = _coordinator(session)
    crd.data.circles["big"] = CircleData("Family", {"a"}, {"mid", "mid2"})
    crd.mem_circles["mid"] = ["cid", "big"]
    await _ring(crd)
    _assert_one_ring(session, "big", "mid")


@pytest.mark.parametrize(
    ("status", "text", "attempts", "match"),
    [
        (
            400,
            '{"errorMessage":"Du har n\\u00e5tt gr\\u00e4nsen","status":400,'
            '"error-code":"find-phone-daily-limit"}',
            1,
            "limit",
        ),
        (429, "", 1, "limit"),
        (400, '{"errorMessage":"Not allowed","error-code":"x"}', 2, "Not allowed"),
        (400, "not json", 2, "error 400"),
        (400, "[]", 2, "error 400"),
        (403, "", 2, "error 403"),
        (404, "", 2, "error 404"),
        (500, "", 1, "error 500"),
    ],
)
async def test_refused(status: int, text: str, attempts: int, match: str) -> None:
    """Test reason is given, and only definite refusals move on to next account."""
    session = _session(status, text)
    with pytest.raises(HomeAssistantError, match=f"Anna.*{match}"):
        await _ring(_coordinator(session, ("a", "b")))
    assert session.post.call_count == attempts


@pytest.mark.parametrize("exc", [ClientConnectionError(), TimeoutError()])
async def test_comm_error(exc: Exception) -> None:
    """Test request is not retried after communication error."""
    session = _session()
    session.post.return_value.__aenter__.side_effect = exc
    with pytest.raises(HomeAssistantError, match="communicating"):
        await _ring(_coordinator(session, ("a", "b")))
    assert session.post.call_count == 1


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
async def test_button(hass: HomeAssistant, MockLife360: MagicMock) -> None:
    """Test button is created, sends nothing by itself, and works when pressed."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=Life360ConfigFlow.VERSION,
        options=cfg_options(1, verbosity=3),
    )
    entry.add_to_hass(hass)
    session = _session()
    with patch(
        "custom_components.life360.coordinator.get_session", return_value=session
    ):
        assert await async_setup_component(hass, DOMAIN, {})
        await hass.async_block_till_done()
        await asyncio.sleep(0.1)
        await hass.async_block_till_done()

    session.post.assert_not_called()
    assert len(hass.states.async_entity_ids("button")) == 1
    entity_id = "button.life360_first1_last1_ring_phone"
    assert hass.states.get(entity_id)
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id}, blocking=True
    )
    _assert_one_ring(session, "cid1", "mid1")
