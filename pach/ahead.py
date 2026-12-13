"""Looking ahead and looking back, worked out in code so that no model has to count days.

Looking ahead: when the user says something of theirs is coming up ("I have an interview on
Thursday"), the sentence and its day are kept, so that the character can wish them well on the day
and ask how it went afterwards.

Looking back: the day something happened comes round again a month, three months, six months and
whole years later.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_NUMBERS = {w: n for n, w in enumerate(
    "a one two three four five six seven eight nine ten eleven twelve thirteen fourteen".split())}
_NUMBERS.update({"a": 1, "an": 1, "couple": 2, "a couple": 2, "a couple of": 2, "few": 3, "a few": 3})

FAR = 60          # days ahead beyond which nothing is kept
_DAY = "|".join(WEEKDAYS)
_COUNT = r"(\d{1,2}|an?|one|two|three|four|five|six|seven|eight|nine|ten|a couple(?: of)?|a few)"

# The user speaking of something of their own that has not happened yet.
_MINE = re.compile(
    r"(?i)\b(i'?m|i am|i'?ll|i will|i'?ve got|i have|i'?ve|i got|i need to|i get to|i start|i finish|i leave|i fly|"
    r"i'?m going|we'?re|we are|we'?ll|we have|we'?ve got|my|our|going to|gonna|have to|supposed to)\b")
# Said in parting, or about being here to talk: nothing to ask after.
_PARTING = re.compile(
    r"(?i)\b((?:talk|chat|speak) (?:to|with|more|again|later|soon|then|tomorrow|tonight)|catch up|be back|come back|back on|be on|be here|be around|log (?:on|off)|"
    r"sign off|head (?:off|to bed)|go(?:ing)? to (?:bed|sleep)|sleep|bed|check in|pick this up)\b")
_PAST = re.compile(r"(?i)\b(yesterday|last (?:night|week|month|year|" + _DAY + r")|ago|went|was|were|did|had)\b")


def _split(text: str) -> list[str]:
    text = re.sub(r"\*[^*]*\*", " ", text)           # what they do, not what they say
    return [s.strip(" \"'“”") for s in re.split(r"(?<=[.!?])\s+|\n+", text) if s.strip()]


def _when(sentence: str, today: date) -> date | None:
    """The day a sentence speaks of, if it names one that is today or still to come."""
    s = sentence.lower()
    if re.search(r"\bday after tomorrow\b", s):
        return today + timedelta(days=2)
    if re.search(r"\btomorrow\b", s):
        return today + timedelta(days=1)
    m = re.search(rf"\bin {_COUNT} (day|week)s?\b", s)
    if m:
        n = int(m.group(1)) if m.group(1).isdigit() else _NUMBERS.get(m.group(1), 0)
        return today + timedelta(days=n * (7 if m.group(2) == "week" else 1)) if n else None
    m = re.search(r"\b(this|next|coming)? ?weekend\b", s)
    if m:
        sunday = today + timedelta(days=6 - today.weekday())
        return sunday + timedelta(days=7 if m.group(1) == "next" else 0)
    m = re.search(rf"\b(?:(next) )?({_DAY})\b", s)
    if m:
        ahead = (WEEKDAYS.index(m.group(2)) - today.weekday()) % 7 or 7
        if m.group(1) and ahead <= 7 - today.weekday() - 1:      # "next Friday", said earlier in the same week
            ahead += 7
        return today + timedelta(days=ahead)
    if re.search(r"\bnext week\b", s):
        return today + timedelta(days=13 - today.weekday())       # the week's end: asked after once it is over
    if re.search(r"\b(tonight|this (?:evening|afternoon|morning)|later today|today)\b", s):
        return today
    return None


def coming_up(text: str, today: date) -> list[tuple[str, date]]:
    """Sentences in what the user said that speak of something of theirs on a day to come, with the day."""
    found = []
    for s in _split(text):
        if not 12 <= len(s) <= 240 or s.endswith("?") or len(s.split()) < 4:
            continue
        if not _MINE.search(s) or re.search(r"(?i)\b(you|your|you're|u)\b", s) or _PARTING.search(s) or _PAST.search(s):
            continue
        day = _when(s, today)
        if day and day - today <= timedelta(days=FAR):
            found.append((s, day))
    return found[:2]


def since(then: date, today: date) -> tuple[str, str] | None:
    """How long ago `then` was, if today is the day it comes round: ("a month", "a month ago")."""
    months = (today.year - then.year) * 12 + today.month - then.month
    if months <= 0:
        return None
    # The 31st comes round on the last day of a shorter month.
    last = (date(today.year + today.month // 12, today.month % 12 + 1, 1) - timedelta(days=1)).day
    if today.day != min(then.day, last):
        return None
    if months % 12 == 0:
        years = months // 12
        span = "a year" if years == 1 else f"{_word(years)} years"
    elif months in (1, 3, 6):
        span = {1: "a month", 3: "three months", 6: "six months"}[months]
    else:
        return None
    return span, f"{span} ago"


def _word(n: int) -> str:
    words = "zero one two three four five six seven eight nine ten".split()
    return words[n] if n < len(words) else str(n)


def days_ago(then: date, today: date) -> str:
    n = (today - then).days
    return ("earlier today" if n <= 0 else "yesterday" if n == 1 else f"{n} days ago" if n < 14
            else f"{n // 7} weeks ago")
