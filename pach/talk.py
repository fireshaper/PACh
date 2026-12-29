"""The chat page's side of a conversation: PACh keeps the transcript, so it knows what each request is.

A chat client such as SillyTavern owns its transcript and sends the whole of it every time; whether a
request is a new message, a swipe or an edit has to be guessed from the record. Here the transcript
is a table of ours (`lines`), and the page says which it is.
"""

from __future__ import annotations

import random
import re
import shutil
import threading
import time
from datetime import timedelta
from pathlib import Path

from .cards import card_block
from .clock import iso, parse
from .engine import TickEngine, rewrite_note
from .models import ModelError
from . import voice as voices
from .pictures import ASKED, LOOKS_SYSTEM, NEGATIVE, PROMPT_SYSTEM, SENT, PictureError, kind_of, one_line, read_prompt
from .store import RecordStore

MAX_TEXT = 8_000          # characters in one message from the page
MAX_PROMPT = 2_000        # characters in a picture's prompt written by the user
HISTORY = 80              # spoken lines handed to the engine; it keeps what fits and is current
CARRIED = 6               # lines of an earlier conversation, held elsewhere, that a new transcript opens with
_COMMAND = re.compile(r"\s*![a-z]+\b", re.I)
_VOICE = re.compile(r"\s*!(?:voice|say|speak)\b\s*$", re.I)                    # her last line, said aloud
_PICTURE = re.compile(r"\s*!(?:picture|pic|photo)\b\s*(.*)", re.I | re.S)     # a picture, asked for outright


class Busy(Exception):
    """She is already writing a reply to this user."""


class Unlinked(Exception):
    """A picture was asked for again, and no image server is linked any more."""


class Talk:
    def __init__(self, store: RecordStore, engine: TickEngine, log=None, painter=None, folder=None,
                 style: str = "", negative: str | None = None, chance: float = 0.25):
        self.store, self.engine = store, engine
        self.log = log or (lambda line: None)      # the server's console
        self._lock = threading.Lock()
        self._writing: set[int] = set()
        self._changes = 0
        self._born = int(time.time())      # so a page open across a restart asks for everything again
        # Pictures: `painter` is the image server (anything with make(prompt, negative) -> (bytes, ext)),
        # `folder` where the files are kept. Without both there are none.
        self.folder = Path(folder) if folder else None
        self.rng = random.Random()
        self._easel = threading.Lock()             # one picture at a time: the image server has one GPU
        self._spawn = lambda work: threading.Thread(target=work, daemon=True).start()
        self.configure(painter, style, negative, chance)
        # Voice notes: `speaker` is the voice server (anything with say(text, voice) -> (bytes, ext)).
        # The files are kept beside the pictures folder, in one called voice.
        self.voice_folder = self.folder.parent / "voice" if self.folder else None
        self._mouth = threading.Lock()             # one voice note at a time
        self.configure_voice()
        if self.folder:
            store.fail_unfinished_pictures("PACh was restarted while it was being made")
            store.fail_unfinished_voices("PACh was restarted while it was being made")

    def configure(self, painter=None, style: str = "", negative: str | None = None, chance: float = 0.25) -> None:
        """Set how pictures are made. Also called while running, when the Settings page is saved:
        pictures already made stay, and the next one is drawn the new way."""
        self.painter = painter if self.folder else None
        self.style = style.strip()                 # put in front of every prompt: the look of the pictures
        self.negative = NEGATIVE if negative is None else negative
        self.chance = chance                       # that a message she starts on her own comes with one
        self.engine.pictures = bool(self.painter)
        self._touch()

    def configure_voice(self, speaker=None, chance: float = 0.15) -> None:
        """Set how voice notes are made. Also called while running, when the Settings page is saved."""
        self.speaker = speaker if self.voice_folder else None
        self.voice_chance = chance                 # that a message she starts on her own is a voice note
        self.engine.voice = bool(self.speaker)
        self._touch()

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
                    if who == "user" and char["was_called"] and e["text"].startswith(char["was_called"] + ": "):
                        name = char["was_called"]        # said before they went by another name in her world
                    text = e["text"][len(name) + 2:] if e["text"].startswith(name + ": ") else e["text"]
                    if text.strip():
                        opening.append((e["ts"], 0, who, text, None))
                shown = {" ".join(o[3].split()) for o in opening}
                opening += [(m["ts"], 1, "self", m["text"], m["id"]) for m in self.store.started_not_shown(cid, day_ago)
                            if " ".join(m["text"].split()) not in shown]
                for ts, _, who, text, message_id in sorted(opening, key=lambda o: o[:2]):
                    self.store.add_line(cid, who, text, message_id=message_id, ts=ts)
                    self._changes += 1
            fresh = []
            for m in self.store.started_not_shown(cid, day_ago):
                fresh.append((self.store.add_line(cid, "self", m["text"], message_id=m["id"], ts=m["ts"]), m["text"]))
                self._changes += 1
        # Something she wrote on her own may come with a picture: when she says she is sending one,
        # and now and then when she does not.
        for line_id, text in fresh:
            if self.painter and (SENT.search(text) or self.rng.random() < self.chance):
                self._picture(cid, line_id)
            if self.speaker and (voices.SENT.search(text) or self.rng.random() < self.voice_chance):
                self._voice(cid, line_id)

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
        pictures = self.store.line_pictures(cid) if self.folder else {}     # those made stay, linked or not
        said = self.store.line_voices(cid) if self.voice_folder else {}
        out["lines"] = [{"id": l["id"], "who": l["who"], "text": l["text"], "ts": l["ts"],
                         "started": l["message_id"] is not None,
                         **({"picture": {k: pictures[l["id"]][k] for k in ("id", "status", "error", "prompt")}}
                            if l["id"] in pictures else {}),
                         **({"voice": {k: said[l["id"]][k] for k in ("id", "status", "error")}}
                            if l["id"] in said else {})} for l in lines]
        out["earlier"] = total - len(lines)
        # How far the user had read before this: the page marks where what is new begins.
        out["seen"] = (self.store.seen(cid) or {}).get("line")
        # What can be done to the end of the conversation, so the page does not have to work it out.
        out["can"] = {
            "voice": bool(self.speaker),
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

    def _reply(self, cid: int, mine: dict, hers: dict | None, replace: bool, note: str = "") -> dict:
        """Have her answer the line `mine`, after `_begin`. Her answer goes into `hers` if there is one,
        else in a new line. `note` is what the user wants the answer to keep to."""
        failed = None
        try:
            result = self.engine.chat(cid, self._history(cid, mine["id"]), replace=replace, note=note)
            name = self.store.get_character(cid)["name"]
            if result.outcome == "out_of_budget":
                self.store.add_line(cid, "note", f"{name} has used today's chat budget and will be back after "
                                                 "the daily reset. Your message is kept.")
            elif result.outcome != "replied":
                failed = result.error or "no reply came"
                self.log(f"chat       {name}: FAILED: {failed}")
            elif not (result.reply or "").strip():
                failed = "the reply came back empty"
            else:
                if hers:
                    self.store.update_line(hers["id"], result.reply)
                    self._drop(cid, line_id=hers["id"])        # the picture went with the reply that is gone
                    self._hush(cid, hers["id"])
                at = hers["id"] if hers else self.store.add_line(cid, "self", result.reply)
                heard = (self.store.line(cid, mine["id"]) or {}).get("text") or ""
                if self.speaker and (voices.ASKED.search(heard) or voices.SENT.search(result.reply)):
                    self._voice(cid, at, forced=bool(voices.ASKED.search(heard)))
                asked = ASKED.search(heard)
                cap = self.store.get_character(cid)["config"].daily_picture_cap
                if (self.painter and (asked or SENT.search(result.reply)) and not self._picture(cid, at) and asked
                        and cap is not None):
                    self.store.add_line(cid, "note", f"No picture: {name} has sent today's {cap}. The limit is under "
                                                     "Daily limits on the Settings tab, and !picture always draws one.")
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
        wanted = _PICTURE.match(text)
        if wanted:
            what = " ".join(wanted.group(1).split())
            self.store.add_line(cid, "user", text)
            if not self.painter:
                self.store.add_line(cid, "note", "No image server is linked. Give its address on the "
                                                 "dashboard's Settings page (or PACH_IMAGE_URL in the .env file).")
            else:
                at = self.store.add_line(cid, "note", f"A picture: {what}" if what else "A picture of this moment.")
                self._picture(cid, at, what or None, forced=True)
            self._touch()
            return self.view(cid)
        if _VOICE.match(text):
            hers = [l for l in self.store.lines(cid) if l["who"] == "self"]
            self.store.add_line(cid, "user", text)
            try:
                if not hers:
                    raise ValueError("there is nothing of theirs to say aloud yet")
                self.speak(cid, hers[-1]["id"])
            except Unlinked:
                self.store.add_line(cid, "note", "No voice server is linked. Give its address on the "
                                                 "dashboard's Settings page, under Voice.")
            except (ValueError, Busy) as e:
                self.store.add_line(cid, "note", "That is being said already." if isinstance(e, Busy)
                                    else str(e)[0].upper() + str(e)[1:] + ".")
            self._touch()
            return self.view(cid)
        if _COMMAND.match(text):
            answer = self.engine.chat(cid, text).reply or ""
            self.store.add_line(cid, "user", text)
            self.store.add_line(cid, "note", re.sub(r"^\(PACh:\s*|\)$", "", answer.strip()))
            self._touch()
            return self.view(cid)
        self._begin(cid)
        return self._reply(cid, {"id": self.store.add_line(cid, "user", text)}, None, replace=False)

    def again(self, cid: int, note: str = "", keep: bool = False) -> dict:
        """Have her write her last reply again, or write the one that never came. A `note` ("Teo has a
        son") is what the new one is to keep to: it is not said in the conversation, and is gone
        afterwards unless `keep` has her remember it."""
        note = rewrite_note(note)
        spoken = [l for l in self.store.lines(cid) if l["who"] != "note"]
        if not spoken or self._is_command(spoken[-1]):
            raise ValueError("there is nothing to write again")
        if spoken[-1]["who"] == "user":
            mine, hers = spoken[-1], None
        elif spoken[-1]["message_id"] is not None or len(spoken) < 2 or spoken[-2]["who"] != "user":
            raise ValueError("only a reply to something you said can be written again")
        else:
            mine, hers = spoken[-2:]
        self._begin(cid)
        if note and keep:
            try:
                self.engine.remember(cid, note)
            except ValueError:
                with self._lock:
                    self._writing.discard(cid)
                    self._changes += 1
                raise
        return self._reply(cid, mine, hers, replace=True, note=note)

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

    def reword(self, cid: int, line_id: int, text: str) -> dict:
        """The user rewrites one of her lines. Nothing is asked of the model: the new words are simply
        what she said, here and in everything she is shown of the conversation afterwards."""
        text = text.strip()
        if not text or len(text) > MAX_TEXT:
            raise ValueError("give the new wording" if not text else f"that is over {MAX_TEXT:,} characters")
        line = self.store.line(cid, line_id)
        if not line or line["who"] != "self":
            raise ValueError(f"only a line of {self.store.get_character(cid)['name']}'s can be changed this way")
        with self._lock:
            if cid in self._writing:
                raise Busy()
        if text != line["text"]:
            self._hush(cid, line_id)                # it said the old words
            self.store.reword_line(line_id, text)
            self.engine.reword(cid, line["text"], text, line["message_id"])
            self._touch()
        return self.view(cid)

    def remove(self, cid: int, line_id: int) -> dict:
        """The user deletes a message she started on her own. It goes from the conversation, from
        what she is shown of it afterwards, and from her record of having sent it."""
        line = self.store.line(cid, line_id)
        if not line or line["who"] != "self" or line["message_id"] is None:
            raise ValueError(f"only a message {self.store.get_character(cid)['name']} started can be deleted")
        with self._lock:
            if cid in self._writing:
                raise Busy()
        self._drop(cid, line_id=line_id)
        self._hush(cid, line_id)
        self.store.withdraw_message(cid, line["message_id"])
        self.store.drop_line(cid, line_id)
        self._touch()
        return self.view(cid)

    # -- pictures --------------------------------------------------------
    def _picture(self, cid: int, line_id: int, asked: str | None = None, forced: bool = False,
                 prompt: str | None = None) -> bool:
        """Start a picture to go with a line. False if there is no image server, or she has sent
        today's share and nobody insisted."""
        if not self.painter:
            return False
        cap = self.store.get_character(cid)["config"].daily_picture_cap
        if not forced and cap is not None and self.store.pictures_today(cid) >= cap:
            return False
        pid = self.store.add_picture(cid, line_id, prompt or "")
        self._touch()
        self._spawn(lambda: self._paint(cid, pid, line_id, asked, prompt))
        return True

    def _paint(self, cid: int, pid: int, line_id: int, asked: str | None, prompt: str | None) -> None:
        """Write the prompt, have the image server draw it, keep the file. Runs on its own thread:
        her reply is on the page long before the picture is."""
        try:
            with self._easel:
                name = self.store.get_character(cid)["name"]
                if not prompt:
                    prompt = self._describe(cid, line_id, asked)
                    self.store.set_picture(pid, "making", prompt=prompt)
                raw, _ = self.painter.make(prompt, self.negative)
                ext = kind_of(raw)[0]
                folder = self.folder / str(cid)
                folder.mkdir(parents=True, exist_ok=True)
                (folder / f"{pid}.{ext}").write_bytes(raw)
                self.store.set_picture(pid, "done", file=f"{pid}.{ext}")
                if not self.store.picture(cid, pid):          # the line it went with was rewritten meanwhile
                    (folder / f"{pid}.{ext}").unlink(missing_ok=True)
                self.log(f"picture    {name}: {prompt[:110]!r}")
        except (PictureError, ModelError, OSError) as e:
            self.store.set_picture(pid, "failed", error=str(e)[:300])
            self.log(f"picture    FAILED: {e}")
        except KeyError:
            pass                                              # the character was removed meanwhile
        finally:
            self._touch()

    def _looks(self, char: dict) -> str:
        """How she looks, in an image generator's words. Taken from the card; worked out from the
        description once, and kept on the card, if the card does not say."""
        looks = (char["seed_card"].get("looks") or "").strip()
        if looks:
            return looks
        reply = self.engine.main.complete("looks", LOOKS_SYSTEM,
                                          f"The description of {char['name']}:\n{card_block(char['seed_card'])[:3000]}")
        self.store.charge(char["id"], "chat", reply.tokens, "looks")
        looks = self._unnamed(one_line(reply.text, 300), char)
        if looks:
            self.store.change_card(char["id"], {"looks": looks}, "worked out from the description, for pictures")
        return looks

    @staticmethod
    def _unnamed(text: str, char: dict) -> str:
        """Without her name or the user's: to an image server a name is a stray word, or a real person."""
        for name in (char["name"], char["config"].user_name, char.get("was_called")):
            if name and name.lower() != "the user":
                text = re.sub(rf"\b{re.escape(name)}(?:'s)?\b", "", text, flags=re.I)
        return re.sub(r"\s*,(?:\s*,)+", ",", " ".join(text.split())).strip(" ,")

    def _describe(self, cid: int, line_id: int, asked: str | None) -> str:
        """The prompt for the picture that goes with a line: the look of the pictures, the tags her
        card adds to every picture, how she looks if she is in it, and what the moment shows."""
        char = self.store.get_character(cid)
        name, user = char["name"], char["config"].user_name
        looks = self._looks(char)
        said = [l for l in self.store.lines(cid) if l["who"] in ("user", "self") and l["id"] <= line_id
                and not self._is_command(l)][-5:]
        with_it = self.store.line(cid, line_id) or {}
        doing = self.engine.usual_part(cid)
        ask = [f"How {name} looks: {looks or '(not known)'}"]
        if doing:
            ask.append(f"What {name} is usually doing at this hour: {doing['doing']}")
        if said:
            ask.append("The conversation, newest last:\n" + "\n".join(
                f"{user if l['who'] == 'user' else name}: {l['text'][:500]}" for l in said))
        if asked:
            ask.append(f"{user} has asked for a picture of: {asked[:300]}")
        elif with_it.get("who") == "self":
            ask.append(f"The picture goes with {name}'s last message above: what {name} is sending or showing "
                       f"{user}, or failing that the moment {name} is in.")
        else:
            ask.append(f"The picture is of the moment {name} is in now.")
        reply = self.engine.main.complete("picture", PROMPT_SYSTEM.format(name=name), "\n\n".join(ask))
        self.store.charge(cid, "chat", reply.tokens, "picture")
        with_her, scene = read_prompt(reply.text)
        scene = self._unnamed(scene or one_line(asked or with_it.get("text") or "", 200).replace("*", ""), char)
        tags = " ".join((char["seed_card"].get("picture_tags") or "").split())     # as typed: names and all
        return ", ".join(p.strip(" ,") for p in (self.style, tags, looks if with_her else "", scene) if p.strip(" ,"))

    def _drop(self, cid: int, line_id: int | None = None, pid: int | None = None) -> None:
        for p in self.store.drop_pictures(cid, line_id, pid):
            if p["file"] and self.folder:
                (self.folder / str(cid) / p["file"]).unlink(missing_ok=True)

    def repaint(self, cid: int, pid: int, prompt: str | None = None) -> dict:
        """Draw a picture again: the same words, a different picture. Also how one that failed is retried.
        Given a prompt, that is drawn instead, word for word: the user has rewritten it, and nothing
        (the style, her tags, how she looks) is added to what they wrote."""
        if prompt is not None:
            prompt = " ".join(prompt.split())
            if not prompt or len(prompt) > MAX_PROMPT:
                raise ValueError("give the prompt to draw" if not prompt
                                 else f"that prompt is over {MAX_PROMPT:,} characters")
        old = self.store.picture(cid, pid)
        if not old:
            raise ValueError("there is no such picture")
        if not self.painter:
            raise Unlinked()
        if old["status"] == "making":
            raise Busy()
        self._drop(cid, pid=pid)
        self._picture(cid, old["line_id"], forced=True, prompt=prompt or old["prompt"] or None)
        return self.view(cid)

    def picture_file(self, cid: int, pid: int) -> tuple[bytes, str] | None:
        """A finished picture: (its bytes, its content type)."""
        p = self.store.picture(cid, pid)
        if not p or p["status"] != "done" or not p["file"] or not self.folder:
            return None
        try:
            raw = (self.folder / str(cid) / p["file"]).read_bytes()
            return raw, kind_of(raw)[1]
        except (OSError, PictureError):
            return None

    # -- voice notes -----------------------------------------------------
    def _voice(self, cid: int, line_id: int, forced: bool = False) -> bool:
        """Start a voice note that says a line of hers aloud. False if there is no voice server, the
        line has nothing in it to say, or she has sent today's share and nobody insisted."""
        line = self.store.line(cid, line_id)
        words = voices.spoken(line["text"]) if line and line["who"] == "self" else ""
        if not self.speaker or not words:
            return False
        cap = self.store.get_character(cid)["config"].daily_voice_cap
        if not forced and cap is not None and self.store.voices_today(cid) >= cap:
            return False
        self._hush(cid, line_id)
        vid = self.store.add_voice(cid, line_id)
        self._touch()
        self._spawn(lambda: self._say(cid, vid, words))
        return True

    def _say(self, cid: int, vid: int, words: str) -> None:
        """Have the voice server say the words, and keep the file. Runs on its own thread."""
        try:
            with self._mouth:
                char = self.store.get_character(cid)
                raw, ext = self.speaker.say(words, char["seed_card"].get("voice") or None)
                folder = self.voice_folder / str(cid)
                folder.mkdir(parents=True, exist_ok=True)
                (folder / f"{vid}.{ext}").write_bytes(raw)
                self.store.set_voice(vid, "done", file=f"{vid}.{ext}")
                if not self.store.voice(cid, vid):            # the line it said was rewritten meanwhile
                    (folder / f"{vid}.{ext}").unlink(missing_ok=True)
                self.log(f"voice      {char['name']}: {words[:90]!r}")
        except (voices.VoiceError, OSError) as e:
            self.store.set_voice(vid, "failed", error=str(e)[:300])
            self.log(f"voice      FAILED: {e}")
        except KeyError:
            pass                                              # the character was removed meanwhile
        finally:
            self._touch()

    def _hush(self, cid: int, line_id: int) -> None:
        """Take away a line's voice note: the line was written again, or is about to be said afresh."""
        for v in self.store.drop_voices(cid, line_id):
            if v["file"] and self.voice_folder:
                (self.voice_folder / str(cid) / v["file"]).unlink(missing_ok=True)

    def speak(self, cid: int, line_id: int) -> dict:
        """The user asks to hear one of her lines: it is said aloud, whatever she has sent today.
        Also how a voice note that failed is tried again."""
        line = self.store.line(cid, line_id)
        if not line or line["who"] != "self":
            raise ValueError(f"only a line of {self.store.get_character(cid)['name']}'s can be said aloud")
        if not self.speaker:
            raise Unlinked()
        if (self.store.line_voices(cid).get(line_id) or {}).get("status") == "making":
            raise Busy()
        if not self._voice(cid, line_id, forced=True):
            raise ValueError("there are no spoken words in that line to say aloud")
        return self.view(cid)

    def sample(self, text: str, voice: str, speaker=None) -> tuple[bytes, str]:
        """A few words in a voice or a mix of voices, to hear before choosing it: (the sound, its
        content type). Nothing is kept."""
        words = voices.spoken(text)[:400]
        if not words:
            raise ValueError("give a few words to say")
        speaker = speaker or self.speaker       # one given is the Settings page trying what is not saved yet
        if not speaker:
            raise Unlinked()
        with self._mouth:
            raw, _ = speaker.say(words, voices.check_voice(voice) or None)
        return raw, voices.kind_of(raw)[1]

    def voice_file(self, cid: int, vid: int) -> tuple[bytes, str] | None:
        """A finished voice note: (its bytes, its content type)."""
        v = self.store.voice(cid, vid)
        if not v or v["status"] != "done" or not v["file"] or not self.voice_folder:
            return None
        try:
            raw = (self.voice_folder / str(cid) / v["file"]).read_bytes()
            return raw, voices.kind_of(raw)[1]
        except (OSError, voices.VoiceError):
            return None

    def forget(self, cid: int) -> None:
        """A character was removed: their pictures and voice notes go with them."""
        if self.folder:
            shutil.rmtree(self.folder / str(cid), ignore_errors=True)
            shutil.rmtree(self.voice_folder / str(cid), ignore_errors=True)
