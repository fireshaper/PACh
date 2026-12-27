"""What the user has written down about a world: what it is, its places, and how its people are tied.

A world is a name on characters' cards; two whose cards name the same one can reach each other. What is
written here is kept beside the cards, once, so everyone in the world is told the same thing: what the
world is and where its places are. A tie is told to the two it is between, and to nobody else.

A tie is kept with the characters' numbers. It is out of use, not gone, while one of the two lives in
another world, and it goes when either is removed.
"""

from __future__ import annotations

import re
import threading

from .cards import fill_macros
from .store import RecordStore

SETTING = "worlds"           # {key: {"name", "about", "places": [{"name", "about"}], "ties": [{"a", "b", "text"}]}}
NAME, ABOUT, PLACE, LINE = 80, 2000, 60, 300      # characters in a name, a description, a place's name, a line about one
PLACES, TIES = 30, 60        # in one world
TOLD = 2400                  # characters of ties one character is told
_lock = threading.Lock()


def key(name) -> str:
    """The world's name as it is compared: capitals and spaces make no difference."""
    return " ".join(str(name or "").lower().split())


def _all(store: RecordStore) -> dict:
    return store.setting(SETTING) or {}


def _living(store: RecordStore) -> list[dict]:
    out = []
    for c in store.list_characters():
        name = " ".join(str(store.get_character(c["id"])["seed_card"].get("world") or "").split())
        out.append({"id": c["id"], "name": c["name"], "world": name})
    return out


def view(store: RecordStore) -> dict:
    """Every world there is, named on a card or written down here, and everybody who could live in one."""
    people, kept, out = _living(store), _all(store), {}
    for k, w in kept.items():
        out[k] = {"key": k, "name": w["name"], "about": w["about"], "places": w["places"]}
    for p in people:
        if p["world"]:
            out.setdefault(key(p["world"]), {"key": key(p["world"]), "name": p["world"], "about": "", "places": []})
    for k, w in out.items():
        w["people"] = [p["id"] for p in people if key(p["world"]) == k]
        w["ties"] = [t for t in kept.get(k, {}).get("ties", []) if t["a"] in w["people"] and t["b"] in w["people"]]
    return {"worlds": sorted(out.values(), key=lambda w: w["key"]), "people": people}


def _line(value, most: int, what: str) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > most:
        raise ValueError(f"{what} is over {most} characters")
    return text


def _list(value, most: int, what: str) -> list[dict]:
    if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
        raise ValueError(f"{what} must be a list")
    if len(value) > most:
        raise ValueError(f"a world has at most {most} {what}")
    return value


def save(store: RecordStore, body: dict) -> str:
    """Keep what the World page sent. Returns the world's key. Raises ValueError with the reason if it will not do.

    `key` is the world being changed, none for a new one. `join` and `leave` are the characters whose
    cards are to name it from now on, or no longer: only those, so somebody whose card was changed
    elsewhere while the page was open is left as they are."""
    name = _line(body.get("name"), NAME, "the world's name")
    if not name:
        raise ValueError("a name for the world, please")
    about = str(body.get("about") or "").strip()
    if len(about) > ABOUT:
        raise ValueError(f"the description is over {ABOUT} characters")
    places, seen = [], set()
    for p in _list(body.get("places", []), PLACES, "places"):
        called, said = _line(p.get("name"), PLACE, "a place's name"), _line(p.get("about"), LINE, "what is said of a place")
        if not called and not said:
            continue
        if not called:
            raise ValueError("one of the places has no name")
        if _bare(called) in seen:
            raise ValueError(f"{called} is on the list of places twice")
        seen.add(_bare(called))
        places.append({"name": called, "about": said})
    was, now = str(body.get("key") or ""), key(name)
    with _lock:
        people = {p["id"]: p for p in _living(store)}
        moves = {}
        for do in ("join", "leave"):
            moves[do] = body.get(do, [])
            if not isinstance(moves[do], list) or any(type(cid) is not int or cid not in people for cid in moves[do]):
                raise ValueError("no such character")
        kept = _all(store)
        named = set(kept) | {key(p["world"]) for p in people.values() if p["world"]}
        if was and was not in named:
            raise ValueError("that world is not there any more. Open the page again")
        if now != was and now in named:
            raise ValueError(f"there is already a world called {name}")
        # Somebody taken out here may have been moved elsewhere meanwhile: then there is nothing to take out.
        leaving = {cid for cid in moves["leave"] if was and key(people[cid]["world"]) == was}
        here = ({cid for cid, p in people.items() if was and key(p["world"]) == was} - leaving) | set(moves["join"])
        ties = []
        for t in _list(body.get("ties", []), TIES, "ties"):
            a, b, text = t.get("a"), t.get("b"), _line(t.get("text"), LINE, "a tie")
            if not text:
                continue
            if type(a) is not int or type(b) is not int or a not in people or b not in people:
                raise ValueError("each tie is between two people: choose both")
            if a == b:
                raise ValueError(f"{people[a]['name']} is on both sides of a tie")
            if a not in here or b not in here:
                raise ValueError(f"{people[a if a not in here else b]['name']} has a tie here but does not live in this world")
            ties.append({"a": a, "b": b, "text": text})
        # A tie the page was not shown, because one of the two lives elsewhere just now, is kept for them.
        lived = {cid for cid, p in people.items() if was and key(p["world"]) == was}
        ties += [t for t in kept.get(was, {}).get("ties", []) if not (t["a"] in lived and t["b"] in lived)]
        kept.pop(was, None)
        kept[now] = {"name": name, "about": about, "places": places, "ties": ties[:2 * TIES]}
        store.set_setting(SETTING, kept)
        for cid in leaving:
            store.change_card(cid, {"world": ""}, "on the World page")
        for cid in here:
            if people[cid]["world"] != name:
                store.change_card(cid, {"world": name}, "on the World page")
    return now


def remove(store: RecordStore, which: str) -> str:
    """Forget what is written of a world nobody lives in. Returns its name."""
    with _lock:
        kept = _all(store)
        if which not in kept:
            raise KeyError(which)
        if any(key(p["world"]) == which for p in _living(store)):
            raise ValueError("somebody still lives there. Take everyone out first")
        name = kept.pop(which)["name"]
        store.set_setting(SETTING, kept or None)
    return name


def forget(store: RecordStore, cid: int) -> None:
    """A character is gone: so are their ties. Their number may be given to somebody else."""
    with _lock:
        kept = _all(store)
        if any(cid in (t["a"], t["b"]) for w in kept.values() for t in w["ties"]):
            for w in kept.values():
                w["ties"] = [t for t in w["ties"] if cid not in (t["a"], t["b"])]
            store.set_setting(SETTING, kept)


# -- what a character is told ------------------------------------------------
def _bare(name: str) -> str:
    return re.sub(r"^the\s+", "", name.lower())


def _of(store: RecordStore, char: dict) -> dict | None:
    return _all(store).get(key(char["seed_card"].get("world"))) if key(char["seed_card"].get("world")) else None


def ties(store: RecordStore, char: dict) -> list[dict]:
    """This character's ties to those who live in the same world: {"id", "name", "text"}."""
    w = _of(store, char)
    mine = [t for t in w["ties"] if char["id"] in (t["a"], t["b"])] if w else []
    if not mine:
        return []
    here = {n["id"]: n["name"] for n in store.neighbours(char["id"])}
    out = []
    for t in mine:
        other = t["b"] if t["a"] == char["id"] else t["a"]
        if other in here:
            out.append({"id": other, "name": here[other], "text": t["text"]})
    return out


def block(store: RecordStore, char: dict) -> list[str]:
    """The world as this character knows it, the same at every request: what it is, the names of its
    places, and who the people in it are to them."""
    w = _of(store, char)
    if not w:
        return []
    fill = lambda text: fill_macros(text, char["name"], char["config"].user_name)
    parts = [f"## Where you live: {w['name']}"] + ([fill(w["about"])] if w["about"] else [])
    if w["places"]:
        parts.append("Places everyone there knows: " + "; ".join(p["name"] for p in w["places"]) + ".")
    if len(parts) == 1:
        parts = []
    known, used = [], 0
    for t in ties(store, char):
        line = f"- You and {t['name']}: {fill(t['text'])}"
        if used + len(line) > TOLD:
            break
        known.append(line)
        used += len(line)
    if known:
        parts += ["## Who people are to you", "\n".join(known), "These are true. Do not contradict them."]
    return parts


def places(store: RecordStore, char: dict, text: str, most: int = 3) -> str:
    """What is written of the places named in the text, the first few."""
    w = _of(store, char)
    out = []
    for p in w["places"] if w else []:
        if p["about"] and re.search(rf"(?<!\w){re.escape(_bare(p['name']))}(?!\w)", " ".join(text.lower().split())):
            out.append(f"- {p['name']}: {fill_macros(p['about'], char['name'], char['config'].user_name)}")
    return "\n".join(out[:most])
