"""Group conversations on the dashboard: the user and several characters of one world, all together.

Each character answers from their own card and memory (the engine writes the line); this module
keeps the transcript and decides who speaks. After the user says something, whoever they named
answers; if they named nobody, one character does, the one who has been quiet longest. Any of them
can be asked to speak next. Somebody of that world who has only a mini card (world.py) can be in it as
well: they speak from that, and from what has been said here. When the conversation has gone quiet, each keeps their own note of it.

Each world also has one chat of its own, where people are brought in and sent away as the scene goes on.
Whoever comes in partway has not heard what was said before, and whoever has left hears no more. Ending
the scene sends everybody away; what is said after that is a new one.
"""
from __future__ import annotations

import re
import threading
import time

from . import world as written
from .engine import TickEngine, rewrite_note
from .store import RecordStore
from .talk import MAX_TEXT, Busy

MOST = 6                  # characters in one group: each line is a whole request to the model
SPEECH = ("user", "self")
_ALL = re.compile(r"(?i)\b(every(one|body)|all of you|both of you|you (two|both|all|three)|the (two|three) of you)\b")


class Groups:
    def __init__(self, store: RecordStore, engine: TickEngine, log=None, background: bool = False):
        self.store, self.engine = store, engine
        # On the server the lines are written on a thread of their own, and the page follows along by
        # asking. A request that waited for all of them would lose every speaker after the first
        # whenever the browser let go of it: a phone switching apps, a proxy's timeout.
        self.background = background
        self.user = lambda: "the user"         # what somebody with a mini card calls them; the server says
        self._failed: dict[int, str] = {}      # group -> why the last line asked for never came
        self.log = log or (lambda line: None)
        self._lock = threading.Lock()
        self._writing: dict[int, int] = {}     # group -> the character writing now
        self._changes = 0
        self._born = int(time.time())

    # -- reading ---------------------------------------------------------
    def _people(self, group: dict) -> list[dict]:
        known = {c["id"]: c for c in self.store.list_characters()}
        for m in group["members"]:
            if isinstance(m, str) and (who := written.guest(self.store, m, "")):      # somebody with a mini card
                known[m] = who
        return [{"id": m, "name": known[m]["name"], "status": known[m]["status"]} for m in group["members"] if m in known]

    def worlds(self) -> list[dict]:
        """The worlds where a group can be made: those two or more characters share, and those with
        somebody who has a mini card. `chat` is the number of the world's own chat, once it has been opened."""
        seen = written.view(self.store)
        names = {p["id"]: p["name"] for p in seen["people"]}
        out = []
        for w in seen["worlds"]:
            mini = [{"id": f["id"], "name": f["name"], "mini": True} for f in w["folk"] if f.get("mini")]
            if len(w["people"]) >= 2 or mini:
                chat = self.store.world_chat(w["key"])
                out.append({"world": w["name"], "key": w["key"], "chat": chat["id"] if chat else None, "members": [{"id": c, "name": names[c]} for c in w["people"]] + mini,
                            "places": [p["name"] for p in w["places"]]})
        return out

    def listing(self) -> list[dict]:
        out, called = [], {w["key"]: w["name"] for w in written.view(self.store)["worlds"]}
        for g in self.store.groups():
            lines = self.store.group_lines(g["id"], 1)
            out.append({"id": g["id"], "name": called.get(g["world"], g["name"]), "place": g["place"], "world": g["world"],
                        "members": self._people(g),
                        "last": {"ts": lines[0]["ts"], "text": lines[0]["text"][:120]} if lines else None})
        return out

    def _need(self, gid: int) -> dict:
        group = self.store.group(gid)
        if not group:
            raise KeyError(gid)
        return group

    def view(self, gid: int, rev: str | None = None, failed: str | None = None) -> dict:
        """What the page shows. Given the `rev` it already has, the answer is short when nothing changed."""
        group = self._need(gid)
        # Who is writing is read before the lines: the other way round, a line finished in between is
        # missing while the next one is already shown as writing.
        with self._lock:
            writing, changes = self._writing.get(gid), self._changes
        lines = self.store.group_lines(gid)
        now = f"{self._born}.{changes}.{lines[-1]['id'] if lines else 0}"
        out: dict = {"rev": now, "writing": writing}
        failed = failed or self._failed.get(gid)
        if failed:
            out["failed"] = failed
        if rev == now:
            return {**out, "same": True}
        spoken = self._spoken(group, lines)
        out.update(id=gid, name=group["name"], place=group["place"], world=group["world"], members=self._people(group),
                   lines=[{"id": l["id"], "who": l["who"], "speaker": l["speaker_id"], "name": l["name"],
                           "text": l["text"], "ts": l["ts"]} for l in lines],
                   earlier=self.store.group_line_count(gid) - len(lines),
                   can={"again": bool(spoken and spoken[-1]["who"] == "self"
                                      and spoken[-1]["speaker_id"] in group["members"])})
        return out

    def _spoken(self, group: dict, lines: list[dict]) -> list[dict]:
        """What of these lines was said by somebody; in a world's chat, in the scene that is on."""
        start = self.store.scene_start(group["id"]) if group["world"] is not None else 0
        return [l for l in lines if l["who"] in SPEECH and l["id"] > start]

    # -- a world's own chat ------------------------------------------------
    def open(self, world: str) -> dict:
        """The chat of a world, made the first time it is asked for."""
        w = written.one(self.store, world)
        if not w:
            raise ValueError("no such world")
        with self._lock:
            chat = self.store.world_chat(world)
            gid = chat["id"] if chat else self.store.add_group(w["name"], [], world=world)
        self._touch()
        return self.view(gid)

    def _scene(self, gid: int) -> dict:
        group = self._need(gid)
        if group["world"] is None:
            raise ValueError("people come and go only in a world's own chat")
        with self._lock:
            if gid in self._writing:
                raise Busy()
        return group

    def bring(self, gid: int, who: int | str) -> dict:
        """Somebody of that world comes into the scene."""
        group = self._scene(gid)
        w = written.one(self.store, group["world"]) or {"people": [], "folk": []}
        names = {f["id"]: f["name"] for f in w["folk"] if f.get("mini")}
        names.update({c: self.store.get_character(c)["name"] for c in w["people"]})
        if who not in names:
            raise ValueError("they do not live in this world, or have no card to speak from")
        if who not in group["members"] and len(group["members"]) >= MOST:
            raise ValueError(f"{MOST} at once is the most. Send somebody away first")
        self.store.scene_join(gid, who, names[who])
        self._touch()
        return self.view(gid)

    def dismiss(self, gid: int, who: int | str) -> dict:
        """Somebody leaves the scene. What they heard of it they still keep a note of."""
        group = self._scene(gid)
        if who not in group["members"]:
            raise ValueError("they are not here")
        self.store.scene_leave(gid, who, next((p["name"] for p in self._people(group) if p["id"] == who), "Somebody"))
        self._touch()
        return self.view(gid)

    def move(self, gid: int, place: str) -> dict:
        self._scene(gid)
        self.store.scene_place(gid, " ".join(place.split())[:120])
        self._touch()
        return self.view(gid)

    def end(self, gid: int) -> dict:
        self._scene(gid)
        self.store.scene_end(gid)
        self._touch()
        return self.view(gid)

    # -- making and removing ---------------------------------------------
    def create(self, members: list[int], name: str = "", place: str = "") -> dict:
        members = list(dict.fromkeys(members))
        if len(members) == 1 and isinstance(members[0], int):
            raise ValueError("a character on their own has a Chat tab; a group is for two or more, or for somebody with a mini card")
        if not 1 <= len(members) <= MOST:
            raise ValueError(f"a group has two to {MOST} characters")
        seen = written.view(self.store)
        homes = {p["id"]: written.key(p["world"]) for p in seen["people"]}
        known = {p["id"]: p["name"] for p in seen["people"]}
        for w in seen["worlds"]:
            for f in w["folk"]:
                if f.get("mini"):
                    homes[f["id"]], known[f["id"]] = w["key"], f["name"]
        if any(m not in known for m in members):
            raise ValueError("no such character")
        if any(homes[m] != homes[members[0]] or not homes[m] for m in members):
            raise ValueError("they are not all in the same world: a group is for characters whose cards name the same world")
        name = " ".join(name.split())[:80] or " and ".join(
            n for n in (", ".join(known[m] for m in members[:-1]), known[members[-1]]) if n)
        gid = self.store.add_group(name, members, " ".join(place.split())[:120])
        self._touch()
        return self.view(gid)

    def remove(self, gid: int) -> None:
        self._need(gid)
        with self._lock:
            if gid in self._writing:
                raise Busy()
        self.store.drop_group(gid)
        self._touch()

    def _touch(self) -> None:
        with self._lock:
            self._changes += 1

    # -- who speaks --------------------------------------------------------
    def _awake(self, group: dict) -> list[dict]:
        return [p for p in self._people(group) if p["status"] != "paused"]

    def _quietest(self, gid: int, people: list[dict]) -> list[dict]:
        """Those who can speak, the one who has gone longest without speaking first."""
        last = {}
        for l in self.store.group_lines(gid, 200):
            if l["who"] == "self":
                last[l["speaker_id"]] = l["id"]
        return sorted(people, key=lambda p: last.get(p["id"], 0))

    def _addressed(self, gid: int, group: dict, text: str) -> list[int]:
        """Who answers what the user just said: anyone they named, in the order named; everyone, if
        they said so; else the one who has been quiet longest."""
        people = self._quietest(gid, self._awake(group))
        if not people:
            return []
        if len(people) == 1:
            return [people[0]["id"]]
        if _ALL.search(text):
            return [p["id"] for p in people]
        named = []
        for p in people:
            words = {p["name"], p["name"].split()[0]}
            found = [m.start() for w in words if len(w) > 1
                     for m in re.finditer(r"(?i)(?<!\w)" + re.escape(w) + r"(?!\w)", text)]
            if found:
                named.append((min(found), p["id"]))
        return [cid for _, cid in sorted(named)] or [people[0]["id"]]

    # -- writing ---------------------------------------------------------
    def _begin(self, gid: int) -> None:
        """One thing at a time in each group. Taken before anything is changed."""
        with self._lock:
            if gid in self._writing:
                raise Busy()
            self._writing[gid] = 0
            self._failed.pop(gid, None)
            self._changes += 1

    def _run(self, gid: int, speakers: list[int], replace: dict | None = None, note: str = "") -> dict:
        """Have these characters speak, one after another, after `_begin`. `replace` is a line being
        written again, and `note` what the user wants the new one to keep to. On the server this returns at once and the lines arrive as they are written."""
        with self._lock:
            self._writing[gid] = speakers[0]
            self._changes += 1
        if self.background:
            threading.Thread(target=self._speak, args=(gid, speakers, replace, note), daemon=True).start()
        else:
            self._speak(gid, speakers, replace, note)
        return self.view(gid)

    def _speak(self, gid: int, speakers: list[int], replace: dict | None, note: str) -> None:
        failed = None
        try:
            names = {p["id"]: p["name"] for p in self._people(self._need(gid))}
            for cid in speakers:
                with self._lock:
                    self._writing[gid] = cid
                    self._changes += 1
                skip = replace["id"] if replace else None
                result = (self.engine.guest_say(cid, gid, self.user(), skip, note) if isinstance(cid, str)
                          else self.engine.group_say(cid, gid, skip=skip, note=note))
                name = names[cid]
                if result.outcome == "out_of_budget":
                    self.store.add_group_line(gid, "note", f"{name} has used today's chat budget and will be back "
                                                           "after the daily reset.")
                elif result.outcome != "replied" or not (result.reply or "").strip():
                    failed = f"{name}: {result.error or 'no reply came'}"
                    self.log(f"group      {name}: FAILED: {failed}")
                    break
                elif replace:
                    self.store.update_group_line(replace["id"], result.reply)
                    self.engine.group_changed(gid, replace["id"])
                    self.log(f"group      {name}: {result.reply[:90]!r}  ({result.tokens} tok)")
                else:
                    self.store.add_group_line(gid, "self", result.reply, cid, name)
                    self.log(f"group      {name}: {result.reply[:90]!r}  ({result.tokens} tok)")
            self.engine.group_heard(gid)
        except Exception as e:      # nothing on a thread of its own may fail unseen
            failed = f"{type(e).__name__}: {e}"
            self.log(f"group      FAILED: {failed}")
        finally:
            with self._lock:
                self._writing.pop(gid, None)
                if failed:
                    self._failed[gid] = failed
                self._changes += 1

    def send(self, gid: int, text: str) -> dict:
        """The user says something to the group."""
        group = self._need(gid)
        text = text.strip()
        if not text:
            raise ValueError("say something first")
        if len(text) > MAX_TEXT:
            raise ValueError(f"that is over {MAX_TEXT:,} characters")
        if re.match(r"\s*![a-z]", text, re.I):
            raise ValueError("commands such as !remember are for a conversation with one character")
        if not group["members"]:
            raise ValueError("nobody is here yet. Bring somebody in first")
        self._begin(gid)
        self.store.add_group_line(gid, "user", text)
        speakers = self._addressed(gid, group, text)
        if not speakers:
            self.store.add_group_line(gid, "note", "Everyone in this group is paused, so nobody answers.")
            with self._lock:
                self._writing.pop(gid, None)
                self._changes += 1
            return self.view(gid)
        return self._run(gid, speakers)

    def speak(self, gid: int, cid: int) -> dict:
        """Have one of them speak next, whoever spoke last."""
        group = self._need(gid)
        if cid not in [p["id"] for p in self._people(group)]:
            raise ValueError("they are not in this group")
        if cid not in [p["id"] for p in self._awake(group)]:
            raise ValueError("they are paused; resume them first")
        self._begin(gid)
        return self._run(gid, [cid])

    def again(self, gid: int, note: str = "", keep: bool = False) -> dict:
        """Have the last line written again by whoever said it, keeping to the user's `note` if there is
        one. With `keep` they remember it; somebody with only a mini card has no memory to keep it in."""
        note = rewrite_note(note)
        group = self._need(gid)
        spoken = self._spoken(group, self.store.group_lines(gid))
        if not spoken or spoken[-1]["who"] != "self" or spoken[-1]["speaker_id"] not in group["members"]:
            raise ValueError("only the last line, if one of them said it, can be written again")
        speaker = spoken[-1]["speaker_id"]
        if note and keep and isinstance(speaker, str):
            raise ValueError(f"{spoken[-1]['name']} has only a mini card, and keeps no memories")
        self._begin(gid)
        if note and keep:
            try:
                self.engine.remember(speaker, note)
            except ValueError:
                with self._lock:
                    self._writing.pop(gid, None)
                    self._changes += 1
                raise
        return self._run(gid, [speaker], replace=spoken[-1], note=note)

    def reword(self, gid: int, line_id: int, text: str) -> dict:
        """The user rewrites one of the characters' lines, the last or any before it. Nothing is asked
        of the model; whatever is written afterwards, the last line again included, follows from it."""
        self._need(gid)
        text = text.strip()
        line = self.store.group_line(gid, line_id)
        if not line or line["who"] != "self":
            raise ValueError("only something one of them said can be rewritten")
        if not text:
            raise ValueError("give the new wording")
        if len(text) > MAX_TEXT:
            raise ValueError(f"that is over {MAX_TEXT:,} characters")
        with self._lock:
            if gid in self._writing:
                raise Busy()
        if text != line["text"]:
            self.store.update_group_line(line_id, text)
            self.engine.group_changed(gid, line_id)
        self._touch()
        return self.view(gid)
