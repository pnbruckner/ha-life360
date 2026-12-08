"""Explicit request-counter opt-in follows this integration's owned sessions."""

from types import SimpleNamespace

from aiohttp import ClientSession

from custom_components.life360.coordinator import (
    CirclesMembersDataUpdateCoordinator,
    L360Coordinators,
)


async def test_account_sessions_follow_replacement_removal_and_close():
    owner = object.__new__(CirclesMembersDataUpdateCoordinator)
    owner._acct_data = {}
    runtime = L360Coordinators(owner, {})
    assert runtime.quota_guard_sessions == ()
    async with ClientSession() as first, ClientSession() as replacement:
        owner._acct_data["example"] = SimpleNamespace(session=first)
        assert runtime.quota_guard_sessions == (first,)
        owner._acct_data["example"] = SimpleNamespace(session=replacement)
        assert runtime.quota_guard_sessions == (replacement,)
        await replacement.close()
        assert runtime.quota_guard_sessions == ()
        owner._acct_data.clear()
        assert runtime.quota_guard_sessions == ()


async def test_runtime_never_offers_another_entry_or_member_data():
    first = object.__new__(CirclesMembersDataUpdateCoordinator)
    second = object.__new__(CirclesMembersDataUpdateCoordinator)
    async with ClientSession() as one, ClientSession() as two:
        first._acct_data = {"one": SimpleNamespace(session=one)}
        second._acct_data = {"two": SimpleNamespace(session=two)}
        assert L360Coordinators(first, {}).quota_guard_sessions == (one,)
        assert L360Coordinators(second, {}).quota_guard_sessions == (two,)
