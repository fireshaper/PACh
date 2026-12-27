"""Group conversations on the dashboard: the user and several characters of one world, all together.

Each character answers from their own card and memory (the engine writes the line); this module
keeps the transcript and decides who speaks. After the user says something, whoever they named
answers; if they named nobody, one character does, the one who has been quiet longest. Any of them
can be asked to speak next. When the conversation has gone quiet, each keeps their own note of it.
"""
from __future__ import annotations

import re
import threading
import time

from . import world as written
from .engine import TickEngine
from .store import RecordStore
from .talk import MAX_TEXT, Busy

MOST = 6                  # characters in one group: each line is a whole request to the model
_ALL = re.compile(r"(?i)\b(every(one|body)|all of you|both of you|you (two|both|all|three)|the (two|three) of you)\b")


class Groups:
    def __init__(self, store: RecordStore, engine: TickEngine, log=None, background: bool = False):
        self.store, self.engine = store, engine
        # On the server the lines are written on a thread of their own, and the page follows along by
        # asking. A request that waited for all of them would lose every speaker after the first
        # whenever the browser let go of it: a phone switching apps, a proxy's timeout.
        self.background = background
        self._failed: dict[int, str] = {}      # group -> why the last line asked for never came
        self.log = log or (lambda line: None)
        self._lock = threading.Lock()
        self._writing: dict[int, int] = {}     # group -> the character writing now
        self._changes = 0
        self._born = int(time.time())

    # -- reading ---------------------------------------------------------
    def _people(self, group: dict) -> list[dict]:
        known = {c["id"]: c for c in self.store.list_characters()}
        return [{"id": m, "name": known[m]["name"], "status": known[m]["status"]} for m in group["members"] if m in known]

    def worlds(self) -> list[dict]:
        """The worlds two or more characters share: where a group can be made."""
        seen: dict[str, dict] = {}
        for c in self.store.list_characters():
            world = str(self.store.get_character(c["id"])["seed_card"].get("world") or "").strip()
            key = " ".join(world.lower().split())
            if key:
                seen.setdefault(key, {"world": world, "members": []})["members"].append({"id": c["id"], "name": c["name"]})
        kept = self.store.setting(written.SETTING) or {}
        return [{**w, "places": [p["name"] for p in kept.get(key, {}).get("places", [])]}
                for key, w in seen.items() if len(w["members"]) >= 2]

    def listing(self) -> list[dict]:
        out = []
        for g in self.store.groups():
            lines = self.store.group_lines(g["id"], 1)
            out.append({"id": g["id"], "name": g["name"], "place": g["place"], "members": self._people(g),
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
        lines = self.store.group_lines(gid)
        writing = self._writing.get(gid)
        now = f"{self._born}.{self._changes}.{lines[-1]['id'] if lines else 0}"
        out: dict = {"rev": now, "writing": writing}
        failed = failed or self._failed.get(gid)
        if failed:
            out["failed"] = failed
        if rev == now:
            return {**out, "same": True}
        spoken = [l for l in lines if l["who"] != "note"]
        out.update(id=gid, name=group["name"], place=group["place"], members=self._people(group),
                   lines=[{"id": l["id"], "who": l["who"], "speaker": l["speaker_id"], "name": l["name"],
                           "text": l["text"], "ts": l["ts"]} for l in lines],
                   earlier=self.store.group_line_count(gid) - len(lines),
                   can={"again": bool(spoken and spoken[-1]["who"] == "self"
                                      and spoken[-1]["speaker_id"] in group["members"])})
        return out

    # -- making and removing ---------------------------------------------
    def create(self, members: list[int], name: str = "", place: str = "") -> dict:
        members = list(dict.fromkeys(members))
        if not 2 <= len(members) <= MOST:
            raise ValueError(f"a group has two to {MOST} characters")
        known = {c["id"]: c["name"] for c in self.store.list_characters()}
        if any(m not in known for m in members):
            raise ValueError("no such character")
        same = {n["id"] for n in self.store.neighbours(members[0])}
        if any(m not in same for m in members[1:]):
            raise ValueError("they are not all in the same world: a group is for characters whose cards name the same world")
        name = " ".join(name.split())[:80] or " and ".join([", ".join(known[m] for m in members[:-1]), known[members[-1]]])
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

    def _run(self, gid: int, speakers: list[int], replace: dict | None = None) -> dict:
        """Have these characters speak, one after another, after `_begin`. `replace` is a line being
        written again. On the server this returns at once and the lines arrive as they are written."""
        with self._lock:
            self._writing[gid] = speakers[0]
            self._changes += 1
        if self.background:
            threading.Thread(target=self._speak, args=(gid, speakers, replace), daemon=True).start()
        else:
            self._speak(gid, speakers, replace)
        return self.view(gid)

    def _speak(self, gid: int, speakers: list[int], replace: dict | None) -> None:
        failed = None
        try:
            names = {c["id"]: c["name"] for c in self.store.list_characters()}
            for cid in speakers:
                with self._lock:
                    self._writing[gid] = cid
                    self._changes += 1
                result = self.engine.group_say(cid, gid, skip=replace["id"] if replace else None)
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

    def again(self, gid: int) -> dict:
        """Have the last line written again by whoever said it."""
        group = self._need(gid)
        spoken = [l for l in self.store.group_lines(gid) if l["who"] != "note"]
        if not spoken or spoken[-1]["who"] != "self" or spoken[-1]["speaker_id"] not in group["members"]:
            raise ValueError("only the last line, if one of them said it, can be written again")
        self._begin(gid)
        return self._run(gid, [spoken[-1]["speaker_id"]], replace=spoken[-1])

    def reword(self, gid: int, line_id: int, text: str) -> dict:
        """The user rewrites one of the characters' lines. Nothing is asked of the model."""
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
        self.store.update_group_line(line_id, text)
        self._touch()
        return self.view(gid)
