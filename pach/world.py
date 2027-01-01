"""What the user has written down about a world: what it is, its places, and the bonds between its people.

A world is a name on characters' cards; two whose cards name the same one, and who have a bond, can reach
each other (in_touch). What is
written here is kept beside the cards, once, so everyone in the world is told the same thing: what the
world is and where its places are. A bond is told to the two it is between, and to nobody else.

A world can also hold people with no card: everyone there knows of them, but they have no days of their
own and cannot be written to. One of them becomes a character by being given a card (cast.py, or a card
of the same name added by hand), and their bonds go with them.

Between the two is a mini card: a few lines on how somebody with no card looks and talks. It is enough
for them to speak in a group conversation (group.py), and nothing more: they have no days and remember
nothing outside that conversation. Given a card of their own, they take their place in it with them.

A bond says what is between two people, and how much affection and trust there is, each from 0 to 100
and the same for both. The scores are the user's to set, and stay where they were put; the two are told
them in words, since a number in front of a character is a number they will say. The user can be one of
the two. A score nobody has set is left out, and the words speak for themselves.

A bond is kept with the characters' numbers, "f1", "f2" for somebody with no card, or "you" for the user. It is out of use,
not gone, while one of the two lives in another world, and it goes when either is removed.

The user can be somebody else in each world: a name, which everybody living there calls them by in place
of the one they were added with (store.get_character), and a few lines on who they are, which everybody
there knows.
"""

from __future__ import annotations

import re
import threading

from . import pronouns
from .cards import fill_macros
from .store import CharacterConfig, RecordStore

SETTING = "worlds"           # {key: {"name", "about", "places": [{"name", "about"}], "folk": [{"id", "name", "about", "mini"}],
#                               "you": {"name", "about"},
#                               "bonds": [{"a", "b", "text", "affection", "trust"}], "ideas": {"people", "bonds"} waiting to be looked over}}
NAME, ABOUT, PLACE, LINE = 80, 2000, 60, 300      # characters in a name, a description, a place's name, a line about one
MINI = 1200                  # characters in a mini card
WHO = 600                    # characters on who the user is in a world
PLACES, BONDS, FOLK = 30, 120, 40        # in one world
TOLD = 2400                  # characters of bonds one character is told
YOU = "you"                  # the user's end of a bond
SCORES = ("affection", "trust")
SCALE = {"affection": ["open dislike", "little warmth", "neither warmth nor coldness", "real fondness", "deep affection"],
         "trust": ["no trust at all", "little trust", "some trust", "a good deal of trust", "complete trust"]}
# What a score means for how one treats the other. A small model told only "there is no trust" agrees to anything.
SHOWS = {"affection": ["You cannot stand {name}. You are short and cold with them, and do them no favours.",
                       "You do not much like {name}. You are polite at best, and offer nothing.", "",
                       "You are fond of {name}, and glad to see them.",
                       "{name} is very dear to you, and you are warm with them."],
         "trust": ["You do not trust {name} at all. You refuse to lend them anything, do them favours that could cost you or tell them anything private, and you doubt what they say.",
                   "Whatever else you feel, you do not quite trust {name}. Asked for a favour or a loan, you do not agree: you ask what it is for, or find a reason not to. You keep private things to yourself.", "",
                   "You trust {name}, and take them at their word.",
                   "You trust {name} completely, and would tell them anything."]}
# Names that are words as well: swapping one for another would spoil the sentences around it.
WORDS = set("""will may mark art rose hope grace faith joy bill pat sky june april august dawn ash frank grant chase
    drew rob sue penny ruby violet daisy lily ivy olive holly heather hunter mason cooper carter page paige miles dean
    jack max guy gene gale victor christian you me friend stranger captain doctor sir boss master""".split())
STEPS = [15, 40, 60, 85]     # where each of those words gives way to the next
NOBODY = {"name": "", "about": ""}       # the user, in a world where nothing is said of them
_lock = threading.Lock()


def key(name) -> str:
    """The world's name as it is compared: capitals and spaces make no difference."""
    return " ".join(str(name or "").lower().split())


def _all(store: RecordStore) -> dict:
    kept = store.setting(SETTING) or {}
    for w in kept.values():
        for part in (w, w.get("ideas") or {}):
            if "ties" in part:                    # what bonds were called before 1.3
                part["bonds"] = part.pop("ties")
    return kept


def _level(score: int) -> int:
    return sum(score >= step for step in STEPS)


def feeling(bond: dict, of: str = "you") -> str:
    """The scores of a bond in words, "" if it has none: "Between you there is real fondness and little trust."."""
    said = [SCALE[s][_level(bond[s])] for s in SCORES if bond.get(s) is not None]
    return f"Between {of} there is {' and '.join(said)}." if said else ""


def told(bond: dict, of: str = "you") -> str:
    """A bond as it is told to somebody: what is written of it, then the scores."""
    text = bond["text"] + ("" if not bond["text"] or bond["text"][-1] in ".!?\"'”’)" else ".")
    return " ".join(t for t in (text, feeling(bond, of)) if t)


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
        out[k] = {"key": k, "name": w["name"], "about": w["about"], "places": w["places"], "you": w.get("you") or dict(NOBODY)}
        if w.get("ideas"):
            out[k]["ideas"] = w["ideas"]
    for p in people:
        if p["world"]:
            out.setdefault(key(p["world"]), {"key": key(p["world"]), "name": p["world"], "about": "", "places": [], "you": dict(NOBODY)})
    for k, w in out.items():
        w["people"] = [p["id"] for p in people if key(p["world"]) == k]
        w["folk"], bonds = _settled(kept.get(k, {}), {p["id"]: p["name"] for p in people if p["id"] in w["people"]})
        there = {YOU, *w["people"], *(f["id"] for f in w["folk"])}
        w["bonds"] = [t for t in bonds if t["a"] in there and t["b"] in there]
    return {"worlds": sorted(out.values(), key=lambda w: w["key"]), "people": people}


def _settled(w: dict, living: dict[int, str]) -> tuple[list[dict], list[dict]]:
    """The people with no card, and the bonds. One who has come to be a character living there, by a card
    of the same name, is not listed twice: their bonds are the character's."""
    now = {f["id"]: cid for f in w.get("folk", []) for cid, name in living.items() if name.lower() == f["name"].lower()}
    bonds = [{**t, "a": now.get(t["a"], t["a"]), "b": now.get(t["b"], t["b"])} for t in w.get("bonds", [])]
    return [f for f in w.get("folk", []) if f["id"] not in now], [t for t in bonds if t["a"] != t["b"]]


def one(store: RecordStore, which: str) -> dict | None:
    """One world as `view` has it."""
    return next((w for w in view(store)["worlds"] if w["key"] == which), None)


def called(store: RecordStore, which, user: str) -> str:
    """What the user goes by in this world, however its name is typed; `user` where they are nobody else."""
    return ((_all(store).get(key(which)) or {}).get("you") or {}).get("name") or user


def names(store: RecordStore, w: dict, user: str = "the user") -> dict:
    """Everybody's name in a world `view` gave, by what a bond calls them."""
    return {YOU: w["you"]["name"] or user, **{c["id"]: c["name"] for c in store.list_characters()}, **{f["id"]: f["name"] for f in w["folk"]}}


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
    you = body.get("you")        # not sent, it is left as it is
    if you is not None:
        if not isinstance(you, dict):
            raise ValueError("who you are here must be a name and a description")
        you = {"name": _line(you.get("name"), PLACE, "your name"), "about": str(you.get("about") or "").strip()}
        if len(you["about"]) > WHO:
            raise ValueError(f"who you are here is over {WHO} characters")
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
        if "pronouns" in f:
            folk[-1]["pronouns"] = pronouns.check(f["pronouns"])
    if "ties" in body:
        raise ValueError("PACh has been updated since this page was opened. Reload the page, and make the change again")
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
        mine = ((you or kept.get(was, {}).get("you") or NOBODY)["name"]).lower()
        if mine and mine in {*called, *(people[c]["name"].lower() for c in here)}:
            raise ValueError("your name here is that of somebody who lives here. One of you needs another")
        bonds, listed = [], {f["id"]: f["name"] for f in folk}
        held = {f["id"]: f for f in kept.get(was, {}).get("folk", [])}
        gone = set(held) - set(listed)
        elsewhere = {f["id"] for k, w in kept.items() if k != was for f in w.get("folk", [])}
        if elsewhere & set(listed):
            raise ValueError("the list of people without a card is muddled. Open the page again")
        for f in folk:
            mini = f.pop("mini", held.get(f["id"], {}).get("mini"))
            if mini:
                f["mini"] = mini
            said = f.pop("pronouns", held.get(f["id"], {}).get("pronouns"))
            if said:
                f["pronouns"] = said
        here_or = lambda x: x == YOU or (type(x) is int and x in people) or (type(x) is str and x in listed)
        called = lambda x: "you" if x == YOU else listed[x] if type(x) is str else people[x]["name"]
        pairs = set()
        for t in _list(body.get("bonds", []), BONDS, "bonds"):
            a, b, text = t.get("a"), t.get("b"), _line(t.get("text"), LINE, "a bond")
            scores = {s: t[s] for s in SCORES if t.get(s) is not None}
            if any(type(v) is not int or not 0 <= v <= 100 for v in scores.values()):
                raise ValueError("affection and trust go from 0 to 100")
            if not text and not scores:
                continue
            if not here_or(a) or not here_or(b):
                raise ValueError("each bond is between two people: choose both")
            if a == b:
                raise ValueError(f"{called(a)} {'are' if a == YOU else 'is'} on both sides of a bond")
            if frozenset((a, b)) in pairs:
                raise ValueError(f"{called(a)} and {called(b)} have two bonds here. Put it all in one")
            pairs.add(frozenset((a, b)))
            away = [x for x in (a, b) if type(x) is int and x not in here]
            if away:
                raise ValueError(f"{called(away[0])} has a bond here but does not live in this world")
            bonds.append({"a": a, "b": b, "text": text, **scores})
        # A bond the page was not shown, because one of the two lives elsewhere just now, is kept for them.
        lived = {cid for cid, p in people.items() if was and key(p["world"]) == was}
        before = kept.pop(was, None) or {}
        shown = lambda x: x in lived or type(x) is str
        bonds += [t for t in before.get("bonds", []) if not (shown(t["a"]) and shown(t["b"])) and not gone & {t["a"], t["b"]}]
        kept[now] = {"name": name, "about": about, "places": places, "folk": folk, "bonds": bonds[:2 * BONDS]}
        you = before.get("you") if you is None else you
        if you and (you["name"] or you["about"]):
            kept[now]["you"] = you
        if before.get("ideas") and body.get("settled") is not True:
            kept[now]["ideas"] = before["ideas"]
        store.set_setting(SETTING, kept)
        if was and was != now:
            store.move_world_chat(was, now)
        chat = store.world_chat(now)
        for cid in leaving:
            if chat:
                store.scene_leave(chat["id"], cid, people[cid]["name"])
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
                user = user and ((w.get("you") or {}).get("name") or user)
                about, mini = (fill_macros(f[part], f["name"], user) if user else f[part] for part in ("about", "mini"))
                return {"id": fid, "name": f["name"], "status": "mini", "config": CharacterConfig(user_name=user),
                        "seed_card": {"name": f["name"], "description": f"{about}\n{mini}".strip(), "about": about,
                                      "world": w["name"], "lore": [], "pronouns": f.get("pronouns") or ""}}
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
        if chat := store.world_chat(which):
            store.drop_group(chat["id"])
        name = kept.pop(which)["name"]
        store.set_setting(SETTING, kept or None)
    return name


def keep_ideas(store: RecordStore, which: str, ideas: dict | None) -> None:
    """Hold the people proposed for a world until the user has looked them over; None throws them away."""
    with _lock:
        kept, w = _all(store), one(store, which)
        if not w:
            raise KeyError(which)
        entry = kept.setdefault(which, {"name": w["name"], "about": "", "places": [], "folk": [], "bonds": []})
        entry.pop("ideas", None)
        if ideas:
            entry["ideas"] = ideas
        store.set_setting(SETTING, kept)


def promote(store: RecordStore, which: str, fid: str, cid: int) -> None:
    """Somebody with no card is a character now: their bonds are the character's, and so is what they said
    in group conversations, which the character then keeps a note of like anybody else who was there."""
    with _lock:
        kept = _all(store)
        w = kept.get(which)
        if w:
            w["folk"] = [f for f in w.get("folk", []) if f["id"] != fid]
            for t in w["bonds"]:
                for side in "ab":
                    if t[side] == fid:
                        t[side] = cid
            store.set_setting(SETTING, kept)
    if store.take_seat(fid, cid):
        store.replace_pending(cid, "group_note", store.clock.now())


def forget(store: RecordStore, cid: int) -> None:
    """A character is gone: so are their bonds. Their number may be given to somebody else."""
    with _lock:
        kept = _all(store)
        if any(cid in (t["a"], t["b"]) for w in kept.values() for t in w["bonds"]):
            for w in kept.values():
                w["bonds"] = [t for t in w["bonds"] if cid not in (t["a"], t["b"])]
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
        w["folk"], w["bonds"] = _settled(w, _here(store, mine))
    return w


def bonds(store: RecordStore, char: dict) -> list[dict]:
    """This character's bonds to those who live in the same world, and to the user: {"id", "name", "text", ...}."""
    return _bonds(store, char, _of(store, char))


def in_touch(store: RecordStore, char: dict) -> list[dict]:
    """Those of this character's neighbours they have a bond with: the only ones they write to or meet on
    their own. The rest live in the same world and have never been introduced."""
    tied = {t["id"] for t in bonds(store, char)}
    return [n for n in store.neighbours(char["id"]) if n["id"] in tied]


def _bonds(store: RecordStore, char: dict, w: dict | None) -> list[dict]:
    mine = [t for t in w["bonds"] if char["id"] in (t["a"], t["b"])] if w else []
    if not mine:
        return []
    here = {**_here(store, key(w["name"])), **{f["id"]: f["name"] for f in w.get("folk", [])}, YOU: char["config"].user_name}
    out = []
    for t in mine:
        other = t["b"] if t["a"] == char["id"] else t["a"]
        if other in here:
            out.append({**{s: t.get(s) for s in SCORES}, "id": other, "name": here[other], "text": t["text"]})
    return sorted(out, key=lambda t: t["id"] != YOU)         # the user first, so that one is never cut


def who(store: RecordStore, char: dict) -> str:
    """Who the user is in this character's world, as everyone there knows. "" where nothing is said of them."""
    you, user = (_of(store, char) or {}).get("you") or NOBODY, char["config"].user_name
    if not you["name"] and not you["about"]:
        return ""
    known = f"Their name is {user}." if user != "the user" else ""
    return " ".join(t for t in (known, fill_macros(you["about"], char["name"], user)) if t)


def sure(store: RecordStore, char: dict) -> list[str]:
    """The same for the end of a prompt, beside the reminder not to make up what the user never said: a
    small model takes that to cover their name and what they do as well."""
    known = who(store, char)
    return [f"This you do know, and need not ask: {known} If asked, say so."] if known else []


def _before(store: RecordStore, char: dict) -> str:
    """The name the user had to this character before they were somebody in the world, where it can be
    put right by swapping one for the other. Not if it is somebody else's there as well, or a plain word."""
    old = char.get("was_called") or ""
    if not old or old.lower() in WORDS:
        return ""
    w = _of(store, char) or {}
    there = [*_here(store, key(char["seed_card"].get("world"))).values(), *(f["name"] for f in w.get("folk", []))]
    return "" if any(old.lower() in (n.lower(), n.lower().split()[0]) for n in there) else old


def renamed(store: RecordStore, char: dict, text: str) -> str:
    """What this character is about to be shown, with the user under the name they go by now: her card, her
    memories and what was said were written while they had the other."""
    old = _before(store, char)
    if not old or not text:
        return text
    return re.sub(rf"(?<!\w){re.escape(old)}(?!\w)", lambda _: char["config"].user_name, text, flags=re.I if old == "the user" else 0)


def turns_renamed(store: RecordStore, char: dict, turns: list[dict]) -> list[dict]:
    """The same for a conversation. Only her own side: what the user wrote is as they wrote it."""
    if not _before(store, char):
        return turns
    return [{**t, "content": renamed(store, char, t["content"])} if t["role"] == "assistant" else t for t in turns]


def folk_called(f: dict) -> str:
    """The pronouns of somebody without a card: as set, or as what is written of them makes plain."""
    return f.get("pronouns") or pronouns.guess(f"{f['about']}\n{f.get('mini') or ''}")


def _called(store: RecordStore, w: dict, who: int | str) -> str:
    """Anybody's pronouns in this world, but for the user's, which nobody has given."""
    if type(who) is int and who != YOU:
        return pronouns.of(store.get_character(who)["seed_card"])
    return next((folk_called(f) for f in w.get("folk", []) if f["id"] == who), "")


def block(store: RecordStore, char: dict, you: bool = True) -> list[str]:
    """The world as this character knows it, the same at every request: what it is, the names of its
    places, and who the people in it are to them. `you` is whether to say who the user is as well."""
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
    user, mine = char["config"].user_name, who(store, char) if you else ""
    if mine:
        parts += [f"## Who {user} is", mine, "Everyone who lives there knows this, and it is true."]
    if char.get("was_called") and not _before(store, char):       # on her card, and in what was said and noted before
        parts.append(f"{user} is who \"{char['was_called']}\" means wherever it is written here. They are one person: call them {user}.")
    known, used = [], 0
    for t in _bonds(store, char, w):
        called = _called(store, w, t["id"])
        line = f"- You and {t['name']}{f' ({called})' if called else ''}: {fill(told(t))}"
        if used + len(line) > TOLD:
            break
        known.append(line)
        used += len(line)
    if known:
        parts += ["## Who people are to you", "\n".join(known), "These are true. Do not contradict them. Let them show in how you treat each of them."]
    return parts


def stance(store: RecordStore, char: dict, present: list) -> list[str]:
    """How this character treats those they are with, from the scores of their bonds. It goes last in a
    prompt, where a small model heeds it."""
    lines = [" ".join(line.format(name=b["name"]) for line in (SHOWS[s][_level(b[s])] for s in SCORES if b[s] is not None) if line)
             for b in bonds(store, char) if b["id"] in present]
    return [line for line in lines if line]


def places(store: RecordStore, char: dict, text: str, most: int = 3) -> str:
    """What is written of the places named in the text, and of the people with no card, the first few."""
    w = _of(store, char)
    out = [f"- {f['name']}: {fill_macros(f['about'], char['name'], char['config'].user_name)}"
           for f in (w.get("folk", []) if w else []) if f["about"] and _named(f["name"], text)]
    for p in w["places"] if w else []:
        if p["about"] and re.search(rf"(?<!\w){re.escape(_bare(p['name']))}(?!\w)", " ".join(text.lower().split())):
            out.append(f"- {p['name']}: {fill_macros(p['about'], char['name'], char['config'].user_name)}")
    return "\n".join(out[:most])
