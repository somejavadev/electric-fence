"""Host names and addresses the user exempts from bans and slowdowns.

A home with a dynamic public address is known by its (dynamic DNS) name. The
names are looked up in the background and kept in memory, so a login only ever
compares addresses and never waits for DNS.
"""

import asyncio
from datetime import timedelta
import logging
import socket
import time
from typing import TYPE_CHECKING

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval

from ..geo.base import classify_ip
from .network import IpAddress, address_key, normalise_ip

if TYPE_CHECKING:
    from ..runtime import Runtime

_LOGGER = logging.getLogger(__name__)

REFRESH_INTERVAL = timedelta(minutes=5)
# How long the addresses of a name outlive failing lookups. Longer would exempt
# whoever holds the address next.
MAX_AGE = 3600.0
LOOKUP_TIMEOUT = 10.0


def _lookup(host: str) -> frozenset[IpAddress]:
    """Return the public addresses of a name (blocking); raises when it fails.

    Local addresses are left out: behind a split DNS a name can point at the
    reverse proxy, and exempting that would exempt every visitor.
    """
    found = set()
    for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM):
        addr = normalise_ip(str(info[4][0]))
        if addr is not None and classify_ip(str(addr))[2]:
            found.add(addr)
    return frozenset(found)


class ExemptHosts:
    """Knows the current addresses of the exempt hosts."""

    def __init__(self, hass: HomeAssistant, runtime: Runtime) -> None:
        """Initialise without any known address."""
        self._hass = hass
        self._runtime = runtime
        # Host name to (when it was looked up, its addresses).
        self._known: dict[str, tuple[float, frozenset[IpAddress]]] = {}
        # Names whose lookup failed last time, to log a failure once.
        self._failed: set[str] = set()
        # Names whose lookup still sits in a thread: a timeout can't stop it.
        self._running: set[str] = set()
        self._unsub: CALLBACK_TYPE | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    @callback
    def async_start(self) -> None:
        """Look the names up now, in the background, and then regularly."""
        self._unsub = async_track_time_interval(
            self._hass,
            self.async_refresh,
            REFRESH_INTERVAL,
            name="electric_fence exempt hosts",
            cancel_on_shutdown=True,
        )
        self.async_refresh()

    @callback
    def async_stop(self) -> None:
        """Stop looking names up."""
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        for task in self._tasks:
            task.cancel()

    @callback
    def async_refresh(self, _now: object = None) -> None:
        """Look up every name in the background."""
        hosts = self._names()
        self._known = {h: v for h, v in self._known.items() if h in hosts}
        self._failed &= hosts
        for host in hosts - self._running:
            task = self._hass.async_create_background_task(
                self._resolve(host), "electric_fence exempt host lookup"
            )
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    def _names(self) -> set[str]:
        """Return the entries that are names, not addresses."""
        hosts = self._runtime.settings.exempt_hosts
        return {h for h in hosts if normalise_ip(h) is None}

    async def _resolve(self, host: str) -> None:
        self._running.add(host)
        job = self._hass.async_add_executor_job(_lookup, host)
        job.add_done_callback(lambda _: self._running.discard(host))
        try:
            async with asyncio.timeout(LOOKUP_TIMEOUT):
                addresses = await asyncio.shield(job)
        except Exception as err:  # noqa: BLE001
            if host not in self._failed:
                self._failed.add(host)
                _LOGGER.warning(
                    "Electric Fence could not look up an exempt host: %s",
                    type(err).__name__,
                )
            return
        self._failed.discard(host)
        self._known[host] = (time.monotonic(), addresses)

    def contains(self, addr: IpAddress) -> bool:
        """Return whether an address belongs to an exempt host; memory only.

        IPv6 is compared per prefix, as failures and bans are counted: the
        devices of a home share its prefix, not one address.
        """
        settings = self._runtime.settings
        if not settings.exempt_hosts:
            return False
        key = address_key(addr, settings.ipv6_prefix)
        oldest = time.monotonic() - MAX_AGE
        for host in settings.exempt_hosts:
            if (literal := normalise_ip(host)) is not None:
                addresses = frozenset({literal})
            else:
                looked_up, addresses = self._known.get(host, (0.0, frozenset()))
                if looked_up < oldest:
                    continue
            if any(address_key(a, settings.ipv6_prefix) == key for a in addresses):
                return True
        return False
