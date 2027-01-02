"""Tests for the abuse scores of addresses that fail to log in."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
from typing import Any
from unittest.mock import Mock, patch

from aiohttp import ClientError
from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker
from pytest_homeassistant.typing import ClientSessionGenerator, WebSocketGenerator

from custom_components.electric_fence import posture, scores as module
from custom_components.electric_fence.abuseipdb import (
    CHECK_URL,
    AbuseIpdbError,
    AddressRefusedError,
    KeyRefusedError,
    RateLimitedError,
    Score,
    async_check,
    async_key_accepted,
)
from custom_components.electric_fence.alerts import Alerter
from custom_components.electric_fence.models import (
    LoginAttempt,
    LoginReason,
    LoginResult,
    Source,
    UserExists,
)
from custom_components.electric_fence.runtime import Runtime
from custom_components.electric_fence.scores import Scores
from custom_components.electric_fence.settings import Settings
from custom_components.electric_fence.storage import (
    _AUDIT_SCHEMA,
    _PROTECTION_SCHEMA,
    _SCHEMA,
    SCHEMA_VERSION,
    FenceStore,
)
from homeassistant.components.persistent_notification import (
    _async_get_or_create_notifications,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from tests.helpers import flush_worker, make_runtime
from tests.test_alerts import settle_loaded

KEY = "SECRET-ABUSE-KEY"
# Public addresses: documentation ranges are not, and only public ones are sent.
IP = "8.8.4.4"
OTHER = "8.8.4.5"
V6 = "2606:4700:1:2::1"
NOON = datetime(2026, 10, 24, 12, tzinfo=UTC)
ON = {"abuse_scores": True, "abuse_api_key": KEY}


def answer(score: Any = 90, **data: Any) -> dict[str, Any]:
    """Return a body as AbuseIPDB sends it."""
    return {
        "data": {
            "abuseConfidenceScore": score,
            "totalReports": 12,
            "isp": "Example Hosting",
            "isTor": False,
            "lastReportedAt": "2026-10-23T10:00:00+00:00",
            **data,
        }
    }


def a_score(score: int = 90, checked_at: datetime | None = None) -> Score:
    """Return a score."""
    return Score(score, 12, "Example Hosting", False, None, checked_at or NOON)


def failed(ip: str | None = IP, **kw: Any) -> LoginAttempt:
    """Return a failed login."""
    base = LoginAttempt(
        ts=dt_util.utcnow(),
        result=LoginResult.FAILED,
        reason=LoginReason.WRONG_PASSWORD,
        username_typed="admin",
        user_exists=UserExists.YES,
        user_id=None,
        provider="homeassistant",
        ip=ip,
        source=Source.REMOTE,
        url=None,
        user_agent=None,
        client_id=None,
    )
    return replace(base, **kw)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[FenceStore]:
    """Return an open store."""
    s = FenceStore(tmp_path / "fence.db")
    s.open()
    yield s
    s.close()


@pytest.fixture
def check() -> Iterator[Mock]:
    """Answer the lookups of the module under test."""
    with patch.object(module, "async_check") as mock:

        async def _answer(*_: Any) -> Score:
            await asyncio.sleep(0)  # as a request does
            return a_score(checked_at=dt_util.utcnow())

        mock.side_effect = _answer
        yield mock


@pytest.fixture
async def runtime(
    hass: HomeAssistant, store: FenceStore, freezer: FrozenDateTimeFactory
) -> Runtime:
    """Return a runtime with scores on."""
    freezer.move_to(NOON)
    assert await async_setup_component(hass, "persistent_notification", {})
    rt = make_runtime(hass, store)
    rt.settings = Settings(abuse_scores=True, abuse_api_key=KEY)
    rt.alerts = Alerter(hass, rt)
    return rt


@pytest.fixture
async def scores(
    hass: HomeAssistant, runtime: Runtime, check: Mock
) -> AsyncIterator[Scores]:
    """Return the scores, started."""
    scores = Scores(hass, runtime)
    runtime.scores = scores
    await scores.async_start()
    yield scores
    scores.async_stop()


async def _settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


async def _later(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, wait: timedelta
) -> None:
    freezer.tick(wait)
    async_fire_time_changed(hass)
    await _settle(hass)


def _asked(check: Mock) -> list[str]:
    return [call.args[2] for call in check.call_args_list]


async def _problem(hass: HomeAssistant, runtime: Runtime) -> list[dict[str, Any]]:
    found = await posture.async_check(hass, runtime, runtime.store)
    return [i for i in found if i["id"] == "score_lookup_failing"]


# The client


async def test_client_sends_only_the_address(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The request holds the address, the period and the key, nothing else."""
    aioclient_mock.get(CHECK_URL, json=answer(isTor=True))
    score = await async_check(async_get_clientsession(hass), KEY, IP)
    assert (score.score, score.reports, score.isp, score.tor) == (
        90,
        12,
        "Example Hosting",
        True,
    )
    assert score.last_reported_at == datetime(2026, 10, 23, 10, tzinfo=UTC)
    _method, url, data, headers = aioclient_mock.mock_calls[0]
    assert dict(url.query) == {"ipAddress": IP, "maxAgeInDays": "90"}
    assert data is None
    assert headers == {"Key": KEY, "Accept": "application/json"}


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (401, KeyRefusedError),
        (403, KeyRefusedError),
        (422, AddressRefusedError),
        (429, RateLimitedError),
        (302, AbuseIpdbError),
        (500, AbuseIpdbError),
    ],
)
async def test_client_errors_hold_no_secret(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    status: int,
    error: type[AbuseIpdbError],
) -> None:
    """Each answer has its error, without the key or the address."""
    aioclient_mock.get(CHECK_URL, status=status, headers={"Retry-After": "120"})
    with pytest.raises(error) as err:
        await async_check(async_get_clientsession(hass), KEY, IP)
    assert type(err.value) is error
    assert KEY not in str(err.value)
    assert IP not in str(err.value)
    if isinstance(err.value, RateLimitedError):
        assert err.value.seconds == 120


@pytest.mark.parametrize(
    "body",
    [[], {}, {"data": []}, answer(None), answer(True), answer(101), answer(-1)],
)
async def test_client_refuses_odd_answers(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, body: Any
) -> None:
    """Something that is not a score is an error."""
    aioclient_mock.get(CHECK_URL, json=body)
    with pytest.raises(AbuseIpdbError, match="unexpected answer"):
        await async_check(async_get_clientsession(hass), KEY, IP)


async def test_client_odd_details_and_no_connection(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Odd details are left out; a failed request names only its type."""
    odd = answer(5, totalReports="many", isp=7, isTor="yes", lastReportedAt="never")
    aioclient_mock.get(CHECK_URL, json=odd)
    session = async_get_clientsession(hass)
    score = await async_check(session, KEY, IP)
    assert (score.score, score.reports, score.isp, score.tor) == (5, 0, None, False)
    assert score.last_reported_at is None
    aioclient_mock.clear_requests()
    aioclient_mock.get(CHECK_URL, exc=ClientError(f"{KEY} {IP}"))
    with pytest.raises(AbuseIpdbError, match=r"request failed \(ClientError\)$"):
        await async_check(session, KEY, IP)


@pytest.mark.parametrize(
    ("status", "accepted"), [(200, True), (429, True), (422, True), (401, False)]
)
async def test_key_check(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    status: int,
    accepted: bool,
) -> None:
    """Only a refused key is refused, and no real address is sent for it."""
    aioclient_mock.get(CHECK_URL, status=status, json=answer(0))
    session = async_get_clientsession(hass)
    if status == 422:
        with pytest.raises(AbuseIpdbError):
            await async_key_accepted(session, KEY)
        return
    assert await async_key_accepted(session, KEY) is accepted
    assert aioclient_mock.mock_calls[0][1].query["ipAddress"] == "127.0.0.1"


# The queue


@pytest.mark.parametrize(
    "settings", [Settings(), Settings(abuse_scores=True), Settings(abuse_api_key=KEY)]
)
async def test_nothing_is_sent_while_off(
    hass: HomeAssistant,
    runtime: Runtime,
    store: FenceStore,
    check: Mock,
    settings: Settings,
) -> None:
    """Without the switch and a key there is no request at all."""
    runtime.settings = settings
    store.insert([failed()])
    scores = Scores(hass, runtime)
    runtime.scores = scores
    await scores.async_start()
    scores.on_record(failed())
    await _settle(hass)
    check.assert_not_called()
    assert scores.view() is None
    assert await _problem(hass, runtime) == []


async def test_address_is_asked_once_a_day(
    hass: HomeAssistant,
    scores: Scores,
    store: FenceStore,
    check: Mock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """An answer is kept, used for 24 hours and then asked for again."""
    heard: list[tuple[str, Score]] = []
    remove = scores.add_listener(lambda ip, s: heard.append((ip, s)))
    for ip in (IP, f"::ffff:{IP}"):
        scores.on_record(failed(ip))
        await _settle(hass)
    assert _asked(check) == [IP]
    assert [ip for ip, _ in heard] == [IP]
    known = scores.known(IP)
    assert known is not None
    assert store.scores_for([IP, OTHER]) == {IP: known}
    view = scores.view()
    assert view is not None
    assert (view.state, view.used_today, view.queued) == ("ok", 1, 0)
    remove()
    freezer.tick(timedelta(hours=24))
    assert scores.known(IP) is None
    scores.on_record(failed())
    await _settle(hass)
    assert _asked(check) == [IP, IP]
    assert len(heard) == 1


async def test_only_failed_public_addresses_are_sent(
    hass: HomeAssistant, scores: Scores, runtime: Runtime, check: Mock
) -> None:
    """Local, exempt and odd addresses stay here, and successful logins."""
    runtime.exempt_hosts = Mock()
    runtime.exempt_hosts.contains = lambda addr: str(addr) == OTHER
    local = ("192.168.1.5", "127.0.0.1", "100.64.0.1", "203.0.113.7", "fd00::1")
    for ip in (*local, OTHER, "nonsense", None):
        scores.on_record(failed(ip))
    success = {"result": LoginResult.SUCCESS, "reason": LoginReason.OK}
    scores.on_record(failed(IP, **success))
    await _settle(hass)
    check.assert_not_called()


async def test_start_looks_up_the_last_day_without_alerts(
    hass: HomeAssistant, runtime: Runtime, store: FenceStore, check: Mock
) -> None:
    """Recent failures without an answer are asked about, newest first."""
    runtime.settings = replace(runtime.settings, notify_reported_address=True)
    store.insert(
        [
            failed(OTHER, ts=NOON - timedelta(hours=2)),
            failed(V6, ts=NOON - timedelta(hours=1)),
            failed(IP, ts=NOON - timedelta(hours=1)),
            failed("8.8.8.8", ts=NOON - timedelta(hours=25)),
        ]
    )
    store.save_score(IP, a_score(checked_at=NOON - timedelta(hours=3)))
    scores = Scores(hass, runtime)
    await scores.async_start()
    await _settle(hass)
    assert _asked(check) == [V6, OTHER]
    assert not _async_get_or_create_notifications(hass)
    scores.async_stop()


async def test_daily_limit_waits_for_midnight(
    hass: HomeAssistant,
    scores: Scores,
    runtime: Runtime,
    check: Mock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Past the limit lookups wait until the next day in UTC."""
    runtime.settings = replace(runtime.settings, abuse_daily_limit=1)
    scores.on_record(failed(IP))
    scores.on_record(failed(OTHER))
    await _settle(hass)
    assert _asked(check) == [IP]
    view = scores.view()
    assert view is not None
    assert (view.state, view.used_today, view.queued) == ("daily_limit", 1, 1)
    assert view.paused_until == NOON + timedelta(hours=12)
    assert (await _problem(hass, runtime))[0]["level"] == "ok"
    await _later(hass, freezer, timedelta(hours=12))
    assert _asked(check) == [IP, OTHER]


async def test_higher_limit_goes_on(
    hass: HomeAssistant, scores: Scores, runtime: Runtime, check: Mock
) -> None:
    """Raising the limit ends the wait."""
    runtime.settings = replace(runtime.settings, abuse_daily_limit=1)
    scores.on_record(failed(IP))
    scores.on_record(failed(OTHER))
    await _settle(hass)
    runtime.settings = replace(runtime.settings, abuse_daily_limit=2)
    scores.async_limit_changed()
    await _settle(hass)
    assert _asked(check) == [IP, OTHER]


async def test_limit_survives_a_restart(
    hass: HomeAssistant, scores: Scores, runtime: Runtime, check: Mock
) -> None:
    """The lookups of today count after a restart too."""
    runtime.settings = replace(runtime.settings, abuse_daily_limit=1)
    scores.on_record(failed(IP))
    await _settle(hass)
    again = Scores(hass, runtime)
    await again.async_start()
    again.on_record(failed(OTHER))
    await _settle(hass)
    assert _asked(check) == [IP]
    again.async_stop()


@pytest.mark.parametrize(
    ("seconds", "wait"), [(120, 120), (1, 60), (None, 900), (10**9, 86400)]
)
async def test_rate_limited(
    hass: HomeAssistant,
    scores: Scores,
    check: Mock,
    freezer: FrozenDateTimeFactory,
    seconds: int | None,
    wait: int,
) -> None:
    """AbuseIPDB's own limit is waited for as it says, within reason."""
    check.side_effect = RateLimitedError(seconds)
    scores.on_record(failed())
    await _settle(hass)
    view = scores.view()
    assert view is not None
    assert view.state == "rate_limited"
    assert view.paused_until == NOON + timedelta(seconds=wait)
    scores.on_record(failed(OTHER))
    await _settle(hass)
    assert check.call_count == 1


async def test_refused_key_stops_until_it_changes(
    hass: HomeAssistant,
    scores: Scores,
    runtime: Runtime,
    store: FenceStore,
    check: Mock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A refused key is reported and not tried again; a new one starts over."""
    check.side_effect = KeyRefusedError("AbuseIPDB refused the API key")
    store.insert([failed()])
    for ip in (IP, OTHER):
        scores.on_record(failed(ip))
        await _settle(hass)
    assert check.call_count == 1
    item = (await _problem(hass, runtime))[0]
    assert item["level"] == "warning"
    assert item["params"]["problem"] == "key_refused"
    assert KEY not in caplog.text
    assert IP not in caplog.text
    check.side_effect = lambda *_: a_score()
    runtime.settings = replace(runtime.settings, abuse_api_key="new")
    await scores.async_apply_settings()
    await _settle(hass)
    assert check.call_args.args[1:] == ("new", IP)
    assert (await _problem(hass, runtime))[0]["level"] == "ok"


async def test_failing_lookup_is_retried_and_reported(
    hass: HomeAssistant,
    scores: Scores,
    runtime: Runtime,
    check: Mock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """It is tried again every 15 minutes; the third failure is reported."""
    works = check.side_effect
    check.side_effect = AbuseIpdbError("AbuseIPDB returned HTTP 500")
    scores.on_record(failed())
    await _settle(hass)
    for count in (2, 3):
        assert (await _problem(hass, runtime))[0]["level"] == "ok"
        await _later(hass, freezer, module.RETRY_AFTER)
        assert check.call_count == count
    item = (await _problem(hass, runtime))[0]
    assert item["params"] == {
        "problem": "failing",
        "last_error": "AbuseIPDB returned HTTP 500",
    }
    check.side_effect = works
    await _later(hass, freezer, module.RETRY_AFTER)
    assert (await _problem(hass, runtime))[0]["level"] == "ok"
    assert scores.known(IP) is not None


async def test_unexpected_error_pauses(
    hass: HomeAssistant, scores: Scores, check: Mock
) -> None:
    """A bug in a lookup counts as a failure and doesn't spin."""
    check.side_effect = RuntimeError(KEY)
    scores.on_record(failed())
    await _settle(hass)
    view = scores.view()
    assert view is not None
    assert (view.state, view.last_error) == ("failing", "RuntimeError")
    assert check.call_count == 1


async def test_refused_address_is_not_sent_again(
    hass: HomeAssistant, scores: Scores, check: Mock
) -> None:
    """An address AbuseIPDB doesn't take doesn't hold up the others."""
    works = check.side_effect

    async def _check(session: Any, key: str, ip: str) -> Score:
        if ip == OTHER:
            raise AddressRefusedError("refused")
        return await works(session, key, ip)

    check.side_effect = _check
    scores.on_record(failed(OTHER))
    scores.on_record(failed(IP))
    await _settle(hass)
    assert _asked(check) == [OTHER, IP]
    scores.on_record(failed(OTHER))
    await _settle(hass)
    assert check.call_count == 2


async def test_queue_is_bounded(
    scores: Scores, check: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a flood the oldest waiting address is dropped."""
    monkeypatch.setattr(module, "MAX_QUEUE", 2)
    for ip in ("8.8.4.1", "8.8.4.2", "8.8.4.3"):
        scores.on_record(failed(ip))
    view = scores.view()
    assert view is not None
    assert view.queued == 2


async def test_storage_errors_are_survived(
    hass: HomeAssistant, scores: Scores, runtime: Runtime, store: FenceStore
) -> None:
    """A database that can't be read or written never raises."""
    with patch.object(store, "save_score", side_effect=sqlite3.Error):
        scores.on_record(failed())
        await _settle(hass)
    assert scores.known(IP) is not None
    with patch.object(store, "scores_since", side_effect=sqlite3.Error):
        await scores.async_start()
    runtime.settings = Settings()
    with patch.object(store, "clear_scores", side_effect=sqlite3.Error):
        await scores.async_apply_settings()
    assert scores.view() is None


# The alert


@pytest.mark.parametrize(
    ("score", "changes", "told"),
    [
        (75, {"notify_reported_address": True}, True),
        (74, {"notify_reported_address": True}, False),
        (30, {"notify_reported_address": True, "reported_score": 30}, True),
        (100, {}, False),
    ],
)
async def test_alert(
    hass: HomeAssistant,
    scores: Scores,
    runtime: Runtime,
    check: Mock,
    score: int,
    changes: dict[str, Any],
    told: bool,
) -> None:
    """A score from the limit on is told, once, and only when asked to."""
    runtime.settings = replace(runtime.settings, **changes)
    check.side_effect = lambda *_: a_score(score)
    scores.on_record(failed())
    await _settle(hass)
    bell = _async_get_or_create_notifications(hass)
    assert ("electric_fence_reported_address" in bell) is told
    if told:
        message = bell["electric_fence_reported_address"]["message"]
        assert message == (
            f"`{IP}` failed to log in. AbuseIPDB gives it a score of {score} "
            "out of 100, from 12 reports."
        )


# The store


def test_migrates_v3(tmp_path: Path) -> None:
    """A v3 database gains the scores and keeps its rows."""
    path = tmp_path / "fence.db"
    with closing(sqlite3.connect(path)) as con:
        con.executescript(_SCHEMA + _PROTECTION_SCHEMA + _AUDIT_SCHEMA)
        con.execute("INSERT INTO app_repositories (url) VALUES ('https://example.org')")
        con.execute("PRAGMA user_version = 3")
        con.commit()
    store = FenceStore(path)
    store.open()
    with closing(sqlite3.connect(path)) as check:
        assert check.execute("PRAGMA user_version").fetchone()[0] == 4 == SCHEMA_VERSION
    assert store.app_repositories() == {"https://example.org"}
    store.save_score(IP, a_score())
    assert store.scores_for([IP]) == {IP: a_score()}
    store.close()


def test_scores_are_purged(store: FenceStore) -> None:
    """Old scores go with the old records."""
    store.save_score(IP, a_score(checked_at=NOON - timedelta(days=2)))
    store.save_score(V6, a_score())
    store.purge_older_than(NOON - timedelta(days=1))
    assert set(store.scores_since(NOON - timedelta(days=9))) == {V6}
    assert set(store.ipv6_scores()) == {V6}
    store.clear_scores()
    assert store.ipv6_scores() == {}


# With the whole integration


async def _call(ws: Any, command: str, **kw: Any) -> Any:
    await ws.send_json_auto_id({"type": f"electric_fence/{command}", **kw})
    msg = await ws.receive_json()
    assert msg["success"]
    return msg["result"]


async def test_panel_gets_scores(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
    hass_client: ClientSessionGenerator,
    check: Mock,
) -> None:
    """Scores show in every list while on, and are gone once turned off."""
    runtime = setup_entry.runtime_data
    ws = await hass_ws_client(hass)
    assert (await _call(ws, "status"))["scores"] is None
    hass.config_entries.async_update_entry(
        setup_entry, options={**setup_entry.options, **ON}
    )
    await settle_loaded(hass)
    now = dt_util.utcnow()
    for network in ("2606:4700:1:2::/64", IP):
        runtime.store.add_ban(
            network,
            banned_at=now,
            expires_at=None,
            failures=5,
            ban_number=1,
            country_code=None,
            hostname=None,
        )
    for row in runtime.store.active_bans():
        runtime.store.end_ban(row.id, now, "expired", None, None)

    await flush_worker(hass)  # the changed options are a record too
    await ws.send_json_auto_id({"type": "electric_fence/subscribe"})
    assert (await ws.receive_json())["success"]
    for ip in (IP, V6):
        runtime.worker.submit(failed(ip))
    await flush_worker(hass)
    await settle_loaded(hass)
    events = [(await ws.receive_json())["event"] for _ in range(4)]
    logins = [e for e in events if e["type"] == "login"]
    pushed = {e["ip"]: e["score"] for e in events if e["type"] == "score"}
    assert [e["item"]["score"] for e in logins] == [None, None]
    assert set(pushed) == {IP, V6}
    assert pushed[IP]["score"] == 90
    runtime.worker.submit(failed(IP))
    await flush_worker(hass)
    assert (await ws.receive_json())["event"]["item"]["score"] == pushed[IP]

    ws = await hass_ws_client(hass)
    items = (await _call(ws, "logins"))["items"]
    assert [i["score"]["score"] for i in items] == [90, 90, 90]
    overview = await _call(ws, "overview")
    assert overview["failed_24h"]["items"][0]["score"]["score"] == 90
    bans = (await _call(ws, "bans", state="history"))["items"]
    assert [b["score"]["score"] for b in bans] == [90, 90]
    status = await _call(ws, "status")
    assert status["settings"]["abuse_api_key_set"] is True
    assert status["scores"] == {
        "state": "ok",
        "used_today": 2,
        "queued": 0,
        "paused_until": None,
        "last_error": None,
    }
    diag = await get_diagnostics_for_config_entry(hass, hass_client, setup_entry)
    assert diag["scores"]["used_today"] == 2
    for shown in (status, diag):
        assert KEY not in json.dumps(shown)
    assert IP not in json.dumps(diag)

    with patch.object(runtime.store, "scores_for", side_effect=sqlite3.Error):
        items = (await _call(ws, "logins"))["items"]
    assert [i["score"] for i in items] == [None] * 3

    hass.config_entries.async_update_entry(setup_entry, options=Settings().to_options())
    await settle_loaded(hass)
    items = (await _call(ws, "logins"))["items"]
    assert [i["score"] for i in items] == [None] * 3
    assert runtime.store.scores_for([IP, V6]) == {}


async def test_changed_limit_is_applied(
    hass: HomeAssistant, setup_entry: MockConfigEntry, check: Mock
) -> None:
    """A new limit goes to the running lookups without starting over."""
    options = {**setup_entry.options, **ON}
    hass.config_entries.async_update_entry(setup_entry, options=options)
    await settle_loaded(hass)
    scores = setup_entry.runtime_data.scores
    with (
        patch.object(scores, "async_limit_changed") as limit,
        patch.object(scores, "async_apply_settings") as apply,
    ):
        hass.config_entries.async_update_entry(
            setup_entry, options={**options, "abuse_daily_limit": 5}
        )
        await settle_loaded(hass)
    limit.assert_called_once_with()
    apply.assert_not_called()
