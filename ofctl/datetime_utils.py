"""Strict local datetime validation with DST gap and ambiguity detection."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .errors import ERR_INVALID_DATETIME, OfctlError

_LOCAL_ISO_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})$")
_DATE_ONLY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


def get_local_tz(tz_name: str | None = None) -> ZoneInfo | timezone:
    if tz_name:
        try:
            return ZoneInfo(tz_name)
        except Exception as exc:
            raise OfctlError(ERR_INVALID_DATETIME, f"Unknown timezone {tz_name!r}: {exc}") from exc
    local_tz = datetime.now().astimezone().tzinfo
    if local_tz is None:
        return timezone.utc
    return local_tz


def parse_local_datetime(value: str | None, tz_name: str | None = None) -> str | None:
    """Validate local wall-clock YYYY-MM-DDTHH:MM:SS (or YYYY-MM-DD -> 10:00:00) and return UTC ISO-8601.

    Rejects:
    - Offsets / trailing Z (caller must pass explicit local wall time)
    - Non-existent DST spring-forward gap times (e.g. 2026-03-08T02:30:00 in America/Denver)
    - Ambiguous DST fall-back repeated times (e.g. 2026-11-01T01:30:00 in America/Denver)
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise OfctlError(ERR_INVALID_DATETIME, "Datetime must be a string or null")

    raw = value.strip()
    if not raw:
        raise OfctlError(ERR_INVALID_DATETIME, "Datetime cannot be empty; pass null to clear")

    if _DATE_ONLY_RE.match(raw):
        raw = f"{raw}T10:00:00"

    if not _LOCAL_ISO_RE.match(raw):
        raise OfctlError(
            ERR_INVALID_DATETIME,
            f"Expected local wall-clock YYYY-MM-DDTHH:MM:SS (no offset/Z) or YYYY-MM-DD, got {value!r}",
        )

    try:
        naive = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%S")
    except ValueError as exc:
        raise OfctlError(ERR_INVALID_DATETIME, f"Invalid calendar date/time {value!r}: {exc}") from exc

    tz = get_local_tz(tz_name)

    dt_fold0 = naive.replace(tzinfo=tz, fold=0)
    dt_fold1 = naive.replace(tzinfo=tz, fold=1)

    # Check for DST spring-forward gap: round-trip through UTC changes local wall time
    rt0 = dt_fold0.astimezone(timezone.utc).astimezone(tz)
    if rt0.replace(tzinfo=None) != naive:
        raise OfctlError(
            ERR_INVALID_DATETIME,
            f"Local datetime {value!r} falls in a non-existent DST spring-forward gap",
            details={"input": value, "timezone": str(tz)},
        )

    # Check for DST fall-back ambiguity: fold=0 and fold=1 map to different UTC instants
    utc0 = dt_fold0.astimezone(timezone.utc)
    utc1 = dt_fold1.astimezone(timezone.utc)
    if utc0 != utc1:
        raise OfctlError(
            ERR_INVALID_DATETIME,
            f"Local datetime {value!r} is ambiguous during DST fall-back transition",
            details={"input": value, "timezone": str(tz)},
        )

    return utc0.strftime("%Y-%m-%dT%H:%M:%SZ")
