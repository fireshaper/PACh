"""What the user has written down about a world: what it is, its places, and how its people are tied.

A world is a name on characters' cards; two whose cards name the same one can reach each other. What is
written here is kept beside the cards, once, so everyone in the world is told the same thing: what the
world is and where its places are. A tie is told to the two it is between, and to nobody else.

A world can also hold people with no card: everyone there knows of them, but they have no days of their
own and cannot be written to. One of them becomes a character by being given a card (cast.py, or a card
of the same name added by hand), and their ties go with them.

Between the two is a mini card: a few lines on how somebody with no card looks and talks. It is enough
for them to speak in a group conversation (group.py), and nothing more: they have no days and remember
nothing outside that conversation. Given a card of their own, they take their place in it with them.

A tie is kept with the characters' numbers, or "f1", "f2" for somebody with no card. It is out of use,
not gone, while one of the two lives in another world, and it goes when either is removed.
"""

from __future__ import annotations

import re
import threading

from .cards import fill_macros
from .store import CharacterConfig, RecordStore

SETTING = "worlds"           # {key: {"name", "about", "places": [{"name", "about"}], "folk": [{"id", "name", "about", "mini"}],
#                               "ties": [{"a", "b", "text"}], "ideas": {"people", "ties"} waiting to be looked over}}
NAME, ABOUT, PLACE, LINE = 80, 2000, 60, 300      # characters in a name, a description, a place's name, a line about one
MINI = 1200                  # characters in a mini card
PLACES, TIES, FOLK = 30, 60, 40        # in one world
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
        if w.get("ideas"):
            out[k]["ideas"] = w["ideas"]
    for p in people:
        if p["world"]:
            out.setdefault(key(p["world"]), {"key": key(p["world"]), "name": p["world"], "about": "", "places": []})
    for k, w in out.items():
        w["people"] = [p["id"] for p in people if key(p["world"]) == k]
        w["folk"], ties = _settled(kept.get(k, {}), {p["id"]: p["name"] for p in people if p["id"] in w["people"]})
        there = {*w["people"], *(f["id"] for f in w["folk"])}
        w["ties"] = [t for t in ties if t["a"] in there and t["b"] in there]
    return {"worlds": sorted(out.values(), key=lambda w: w["key"]), "people": people}


def _settled(w: dict, living: dict[int, str]) -> tuple[list[dict], list[dict]]:
    """The people with no card, and the ties. One who has come to be a character living there, by a card
    of the same name, is not listed twice: their ties are the character's."""
    now = {f["id"]: cid for f in w.get("folk", []) for cid, name in living.items() if name.lower() == f["name"].lower()}
    ties = [{**t, "a": now.get(t["a"], t["a"]), "b": now.get(t["b"], t["b"])} for t in w.get("ties", [])]
    return [f for f in w.get("folk", []) if f["id"] not in now], [t for t in ties if t["a"] != t["b"]]


def one(store: RecordStore, which: str) -> dict | None:
    """One world as `view` has it."""
    return next((w for w in view(store)["worlds"] if w["key"] == which), None)


def names(store: RecordStore, w: dict) -> dict:
    """Everybody's name in a world `view` gave, by what a tie calls them."""
    return {**{c["id"]: c["name"] for c in store.list_characters()}, **{f["id"]: f["name"] for f in w["folk"]}}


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
    folk, called = [], set()
    for f in _list(body.get("folk", []), FOLK, "people without a card"):
        who, said = _line(f.get("name"), PLACE, "a name"), _line(f.get("about"), LINE, "what is said of somebody")
        if not who and not said:
            continue
        if not who:
            raise ValueError("one of the people without a card has no name")
        if not re.fullmatch(r"f\d{1,6}", str(f.get("id"))) or any(f["id"] == o["id"] for o in folk):
            raise ValueError("the list of people without a card is muddled. Open the page again")
        if who.lower() in called:
            raise ValueError(f"{who} is on the list of people twice")
        called.add(who.lower())
        folk.append({"id": f["id"], "name": who, "about": said})
        if "mini" in f:          # not sent, it is left as it is: it may have been written while the page was open
            folk[-1]["mini"] = str(f["mini"] or "").strip()
            if len(folk[-1]["mini"]) > MINI:
                raise ValueError(f"{who}'s mini card is over {MINI:,} characters")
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
        ties, listed = [], {f["id"]: f["name"] for f in folk}
        held = {f["id"]: f for f in kept.get(was, {}).get("folk", [])}
        gone = set(held) - set(listed)
        elsewhere = {f["id"] for k, w in kept.items() if k != was for f in w.get("folk", [])}
        if elsewhere & set(listed):
            raise ValueError("the list of people without a card is muddled. Open the page again")
        for f in folk:
            mini = f.pop("mini", held.get(f["id"], {}).get("mini"))
            if mini:
                f["mini"] = mini
        here_or = lambda x: (type(x) is int and x in people) or (type(x) is str and x in listed)
        called = lambda x: listed[x] if type(x) is str else people[x]["name"]
        for t in _list(body.get("ties", []), TIES, "ties"):
            a, b, text = t.get("a"), t.get("b"), _line(t.get("text"), LINE, "a tie")
            if not text:
                continue
            if not here_or(a) or not here_or(b):
                raise ValueError("each tie is between two people: choose both")
            if a == b:
                raise ValueError(f"{called(a)} is on both sides of a tie")
            away = [x for x in (a, b) if type(x) is int and x not in here]
            if away:
                raise ValueError(f"{called(away[0])} has a tie here but does not live in this world")
            ties.append({"a": a, "b": b, "text": text})
        # A tie the page was not shown, because one of the two lives elsewhere just now, is kept for them.
        lived = {cid for cid, p in people.items() if was and key(p["world"]) == was}
        before = kept.pop(was, None) or {}
        shown = lambda x: x in lived or type(x) is str
        ties += [t for t in before.get("ties", []) if not (shown(t["a"]) and shown(t["b"])) and not gone & {t["a"], t["b"]}]
        kept[now] = {"name": name, "about": about, "places": places, "folk": folk, "ties": ties[:2 * TIES]}
        if before.get("ideas") and body.get("settled") is not True:
            kept[now]["ideas"] = before["ideas"]
        store.set_setting(SETTING, kept)
        for cid in leaving:
            store.change_card(cid, {"world": ""}, "on the World page")
        for cid in here:
            if people[cid]["world"] != name:
                store.change_card(cid, {"world": name}, "on the World page")
        for fid in gone:
            store.leave_groups(fid)
    settle(store)        # somebody whose card was finished while the page was open is on its list still
    return now


def settle(store: RecordStore) -> None:
    """Make good what `_settled` reads: anybody listed who is a character living there is the character."""
    for w in view(store)["worlds"]:
        listed = {f["id"] for f in w["folk"]}
        living = {store.get_character(cid)["name"].lower(): cid for cid in w["people"]}
        for f in _all(store).get(w["key"], {}).get("folk", []):
            if f["id"] not in listed and f["name"].lower() in living:
                promote(store, w["key"], f["id"], living[f["name"].lower()])


def keep_mini(store: RecordStore, which: str, fid: str, text: str) -> None:
    with _lock:
        kept = _all(store)
        for f in kept.get(which, {}).get("folk", []):
            if f["id"] == fid:
                f["mini"] = text[:MINI]
                store.set_setting(SETTING, kept)


def guest(store: RecordStore, fid: str, user: str) -> dict | None:
    """Somebody with a mini card, in the shape of a character, for as far as a group conversation needs
    one. None if they are not there any more, or have no mini card."""
    for w in _all(store).values():
        for f in w.get("folk", []):
            if f["id"] == fid and f.get("mini"):
                about, mini = (fill_macros(f[part], f["name"], user) if user else f[part] for part in ("about", "mini"))
                return {"id": fid, "name": f["name"], "status": "mini", "config": CharacterConfig(user_name=user),
                        "seed_card": {"name": f["name"], "description": f"{about}\n{mini}".strip(), "about": about,
                                      "world": w["name"], "lore": []}}
    return None


def remove(store: RecordStore, which: str) -> str:
    """Forget what is written of a world nobody lives in. Returns its name."""
    with _lock:
        kept = _all(store)
        if which not in kept:
            raise KeyError(which)
        if any(key(p["world"]) == which for p in _living(store)):
            raise ValueError("somebody still lives there. Take everyone out first")
        for f in kept[which].get("folk", []):
            store.leave_groups(f["id"])
        name = kept.pop(which)["name"]
        store.set_setting(SETTING, kept or None)
    return name


def keep_ideas(store: RecordStore, which: str, ideas: dict | None) -> None:
    """Hold the people proposed for a world until the user has looked them over; None throws them away."""
    with _lock:
        kept, w = _all(store), one(store, which)
        if not w:
            raise KeyError(which)
        entry = kept.setdefault(which, {"name": w["name"], "about": "", "places": [], "folk": [], "ties": []})
        entry.pop("ideas", None)
        if ideas:
            entry["ideas"] = ideas
        store.set_setting(SETTING, kept)


def promote(store: RecordStore, which: str, fid: str, cid: int) -> None:
    """Somebody with no card is a character now: their ties are the character's, and so is what they said
    in group conversations, which the character then keeps a note of like anybody else who was there."""
    with _lock:
        kept = _all(store)
        w = kept.get(which)
        if w:
            w["folk"] = [f for f in w.get("folk", []) if f["id"] != fid]
            for t in w["ties"]:
                for side in "ab":
                    if t[side] == fid:
                        t[side] = cid
            store.set_setting(SETTING, kept)
    if store.take_seat(fid, cid):
        store.replace_pending(cid, "group_note", store.clock.now())


def forget(store: RecordStore, cid: int) -> None:
    """A character is gone: so are their ties. Their number may be given to somebody else."""
    with _lock:
        kept = _all(store)
        if any(cid in (t["a"], t["b"]) for w in kept.values() for t in w["ties"]):
            for w in kept.values():
                w["ties"] = [t for t in w["ties"] if cid not in (t["a"], t["b"])]
            store.set_setting(SETTING, kept)


# -- what a character is told ------------------------------------------------
def _named(name: str, text: str) -> bool:
    """Whether somebody is named in what was said, in full or by first name, however it is typed."""
    first = name.split()[0]
    ways = [name] + ([first] if len(first) > 2 and first.lower().strip(".") not in ("mrs", "miss", "the", "old", "sir", "captain", "father", "sister", "doctor") else [])
    return any(re.search(rf"(?i)(?<!\w){re.escape(w)}(?!\w)", text) for w in ways)


def _bare(name: str) -> str:
    return re.sub(r"^the\s+", "", name.lower())


def _here(store: RecordStore, which: str) -> dict[int, str]:
    return {p["id"]: p["name"] for p in _living(store) if key(p["world"]) == which}


def residents(store: RecordStore, char: dict) -> list[int]:
    """The characters living in this one's world, this one included if they are a character."""
    return list(_here(store, key(char["seed_card"].get("world"))))


def _of(store: RecordStore, char: dict) -> dict | None:
    mine = key(char["seed_card"].get("world"))
    w = _all(store).get(mine) if mine else None
    if w and w.get("folk"):
        w["folk"], w["ties"] = _settled(w, _here(store, mine))
    return w


def ties(store: RecordStore, char: dict) -> list[dict]:
    """This character's ties to those who live in the same world: {"id", "name", "text"}."""
    return _ties(store, char, _of(store, char))


def _ties(store: RecordStore, char: dict, w: dict | None) -> list[dict]:
    mine = [t for t in w["ties"] if char["id"] in (t["a"], t["b"])] if w else []
    if not mine:
        return []
    here = {**_here(store, key(w["name"])), **{f["id"]: f["name"] for f in w.get("folk", [])}}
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
    if w.get("folk"):
        others = [f["name"] for f in w["folk"] if f["id"] != char["id"]]
        parts += ["Others who live there: " + "; ".join(others) + "."] if others else []
    if len(parts) == 1:
        parts = []
    known, used = [], 0
    for t in _ties(store, char, w):
        line = f"- You and {t['name']}: {fill(t['text'])}"
        if used + len(line) > TOLD:
            break
        known.append(line)
        used += len(line)
    if known:
        parts += ["## Who people are to you", "\n".join(known), "These are true. Do not contradict them."]
    return parts


def places(store: RecordStore, char: dict, text: str, most: int = 3) -> str:
    """What is written of the places named in the text, and of the people with no card, the first few."""
    w = _of(store, char)
    out = [f"- {f['name']}: {fill_macros(f['about'], char['name'], char['config'].user_name)}"
           for f in (w.get("folk", []) if w else []) if f["about"] and _named(f["name"], text)]
    for p in w["places"] if w else []:
        if p["about"] and re.search(rf"(?<!\w){re.escape(_bare(p['name']))}(?!\w)", " ".join(text.lower().split())):
            out.append(f"- {p['name']}: {fill_macros(p['about'], char['name'], char['config'].user_name)}")
    return "\n".join(out[:most])
