"""Tests for the hosts the user exempts from bans and slowdowns."""

import asyncio
from collections.abc import Iterator
from dataclasses import replace
import socket
import threading
from typing import Any
from unittest.mock import Mock, patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.electric_fence import posture
from custom_components.electric_fence.models import LoginReason, LoginResult
from custom_components.electric_fence.protection import exempt_hosts as module
from custom_components.electric_fence.protection.exempt_hosts import ExemptHosts
from custom_components.electric_fence.protection.network import is_exempt, normalise_ip
from custom_components.electric_fence.runtime import Runtime
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from tests.helpers import make_runtime

HOST = "home.example.org"
# Public addresses: documentation ranges are not, and only public ones count.
HOME = "8.8.4.4"
MOVED = "8.8.4.5"
HOME_V6 = "2606:4700:1:2::1"


def _answer(*ips: str) -> list[tuple[Any, ...]]:
    return [
        (socket.AF_INET6 if ":" in ip else socket.AF_INET, 1, 6, "", (ip, 0))
        for ip in ips
    ]


@pytest.fixture
def dns() -> Iterator[Mock]:
    """Answer lookups of the module under test."""
    with patch.object(module.socket, "getaddrinfo") as mock:
        mock.return_value = _answer(HOME)
        yield mock


@pytest.fixture
def runtime(hass: HomeAssistant) -> Runtime:
    """Return a runtime with one exempt host."""
    runtime = make_runtime(hass)
    runtime.settings = replace(runtime.settings, exempt_hosts=(HOST,))
    return runtime


@pytest.fixture
def hosts(hass: HomeAssistant, runtime: Runtime, dns: Mock) -> Iterator[ExemptHosts]:
    """Return the exempt hosts, started."""
    hosts = ExemptHosts(hass, runtime)
    runtime.exempt_hosts = hosts
    hosts.async_start()
    yield hosts
    hosts.async_stop()


def _has(hosts: ExemptHosts, ip: str) -> bool:
    addr = normalise_ip(ip)
    assert addr is not None
    return hosts.contains(addr)


async def _settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


async def _refresh(hass: HomeAssistant, hosts: ExemptHosts) -> None:
    await _settle(hass)  # a name being looked up is not looked up twice
    hosts.async_refresh()
    await _settle(hass)


async def test_name_is_exempt(
    hass: HomeAssistant, hosts: ExemptHosts, runtime: Runtime
) -> None:
    """The address behind a name is exempt, mapped too; others are not."""
    await _settle(hass)
    for ip in (HOME, f"::ffff:{HOME}"):
        assert is_exempt(hass, ip, exempt_local=False, hosts=hosts) is True
    assert is_exempt(hass, MOVED, exempt_local=False, hosts=hosts) is False
    assert is_exempt(hass, HOME, exempt_local=False) is False


async def test_new_address_is_followed(
    hass: HomeAssistant, hosts: ExemptHosts, dns: Mock
) -> None:
    """Names are looked up again, and the old address is no longer exempt."""
    await _settle(hass)
    dns.return_value = _answer(MOVED)
    async_fire_time_changed(hass, dt_util.utcnow() + module.REFRESH_INTERVAL)
    await _settle(hass)
    assert _has(hosts, MOVED)
    assert not _has(hosts, HOME)


async def test_failing_lookup_keeps_the_address_for_a_while(
    hass: HomeAssistant,
    hosts: ExemptHosts,
    dns: Mock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A short DNS outage changes nothing; after an hour the address goes."""
    await _settle(hass)
    dns.side_effect = socket.gaierror
    await _refresh(hass, hosts)
    await _refresh(hass, hosts)
    assert _has(hosts, HOME)
    assert caplog.text.count("could not look up an exempt host") == 1
    assert HOST not in caplog.text
    later = module.time.monotonic() + module.MAX_AGE + 1
    with patch.object(module.time, "monotonic", return_value=later):
        assert not _has(hosts, HOME)


@pytest.mark.parametrize("ip", ["192.168.1.2", "127.0.0.1", "100.64.0.1", "fd00::1"])
async def test_name_with_a_local_address_exempts_nothing(
    hass: HomeAssistant, hosts: ExemptHosts, dns: Mock, ip: str
) -> None:
    """Behind a split DNS the name can be the proxy that everyone comes through."""
    dns.return_value = _answer(ip)
    await _refresh(hass, hosts)
    assert not _has(hosts, ip)


async def test_ipv6_per_prefix(
    hass: HomeAssistant, hosts: ExemptHosts, dns: Mock
) -> None:
    """The devices of a home share its prefix."""
    dns.return_value = _answer(HOME, HOME_V6)
    await _refresh(hass, hosts)
    assert _has(hosts, "2606:4700:1:2:aaaa::9")
    assert not _has(hosts, "2606:4700:1:3::1")


async def test_addresses_are_not_looked_up(
    hass: HomeAssistant, runtime: Runtime, dns: Mock
) -> None:
    """An IP address works at once and without DNS."""
    runtime.settings = replace(runtime.settings, exempt_hosts=(HOME, HOME_V6))
    hosts = ExemptHosts(hass, runtime)
    hosts.async_start()
    assert _has(hosts, HOME)
    assert _has(hosts, HOME_V6)
    assert not _has(hosts, MOVED)
    assert [(v.state, v.addresses) for v in hosts.views()] == [
        ("ok", (HOME,)),
        ("ok", ("2606:4700:1:2::/64",)),
    ]
    assert hosts.keep_failing() is None
    await _settle(hass)
    dns.assert_not_called()
    hosts.async_stop()


async def test_removed_host_is_counted_again(
    hass: HomeAssistant, hosts: ExemptHosts, runtime: Runtime
) -> None:
    """Taking a host off the list works before the next lookup."""
    await _settle(hass)
    assert _has(hosts, HOME)
    runtime.settings = replace(runtime.settings, exempt_hosts=())
    assert not _has(hosts, HOME)


async def test_slow_lookup_is_not_started_twice(
    hass: HomeAssistant, runtime: Runtime, dns: Mock
) -> None:
    """A resolver that hangs holds one thread per name, and no login."""
    release = threading.Event()

    def slow(*_args: Any, **_kwargs: Any) -> list[tuple[Any, ...]]:
        release.wait(5)
        return _answer(HOME)

    dns.side_effect = slow
    hosts = ExemptHosts(hass, runtime)
    try:
        with patch.object(module, "LOOKUP_TIMEOUT", 0.01):
            hosts.async_start()
            await asyncio.sleep(0.05)
            hosts.async_refresh()
            await asyncio.sleep(0.05)
        assert not _has(hosts, HOME)
        assert dns.call_count == 1
    finally:
        release.set()
        hosts.async_stop()
    await _settle(hass)


async def test_lookups_are_capped(
    hass: HomeAssistant, runtime: Runtime, dns: Mock
) -> None:
    """Hanging lookups hold a few threads; the other names wait their turn."""
    names = tuple(f"h{n}.example.org" for n in range(module.MAX_RUNNING + 3))
    runtime.settings = replace(runtime.settings, exempt_hosts=names)
    release = threading.Event()

    def slow(*_args: Any, **_kwargs: Any) -> list[tuple[Any, ...]]:
        release.wait(5)
        return _answer(HOME)

    dns.side_effect = slow
    hosts = ExemptHosts(hass, runtime)
    try:
        # Past their timeout they still hold their place.
        with patch.object(module, "LOOKUP_TIMEOUT", 0.01):
            hosts.async_start()
            await asyncio.sleep(0.05)
            hosts.async_refresh()
            await asyncio.sleep(0.05)
        assert dns.call_count == module.MAX_RUNNING
        states = [v.state for v in hosts.views()]
        assert states == ["failing"] * module.MAX_RUNNING + ["pending"] * 3
        release.set()
        async with asyncio.timeout(5):
            while dns.call_count < len(names):
                await asyncio.sleep(0.01)
        await _settle(hass)
        assert [v.state for v in hosts.views()][-3:] == ["ok"] * 3
        assert [c.args[0] for c in dns.call_args_list] == list(names)
    finally:
        release.set()
        hosts.async_stop()
    await _settle(hass)


async def test_stop_starts_no_waiting_lookup(
    hass: HomeAssistant, runtime: Runtime, dns: Mock
) -> None:
    """Names still waiting when Electric Fence stops are never looked up."""
    names = tuple(f"h{n}.example.org" for n in range(module.MAX_RUNNING + 3))
    runtime.settings = replace(runtime.settings, exempt_hosts=names)
    release = threading.Event()
    dns.side_effect = lambda *_a, **_k: release.wait(5) and _answer(HOME)
    hosts = ExemptHosts(hass, runtime)
    hosts.async_start()
    await asyncio.sleep(0.05)
    hosts.async_stop()
    release.set()
    await _settle(hass)
    assert dns.call_count == module.MAX_RUNNING


async def test_views(
    hass: HomeAssistant, hosts: ExemptHosts, runtime: Runtime, dns: Mock
) -> None:
    """Each state shows, with what is exempt at that moment."""
    [view] = ExemptHosts(hass, runtime).views()
    assert (view.state, view.addresses, view.looked_up_at) == ("pending", (), None)
    await _settle(hass)
    [view] = hosts.views()
    assert (view.state, view.addresses) == ("ok", (HOME,))
    assert view.looked_up_at is not None
    dns.side_effect = socket.gaierror
    await _refresh(hass, hosts)
    [failing] = hosts.views()
    assert (failing.state, failing.addresses) == ("failing", (HOME,))
    assert failing.looked_up_at == view.looked_up_at
    later = module.time.monotonic() + module.MAX_AGE + 1
    with patch.object(module.time, "monotonic", return_value=later):
        assert hosts.views()[0].addresses == ()
    dns.side_effect = None
    dns.return_value = _answer("192.168.1.2")
    await _refresh(hass, hosts)
    [view] = hosts.views()
    assert (view.state, view.addresses) == ("no_public_address", ())


async def test_posture_warns_when_a_name_keeps_failing(
    hass: HomeAssistant,
    hosts: ExemptHosts,
    runtime: Runtime,
    dns: Mock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """One missed lookup is no warning; the third in a row is."""

    async def items() -> list[dict[str, Any]]:
        found = await posture.async_check(hass, runtime, Mock())
        return [i for i in found if i["id"] == "exempt_host_failing"]

    async def item() -> tuple[str, list[str]]:
        [found] = await items()
        return found["level"], found["params"]["hosts"]

    await _settle(hass)
    assert await item() == ("ok", [])
    dns.side_effect = socket.gaierror
    await _refresh(hass, hosts)
    assert await item() == ("ok", [])
    freezer.tick(module.REFRESH_INTERVAL)
    await _refresh(hass, hosts)
    assert await item() == ("ok", [])
    freezer.tick(module.REFRESH_INTERVAL)
    await _refresh(hass, hosts)
    assert await item() == ("warning", [HOST])
    dns.side_effect = None
    await _refresh(hass, hosts)
    assert await item() == ("ok", [])
    runtime.settings = replace(runtime.settings, exempt_hosts=())
    assert await items() == []


async def test_not_banned_end_to_end(
    hass: HomeAssistant, setup_entry: MockConfigEntry, dns: Mock
) -> None:
    """Adding a host in the settings works at once for the ban rule."""
    runtime: Runtime = setup_entry.runtime_data
    assert runtime.ip_policy is not None
    assert runtime.bans is not None
    assert runtime.exempt_hosts is not None
    hass.config_entries.async_update_entry(
        setup_entry, options={**setup_entry.options, "exempt_hosts": HOST}
    )
    # Not `_settle`: the worker of a real entry is a task that never ends.
    async with asyncio.timeout(5):
        while not _has(runtime.exempt_hosts, HOME):
            await asyncio.sleep(0.01)
    for ip in (HOME, MOVED):
        for _ in range(runtime.settings.ban_threshold):
            runtime.ip_policy.on_attempt(
                ip, LoginResult.FAILED, LoginReason.WRONG_PASSWORD, username="x"
            )
    await hass.async_block_till_done()
    assert runtime.bans.is_blocked(HOME) is False
    assert runtime.bans.is_blocked(MOVED) is True
    assert await runtime.bans.async_ban(HOME, 5, None, None) is False
