"""What a character is called in the third person: she/her, he/him, they/them, or words of their own.

A model is told nothing of this but what the card happens to say, and a card written as "you" or
with the name alone says nothing. So it is kept with the card: as the user set it, or else worked
out from the description where that is plain. Where it is not, nothing is said, sooner than a guess.
"""
from __future__ import annotations

import re

USUAL = {"she": "she/her", "he": "he/him", "they": "they/them"}
MOST = 40
_WORDS = {"she": r"she|her|hers|herself", "he": r"he|him|his|himself", "they": r"they|them|their|theirs|themself|themselves"}
_SAYS = re.compile(r"(?i)\bpronouns?\b\W{0,6}(she|he|they)\b(?:\s*/\s*(she|he|they)\b)?")
_IS = re.compile(r"(?i)\b(?:gender|sex)\b\W{1,6}(female|woman|girl|male|man|boy|non-?binary)\b")
_KIND = {"female": "she", "woman": "she", "girl": "she", "male": "he", "man": "he", "boy": "he"}


def check(text: str) -> str:
    """Pronouns as they are kept: "He / Him" is he/him, and "she" she/her. ValueError if it is not a few words."""
    text = re.sub(r"\s*/\s*", "/", " ".join(str(text or "").split())).strip("/ .")
    if len(text) > MOST or re.search(r"[^\w/' ,-]", text):
        raise ValueError(f"give pronouns as a word or two, such as she/her ({MOST} characters at most)")
    return USUAL.get(text.lower(), text.lower() if text.lower() in USUAL.values() else text)


def guess(text: str) -> str:
    """What a description calls them, or "" where it is not plain. The other people in it have pronouns
    too, so one set has to stand well clear of the other."""
    said = _SAYS.search(text)
    if said:
        return USUAL[said.group(1).lower()] if not said.group(2) or said.group(2).lower() == said.group(1).lower() else ""
    said = _IS.search(text)
    if said:
        return USUAL[_KIND.get(said.group(1).lower(), "they")]
    count = {k: len(re.findall(rf"(?i)\b(?:{_WORDS[k]})\b", text)) for k in ("she", "he")}
    most, least = sorted(count, key=count.get, reverse=True)
    does = re.search(rf"(?i)\b{most}\b", text)             # "her mother" alone is as likely to be of somebody else's
    return USUAL[most] if does and count[most] >= 3 * count[least] and count[most] else ""


def of(card: dict) -> str:
    """A character's pronouns: those set for them, or those their card makes plain."""
    return card.get("pronouns") or guess("\n".join(str(card.get(k) or "") for k in ("description", "personality")))


def told(people: list[tuple[str, str]]) -> str:
    """The pronouns of these (name, pronouns), in one line for a prompt. "" if none are known."""
    known = [f"{name} ({p})" for name, p in people if p]
    return f"Pronouns: {', '.join(known)}." if known else ""


def not_theirs(pronouns: str) -> str:
    """The words, as part of a pattern, that somebody with these pronouns is not told of by: "" when that
    cannot be said. "They" is never one of them, since it is anybody and any number of people."""
    return {"she/her": "he", "he/him": "she", "they/them": "she|he"}.get(pronouns.lower(), "")      # she/they may be either
