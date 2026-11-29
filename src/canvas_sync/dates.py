"""Local <-> UTC date handling (CONTRACTS.md section 3).

Dates in the course tree are written in the course's local time zone and
converted to UTC only when talking to Canvas. All conversion goes through
``zoneinfo`` so DST is handled by the tz database.

Ambiguous and nonexistent local times
-------------------------------------
During the November "fall back" transition a local time such as 01:30 occurs
twice; we resolve it with ``fold=0``, i.e. the first occurrence (still on
daylight time). During the March "spring forward" transition a time such as
02:30 does not exist; with ``fold=0`` it is read using the offset in force
before the gap and so normalises to 03:30 (daylight time). ``parse_local``
always returns the normalised, valid local time.

Known limitation: the written form ``YYYY-MM-DD HH:MM`` does not say which
occurrence of an ambiguous time is meant, so a time fetched from the second
(standard-time) occurrence re-parses as the first and drifts by an hour. Use
``is_ambiguous_local`` to warn. Compare round trips with ``to_canvas`` strings:
datetime ``==`` ignores ``fold``.

Seconds are preserved (Canvas commonly uses 23:59:59): ``format_local`` omits
``:SS`` only when seconds are zero.

Relative dates (term rollover)
------------------------------
``week N <day> [HH:MM]`` (e.g. ``week 3 fri 23:59``) is resolved against a ``Term``
(``term_start`` and ``term_breaks`` from course.yaml). The result is a ``RelativeDT``: a
``datetime`` that also remembers the text it was written as, so ``format_local`` writes the
relative form back. It compares and converts like the instant it resolves to; ``replace``
or arithmetic yields a plain datetime or a copy without the text (``format_local`` then writes
the absolute form).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, SupportsIndex
from zoneinfo import ZoneInfo

from canvas_sync.errors import ValidationError

LocalDT = datetime  # always timezone-aware, in the course zone, microseconds = 0

_FORMAT = "%Y-%m-%d %H:%M"
_FORMAT_SECONDS = "%Y-%m-%d %H:%M:%S"

MAX_WEEK = 200
_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_WEEK_WORD = re.compile(r"week\b", re.IGNORECASE)
_RELATIVE = re.compile(
    r"week\s+(-?\d+)\s+([a-z]+)(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?", re.IGNORECASE
)


class RelativeDT(datetime):
    """A resolved datetime that remembers its relative text (``week 3 fri 23:59``)."""

    relative: str = ""

    @classmethod
    def of(cls, dt: datetime, text: str) -> RelativeDT:
        out = cls(
            dt.year,
            dt.month,
            dt.day,
            dt.hour,
            dt.minute,
            dt.second,
            0,
            dt.tzinfo,
            fold=dt.fold,
        )
        out.relative = text
        return out

    def __reduce_ex__(self, protocol: SupportsIndex) -> tuple[Any, ...]:  # type: ignore[override]
        """Copy, deepcopy and pickle keep the relative text."""
        plain = datetime(
            self.year,
            self.month,
            self.day,
            self.hour,
            self.minute,
            self.second,
            0,
            self.tzinfo,
            fold=self.fold,
        )
        return (_restore_relative, (plain, self.relative))


def _restore_relative(plain: datetime, text: str) -> RelativeDT:
    return RelativeDT.of(plain, text)


@dataclass(frozen=True)
class Term:
    """Week numbering: week 1 is the Monday-Sunday week containing ``start``; weeks that
    contain a date of ``breaks`` are not counted."""

    start: date
    breaks: tuple[date, ...] = ()

    def monday_of(self, week: int) -> date:
        """Monday of week ``week`` (>= 1)."""
        if not 1 <= week <= MAX_WEEK:
            raise ValidationError(f"week {week} is out of range: weeks are 1 to {MAX_WEEK}")
        first = self.start - timedelta(days=self.start.weekday())
        offbeat = sorted({b - timedelta(days=b.weekday()) for b in self.breaks})
        cand = first + timedelta(weeks=week - 1)
        for b in offbeat:
            if b < first:
                continue
            if b <= cand:
                cand += timedelta(weeks=1)
            else:
                break
        return cand


def _relative(text: str, tz: ZoneInfo, default_time: time, term: Term | None) -> LocalDT:
    m = _RELATIVE.fullmatch(text)
    if m is None:
        raise ValidationError(f"invalid relative date {text!r}: expected week N <mon..sun> [HH:MM]")
    week, day = int(m[1]), m[2].lower()
    if day not in _DAYS:
        raise ValidationError(
            f"invalid relative date {text!r}: unknown day {m[2]!r} (use mon, tue, wed, thu, "
            "fri, sat or sun)"
        )
    if week < 1:
        raise ValidationError(f"invalid relative date {text!r}: weeks start at 1")
    if week > MAX_WEEK:
        raise ValidationError(f"invalid relative date {text!r}: weeks are 1 to {MAX_WEEK}")
    if term is None:
        raise ValidationError(f"relative date {text!r} needs term_start in course.yaml")
    if m[3] is None:
        at = default_time
    else:
        try:
            at = time(int(m[3]), int(m[4]), int(m[5] or 0))
        except ValueError:
            raise ValidationError(f"invalid relative date {text!r}: bad time") from None
    d = term.monday_of(week) + timedelta(days=_DAYS.index(day))
    return RelativeDT.of(_normalise(datetime.combine(d, at), tz), text)


def _normalise(naive: datetime, tz: ZoneInfo) -> LocalDT:
    """Attach ``tz`` (fold=0) and normalise via UTC so nonexistent times are fixed."""
    naive = naive.replace(microsecond=0, fold=0, tzinfo=None)
    return naive.replace(tzinfo=tz).astimezone(UTC).astimezone(tz)


def parse_local(
    value: str | date | datetime, tz: ZoneInfo, default_time: time, term: Term | None = None
) -> LocalDT:
    """Parse a date or datetime in course-local time.

    Accepts ``"YYYY-MM-DD"`` (uses ``default_time``), ``"YYYY-MM-DD HH:MM"``,
    a ``date`` or a ``datetime``. Naive datetimes are taken as local; aware
    ones are converted to ``tz``. ``week N <day> [HH:MM]`` is resolved against ``term``
    (ValidationError when there is none) and the result remembers its text.
    """
    if not isinstance(value, str | date):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ValidationError(f"invalid date {value!r}: expected a string or date")
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(UTC).astimezone(tz).replace(microsecond=0)
        return _normalise(value, tz)
    if isinstance(value, date):
        return _normalise(datetime.combine(value, default_time), tz)
    text = value.strip()
    if _WEEK_WORD.match(text):
        return _relative(text, tz, default_time, term)
    try:
        if len(text) == 10:
            return _normalise(datetime.combine(date.fromisoformat(text), default_time), tz)
        fmt = _FORMAT_SECONDS if len(text) > 16 else _FORMAT
        return _normalise(datetime.strptime(text, fmt), tz)
    except ValueError:
        raise ValidationError(
            f"invalid date {value!r}: expected YYYY-MM-DD, YYYY-MM-DD HH:MM or YYYY-MM-DD HH:MM:SS"
        ) from None


def format_local(dt: LocalDT) -> str:
    """``"YYYY-MM-DD HH:MM"``, or with ``:SS`` appended if seconds are non-zero. A relative
    date (``RelativeDT``) is written in its relative form."""
    if isinstance(dt, RelativeDT) and dt.relative:
        return dt.relative
    return dt.strftime(_FORMAT if dt.second == 0 else _FORMAT_SECONDS)


def is_ambiguous_local(dt: LocalDT) -> bool:
    """True if this wall-clock time occurs twice (the fall-back hour)."""
    wall = dt.replace(fold=0)
    return wall.utcoffset() != dt.replace(fold=1).utcoffset()


def to_canvas(dt: LocalDT | None) -> str | None:
    """UTC ISO 8601 with a ``Z`` suffix, e.g. ``2025-01-10T07:59:00Z``."""
    if dt is None:
        return None
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def from_canvas(s: str | None, tz: ZoneInfo) -> LocalDT | None:
    """Parse a Canvas UTC timestamp into course-local time ."""
    if s is None:
        return None
    try:
        parsed = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        raise ValidationError(f"invalid Canvas timestamp {s!r}") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(tz).replace(microsecond=0)
