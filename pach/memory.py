"""The lorebook a character grows herself: lasting facts, recalled when their words come up.

Card lore is written by the card's author and never changes. These are added afterwards, by the
character at reflection or by the user with `!remember`, and work the same way in a prompt.
"""

from __future__ import annotations

import re

from .store import RecordStore
from .tools import _COMMON

_SHORT = set("""the and was for are you not but has had her his she him its our out who how why can did got get
all any one two now too yes off own say see way new old may let put use yet ago per via nor""".split())


def stems(text: str, skip: frozenset[str] = frozenset()) -> set[str]:
    """Distinctive words, lightly normalised so "cats", "cat's" and "ferries" find "cat" and "ferry"."""
    out = set()
    for w in re.findall(r"[a-z0-9']{3,}", text.lower()):
        w = w.removesuffix("'s").strip("'")
        if len(w) > 4 and w.endswith("ies"):
            w = w[:-3] + "y"
        elif len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        if len(w) >= 3 and w not in skip and w not in _COMMON and w not in _SHORT:
            out.add(w)
    return out


# How a thing to bring up is worded, whatever it is about: "I want to tell them about ...".
_ASKING = frozenset("want tell share bring ask talk mention know hear excited news".split())


def subject(text: str, skip: frozenset[str] = frozenset()) -> set[str]:
    """What a thing to bring up is about: its distinctive words, without the wanting and telling."""
    return stems(text, skip) - _ASKING


def names(*people: str) -> frozenset[str]:
    """The character's and user's names: in every memory, so useless for telling them apart."""
    return frozenset(stems(" ".join(people)))


_FEELING = (r"feeling|excited|satisfied|happy|glad|pleased|proud|nervous|relieved|thrilled|delighted|eager|"
            r"anxious|worried|grateful|curious|looking forward|can't wait|cannot wait")
# "..., which I'm excited to see" and "... and I'm feeling satisfied with the results": how she felt
# when she saved it, which is not how she will feel when it comes back.
_FELT = re.compile(rf"(?i),?\s+(?:and|which|but|so)\s+(?:I'm|I am|I was|I feel|I felt)\s+(?:\w+\s+){{0,2}}?"
                   rf"(?:{_FEELING})\b[^.!?]*")
_JUST = re.compile(r"(?i)\b(I've|I have|has|have|had)\s+just\b")
# Something under way: true for an hour, and recalled next week as if it still were.
_UNDER_WAY = re.compile(
    r"(?i)\b(?:(?:is|are|am|was|were)|\w+'(?:s|m|re))\s+(?:\w+ly\s+|now\s+|still\s+)?"
    r"(?:on (?:their|his|her|my|your|our|the) way|en route|about to|heading|coming|arriving|travell?ing|"
    r"here|bringing|sailing|driving|walking|crossing)\b"
    r"|\b(?:right now|at the moment|at present|currently|any minute|in (?:about )?(?:an?|half an|a few|\d+) "
    r"(?:hours?|minutes?))\b")
# With a day named it is an arrangement, which is worth keeping: "Tam Orrin is coming on Thursday".
_DAY = re.compile(r"(?i)\b(?:(?:mon|tues|wednes|thurs|fri|satur|sun)day|january|february|march|april|june|july|"
                  r"august|september|october|november|december|next (?:week|month|year)|\d{1,2}(?:st|nd|rd|th))\b")


def settle(text: str) -> str | None:
    """A memory as it should read when it comes back later, or None if it will not still be true then."""
    text = " ".join(str(text).split())
    text = _JUST.sub(r"\1", _FELT.sub("", text)).strip(" ,;")
    if _UNDER_WAY.search(text) and not _DAY.search(text):
        return None
    return text or None


def recall(store: RecordStore, cid: int, text: str, skip: frozenset[str], limit: int = 4,
           budget: int = 900) -> list[dict]:
    """Memories sharing a distinctive word with `text`, best match first."""
    heard = stems(text, skip)
    scored = []
    for m in store.memories(cid):
        hits = len(stems(m["text"], skip) & heard)
        if hits:
            scored.append((hits, m["pinned"], m["id"], m))
    out, used = [], 0
    for *_, m in sorted(scored, key=lambda s: s[:3], reverse=True)[:limit]:
        if used + len(m["text"]) > budget:
            break
        out.append(m)
        used += len(m["text"])
    return out


def save(store: RecordStore, cid: int, text: str, skip: frozenset[str], card_text: str = "",
         pinned: bool = False) -> str:
    """Add a memory. Returns what happened: saved | replaced | kept | known | thin."""
    text = " ".join(str(text).split()).strip(" -*")[:400]
    mine = stems(text, skip)
    if len(mine) < 2:
        return "thin"          # nothing specific enough to find it again by
    if not pinned and len(mine & stems(card_text, skip)) / len(mine) >= 0.8:
        return "known"         # the card already says so
    outcome = "saved"
    for m in store.memories(cid):
        if len(mine & stems(m["text"], skip)) / len(mine) < 0.6:
            continue
        # The same subject again. What the user pinned stands; otherwise the newer wording wins,
        # which is also how a fact changes.
        if m["pinned"] and not pinned:
            return "kept"
        store.close_memory(cid, m["id"], "replaced")
        outcome = "replaced"
    store.add_memory(cid, text if text[-1] in ".!?" else text + ".", pinned, "user" if pinned else "reflection")
    return outcome


def keep(store: RecordStore, cid: int, text: str, skip: frozenset[str]) -> None:
    """Pin what the user ticked to be remembered. "Teo has a son" has one word to find it by, too few
    for `save` to tell it from what else is known of the son, so it is added beside that and takes
    the place of nothing."""
    text = " ".join(text.split()).strip(" -*")
    if not stems(text, skip):
        raise ValueError("that note is too short to be remembered; add a few specific words, or untick Remember this")
    if save(store, cid, text, skip, pinned=True) == "thin":
        text = text if text[-1] in ".!?" else text + "."
        if not any(m["pinned"] and m["text"].lower() == text.lower() for m in store.memories(cid)):
            store.add_memory(cid, text, True, "user")


def forget(store: RecordStore, cid: int, query: str, skip: frozenset[str]) -> list[str]:
    """Drop every memory that mentions the query. Returns the texts dropped."""
    wanted, plain = stems(query, skip), query.strip().lower()
    gone = []
    for m in store.memories(cid):
        if (plain and plain in m["text"].lower()) or (wanted and wanted <= stems(m["text"], skip)):
            store.close_memory(cid, m["id"], "forgotten")
            gone.append(m["text"])
    return gone
