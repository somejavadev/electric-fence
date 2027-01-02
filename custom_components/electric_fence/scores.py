"""Abuse scores of the addresses that fail to log in.

Off unless the user turns it on and gives an AbuseIPDB key. Everything happens
in the background after a failed login is stored, so a login never waits for
it, and only the public address itself is sent.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING, Literal

from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .abuseipdb import (
    AbuseIpdbError,
    AddressRefusedError,
    KeyRefusedError,
    RateLimitedError,
    Score,
    async_check,
)
from .failopen import FailOpen
from .geo.base import classify_ip
from .models import LoginAttempt, LoginResult, Record
from .protection.network import normalise_ip

if TYPE_CHECKING:
    from .runtime import Runtime

_LOGGER = logging.getLogger(__name__)

# An answer is used this long before the address is asked about again.
MAX_AGE = timedelta(hours=24)
RETRY_AFTER = timedelta(minutes=15)
_SHORTEST_WAIT = 60
_LONGEST_WAIT = 86400
# Addresses waiting at one time; in a flood the oldest are dropped.
MAX_QUEUE = 500
# The third failure in a row, so one missed lookup says nothing.
FAILING_AFTER = timedelta(minutes=29)

type ScoresState = Literal[
    "ok", "daily_limit", "rate_limited", "failing", "key_refused"
]
type ScoreListener = Callable[[str, Score], None]


@dataclass(frozen=True, slots=True)
class ScoresView:
    """How the lookups are doing."""

    state: ScoresState
    used_today: int
    queued: int
    paused_until: datetime | None
    last_error: str | None


def _midnight(now: datetime) -> datetime:
    """Return the start of the day in UTC, when AbuseIPDB starts counting."""
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def score_key(ip: str | None) -> str | None:
    """Return the form a score is stored under; None for no or a bad address."""
    addr = None if ip is None else normalise_ip(ip)
    return None if addr is None else str(addr)


class Scores:
    """Looks up the addresses of failed logins, one at a time."""

    def __init__(self, hass: HomeAssistant, runtime: Runtime) -> None:
        """Initialise; nothing is asked before `async_start`."""
        self._hass = hass
        self._runtime = runtime
        self._guard = FailOpen("address scores")
        # Answers of the last 24 hours. They also count the lookups of today:
        # no address is asked about twice within a day.
        self._fresh: dict[str, Score] = {}
        # Waiting addresses, the newest last, and whether a high score is told.
        self._queue: dict[str, bool] = {}
        # Addresses AbuseIPDB doesn't take, so they aren't sent again.
        self._refused_ips: set[str] = set()
        self._state: ScoresState = "ok"
        self._paused_until: datetime | None = None
        self._failing_since: datetime | None = None
        self._last_error: str | None = None
        self._started = False
        self._task: asyncio.Task[None] | None = None
        self._unsub_pause: CALLBACK_TYPE | None = None
        self._listeners: set[ScoreListener] = set()

    @property
    def enabled(self) -> bool:
        """Return whether scores are on and there is a key."""
        settings = self._runtime.settings
        return settings.abuse_scores and bool(settings.abuse_api_key)

    async def async_start(self) -> None:
        """Load the recent answers, then look up what has none. Never raises."""
        self._started = True
        if not self.enabled:
            return
        since = dt_util.utcnow() - MAX_AGE
        try:
            self._fresh, ips = await self._hass.async_add_executor_job(
                self._load, since
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Electric Fence could not load address scores: %s", type(err).__name__
            )
            return
        for ip in reversed(ips):
            # Old news: shown in the panel, but nobody is told.
            self._add(ip, tell=False)
        self._work()

    def _load(self, since: datetime) -> tuple[dict[str, Score], list[str]]:
        store = self._runtime.store
        return store.scores_since(since), store.failed_ips_since(since, MAX_QUEUE)

    @callback
    def async_stop(self) -> None:
        """Stop looking addresses up."""
        self._started = False
        self._reset()
        self._listeners.clear()

    def _reset(self) -> None:
        self._queue.clear()
        self._end_pause()
        self._state = "ok"
        self._failing_since = self._last_error = None
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def async_apply_settings(self) -> None:
        """Start over with a changed switch or key. Never raises.

        Turning scores off also deletes them.
        """
        self._reset()
        self._refused_ips.clear()
        if self.enabled:
            await self.async_start()
            return
        self._fresh = {}
        try:
            await self._hass.async_add_executor_job(self._runtime.store.clear_scores)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Electric Fence could not delete address scores: %s",
                type(err).__name__,
            )

    @callback
    def async_limit_changed(self) -> None:
        """Go on at once when a higher daily limit allows it."""
        if self._state == "daily_limit":
            self._end_pause()
            self._state = "ok"
            self._work()

    @callback
    def on_record(self, rec: Record) -> None:
        """Queue the address of a stored failed login (worker listener)."""
        if (
            self.enabled
            and isinstance(rec, LoginAttempt)
            and rec.result is LoginResult.FAILED
            and rec.ip is not None
        ):
            self._add(rec.ip, tell=True)
            self._work()

    def known(self, ip: str | None) -> Score | None:
        """Return the answer of the last 24 hours, if any; memory only."""
        key = score_key(ip)
        if key is None or not self.enabled or (found := self._fresh.get(key)) is None:
            return None
        return found if dt_util.utcnow() - found.checked_at < MAX_AGE else None

    def _add(self, ip: str, *, tell: bool) -> None:
        addr = normalise_ip(ip)
        if addr is None or not classify_ip(str(addr))[2]:
            return
        hosts = self._runtime.exempt_hosts
        if hosts is not None and hosts.contains(addr):
            # A place the user trusts, mostly their own home.
            return
        key = str(addr)
        if key in self._refused_ips or self.known(key) is not None:
            return
        # Again at the end: the newest is the one somebody is looking at.
        self._queue[key] = self._queue.pop(key, False) or tell
        if len(self._queue) > MAX_QUEUE:
            del self._queue[next(iter(self._queue))]

    def _used_today(self) -> int:
        now = dt_util.utcnow()
        self._fresh = {
            ip: s for ip, s in self._fresh.items() if now - s.checked_at < MAX_AGE
        }
        today = _midnight(now)
        return sum(s.checked_at >= today for s in self._fresh.values())

    @callback
    def _work(self) -> None:
        if (
            self._started
            and self.enabled
            and self._queue
            and self._task is None
            and self._paused_until is None
            and self._state != "key_refused"
        ):
            task = self._hass.async_create_background_task(
                self._run(), "electric_fence address scores"
            )
            self._task = task
            task.add_done_callback(self._on_done)

    @callback
    def _on_done(self, task: asyncio.Task[None]) -> None:
        if self._task is not task:
            return
        self._task = None
        if not task.cancelled() and (err := task.exception()) is not None:
            self._fail(type(err).__name__)
        # An address may have come in after the last look at the queue.
        self._work()

    @callback
    def _pause(self, state: ScoresState, wait: timedelta) -> None:
        self._end_pause()
        self._state = state
        self._paused_until = dt_util.utcnow() + wait

        @callback
        def _again(_now: datetime) -> None:
            self._unsub_pause = None
            self._paused_until = None
            # A failing lookup stays failing until one works.
            if self._state != "failing":
                self._state = "ok"
            self._work()

        self._unsub_pause = async_call_later(
            self._hass,
            wait,
            HassJob(_again, "electric_fence score pause", cancel_on_shutdown=True),
        )

    def _end_pause(self) -> None:
        self._paused_until = None
        if self._unsub_pause is not None:
            self._unsub_pause()
            self._unsub_pause = None

    @callback
    def _fail(self, error: str) -> None:
        if self._failing_since is None:
            self._failing_since = dt_util.utcnow()
            _LOGGER.warning("Electric Fence could not look up a score: %s", error)
        self._last_error = error
        self._pause("failing", RETRY_AFTER)

    async def _run(self) -> None:
        """Ask about one waiting address after the other."""
        session = async_get_clientsession(self._hass)
        while self._queue:
            settings = self._runtime.settings
            if self._used_today() >= settings.abuse_daily_limit:
                now = dt_util.utcnow()
                self._pause("daily_limit", _midnight(now) + timedelta(days=1) - now)
                return
            ip = next(reversed(self._queue))
            try:
                score = await async_check(session, settings.abuse_api_key or "", ip)
            except KeyRefusedError as err:
                self._state = "key_refused"
                self._last_error = str(err)
                _LOGGER.warning("AbuseIPDB refused the API key")
                return
            except RateLimitedError as err:
                seconds = err.seconds or int(RETRY_AFTER.total_seconds())
                seconds = min(max(seconds, _SHORTEST_WAIT), _LONGEST_WAIT)
                self._pause("rate_limited", timedelta(seconds=seconds))
                return
            except AddressRefusedError:
                self._queue.pop(ip, None)
                if len(self._refused_ips) < MAX_QUEUE:
                    self._refused_ips.add(ip)
                continue
            except AbuseIpdbError as err:
                self._fail(str(err))
                return
            self._state = "ok"
            self._failing_since = self._last_error = None
            tell = self._queue.pop(ip, False)
            self._fresh[ip] = score
            await self._save(ip, score)
            self._publish(ip, score)
            if tell and self._runtime.alerts is not None:
                self._runtime.alerts.reported_address(ip, score)

    async def _save(self, ip: str, score: Score) -> None:
        try:
            await self._hass.async_add_executor_job(
                self._runtime.store.save_score, ip, score
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Electric Fence could not save an address score: %s",
                type(err).__name__,
            )

    @callback
    def add_listener(self, cb: ScoreListener) -> CALLBACK_TYPE:
        """Call `cb` with each new answer."""
        self._listeners.add(cb)

        @callback
        def _remove() -> None:
            self._listeners.discard(cb)

        return _remove

    def _publish(self, ip: str, score: Score) -> None:
        for listener in list(self._listeners):
            self._guard.call(listener, ip, score)

    def view(self) -> ScoresView | None:
        """Return how the lookups are doing; None while scores are off."""
        if not self.enabled:
            return None
        return ScoresView(
            self._state,
            self._used_today(),
            len(self._queue),
            self._paused_until,
            self._last_error,
        )

    def problem(self) -> Literal["key_refused", "failing"] | None:
        """Return what keeps lookups from working, once it has lasted."""
        if self._state == "key_refused":
            return "key_refused"
        since = self._failing_since
        if since is not None and dt_util.utcnow() - since >= FAILING_AFTER:
            return "failing"
        return None
