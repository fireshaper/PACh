"""The time of year: the month, the season, and the holidays that are near.

A character is told the date, but a small model reads "16 December" and still writes about a warm
evening, and never notices that Christmas is next week. So the part of the month, the season and
the days coming up are spelled out for it, worked out here in code.

The holidays are the ones widely kept in the United States; the Settings page can add the user's
own (a birthday, a holiday of another country) and turn the whole thing off.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

AHEAD = 21        # days ahead a holiday is spoken of
MOST = 3          # holidays named at once
MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december"]
FIXED = [(1, 1, "New Year's Day"), (2, 14, "Valentine's Day"), (3, 17, "St Patrick's Day"), (7, 4, "the Fourth of July"),
         (10, 31, "Halloween"), (12, 24, "Christmas Eve"), (12, 25, "Christmas Day"), (12, 31, "New Year's Eve")]


def _nth(year: int, month: int, weekday: int, n: int) -> date:
    """The nth of a weekday in a month (Monday is 0); n = -1 for the last."""
    if n > 0:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    last = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def easter(year: int) -> date:
    """Easter Sunday in the Gregorian calendar (the anonymous algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    j, k = c // 4, c % 4
    m = (a + 11 * h) // 319
    r = (2 * e + 2 * j - k - h + m + 32) % 7
    month = (h - m + r + 90) // 25
    return date(year, month, (h - m + r + month + 19) % 32)


def of_year(year: int) -> list[tuple[date, str]]:
    days = [(date(year, m, d), name) for m, d, name in FIXED]
    days += [(easter(year), "Easter Sunday"), (_nth(year, 5, 6, 2), "Mother's Day"), (_nth(year, 5, 0, -1), "Memorial Day"),
             (_nth(year, 6, 6, 3), "Father's Day"), (_nth(year, 9, 0, 1), "Labor Day"), (_nth(year, 11, 3, 4), "Thanksgiving")]
    return days


def parse_own(text: str) -> list[tuple[int, int, str]]:
    """The user's own days, as typed on the Settings page: "2 May: Flynn's birthday; 5 November:
    Bonfire Night", one after another with ; or a new line between. Returns (month, day, name).
    ValueError says which one could not be read."""
    out = []
    for part in re.split(r"[;\n]+", text or ""):
        part = " ".join(part.split())
        if not part:
            continue
        m = re.fullmatch(r"(?i)(?:(\d{1,2})(?:st|nd|rd|th)?(?: of)? ([a-z]{3,9})|([a-z]{3,9}) (\d{1,2})(?:st|nd|rd|th)?"
                         r"|(\d{1,2})[-/](\d{1,2}))\s*[:,-]\s*(.{1,80})", part)
        try:
            if not m:
                raise ValueError
            if m.group(5):
                month, day = int(m.group(5)), int(m.group(6))
            else:
                word = (m.group(2) or m.group(3)).lower()
                month = next(i + 1 for i, name in enumerate(MONTHS) if name.startswith(word[:3]) and word in name)
                day = int(m.group(1) or m.group(4))
            date(2024, month, day)          # a leap year, so that 29 February stands
        except (ValueError, StopIteration):
            raise ValueError(f'"{part[:40]}" is not a day and its name. Write it like "2 May: a birthday", '
                             "with ; between one and the next") from None
        out.append((month, day, m.group(7).strip(" .")))
    if len(out) > 40:
        raise ValueError("40 days of your own at most")
    return out


def near(today: date, own: list[tuple[int, int, str]] | None = None) -> list[tuple[int, str]]:
    """The holidays around today: (days from now, name), yesterday's first, then the nearest."""
    found = []
    for year in (today.year - 1, today.year, today.year + 1):
        days = of_year(year)
        for month, day, name in own or []:
            try:
                days.append((date(year, month, day), name))
            except ValueError:
                pass                    # 29 February, most years
        found += [((d - today).days, name) for d, name in days if -1 <= (d - today).days <= AHEAD]
    return sorted(set(found))


def season(day: date, south: bool = False) -> str:
    names = ["winter", "spring", "summer", "autumn"]
    return names[((day.month % 12) // 3 + (2 if south else 0)) % 4]


def today_is(today: date, own: list | None = None) -> list[str]:
    """The holidays that are today."""
    return [name for days, name in near(today, own) if days == 0]


def line(today: date, own: list | None = None, south: bool = False) -> str:
    """The time of year in a sentence or two, as a character is told it."""
    part = "the start" if today.day <= 10 else "the middle" if today.day <= 20 else "the end"
    out = [f"It is {part} of {today:%B}, {season(today, south)}."]
    around = near(today, own)
    out += [f"Yesterday was {name}." for days, name in around if days == -1]
    out += [f"Today is {name}." for days, name in around if days == 0]
    coming = [f"{name} is {'tomorrow' if days == 1 else f'in {days} days'} ({today + timedelta(days=days):%A %d %B})"
              for days, name in around if days > 0][:MOST]
    if coming:
        out.append("Coming up: " + "; ".join(coming) + ".")
    return " ".join(out)
