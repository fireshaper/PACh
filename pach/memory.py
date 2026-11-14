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


def names(*people: str) -> frozenset[str]:
    """The character's and user's names: in every memory, so useless for telling them apart."""
    return frozenset(stems(" ".join(people)))


def recall(store: RecordStore, cid: int, text: str, skip: frozenset[str], limit: int = 4,
           budget: int = 900) -> list[str]:
    """Memories sharing a distinctive word with `text`, best match first."""
    heard = stems(text, skip)
    scored = []
    for m in store.memories(cid):
        hits = len(stems(m["text"], skip) & heard)
        if hits:
            scored.append((hits, m["pinned"], m["id"], m["text"]))
    out, used = [], 0
    for *_, body in sorted(scored, reverse=True)[:limit]:
        if used + len(body) > budget:
            break
        out.append(body)
        used += len(body)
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


def forget(store: RecordStore, cid: int, query: str, skip: frozenset[str]) -> list[str]:
    """Drop every memory that mentions the query. Returns the texts dropped."""
    wanted, plain = stems(query, skip), query.strip().lower()
    gone = []
    for m in store.memories(cid):
        if (plain and plain in m["text"].lower()) or (wanted and wanted <= stems(m["text"], skip)):
            store.close_memory(cid, m["id"], "forgotten")
            gone.append(m["text"])
    return gone
