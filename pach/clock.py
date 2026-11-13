"""Injectable clock. Everything that needs the time takes a Clock, never datetime.now()."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Protocol

UTC = timezone.utc


def iso(dt: datetime) -> str:
    """Canonical storage format: UTC, second precision. Sorts lexicographically."""
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def parse(s: str) -> datetime:
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class SimClock:
    """A clock that only moves when told to. Never moves backwards."""

    def __init__(self, start: datetime | None = None):
        self._now = (start or datetime(2026, 1, 1, 8, 0, tzinfo=UTC)).astimezone(UTC)

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> None:
        if delta < timedelta(0):
            raise ValueError("SimClock cannot move backwards")
        self._now += delta

    def set(self, when: datetime) -> None:
        if when < self._now:
            raise ValueError("SimClock cannot move backwards")
        self._now = when.astimezone(UTC)
