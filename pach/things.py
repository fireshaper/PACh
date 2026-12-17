"""Belongings: the things a character has.

A gift from three weeks ago should still be on her shelf. Without a list, nothing holds "you gave
me a brass compass" once the conversation has scrolled away: she forgets it, or later invents a
different one. When she looks back over what has happened she is asked what she has come to have
and what has gone, and code decides what of that is kept: a thing, named in what was actually
said or noted, and not there already.
"""
from __future__ import annotations

import re

from . import memory

MOST = 80                 # things one character keeps at a time
SOURCES = ("user", "self", "card")     # given by the user; got, made or found herself; hers from the start

_GOT = r"got|gained|have|has|received|given|bought|found|made|new|kept|took|picked up|won|borrowed|inherited"
_GONE = r"lost|gone|gave away|gave|given away|broke|broken|sold|used up|used|threw away|thrown away|returned|ate|drank|spent|left"
_LINE = re.compile(rf"(?i)^\W*(?P<kind>{_GONE}|{_GOT})\s*[:\-\u2013\u2014]\s*(?P<rest>.+)$")
_LEAD = re.compile(r"(?i)^(?:a|an|the|my|some|one|her|his|their|your|this|that|two|three|a pair of|a set of)\s+")
# Not things: what a small model offers when asked what it now has.
_NOT_THINGS = set("""idea ideas feeling feelings thought thoughts plan plans hope hopes time moment memory memories
message messages text call hug kiss smile look promise news dream sleep rest walk talk chat conversation
headache cold fever mood answer question advice help visit day night morning evening afternoon week
chance reason story secret laugh job work task errand trip appointment meeting invitation friend
friendship feeling sense peace quiet energy courage patience confidence nothing none something anything""".split())
# Gone as soon as they are had: not worth a place on the list.
_EATEN = set("""coffee tea sandwich meal lunch dinner breakfast supper snack drink beer wine water juice soup
cake pie biscuit biscuits cookie cookies bread toast pizza pasta salad fruit apple apples orange banana
chocolate sweets candy pastry croissant muffin stew curry rice noodles burger chips fries milk""".split())
_GIVING = re.compile(r"(?i)\b(gave|give|giving|given|brought|bring|sent|send|got you|bought you|made you|"
                     r"for you|present|gift|here'?s|here is|take this|have this|keep it|it'?s yours|yours now)\b")


def clean(name: str) -> str:
    """A thing's name as it is kept: a few words, no leading "a" or "my"."""
    name = " ".join(str(name or "").split()).strip(" .,;:!?\"'*")
    for _ in range(2):
        name = _LEAD.sub("", name)
    return name[:60].strip()


def check(name: str, note: str = "") -> tuple[str, str]:
    """A thing typed on the dashboard, as it is kept, or ValueError saying what is wrong."""
    name = clean(name)
    if not re.search(r"[A-Za-z]{2}", name):
        raise ValueError("give the thing a name, a few words at most")
    return name, " ".join(str(note or "").split())[:300]


def read(line: str) -> tuple[str, str, str] | None:
    """One line of her answer, as ("got" or "gone", name, note), or None if it says neither.
    "got: a brass compass, a present from Flynn" and "lost: the red umbrella, left on the ferry"."""
    m = _LINE.match(" ".join(str(line).split()))
    if not m:
        return None
    kind = "gone" if re.fullmatch(_GONE, m.group("kind").lower()) else "got"
    name, _, note = m.group("rest").partition(",")
    if len(name.split()) > 7:           # a sentence, not a thing: take what comes before "from" or "that"
        name = re.split(r"(?i)\s+(?:from|that|which|because|when|after|for)\s+", name)[0]
    name = clean(name)
    return (kind, name, " ".join(note.split()).strip(" .")[:300]) if name else None


def is_thing(name: str) -> bool:
    """Something that can be held, kept and lost: not a feeling, a plan or a cup of tea."""
    words = re.findall(r"[a-z']+", name.lower())
    if not words or len(words) > 7 or not any(len(w) >= 3 for w in words):
        return False
    return words[-1] not in _NOT_THINGS and words[-1] not in _EATEN and not set(words) <= (_NOT_THINGS | _EATEN)


def same(a: str, b: str) -> bool:
    """Whether two names are of one thing: "brass compass" and "the old brass compass"."""
    x, y = memory.stems(a), memory.stems(b)
    return bool(x and y) and len(x & y) / min(len(x), len(y)) >= 0.6 and bool(_last(a) & _last(b))


def _last(name: str) -> set[str]:
    words = re.findall(r"[a-z0-9']+", name.lower())
    return memory.stems(words[-1]) if words else set()


def named_in(name: str, text: str, skip: frozenset[str] = frozenset()) -> bool:
    """Whether a thing is made of words that were actually said or noted, and not made up on the spot."""
    mine = memory.stems(name, skip)
    return bool(mine) and len(mine & memory.stems(text, skip)) / len(mine) >= 0.6


def from_user(name: str, lines: list[tuple[str, str]], skip: frozenset[str] = frozenset()) -> bool:
    """Whether the user gave it: a line of the conversation that names it and speaks of giving.
    `lines` are (who, text), who being "user" or "self"."""
    mine = memory.stems(name, skip)
    for who, text in lines:
        if mine and mine & memory.stems(text, skip) and _GIVING.search(text):
            if who == "user" or re.search(r"(?i)\b(you|thank)\b", text):
                return True
    return False


def bearing_on(items: list[dict], text: str, skip: frozenset[str] = frozenset(), most: int = 3) -> list[dict]:
    """The things a conversation touches on: those whose name or note shares a word with it. One
    the user gave comes up on less."""
    heard = memory.stems(text, skip)
    scored = []
    for item in items:
        name = memory.stems(item["name"], skip)
        hits = len(name & heard) * 2 + len(memory.stems(item.get("note") or "", skip) & heard)
        if hits >= (1 if item["source"] == "user" else 2) and name & heard:
            scored.append((hits, item["id"], item))
    return [i for _, _, i in sorted(scored, key=lambda s: s[:2], reverse=True)[:most]]


ASKED = re.compile(r"(?i)\b(what (?:do|did) you (?:have|own|carry|keep)|your (?:things|belongings|stuff|possessions)|"
                   r"in your (?:bag|pockets?|room|drawer)|inventory|what have you got)\b")
