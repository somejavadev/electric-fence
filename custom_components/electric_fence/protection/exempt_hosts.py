"""Host names and addresses the user exempts from bans and slowdowns.

A home with a dynamic public address is known by its (dynamic DNS) name. The
names are looked up in the background and kept in memory, so a login only ever
compares addresses and never waits for DNS.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
import socket
import time
from typing import TYPE_CHECKING, Literal

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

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
# Resolver calls at one time, over all names; the others wait for their turn.
MAX_RUNNING = 4
# A name is reported once its lookups have failed for this long: the third
# failure in a row, so one missed lookup says nothing.
FAILING_AFTER = timedelta(minutes=9)

type HostState = Literal["ok", "pending", "no_public_address", "failing"]


@dataclass(frozen=True, slots=True)
class ExemptHostView:
    """What an exempt host stands for now."""

    host: str
    state: HostState
    # What is exempt right now, as bans count it: IPv6 per prefix.
    addresses: tuple[str, ...]
    # When the addresses were looked up; None for an address, or not yet.
    looked_up_at: datetime | None = None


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


@dataclass(frozen=True, slots=True)
class _Known:
    """The answer of the last lookup that worked."""

    at: float  # monotonic, for its age
    looked_up_at: datetime
    addresses: frozenset[IpAddress]


class ExemptHosts:
    """Knows the current addresses of the exempt hosts."""

    def __init__(self, hass: HomeAssistant, runtime: Runtime) -> None:
        """Initialise without any known address."""
        self._hass = hass
        self._runtime = runtime
        self._known: dict[str, _Known] = {}
        # Names whose last lookup failed, and since when they fail.
        self._failing: dict[str, datetime] = {}
        # Names whose lookup still sits in a thread: a timeout can't stop it.
        self._running: set[str] = set()
        # Names waiting for a free place, in order (a dict keeps it).
        self._queue: dict[str, None] = {}
        self._stopped = False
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
        self._stopped = True
        self._queue.clear()
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        for task in self._tasks:
            task.cancel()

    @callback
    def async_refresh(self, _now: object = None) -> None:
        """Look up every name in the background, a few at a time."""
        hosts = self._names()
        self._known = {h: v for h, v in self._known.items() if h in hosts}
        self._failing = {h: v for h, v in self._failing.items() if h in hosts}
        self._queue = {h: None for h in self._queue if h in hosts}
        for host in hosts:
            if host not in self._running:
                self._queue.setdefault(host)
        self._start_queued()

    @callback
    def _start_queued(self) -> None:
        while self._queue and len(self._running) < MAX_RUNNING:
            host = next(iter(self._queue))
            del self._queue[host]
            self._running.add(host)
            task = self._hass.async_create_background_task(
                self._resolve(host), "electric_fence exempt host lookup"
            )
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    def _names(self) -> list[str]:
        """Return the entries that are names, not addresses."""
        hosts = self._runtime.settings.exempt_hosts
        return [h for h in hosts if normalise_ip(h) is None]

    @callback
    def _done_running(self, host: str) -> None:
        self._running.discard(host)
        if not self._stopped:
            self._start_queued()

    async def _resolve(self, host: str) -> None:
        job = self._hass.async_add_executor_job(_lookup, host)
        job.add_done_callback(lambda _: self._done_running(host))
        try:
            async with asyncio.timeout(LOOKUP_TIMEOUT):
                addresses = await asyncio.shield(job)
        except Exception as err:  # noqa: BLE001
            if host not in self._failing:
                self._failing[host] = dt_util.utcnow()
                _LOGGER.warning(
                    "Electric Fence could not look up an exempt host: %s",
                    type(err).__name__,
                )
            return
        self._failing.pop(host, None)
        self._known[host] = _Known(time.monotonic(), dt_util.utcnow(), addresses)

    def _addresses(self, host: str) -> frozenset[IpAddress]:
        """Return the addresses a host exempts now; memory only."""
        if (literal := normalise_ip(host)) is not None:
            return frozenset({literal})
        known = self._known.get(host)
        if known is None or known.at < time.monotonic() - MAX_AGE:
            return frozenset()
        return known.addresses

    def contains(self, addr: IpAddress) -> bool:
        """Return whether an address belongs to an exempt host; memory only.

        IPv6 is compared per prefix, as failures and bans are counted: the
        devices of a home share its prefix, not one address.
        """
        settings = self._runtime.settings
        if not settings.exempt_hosts:
            return False
        key = address_key(addr, settings.ipv6_prefix)
        return any(
            address_key(known, settings.ipv6_prefix) == key
            for host in settings.exempt_hosts
            for known in self._addresses(host)
        )

    def views(self) -> list[ExemptHostView]:
        """Return every exempt host with what it stands for now."""
        return [self._view(host) for host in self._runtime.settings.exempt_hosts]

    def _view(self, host: str) -> ExemptHostView:
        prefix = self._runtime.settings.ipv6_prefix
        addresses = tuple(
            sorted({address_key(a, prefix) for a in self._addresses(host)})
        )
        if normalise_ip(host) is not None:
            return ExemptHostView(host, "ok", addresses)
        known = self._known.get(host)
        state: HostState
        if host in self._failing:
            state = "failing"
        elif known is None:
            state = "pending"
        else:
            state = "ok" if known.addresses else "no_public_address"
        return ExemptHostView(
            host, state, addresses, known.looked_up_at if known else None
        )

    def keep_failing(self) -> list[str] | None:
        """Return the names that keep failing; None without any name."""
        if not (names := self._names()):
            return None
        before = dt_util.utcnow() - FAILING_AFTER
        return [h for h in names if (at := self._failing.get(h)) and at <= before]
