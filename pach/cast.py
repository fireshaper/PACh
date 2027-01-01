"""A cast for a world: people the model proposes, and cards written for those the user picks.

Two jobs, both slow on a model server at home, so they run on a thread of their own and the page
follows along. Proposing asks twice, first for the people and then for how they are tied, since a small
model asked for both at once loses count. What comes back waits with the world until the user has looked
it over; no character is told of any of it before that.

A mini card is one request, and enough for a group conversation (world.py). Writing a whole card asks for one part at a time, as the Add page does (writer.py), from what the world, the
person's own line and their bonds say. The person then becomes a character, and their bonds go with them.
"""

from __future__ import annotations

import re
import threading

from . import people, world, writer
from .models import ModelError, background, extract_json
from .store import RecordStore

MOST = 8            # people proposed at once

PEOPLE = """You help {user} fill a fictional world with people. Reply with JSON only:
{{"people": [{{"name": "...", "age": 41, "who": "..."}}]}}
- Exactly {count} new people. Every one is an adult, 18 or older.
- name: first name and surname, fitting the world. No two alike, and none like a name already taken.
- who: two short sentences, 30 words at the very most. The first says their work and what they are like, the second one thing that is going on in their life. Plain facts a neighbour would tell, faults included: no praise, nothing they are "known for". Only what the neighbours would know: no secrets.
Make them different from each other in age, work and temper: people who would get in each other's way as well as get on. Ordinary lives are fine. {user} is a real person: do not list {user}."""

BONDS = """You decide the bonds between people in a fictional world. Reply with JSON only:
{{"bonds": [{{"a": "...", "b": "...", "text": "...", "affection": 0, "trust": 0}}]}}
- a and b: two different names from the list, exactly as written there.
- text: one short sentence, 20 words at the very most, that says what is between the two, using both their names: family, an old quarrel, a debt, work, a friendship, a love that ended. Both of them know it, so no secrets.
- affection: how fond they are of each other, from 0 (open dislike) through 50 (neither warm nor cold) to 100 (devoted).
- trust: how far they trust each other, from 0 (not at all) to 100 (completely). The two need not go together: people can love somebody they do not trust.
Both numbers must fit the sentence. Use the whole range.
Give each new person one or two bonds, and give some of them a bond with the people who were there before. About {count} bonds in all, no pair twice. They must fit what is said of each."""


def _said(value, most: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= most:
        return text
    ends = [m.end() for m in re.finditer(r"[.!?](?=\s)", text[:most])]       # whole sentences, if any fit
    return text[:ends[-1]] if ends and ends[-1] > most // 4 else text[:most].rsplit(" ", 1)[0].rstrip(" ,;:")


def _entries(text: str, key: str) -> list[dict]:
    """The entries of the list called for. From an answer cut off half way, those that came whole."""
    whole = extract_json(text) or {}
    if isinstance(whole.get(key), list):
        return [e for e in whole[key] if isinstance(e, dict)]
    return [e for e in (extract_json(m.group(0)) for m in re.finditer(r"\{[^{}]*\}", text)) if e]


def _first(name: str) -> str:
    return name.split()[0].lower()


def _scene(store: RecordStore, w: dict) -> tuple[str, list[dict]]:
    """The world in words, and everybody in it already: {"name", "who"}."""
    said = [f"# The world: {w['name']}", w["about"] or "(nothing more is written about it)"]
    if w["places"]:
        said.append("Places: " + "; ".join(p["name"] + (f" ({p['about']})" if p["about"] else "") for p in w["places"]))
    if w["you"]["about"]:
        said.append(f"{w['you']['name'] or '{{user}}'}, who is not to be listed: {w['you']['about']}")
    here = []
    for cid in w["people"]:
        char = store.get_character(cid)
        about = re.split(r"(?<=[.!?])\s+", str(char["seed_card"].get("description") or ""))[0]
        here.append({"name": char["name"], "who": _said(about, 240)})
    return "\n".join(said), here + [{"name": f["name"], "who": f["about"]} for f in w["folk"]]


def _roll(everyone: list[dict]) -> str:
    return "\n".join(f"- {p['name']}" + (f": {p['who']}" if p["who"] else "") for p in everyone)


def propose(store: RecordStore, model, key: str, count: int, wish: str, user: str, doing=lambda what: None,
            stopped=lambda: False) -> dict | None:
    """Ask for `count` new people and how they are tied. None if it was stopped. ValueError if nothing usable came."""
    w = world.one(store, key)
    fill = lambda text: re.sub(r"(?i)\{\{user\}\}", lambda _: user, text)
    scene, here = _scene(store, w)
    scene = fill(scene)
    taken = [p["name"] for p in here] + [c["name"] for c in store.list_characters()] + ([user] if user != "the user" else [])
    # Those the characters have already spoken of are the natural ones to begin with. Not what was said in confidence.
    spoken = [p for p in people.view(store, user)["people"] if world.key(p["world"]) == key and not p["private"]
              and not any(people.same(p["name"], t) for t in taken)][:6]
    asked = [scene]
    if here:
        asked.append("# People there already: do not list these\n" + _roll(here))
    if spoken:
        asked.append("# Spoken of there, but nothing is written about them yet: begin with these\n" + _roll(spoken))
    asked.append(f"# What {user} asks for\n{wish.strip() or 'Whoever this world needs.'}")
    asked.append(f"# Now list {count} new people")
    doing("people")
    new: list[dict] = []
    for e in _entries(model.complete("cast", PEOPLE.format(user=user, count=count), "\n\n".join(asked)).text, "people"):
        name = _said(re.sub(r"\(.*?\)|[\"“”]", " ", str(e.get("name") or "")), world.PLACE).strip(" ,.;:")
        age = re.match(r"\s*(\d+)", str(e.get("age") if e.get("age") is not None else ""))
        if not name or not any(c.isupper() for c in name) or not age or int(age.group(1)) < 18:
            continue
        if any(people.same(name, t) or _first(name) == _first(t) for t in taken + [p["name"] for p in new]):
            continue
        who = _said(e.get("who"), world.LINE - 12)
        new.append({"name": name, "about": who if age.group(1) in who or not who else f"{who.rstrip('.')}. Aged {age.group(1)}."})
    new = new[:count]
    if not new:
        raise ValueError("the model did not come up with anybody new. Try again, or ask for something else")
    if stopped():
        return None
    doing("bonds")
    everyone = here + [{"name": p["name"], "who": p["about"]} for p in new]
    names, bonds, pairs = [p["name"] for p in everyone], [], set()
    if len(everyone) > 1:
        roll = ("# There before\n" + _roll(here) + "\n\n" if here else "") + "# New\n" + _roll(everyone[len(here):])
        try:
            answer = model.complete("bonds", BONDS.format(count=min(len(new) + 2, 10)), f"{scene}\n\n{roll}").text
        except ModelError:
            answer = ""          # the people are worth having without
        for e in _entries(answer, "bonds"):
            two = [next((n for n in names if n.lower() == str(e.get(s) or "").strip().lower()),
                        next((n for n in names if people.same(n, str(e.get(s) or ""))), None)) for s in "ab"]
            text = _said(e.get("text"), world.LINE)
            fresh = {p["name"] for p in new}
            # Only what is new: how those who were there before stand is the user's to say.
            if None in two or two[0] == two[1] or frozenset(two) in pairs or not text or not fresh & set(two):
                continue
            if not all(people._named(n, text) for n in two):       # "They grew up together": about whom, once it is on a list
                text = f"{two[0]} and {two[1]}: {text}"[:world.LINE]
            pairs.add(frozenset(two))
            scores = {s: min(100, max(0, int(e[s]))) for s in world.SCORES
                      if isinstance(e.get(s), (int, float)) and not isinstance(e[s], bool) and e[s] == e[s] and abs(e[s]) < 1e6}
            bonds.append({"a": two[0], "b": two[1], "text": text, **scores})
    return {"people": new, "bonds": bonds}


def idea(store: RecordStore, w: dict, person: dict, user: str) -> str:
    """What a card for one of the world's people is written from."""
    spoken = store.said_in_groups(person["id"], 8)
    names = world.names(store, w, user)
    said = [f"{person['name']} lives in {w['name']}. {person['about']}".strip()]
    if world.folk_called(person):
        said.append(f"{person['name']}'s pronouns are {world.folk_called(person)}.")
    if w["about"]:
        said.append(f"About {w['name']}: {w['about']}")
    if w["you"]["about"]:
        said.append(f"Who {names[world.YOU]} is there, as everyone knows: {w['you']['about']}")
    bonds = [t for t in w["bonds"] if person["id"] in (t["a"], t["b"])]
    if bonds:
        said.append("How they stand with others, all of it true:\n" + "\n".join(
            f"- with {names[t['b'] if t['a'] == person['id'] else t['a']]}: {world.told(t, 'them')}" for t in bonds))
    if w["places"]:
        said.append("Places there: " + "; ".join(p["name"] + (f" ({p['about']})" if p["about"] else "") for p in w["places"]))
    if person.get("mini"):
        said.append(f"How {person['name']} looks, is and talks. Keep to it:\n{person['mini']}")
    if spoken:
        said.append(f"What {person['name']} has said lately. It stays true:\n" + "\n".join(f"- {_said(t, 240)}" for t in spoken))
    said.append(f"{person['name']} is an adult. Do not contradict any of this, and do not give the others new jobs or new histories.")
    return re.sub(r"(?i)\{\{user\}\}", lambda _: user, "\n\n".join(said))[:6000]


class Cast:
    """The one job there is at a time. `add(name, card)` makes a character of a finished card and returns their id."""

    def __init__(self, store: RecordStore, model, add, user, looks, log=None):
        self.store, self.model, self.add = store, model, add       # model, user and looks are asked afresh each time
        self.user, self.looks = user, looks
        self.log = log or (lambda line: None)
        self._lock = threading.Lock()
        self._stop = False
        self.work: dict = {"busy": False}
        self.thread: threading.Thread | None = None

    def view(self) -> dict:
        return dict(self.work)

    def _begin(self, job, **work) -> None:
        with self._lock:
            if self.work["busy"]:
                raise RuntimeError("something is being written already. Wait for it, or press Stop")
            self._stop = False
            self.work = {"busy": True, "made": [], "failed": None, **work}

        def run():
            try:
                with background():       # it gives way to anybody talking
                    job()
            except (ModelError, ValueError, KeyError) as e:
                self._say(failed="that world is not there any more" if isinstance(e, KeyError) else str(e)[:300])
            except Exception as e:      # a thread that dies silently would leave the page waiting for good
                self._say(failed=f"something went wrong: {type(e).__name__}: {e}"[:300])
            finally:
                if self.work["failed"]:
                    self.log(f"world      stopped: {self.work['failed']}")
                self._say(busy=False, stopped=self._stop)
        self.thread = threading.Thread(target=run, name="cast", daemon=True)
        self.thread.start()

    def _say(self, **what) -> None:
        self.work = {**self.work, **what}      # replaced whole, so the page never reads one half changed

    def stop(self) -> None:
        """Nothing more is asked of the model. The answer it is writing now is not kept."""
        self._stop = True
        if self.work["busy"]:
            self._say(stopping=True)

    def suggest(self, key: str, count: int, wish: str) -> None:
        if world.one(self.store, key) is None:
            raise KeyError(key)

        def job():
            found = propose(self.store, self.model(), key, count, wish, world.called(self.store, key, self.user()), lambda what: self._say(doing=what),
                            lambda: self._stop)
            if found and not self._stop:
                world.keep_ideas(self.store, key, found)
                self.log(f"world      {len(found['people'])} people proposed for {key}")
        self._begin(job, key=key, doing="people")

    def write(self, key: str, ids: list[str], mini: bool = False) -> None:
        """Cards for these people, one after another: whole ones, which make characters of them, or mini
        ones, which let them join a group conversation and no more."""
        w = world.one(self.store, key)
        if w is None:
            raise KeyError(key)
        known = {f["id"]: f["name"] for f in w["folk"]}
        ids = list(dict.fromkeys(ids))
        if not ids or any(i not in known for i in ids):
            raise ValueError("choose who to write a card for")
        here = {c["name"].lower() for c in self.store.list_characters()}
        for i in ids:
            if known[i].lower() in here and not mini:
                raise ValueError(f"there is already a character called {known[i]}. Give this one another name first")

        def job():
            for n, i in enumerate(ids):
                w = world.one(self.store, key)
                person = next((f for f in w["folk"] if f["id"] == i), None) if w else None
                if person is None:
                    continue             # taken off the list meanwhile
                self._say(who=person["name"], left=len(ids) - n - 1)
                user, parts = world.called(self.store, key, self.user()), {}
                said = idea(self.store, w, person, user)
                if mini:
                    said = idea(self.store, w, {**person, "mini": ""}, user)       # written afresh, not from the last one
                    text = writer.mini(self.model(), person["name"], said, user,
                                       any({person["id"], world.YOU} == {t["a"], t["b"]} for t in w["bonds"]))
                    if self._stop:
                        return
                    world.keep_mini(self.store, key, i, text)
                    self._say(made=self.work["made"] + [{"id": i, "name": person["name"]}])
                    continue
                for part in writer.PARTS:
                    if part == "looks" and not self.looks():
                        continue
                    if self._stop:
                        return
                    self._say(part=writer.PARTS[part][0].lower())
                    parts[part] = writer.write(self.model(), person["name"], said, part, parts, user)
                if self._stop:
                    return
                now = world.one(self.store, key)        # it may have been changed or removed in these minutes
                if not now or not any(f["id"] == i and f["name"] == person["name"] for f in now["folk"]):
                    continue
                file = writer.card_file(person["name"], parts, user, now["name"])
                if person.get("pronouns"):
                    file["data"]["extensions"]["pach"]["pronouns"] = person["pronouns"]
                cid = self.add(person["name"], file)
                world.promote(self.store, key, i, cid)
                self._say(made=self.work["made"] + [{"id": cid, "name": person["name"]}])
        self._begin(job, key=key, doing="minis" if mini else "cards", who=known[ids[0]], part="" if mini else "description", left=len(ids) - 1)
