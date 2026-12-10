"""The chat page's side of a conversation: PACh keeps the transcript, so it knows what each request is.

A chat client such as SillyTavern owns its transcript and sends the whole of it every time; whether a
request is a new message, a swipe or an edit has to be guessed from the record. Here the transcript
is a table of ours (`lines`), and the page says which it is.
"""

from __future__ import annotations

import re
import threading
import time
from datetime import timedelta

from .clock import iso, parse
from .engine import TickEngine
from .store import RecordStore

MAX_TEXT = 8_000          # characters in one message from the page
HISTORY = 80              # spoken lines handed to the engine; it keeps what fits and is current
CARRIED = 6               # lines of an earlier conversation, held elsewhere, that a new transcript opens with
_COMMAND = re.compile(r"\s*![a-z]+\b", re.I)


class Busy(Exception):
    """She is already writing a reply to this user."""


class Talk:
    def __init__(self, store: RecordStore, engine: TickEngine, log=None):
        self.store, self.engine = store, engine
        self.log = log or (lambda line: None)      # the server's console
        self._lock = threading.Lock()
        self._writing: set[int] = set()
        self._changes = 0
        self._born = int(time.time())      # so a page open across a restart asks for everything again

    # -- reading ---------------------------------------------------------
    def _touch(self) -> None:
        with self._lock:
            self._changes += 1

    def _sync(self, cid: int) -> None:
        """Bring the transcript up to date with what happened away from the page: her greeting, the
        first time, and any message she started on her own."""
        with self._lock:
            char = self.store.get_character(cid)
            opened = self.store.chat_opened(cid)
            if not opened:
                first = self.store.line_count(cid) == 0
                opened = iso(self.store.clock.now())
                self.store.add_line(cid, "open", "", ts=opened)
            else:
                first = False
            # What she wrote on her own counts from a day before the page was first opened: what was
            # waiting then, and everything since. Older ones stay on the feed.
            day_ago = iso(parse(opened) - timedelta(days=1))
            if first:
                greeting = (char["seed_card"].get("first_mes") or "").strip()
                before = self.store.events_of_types(cid, ("chat",), CARRIED)
                # A greeting is how a card opens a first meeting. Someone she already knows is not met
                # again: the page opens with the end of what was last said, wherever it was said, along
                # with anything she has written on her own in the last day, in the order it happened.
                if greeting and not before:
                    self.store.add_line(cid, "self", greeting)
                    self._changes += 1
                opening = []
                for e in before:
                    who = "user" if e["provenance"] == "user" else "self"
                    name = char["config"].user_name if who == "user" else char["name"]
                    text = e["text"][len(name) + 2:] if e["text"].startswith(name + ": ") else e["text"]
                    if text.strip():
                        opening.append((e["ts"], 0, who, text, None))
                shown = {" ".join(o[3].split()) for o in opening}
                opening += [(m["ts"], 1, "self", m["text"], m["id"]) for m in self.store.started_not_shown(cid, day_ago)
                            if " ".join(m["text"].split()) not in shown]
                for ts, _, who, text, message_id in sorted(opening, key=lambda o: o[:2]):
                    self.store.add_line(cid, who, text, message_id=message_id, ts=ts)
                    self._changes += 1
            for m in self.store.started_not_shown(cid, day_ago):
                self.store.add_line(cid, "self", m["text"], message_id=m["id"], ts=m["ts"])
                self._changes += 1

    def view(self, cid: int, rev: str | None = None, failed: str | None = None) -> dict:
        """What the page shows. Given the `rev` it already has, the answer is short when nothing changed."""
        self._sync(cid)
        lines = self.store.lines(cid)
        now = f"{self._born}.{self._changes}.{lines[-1]['id'] if lines else 0}"
        out: dict = {"rev": now, "writing": cid in self._writing}
        if failed:
            out["failed"] = failed
        if rev == now and not failed:
            return {**out, "same": True}
        total = self.store.line_count(cid)
        spoken = [l for l in lines if l["who"] != "note"]
        last = spoken[-1] if spoken else None
        out["lines"] = [{"id": l["id"], "who": l["who"], "text": l["text"], "ts": l["ts"],
                         "started": l["message_id"] is not None} for l in lines]
        out["earlier"] = total - len(lines)
        # What can be done to the end of the conversation, so the page does not have to work it out.
        out["can"] = {
            "again": bool(last and not self._is_command(last)
                          and (last["who"] == "user" or (last["message_id"] is None and len(spoken) > 1
                                                         and spoken[-2]["who"] == "user"))),
            "edit": bool(self._last_said(spoken)),
        }
        return out

    @staticmethod
    def _is_command(line: dict) -> bool:
        return line["who"] == "user" and bool(_COMMAND.match(line["text"]))

    def _last_said(self, spoken: list[dict]) -> dict | None:
        """The user's last message, if it can still be changed: nothing after it but her reply to it."""
        if spoken and spoken[-1]["who"] == "user":
            mine = spoken[-1]
        elif len(spoken) > 1 and spoken[-2]["who"] == "user" and spoken[-1]["message_id"] is None:
            mine = spoken[-2]
        else:
            return None
        return None if self._is_command(mine) else mine

    def _history(self, cid: int, upto: int) -> list[dict]:
        """The conversation as the engine takes it, ending with the line `upto`."""
        said = [l for l in self.store.lines(cid) if l["who"] != "note" and l["id"] <= upto and not self._is_command(l)]
        return [{"role": "user" if l["who"] == "user" else "assistant", "content": l["text"]} for l in said[-HISTORY:]]

    # -- writing ---------------------------------------------------------
    def _begin(self, cid: int) -> None:
        """One reply at a time for each character. Taken before anything is changed."""
        with self._lock:
            if cid in self._writing:
                raise Busy()
            self._writing.add(cid)
            self._changes += 1

    def _reply(self, cid: int, mine: dict, hers: dict | None, replace: bool) -> dict:
        """Have her answer the line `mine`, after `_begin`. Her answer goes into `hers` if there is one,
        else in a new line."""
        failed = None
        try:
            result = self.engine.chat(cid, self._history(cid, mine["id"]), replace=replace)
            name = self.store.get_character(cid)["name"]
            if result.outcome == "out_of_budget":
                self.store.add_line(cid, "note", f"{name} has used today's chat budget and will be back after "
                                                 "the daily reset. Your message is kept.")
            elif result.outcome != "replied":
                failed = result.error or "no reply came"
                self.log(f"chat       {name}: FAILED: {failed}")
            elif not (result.reply or "").strip():
                failed = "the reply came back empty"
            elif hers:
                self.store.update_line(hers["id"], result.reply)
            else:
                self.store.add_line(cid, "self", result.reply)
            if not failed and result.outcome == "replied":
                self.log(f"chat       {name}: {result.reply[:90]!r}  ({result.tokens} tok)")
        finally:
            with self._lock:
                self._writing.discard(cid)
                self._changes += 1
        return self.view(cid, failed=failed)

    def send(self, cid: int, text: str) -> dict:
        """The user says something new. A line starting with ! is a command and is answered by PACh."""
        text = text.strip()
        if not text:
            raise ValueError("say something first")
        if len(text) > MAX_TEXT:
            raise ValueError(f"that is over {MAX_TEXT:,} characters")
        self._sync(cid)       # a message she started just now comes before the answer to it
        if _COMMAND.match(text):
            answer = self.engine.chat(cid, text).reply or ""
            self.store.add_line(cid, "user", text)
            self.store.add_line(cid, "note", re.sub(r"^\(PACh:\s*|\)$", "", answer.strip()))
            self._touch()
            return self.view(cid)
        self._begin(cid)
        return self._reply(cid, {"id": self.store.add_line(cid, "user", text)}, None, replace=False)

    def again(self, cid: int) -> dict:
        """Have her write her last reply again, or write the one that never came."""
        spoken = [l for l in self.store.lines(cid) if l["who"] != "note"]
        if not spoken or self._is_command(spoken[-1]):
            raise ValueError("there is nothing to write again")
        if spoken[-1]["who"] == "user":
            self._begin(cid)
            return self._reply(cid, spoken[-1], None, replace=True)
        if spoken[-1]["message_id"] is not None or len(spoken) < 2 or spoken[-2]["who"] != "user":
            raise ValueError("only a reply to something you said can be written again")
        self._begin(cid)
        return self._reply(cid, spoken[-2], spoken[-1], replace=True)

    def edit(self, cid: int, text: str) -> dict:
        """The user changes their last message; her reply to it is written again."""
        text = text.strip()
        if not text or len(text) > MAX_TEXT or _COMMAND.match(text):
            raise ValueError("give the new wording of your message" if not text or _COMMAND.match(text)
                             else f"that is over {MAX_TEXT:,} characters")
        spoken = [l for l in self.store.lines(cid) if l["who"] != "note"]
        mine = self._last_said(spoken)
        if not mine:
            raise ValueError("only your last message can be changed")
        self._begin(cid)
        self.store.update_line(mine["id"], text)
        hers = spoken[-1] if spoken[-1]["who"] == "self" else None
        return self._reply(cid, mine, hers, replace=True)
