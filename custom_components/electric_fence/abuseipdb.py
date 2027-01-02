"""AbuseIPDB client: how often others reported an address.

Only ever called with a public address, and only while the user has turned
scores on. Errors carry neither the key nor the address, so they can be logged.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout

from homeassistant.util import dt as dt_util

CHECK_URL = "https://api.abuseipdb.com/api/v2/check"
# Reports older than this don't count towards the score.
REPORT_DAYS = 90
# Asked about when a key is checked: this machine, so no address is sent.
KEY_CHECK_IP = "127.0.0.1"
_TIMEOUT = ClientTimeout(total=15)
_MAX_TEXT = 100


class AbuseIpdbError(Exception):
    """AbuseIPDB could not be asked, or gave no usable answer."""


class KeyRefusedError(AbuseIpdbError):
    """AbuseIPDB refused the API key."""


class AddressRefusedError(AbuseIpdbError):
    """AbuseIPDB does not accept this address; asking again won't help."""


class RateLimitedError(AbuseIpdbError):
    """The key's own daily limit at AbuseIPDB is used up."""

    def __init__(self, seconds: int | None) -> None:
        """Keep how long AbuseIPDB asks to wait, if it said so."""
        super().__init__("rate limited")
        self.seconds = seconds


@dataclass(frozen=True, slots=True)
class Score:
    """What AbuseIPDB knew about an address when it was asked."""

    score: int  # 0 to 100
    reports: int
    isp: str | None
    tor: bool
    last_reported_at: datetime | None
    checked_at: datetime


def _time(value: Any) -> datetime | None:
    parsed = dt_util.parse_datetime(value) if isinstance(value, str) else None
    return None if parsed is None else dt_util.as_utc(parsed)


def _count(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _parse(body: Any) -> Score:
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        raise AbuseIpdbError("unexpected answer")
    score, isp = _count(data.get("abuseConfidenceScore")), data.get("isp")
    if score is None or score > 100:
        raise AbuseIpdbError("unexpected answer")
    return Score(
        score=score,
        reports=_count(data.get("totalReports")) or 0,
        isp=isp[:_MAX_TEXT] if isinstance(isp, str) and isp else None,
        tor=data.get("isTor") is True,
        last_reported_at=_time(data.get("lastReportedAt")),
        checked_at=dt_util.utcnow(),
    )


async def async_check(session: ClientSession, key: str, ip: str) -> Score:
    """Return the score of an address; raises an AbuseIpdbError."""
    try:
        async with session.get(
            CHECK_URL,
            params={"ipAddress": ip, "maxAgeInDays": str(REPORT_DAYS)},
            headers={"Key": key, "Accept": "application/json"},
            timeout=_TIMEOUT,
            allow_redirects=False,
        ) as resp:
            if resp.status in (401, 403):
                raise KeyRefusedError("AbuseIPDB refused the API key")
            if resp.status == 429:
                wait = resp.headers.get("Retry-After", "")
                raise RateLimitedError(
                    int(wait) if wait.isascii() and wait.isdecimal() else None
                )
            if resp.status in (400, 422):
                raise AddressRefusedError("AbuseIPDB refused the address")
            if resp.status != 200:
                raise AbuseIpdbError(f"AbuseIPDB returned HTTP {resp.status}")
            return _parse(await resp.json())
    except (ClientError, TimeoutError, ValueError) as err:
        raise AbuseIpdbError(
            f"AbuseIPDB request failed ({type(err).__name__})"
        ) from None


async def async_key_accepted(session: ClientSession, key: str) -> bool:
    """Return whether AbuseIPDB accepts a key; raises when it can't be asked."""
    try:
        await async_check(session, key, KEY_CHECK_IP)
    except KeyRefusedError:
        return False
    except RateLimitedError:
        # Used up for today, so it is a real key.
        return True
    return True
