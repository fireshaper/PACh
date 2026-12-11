"""How a character is told the date.

Left alone, a character is told the real date and time of the machine PACh runs on. A card can say
otherwise, in its `calendar` field:

- a date in the character's own world as it stands today ("Day 41 of the voyage", "the 3rd of
  Harvest, year 212"). The first number in it counts up by one with every real day; with no number
  it stays as written;
- "none", to leave the date out altogether.

The time of day is always the real one. With a calendar of their own, the days of things past are
given as "yesterday" or "3 days ago", so that no real date reaches them by the back door.
"""

from __future__ import annotations

import re
from datetime import date, datetime

from .clock import parse

NONE = {"none", "no date", "off", "-"}
_NUMBER = re.compile(r"(\d+)(st|nd|rd|th)?", re.I)


def _local(when: datetime | str) -> datetime:
    return (parse(when) if isinstance(when, str) else when).astimezone()


def _ordinal(n: int) -> str:
    return "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")


def story_date(char: dict, now: datetime) -> str | None:
    """The date as this character has it today: None for the real one, "" for none at all."""
    card = char["seed_card"]
    text = " ".join(str(card.get("calendar") or "").split())[:200]
    if not text:
        return None
    if text.lower() in NONE:
        return ""
    # The day it was written down: the day the card's calendar was last set, or else the day they were added.
    since = card.get("calendar_set") or char.get("created_at")
    today = _local(now).date()
    # `calendar_set` is a plain local date; a time of creation is a moment, to be read in local time.
    began = today if not since else date.fromisoformat(since) if len(since) == 10 else _local(since).date()
    days = max((today - began).days, 0)

    def moved(m: re.Match) -> str:
        n = int(m.group(1)) + days
        return str(n) + (_ordinal(n) if m.group(2) else "")
    return _NUMBER.sub(moved, text, count=1)


def part_of_day(hour: int) -> str:
    return ("the middle of the night" if hour < 5 else "early morning" if hour < 8 else "morning" if hour < 12
            else "afternoon" if hour < 17 else "evening" if hour < 21 else "late evening")


def now_line(char: dict, now: datetime) -> str:
    """The present as a character is told it, with the part of the day spelled out: small models read
    "00:44" and still write about their morning."""
    t, story = _local(now), story_date(char, now)
    clock = f"{t:%H:%M} ({part_of_day(t.hour)})"
    if story is None:
        return f"{t:%A %d %B %Y}, {clock}"
    return f"{story}, {clock}" if story else clock


def when(char: dict, ts: datetime | str, now: datetime, fmt: str) -> str:
    """The day (and time, if `fmt` has one) of something past, as a character is told it."""
    t = _local(ts)
    if story_date(char, now) is None:
        return t.strftime(fmt)
    days = (_local(now).date() - t.date()).days
    day = "today" if days <= 0 else "yesterday" if days == 1 else f"{days} days ago"
    return f"{day}, {t:%H:%M}" if "%H" in fmt else day


def on(char: dict, ts: datetime | str, now: datetime) -> str:
    """The same, to finish a sentence: "on 10 December", or "yesterday"."""
    if story_date(char, now) is None:
        return f"on {_local(ts):%d %B}"
    return when(char, ts, now, "%d %B")
