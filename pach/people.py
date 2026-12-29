"""The people characters mention who have no card of their own yet.

The user presses a button on the Add page. The model reads what a character's card, lorebook, memories,
storylines and own words say, and names the people in them. The rest is done here in code: a name that
is nowhere in the text is dropped, and so is anybody who is already a character.

Only the name and a line on who they are is kept. The words they were found in are looked up again each
time the page asks, so a memory that has been forgotten is not still quoted here.

A new card is started from what the card and lorebook say. Memories, storylines and things said are
often told in confidence: they are shown to the user, but never put into the card for them.
"""

from __future__ import annotations

import re
import threading

from .models import extract_json
from .store import RecordStore

SETTING = "people"            # {"found": {character id: [{"name", "who", "heard"}]}, "gone": [{"by": id, "name"}]}
PIECE, PIECES = 7000, 3       # characters of text read in one request, and requests for the card and for the rest
CARD = ("card", "lorebook")   # where what is said of somebody is no secret of the user's and the character's
FACTS = 2200                  # characters of what is known that go into the words a card is written from

SYSTEM = """You read notes about {char}, a fictional character, and list the other people in them.
Reply with JSON only: {{"people": [{{"name": "...", "kind": "adult", "who": "..."}}]}}
- name: the name the notes use most for them, exactly as it is written there. Each person once.
- who: who they are, in 4 to 12 words, like "{char}'s neighbour, who runs the bakery". Only what the notes say, and no secrets: nothing {char} has kept from them. Only for an adult: "" for every other kind.
- kind: "adult" for a grown person who is alive. "child" for anyone under 18. "dead" for anyone who has died. "real" for anyone from the life of {user}, the person {char} talks to: {user}'s family, friends, colleagues. "thing" for a name you listed that turns out not to be a person's.
Leave out {char} and {user}, anyone with no name, and every ship, place, animal and company: do not list those at all.
If there is nobody, reply {{"people": []}}."""

_KIN = (r"(?:mother|father|mum|mom|dad|parents?|sister|brother|siblings?|wife|husband|spouse|partner|girlfriend|boyfriend|"
        r"fianc[eé]e?|ex|son|daughter|kids?|child(?:ren)?|baby|aunt|uncle|cousin|niece|nephew|grand\w+|friend|"
        r"boss|manager|colleague|cowork\w+|co-worker|neighbou?r|doctor|therapist|teacher|roommate|flatmate)")
_TITLES = {"mr", "mrs", "ms", "miss", "dr", "doctor", "captain", "sheriff", "sister", "brother", "father", "mother",
           "uncle", "aunt", "old", "the", "st", "saint", "sir", "lady", "lord", "professor", "officer", "deputy"}
# A sentence about what somebody has not been told, which a card of theirs should not give away.
_KEPT = re.compile(r"(?i)\b(?:(?:has|have|had)(?: not|n't| never) (?:told|said|mentioned|admitted)|(?:did|does|do)(?: not|n't) know|"
                   r"secret(?:ly)?|suspects?|never told|unaware|no idea)\b")
# "Teo's employer, the freight company": taken for a person, and by its own account not one.
_THING = re.compile(r"(?i)(?:^|,\s)(?:the|an?)\s+(?:[\w-]+\s+){0,3}(?:company|corporation|firm|ship|boat|station|town|city|planet|"
                    r"island|dog|cat|seal|club|gang)$")
_lock = threading.Lock()


def _words(name: str) -> list[str]:
    return [w for w in re.findall(r"[^\W_]+(?:['’-][^\W_]+)*", name.lower()) if w not in _TITLES]


def same(one: str, other: str) -> bool:
    """Whether two names are one person's: "Dale" and "Dale Voss" are, "Dale Voss" and "Ann Voss" are not."""
    if " ".join(one.lower().split()) == " ".join(other.lower().split()):
        return True
    a, b = _words(one), _words(other)
    return bool(a and b) and (set(a) <= set(b) or set(b) <= set(a))


def _named(name: str, text: str) -> bool:
    """Whether the text names them, in full or by first name."""
    first = name.split()[0]
    ways = [name] + ([first] if len(first) > 2 and first.lower().strip(".") not in _TITLES else [])
    return any(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", text) for w in ways)


def sources(store: RecordStore, cid: int) -> list[dict]:
    """Everything that may name somebody, as {"from", "text"}: the card's own words first, then the newest
    of what has come since. What is known about the user is left out: the people in it are real."""
    card = store.get_character(cid)["seed_card"]
    out = [{"from": "card", "text": p.strip()} for f in ("description", "personality", "scenario")
           for p in re.split(r"\n+", str(card.get(f) or "")) if p.strip()]
    out += [{"from": "lorebook", "text": e["content"]} for e in card.get("lore", []) if e.get("content")]
    out += [{"from": "storyline", "text": ": ".join(t for t in (a["title"], a["stands"]) if t)}
            for a in reversed(store.arcs(cid)) if a["title"] or a["stands"]]
    out += [{"from": "memory", "text": m["text"]} for m in reversed(store.memories(cid))]
    out += [{"from": "said", "text": t["text"]} for t in reversed(store.told(cid, 200))]
    return [{**s, "text": " ".join(s["text"].split())} for s in out]


def _pieces(lines: list[dict]) -> list[str]:
    pieces, now = [], ""
    for line in lines:
        text = "- " + line["text"][:PIECE - 10]
        if now and len(now) + len(text) + 1 > PIECE:
            pieces.append(now)
            now = ""
        now += ("\n" if now else "") + text
    return (pieces + [now] if now else pieces)[:PIECES]


def _theirs(name: str, lines: list[dict], user: str) -> bool:
    """Whether this is somebody from the user's own life, by how they are spoken of: "Rory's sister Ann".
    The model is asked as well. Somebody the card itself names belongs to the story."""
    if any(l["from"] in CARD for l in lines):
        return False
    of = re.compile(rf"(?i)(?<!\w){re.escape(user)}['’]s?\s+(?:[\w-]+\s+){{0,3}}{_KIN}\b")
    return any(of.search(l["text"]) for l in lines)


def _own(name: str, char: dict) -> bool:
    """Whether this is the character's own name in full: Teo's card opens with "Teodor Varga"."""
    opening = str(char["seed_card"].get("description") or "")[:200]
    return name.lower().startswith(char["name"].lower()) and name in opening


def _listed(reply: str) -> list | None:
    """The people in a reply. One cut off part-way still has all those written out before the cut."""
    told = extract_json(reply)
    if told and isinstance(told.get("people"), list):
        return told["people"]
    if '"people"' not in reply:
        return None
    whole = [extract_json(m) for m in re.findall(r"\{[^{}]*\}", reply)]
    return [p for p in whole if p and p.get("name")]


def find(store: RecordStore, model, cid: int, user: str) -> int:
    """Have the model read one character through and keep who it finds. Returns how many."""
    char = store.get_character(cid)
    user = char["config"].user_name or user
    lines, found, answered = sources(store, cid), [], False
    # The card is read apart from the rest, so that who somebody is comes from the card where it can:
    # those words go into the new card, and nothing said in confidence should.
    pieces = [(p, on_card) for on_card in (True, False)
              for p in _pieces([l for l in lines if (l["from"] in CARD) == on_card])]
    for piece, on_card in pieces:
        if found:       # not written out again: a slow model server takes a minute over a dozen of them
            piece += "\n\n# Listed already, leave out\n" + ", ".join(f["name"] for f in found)
        told = _listed(model.complete("people", SYSTEM.format(char=char["name"], user=user),
                                           f"# Notes about {char['name']}\n{piece}").text)
        if told is None:
            continue
        answered = True
        for p in told:
            if not isinstance(p, dict) or str(p.get("kind") or "adult").strip().lower() != "adult":
                continue
            name = " ".join(re.sub(r"\(.*?\)|[\"“”]", " ", str(p.get("name") or "")).split()).strip(" ,.;:")
            who = " ".join(str(p.get("who") or "").split())[:200]
            if not name or len(name) > 60 or len(name.split()) > 5 or not any(c.isupper() for c in name):
                continue
            if _THING.search(who) or _own(name, char) or same(name, char["name"]) or same(name, user) or not any(_named(name, l["text"]) for l in lines):
                continue
            if not any(same(name, f["name"]) for f in found):
                found.append({"name": name, "who": who, "heard": not on_card})
    if pieces and not answered:
        raise ValueError("the model did not answer with a list of people")
    with _lock:
        if cid not in {c["id"] for c in store.list_characters()}:      # removed while the model was reading
            return 0
        kept = store.setting(SETTING) or {}
        store.set_setting(SETTING, {"found": {**kept.get("found", {}), str(cid): found}, "gone": kept.get("gone", [])})
    return len(found)


def dismiss(store: RecordStore, by: list[int], name: str) -> None:
    """Never suggest this person again from these characters."""
    with _lock:
        kept = store.setting(SETTING) or {}
        gone = kept.get("gone", [])
        gone += [g for g in ({"by": cid, "name": name} for cid in by) if g not in gone]
        store.set_setting(SETTING, {"found": kept.get("found", {}), "gone": gone})


def forget(store: RecordStore, cid: int, dismissed: bool = True) -> None:
    """A character has been removed, and their number is given out again, so nothing may be left under it.
    One who starts over keeps only who the user has said not to suggest (`dismissed` false)."""
    with _lock:
        kept = store.setting(SETTING)
        if kept:
            store.set_setting(SETTING, {"found": {k: v for k, v in kept.get("found", {}).items() if k != str(cid)},
                                        "gone": [g for g in kept.get("gone", []) if g["by"] != cid or not dismissed]})


def _facts(name: str, line: dict) -> str:
    """What a paragraph says about them: all of it if it opens with them, or else the sentences that name
    them and those that go on about them. Nothing about what they have not been told."""
    said = re.split(r"(?<=[.!?])\s+(?=[A-Z\"'“])", line["text"])
    whole, on, kept = _named(name, said[0]) and line["from"] == "lorebook", False, []
    for s in said:
        on = whole or _named(name, s) or (on and bool(re.match(r"(?:He|She|They|His|Her|Their)\b", s)))
        if on and not _KEPT.search(s):
            kept.append(s)
    return " ".join(kept)


def _idea(p: dict) -> str:
    """The words the card writer starts from."""
    out, used = [p["who"]] if p["who"] and not p["heard"] else [], 0
    for by in p["by"]:
        facts = []
        for line in p["lines"]:
            text = _facts(p["name"], line) if line["by"] == by["name"] and line["from"] in CARD else ""
            if text and used + len(text) <= FACTS:
                facts.append("- " + text)
                used += len(text)
        if facts:
            out.append(f"From {by['name']}'s card:\n" + "\n".join(facts))
    others = " and ".join(b["name"] for b in p["by"])
    out.append(f"{p['name']} and {others} know each other. Leave out anything {p['name']} would have no way of knowing.")
    return "\n\n".join(out)


def view(store: RecordStore, user: str, waiting: list[str] = ()) -> dict:
    """Who there is to suggest, those most spoken of first. `waiting` is the names on card files that
    nobody has been made from yet: those people have a card already."""
    kept = store.setting(SETTING) or {}
    chars = {c["id"]: store.get_character(c["id"]) for c in store.list_characters()}
    taken = [c["name"] for c in chars.values()] + [w for w in waiting if w]
    taken += [n for c in chars.values() for n in (c["config"].user_name, c["was_called"]) if n and n != "the user"]
    out: list[dict] = []
    for cid, char in chars.items():
        found = kept.get("found", {}).get(str(cid)) or []
        read = sources(store, cid) if found else []
        world = " ".join(str(char["seed_card"].get("world") or "").split())
        gone = [g["name"] for g in kept.get("gone", []) if g["by"] == cid]
        for f in found:
            name = f["name"]
            lines = [{**l, "by": char["name"]} for l in read if _named(name, l["text"])]
            if (not lines or any(same(name, t) for t in taken) or any(same(name, g) for g in gone)
                    or _theirs(name, lines, char["config"].user_name or user)):
                continue
            # Two characters of one world who both speak of somebody mean the same person.
            known = next((p for p in out if world and p["world"].lower() == world.lower() and same(p["name"], name)), None)
            if known:
                known["name"] = max(known["name"], name, key=len)
                if known["heard"] or not known["who"]:      # what a card says of them, before what was heard
                    known["who"], known["heard"] = f["who"], f.get("heard", False)
                known["by"].append({"id": cid, "name": char["name"]})
                known["lines"] += lines
            else:
                out.append({"name": name, "who": f["who"], "heard": f.get("heard", False), "world": world, "by": [{"id": cid, "name": char["name"]}],
                            "lines": lines})
    for p in out:
        p["private"] = not any(l["from"] in CARD for l in p["lines"])
        p["idea"] = _idea(p)
        p["mentions"] = len(p["lines"])
        p["lines"] = [{**l, "text": _around(p["name"], l["text"])} for l in p["lines"][:4]]
    out.sort(key=lambda p: -p["mentions"])
    return {"people": out, "read": [cid for cid in chars if str(cid) in kept.get("found", {})]}


def _around(name: str, text: str, most: int = 260) -> str:
    """The part of a long paragraph that names them."""
    if len(text) <= most:
        return text
    said = re.split(r"(?<=[.!?])\s+", text)
    at = next((i for i, s in enumerate(said) if _named(name, s)), 0)
    cut = " ".join(said[at:])
    return ("… " if at else "") + (cut if len(cut) <= most else cut[:most].rsplit(" ", 1)[0] + " …")
