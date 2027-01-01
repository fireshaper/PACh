"""Run PACh as a service: an OpenAI-compatible chat endpoint plus the background scheduler.

    python -m pach.serve --card path/to/card.json --base-url http://localhost:5001/v1

In SillyTavern: API = Chat Completion, source = Custom (OpenAI-compatible),
endpoint = http://<this machine>:8000/v1, then pick the character as the model.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import signal
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import shutil
import tempfile

from . import __version__, backup, calendar
from .avatars import Avatars
from .cards import fill_macros, load_card, normalize
from .clock import SystemClock
from .engine import TickEngine, _local
from .models import (DemoModel, ModelError, OpenAICompatBackend, Patience, ask_model_server, background, build_models,
                     check_model_settings, model_from_start, same_server)
from .notify import NotifyError, check_notify, is_quiet, notify_from_start, publish
from . import cast as casting, habits, holidays, people as mentioned, pronouns, push, things, world as written, writer
from . import voice as voices
from .pictures import A1111, PictureError, ask_server, check_settings, from_start, to_params
from .scheduler import Scheduler
from .store import CharacterConfig, RecordStore
from .group import Groups
from .talk import Busy, Talk, Unlinked
from .tools import default_tools


def refresh_lore(store: RecordStore, cid: int, path: str) -> tuple[int, int]:
    """Replace a character's lore with what their card file holds now. Returns (entries before, after)."""
    # Fill {{user}} with the name she already knows you by, not this run's --user-name.
    char = store.get_character(cid)
    card = load_card(path, char["config"].user_name)
    if card["name"].lower() != char["name"].lower():
        raise ValueError(f"it is now a card for {card['name']}, not {char['name']}")
    return store.replace_lore(cid, card["lore"]), len(card["lore"])


GUIDE_PICTURE = Path(__file__).with_name("teo.png")      # Teo, who shows newcomers round: his picture, if PACh comes with one


def guide_picture() -> bytes | None:
    try:
        return GUIDE_PICTURE.read_bytes()
    except OSError:
        return None


def is_guide(card: dict, path: str) -> bool:
    """Whether a card is the Teo that comes with PACh, and not someone else of that name. The page knows him the same way."""
    return (Path(path).name, card["name"], (card.get("world") or "").strip().lower()) == ("teo.json", "Teo", "the tessel reach")


def paper_title(paper: dict) -> str:
    """What a morning paper is called, as the page has it: a world may have its own "The" in its name."""
    if paper.get("solo"):
        return f"News of {paper['place']}"
    return "The " + re.sub(r"(?i)^the\s+", "", paper["place"]) + " Morning Paper"


def address(store: RecordStore, cid: int, name: str) -> str:
    """Where a character is on the dashboard, after the #: their name in plain letters. One whose name
    has none, or comes out the same as another's, has their number added, as the page does it."""
    plain = lambda s: re.sub(r"[^a-z0-9]+", "-", s.lower())
    mine = plain(name)
    shared = sum(plain(c["name"]) == mine for c in store.list_characters()) > 1
    return f"{mine}~{cid}" if shared or not mine.strip("-") else mine


# What the dashboard may set a daily limit to. The token pools must leave room for a reply and
# for the slice held back for reflection; 0 messages means she never writes first. Any of them
# may also be null: no limit.
LIMIT_BOUNDS = {"daily_tokens_chat": (5_000, 1_000_000_000), "daily_tokens_auto": (5_000, 1_000_000_000),
                "daily_message_cap": (0, 50), "daily_picture_cap": (0, 200), "daily_voice_cap": (0, 200)}
EDITABLE = ("description", "personality", "scenario", "mes_example", "world", "looks",
            "picture_tags", "calendar", "voice", "habits", "pronouns")  # what the dashboard may rewrite


def _scrypt(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)


class Account:
    """Who this PACh belongs to, when no password came with the start: a name and a password chosen
    on the dashboard the first time it is opened. Kept in a file of its own beside the record, as a
    salted hash, so it is in no backup and the password itself is written down nowhere."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._known: set[bytes] = set()     # passwords already checked against the hash, by their digest
        try:
            self.held = json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            self.held = None

    @property
    def made(self) -> bool:
        return isinstance(self.held, dict)

    @property
    def locked(self) -> bool:
        return self.made and bool(self.held.get("hash"))

    def make(self, name: str, password: str | None) -> None:
        held = {"name": name}
        if password:
            salt = os.urandom(16)
            held.update(salt=salt.hex(), hash=_scrypt(password, salt).hex())
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(held), "utf-8")
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
            self.held, self._known = held, set()

    def opens(self, given: str) -> bool:
        """Whether this is the password. The slow check is made once for each thing tried; after
        that a right one is known by its digest, so a page's every request does not pay for it."""
        if not self.locked or not given:
            return False
        digest = hashlib.sha256(bytes.fromhex(self.held["salt"]) + given.encode()).digest()
        if digest in self._known:
            return True
        with self._lock:
            right = hmac.compare_digest(_scrypt(given, bytes.fromhex(self.held["salt"])), bytes.fromhex(self.held["hash"]))
            if right:
                self._known.add(digest)
        return right


class Sessions:
    """Who is signed in on the dashboard. A browser that gave the password is handed a cookie good
    for a month: when it runs out, a random part, and a seal over both made with a key only this
    PACh holds and with the password as it stands, so changing the password signs everyone out."""

    NAME, DAYS = "pach_session", 30

    def __init__(self, path: str | Path | None = None):
        self.key = os.urandom(32)       # with nowhere to keep it, sign-ins last until the restart
        if path:
            path = Path(path)
            try:
                self.key = bytes.fromhex(path.read_text("ascii").strip())
            except (OSError, ValueError):
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(self.key.hex(), "ascii")
                    os.chmod(path, 0o600)
                except OSError:
                    pass
        # A browser sends a cookie to every port of a machine. With a name of its own, signing in to one
        # PACh does not sign the browser out of another beside it.
        self.name = f"{self.NAME}_{hashlib.sha256(self.key).hexdigest()[:8]}"

    def _seal(self, body: str, secret: str) -> str:
        return hmac.new(self.key + hashlib.sha256(secret.encode()).digest(), body.encode(), hashlib.sha256).hexdigest()

    def issue(self, secret: str) -> str:
        body = f"{int(time.time()) + self.DAYS * 86400}.{os.urandom(12).hex()}"
        return f"{body}.{self._seal(body, secret)}"

    def valid(self, token: str, secret: str) -> bool:
        body, _, seal = token.rpartition(".")
        until = body.partition(".")[0]
        return bool(body and until.isdigit() and int(until) > time.time()
                    and hmac.compare_digest(seal, self._seal(body, secret)))

    def cookie(self, token: str | None) -> str:
        """The Set-Cookie line that signs a browser in, or out with no token."""
        return (f"{self.name}={token or ''}; Path=/; HttpOnly; SameSite=Strict; "
                f"Max-Age={self.DAYS * 86400 if token else 0}")


class Body:
    """The body of a request, and no more of the connection than that."""

    def __init__(self, stream, length: int):
        self.stream, self.left = stream, length

    def read(self, size: int = -1) -> bytes:
        got = self.stream.read(self.left if size is None or size < 0 else min(size, self.left)) if self.left else b""
        self.left -= len(got)
        return got

    def drain(self) -> bool:
        """Read what is left and drop it. False if the connection broke off first."""
        try:
            while self.left:
                if not self.read(1 << 20):
                    return False
            return True
        except OSError:
            return False


class Notifier:
    """Tells the user's phone when a character writes to them first, or a morning paper is out, by way
    of an ntfy server. The access token comes from the start (PACH_NTFY_TOKEN) and is only ever sent to
    the ntfy address PACh was started with, whatever the Settings page says later."""

    def __init__(self, store: RecordStore, started: dict | None = None, token: str | None = None, log=print,
                 pusher: push.Pusher | None = None):
        self.store, self.started, self.token, self.log = store, started or notify_from_start(), token or None, log
        self.pusher = pusher        # the browsers that asked to be told as well, each by its own push service

    def settings(self) -> tuple[dict, list[str]]:
        return settings_in_force(self.store, "notify", self.started, check_notify)

    def _token_for(self, url: str) -> str | None:
        return self.token if self.token and same_server(url, self.started["url"]) else None

    def send(self, title: str, text: str, where: str = "", tags: list[str] | None = None, values: dict | None = None) -> None:
        """One notification, by the settings in force or those given. Raises NotifyError if it did not go."""
        values = values or self.settings()[0]
        if not values["url"] or not values["topic"]:
            raise NotifyError("give the ntfy server's address and a topic first")
        publish(values["url"], values["topic"], title, text, self._token_for(values["url"]),
                f"{values['link']}/#{where}" if values["link"] else None, tags)

    def sweep(self, papers: list[dict] | None = None) -> int:
        """Send what is new since the last pass: messages characters started, and papers just written.
        Called on every pass of the scheduler. What could not be sent is let go, not saved up: a phone
        that was out of reach is not buried when it comes back. Returns how many went."""
        values, _ = self.settings()
        kept = self.store.setting("notified") or {}
        if is_quiet(values, _local(self.store.clock.now()).hour):
            # Nothing is sent, and nothing is let go either: what characters write in these hours is
            # told of when they are over, and so is a paper that came out in them.
            now = {"message": kept.get("message", self.store.last_message_id()), "quiet": True,
                   "papers": (kept.get("papers", []) + [{k: p.get(k) for k in ("place", "headline", "solo")}
                                                        for p in papers or []])[-5:]}
            # Numbers are given out again when the newest messages are deleted (Start over, Remove).
            now["message"] = min(now["message"], self.store.last_message_id())
            if now != kept:
                self.store.set_setting("notified", now)
            return 0
        papers = kept.get("papers", []) + list(papers or [])
        ntfy = bool(values["url"] and values["topic"])
        browsers = bool(self.pusher and self.pusher.count())
        on = ntfy or browsers
        seen = kept.get("message")
        newest = self.store.last_message_id()
        due = self.store.initiated_after(seen) if on and values["first"] and seen is not None else []
        # A character whose own Settings tab says not to: their messages wait on the chat page unannounced.
        told = {}
        due = [m for m in due if told.setdefault(
            m["character_id"], self.store.get_character(m["character_id"])["config"].notify)]
        if kept.get("quiet"):       # held since the night: what has been read on the page meanwhile is not news
            due = [m for m in due if (self.store.seen(m["character_id"]) or {}).get("at", "") < m["ts"]]
        if kept != {"message": newest}:
            self.store.set_setting("notified", {"message": newest})
        sent = 0
        notes = [(m["name"], m["text"], f"{address(self.store, m['character_id'], m['name'])}/chat", ["speech_balloon"]) for m in due]
        for p in (papers or []) if on and values["paper"] else []:
            # The page opens on the people of the world it is about; "~" is those who live in none.
            where = "~" if p.get("solo") else urllib.parse.quote(written.key(p["place"]), safe="")
            notes.append((paper_title(p), p["headline"], f"!everyone/{where}", ["newspaper"]))
        if browsers and notes:
            wrong = self.pusher.tell([{"title": title[:200], "body": text[:600], "where": where, "tag": where}
                                      for title, text, where, _ in notes],
                                     contact=values["link"] if values["link"].startswith("https://") else "")
            for why in wrong:
                self.log(f"[{time.strftime('%H:%M')}] notify     a browser was not reached: {why}")
            if not ntfy:
                sent = len(notes)
        for title, text, where, tags in notes if ntfy else []:
            try:
                self.send(title, text, where, tags, values)
                sent += 1
            except NotifyError as e:
                self.log(f"[{time.strftime('%H:%M')}] notify     not sent ({title}): {e}")
                break       # the server is not answering: the rest would fail the same way
        return sent


def settings_in_force(store: RecordStore, group: str, started: dict, check) -> tuple[dict, list[str]]:
    """A group of settings as in force: what PACh was started with, under what the Settings page
    saved. Also the names of those saved on the page."""
    try:
        saved = check(store.setting(group) or {})
    except ValueError:
        saved = {}              # written by some other version; what PACh was started with stands
    return {**started, **saved}, sorted(saved)


def keep_settings(store: RecordStore, group: str, started: dict, check, typed: dict) -> None:
    """Add what was typed on the Settings page to what is saved for a group. Only what differs from
    what PACh was started with is kept, so the rest still follows the .env file when that changes."""
    _, here = settings_in_force(store, group, started, check)
    saved = {**{k: v for k, v in (store.setting(group) or {}).items() if k in here}, **typed}
    store.set_setting(group, {k: v for k, v in saved.items() if v != started[k]} or None)


# How characters behave, as the dashboard's Settings page shows it.
BEHAVIOUR_BLANK = {"user_name": "the user", "sleep": True, "sleep_from": 0, "sleep_until": 7, "night_events": 0.02,
                   "dreams": 0.5, "arcs": True, "arc_from": 2.0, "arc_to": 4.0, "peer_messages": 3, "meetings": 1,
                   "wake_minutes": 30, "moods": True, "rhythm": True, "visits": True, "paper": True,
                   "holidays": True, "south": False, "own_days": ""}
_BEHAVIOUR_NUMBERS = {"sleep_from": (int, 0, 23), "sleep_until": (int, 0, 23), "night_events": (float, 0, 1), "dreams": (float, 0, 1),
                      "arc_from": (float, 0.5, 60), "arc_to": (float, 0.5, 60), "peer_messages": (int, 0, 50),
                      "meetings": (int, 0, 5), "wake_minutes": (int, 10, 240)}


def behaviour_from_start(sleep: str = "0-7", night_events: float = 0.02, arc_days: str = "2-4", peer_messages: int = 3,
                         moods: bool = True, rhythm: bool = True, visits: bool = True,
                         user_name: str = "the user", meetings: int = 1) -> dict:
    """The behaviour settings PACh was started with (its flags, the .env file), in the page's shape."""
    out = dict(BEHAVIOUR_BLANK, night_events=night_events, peer_messages=max(peer_messages, 0), moods=moods,
               meetings=min(max(meetings, 0), 5),
               rhythm=rhythm, visits=visits, user_name=user_name or "the user")
    if sleep == "off":
        out["sleep"] = False
    else:
        out["sleep_from"], out["sleep_until"] = (int(h) % 24 for h in sleep.split("-")[:2])
    if arc_days == "off":
        out["arcs"] = False
    else:
        out["arc_from"], out["arc_to"] = (float(d) for d in arc_days.split("-")[:2])
    return out


def behaviour_of(engine: TickEngine, user_name: str = "the user") -> dict:
    """The same, read off an engine as it is running."""
    out = dict(BEHAVIOUR_BLANK, sleep=bool(engine.sleep_hours), arcs=bool(engine.arc_days),
               night_events=engine.night_event_chance, peer_messages=engine.peer_cap, moods=engine.moods,
               meetings=engine.meet_cap, dreams=engine.dream_chance,
               rhythm=engine.rhythm, visits=engine.visits, user_name=user_name, paper=engine.paper,
               holidays=engine.holidays, south=engine.south)
    if engine.beat_minutes is not None:
        out["wake_minutes"] = engine.beat_minutes
    if engine.sleep_hours:
        out["sleep_from"], out["sleep_until"] = engine.sleep_hours
    if engine.arc_days:
        out["arc_from"], out["arc_to"] = (float(d) for d in engine.arc_days)
    return out


def check_behaviour(given: dict) -> dict:
    """Behaviour settings as typed on the page, made tidy. ValueError says what is wrong with them."""
    if not isinstance(given, dict):
        raise ValueError("send the settings as a JSON object")
    names = {"sleep_from": "asleep from", "sleep_until": "awake at", "night_events": "the chance of being woken", "dreams": "the chance of a dream",
             "arc_from": "days between steps, at the soonest", "arc_to": "days between steps, at the latest",
             "peer_messages": "messages to each other", "meetings": "meetings in person",
             "wake_minutes": "minutes between looks"}
    out = {}
    for key, value in given.items():
        if key not in BEHAVIOUR_BLANK:
            raise ValueError(f"there is no behaviour setting called {key}")
        if key in _BEHAVIOUR_NUMBERS:
            kind, low, high = _BEHAVIOUR_NUMBERS[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or (kind is int and value != int(value)) \
                    or not low <= value <= high:
                raise ValueError(f"{names[key]}: a {'whole ' if kind is int else ''}number from {low} to {high}")
            out[key] = kind(value)
        elif key == "user_name":
            if not isinstance(value, str):
                raise ValueError("what new characters call you: a name")
            out[key] = " ".join(value.split())[:60]
        elif key == "own_days":
            if not isinstance(value, str) or len(value) > 4000:
                raise ValueError("days of your own: text, 4,000 characters at most")
            out[key] = "; ".join(" ".join(p.split()) for p in re.split(r"[;\n]+", value) if p.strip())
            holidays.parse_own(out[key])
        else:
            if not isinstance(value, bool):
                raise ValueError(f"{key}: on or off")
            out[key] = value
    return out


def behaviour_settings(store: RecordStore, started: dict) -> tuple[dict, list[str]]:
    return settings_in_force(store, "behaviour", started, check_behaviour)


def apply_behaviour(store: RecordStore, engine: TickEngine, started: dict) -> dict:
    """Have the characters live by the behaviour settings in force, from their next wake-up on."""
    values, _ = behaviour_settings(store, started)
    engine.sleep_hours = (values["sleep_from"], values["sleep_until"]) if values["sleep"] else None
    engine.night_event_chance = values["night_events"]
    engine.dream_chance = values["dreams"]
    engine.beat_minutes = values["wake_minutes"]
    engine.arc_days = (values["arc_from"], values["arc_to"]) if values["arcs"] else None
    engine.peer_cap = values["peer_messages"]
    engine.meet_cap = values["meetings"]
    engine.moods, engine.rhythm, engine.visits = values["moods"], values["rhythm"], values["visits"]
    engine.paper = values["paper"]
    engine.holidays, engine.south = values["holidays"], values["south"]
    engine.own_days = holidays.parse_own(values["own_days"])
    return values


def picture_settings(store: RecordStore, started: dict) -> tuple[dict, list[str]]:
    return settings_in_force(store, "pictures", started, check_settings)


def model_settings(store: RecordStore, started: dict) -> tuple[dict, list[str]]:
    return settings_in_force(store, "model", started, check_model_settings)


def apply_model_settings(store: RecordStore, engine: TickEngine, started: dict, api_key: str | None = None) -> dict:
    """Have every reply and thought from now on come from the model the settings in force name.
    One being written at this moment finishes with the model it began with."""
    values, _ = model_settings(store, started)
    engine.main, engine.triage = build_models(values, api_key, started["url"])
    return values


def apply_picture_settings(store: RecordStore, talk: Talk, started: dict) -> dict:
    """Have the chat page draw pictures the way the settings in force say."""
    values, _ = picture_settings(store, started)
    painter = A1111(values["url"], to_params(values)) if values["url"] else None
    talk.configure(painter, values["style"], values["negative"], values["chance"])
    talk.portraits = values["portraits"]       # read by the avatars: whether any are drawn unasked
    return values


# The voice settings PACh was started with: only the server's address (--voice-url, PACH_VOICE_URL)
# comes from there. The Settings page can change all of them.
VOICE_STARTED = dict(voices.BLANK)


def voice_settings(store: RecordStore) -> tuple[dict, list[str]]:
    return settings_in_force(store, "voice", VOICE_STARTED, voices.check_settings)


def apply_voice_settings(store: RecordStore, talk: Talk) -> dict:
    """Have the chat page make voice notes the way the settings in force say."""
    values, _ = voice_settings(store)
    speaker = voices.Kokoro(values["url"], values["voice"], values["speed"]) if values["url"] else None
    talk.configure_voice(speaker, values["chance"])
    return values


def reimport_card(store: RecordStore, cid: int, path: str) -> list[str]:
    """Replace a character's whole card with what their card file holds now: description, personality,
    scenario, example lines and lore. Returns what changed. Memories, notes and history are kept."""
    char = store.get_character(cid)
    card = load_card(path, char["config"].user_name)
    if card["name"].lower() != char["name"].lower():
        raise ValueError(f"it is now a card for {card['name']}, not {char['name']}")
    fields = {k: card[k] for k in (*EDITABLE, "first_mes", "lore")}
    for ours in ("world", "looks", "picture_tags", "calendar", "voice", "habits", "pronouns"):
        if not card[ours]:
            del fields[ours]    # a file that does not say leaves what was set on the dashboard alone
    return store.change_card(cid, fields, f"read again from {Path(path).name}")


def _holds_another(path: Path, name: str) -> bool:
    """Whether this file is somebody else's card: two names can come out as one file name."""
    try:
        return path.is_file() and load_card(path)["name"].lower() != name.lower()
    except Exception:       # broken, so nobody's: it can be written over
        return False


def card_place(folder: Path, name: str, ext: str) -> Path:
    """Where a character's card file is kept among those sent from the browser. The file's name is made
    from theirs. One file per character: whatever is there of theirs already is cleared away."""
    stem = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "card"
    if any(_holds_another(folder / (stem + kind), name) for kind in CARD_KINDS):
        stem += "-" + hashlib.sha1(name.lower().encode()).hexdigest()[:8]
    target = folder / (stem + ext)
    for other in CARD_KINDS:
        target.with_suffix(other).unlink(missing_ok=True)
    return target


CARD_KINDS = {".json": "application/json", ".png": "image/png"}
_read_cards: dict = {}      # (path, changed, size) -> what the file turned out to hold


def cards_on_disk(folders) -> list[dict]:
    """Every card file in these folders: its file name and path, and the character's name and lore
    count, or the error if it cannot be read. A name found in an earlier folder hides a later one."""
    found: dict[str, dict] = {}
    for folder in folders:
        folder = Path(folder)
        for path in sorted(folder.iterdir()) if folder.is_dir() else []:
            if path.suffix.lower() not in CARD_KINDS or not path.is_file() or path.name in found:
                continue
            stat = path.stat()
            key = (str(path), stat.st_mtime_ns, stat.st_size)
            if key not in _read_cards:
                try:
                    card = load_card(path)
                    _read_cards[key] = {"name": card["name"], "lore": len(card["lore"]), "world": card["world"]}
                except Exception as e:      # a broken file is shown as broken, not hidden
                    _read_cards[key] = {"error": f"{type(e).__name__}: {e}"[:200]}
            found[path.name] = {"file": path.name, "path": str(path), **_read_cards[key]}
    return list(found.values())


def waiting_cards(store: RecordStore, folders, card_files: dict[int, str]) -> list[dict]:
    """The card files that are nobody's yet. A file for a character who has none becomes theirs, so
    their card can be read again from it."""
    ids = {c["name"].lower(): c["id"] for c in store.list_characters()}
    waiting = []
    for card in cards_on_disk(folders):
        cid = ids.get(card.get("name", "").lower())
        if cid is None:
            # In a world where the user is somebody, that is what the character will call them.
            waiting.append({**card, "calls": written.called(store, card.get("world"), "")})
        else:
            card_files.setdefault(cid, card["path"])
    return waiting


def make_server(store: RecordStore, engine: TickEngine, host: str = "127.0.0.1", port: int = 8000,
                card_files: dict[int, str] | None = None, password: str | None = None,
                card_folders: list | None = None, uploads: str | Path | None = None,
                user_name: str = "the user", talk: Talk | None = None, pictures_started: dict | None = None,
                model_started: dict | None = None, api_key: str | None = None,
                behaviour_started: dict | None = None, account: Account | None = None,
                notifier: Notifier | None = None, snapshot_folder: str | Path | None = None,
                avatars: Avatars | None = None):
    card_files = {} if card_files is None else card_files      # character id -> their card file
    pusher = notifier.pusher if notifier else None
    # With no password from the start, the dashboard asks whoever opens it first to choose one.
    sessions = Sessions(account.path.with_name("session.key") if account else None)
    account = None if password else account
    locked = lambda: bool(password or (account and account.locked))
    # What a sign-in is sealed with: the password itself, or the scrambled check of the one chosen here.
    secret = lambda: password or (account.held["hash"] if account and account.locked else "")
    right = lambda given: bool(given) and (hmac.compare_digest(given.encode(), password.encode()) if password
                                           else bool(account and account.opens(given)))
    setup_due = lambda: bool(account and not account.made)
    # Where the password comes from: "start" (PACH_PASSWORD or a file, changed there), "chosen" on the
    # dashboard, or "none" chosen there. Only the last two can be changed on the Settings page.
    word_from = lambda: ("start" if password else None if not (account and account.made)
                         else "chosen" if account.locked else "none")
    # Where card files are looked for, uploaded ones first, so a newer upload stands in for an older file.
    card_folders = ([uploads] if uploads else []) + list(card_folders or [])

    def was_sent(card: dict) -> bool:
        """Whether a card file was sent from the browser, and so is PACh's to delete. One in the cards
        folder is the user's own, and Docker mounts that folder read-only."""
        return bool(uploads) and Path(card["path"]).parent == Path(uploads)
    # The chat page's conversations.
    say = lambda line: print(f"[{time.strftime('%H:%M')}] {line}", flush=True)
    talk = talk or (Talk(store, engine, say) if engine else None)
    groups = Groups(store, engine, say, background=True) if engine else None     # conversations with several characters at once
    # Each character's own picture: their card's, or one the image server draws.
    if avatars is None and talk and talk.folder:
        avatars = Avatars(store, talk, talk.folder.parent / "avatars", say)
    # The picture settings PACh was started with: what the Settings page falls back to.
    pictures_started = pictures_started or from_start()
    # And how the characters were behaving. The name new characters call the user is among it.
    if engine and behaviour_started is None:
        behaviour_started = behaviour_of(engine, user_name)
    calls_you = lambda: behaviour_settings(store, behaviour_started)[0]["user_name"] if behaviour_started else user_name
    if groups:
        groups.user = calls_you

    def add_written(name: str, card: dict) -> int:
        """Make a character of a card written for the World page. The card is kept as a file as well, like
        one sent from the browser, so that it can be read again."""
        if store.find_character(name) is not None:
            raise ValueError(f"there is already a character called {name}")
        loaded = normalize(card)
        user = written.called(store, loaded["world"], calls_you())
        loaded = normalize(card, user)
        path = None
        if uploads:
            Path(uploads).mkdir(parents=True, exist_ok=True)
            path = card_place(Path(uploads), name, ".json")
            path.write_text(json.dumps(card, ensure_ascii=False, indent=2) + "\n", "utf-8")
        cid = store.create_character(loaded["name"], loaded, CharacterConfig(user_name=user))
        if path:
            card_files[cid] = str(path)
        say(f"world      {name} has a card now, and is a character")
        return cid

    # The World page's cast: people proposed, and their cards written, while the page may be closed.
    cast = casting.Cast(store, lambda: engine.main, add_written, calls_you, lambda: bool(talk and talk.painter), say) if engine else None

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 120       # seconds a connection may sit with nothing sent: a phone that has gone out of range

        def log_message(self, fmt, *args):  # keep the console for tick output
            pass

        def _backup(self) -> None:
            """Everything PACh keeps, as one zip file to download. Built in a temporary file, not in
            memory: a year of pictures is large."""
            with tempfile.TemporaryFile() as made:
                try:
                    held = backup.write_backup(store, made, store.clock.now(), talk.folder if talk else None,
                                               engine.workspace_root if engine else None,
                                               talk.voice_folder if talk else None,
                                               avatars.folder if avatars else None)
                except Exception as e:      # a full disk, a locked file: say so, and stay up
                    return self._error(500, f"the backup could not be made: {type(e).__name__}: {e}")
                size = made.tell()
                made.seek(0)
                print(f"[{time.strftime('%H:%M')}] dashboard  backup downloaded ({held['characters']} characters, "
                      f"{held['pictures']} pictures, {size / 1_000_000:.1f} MB)", flush=True)
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(size))
                self.send_header("Content-Disposition",
                                 f'attachment; filename="pach-backup-{_local(store.clock.now()):%Y-%m-%d}.zip"')
                self.send_header("Cache-Control", "no-store")
                try:
                    self.end_headers()
                    shutil.copyfileobj(made, self.wfile, 1 << 20)
                except (BrokenPipeError, ConnectionResetError):
                    print(f"[{time.strftime('%H:%M')}] client disconnected before the backup was sent", flush=True)

        def _snapshot(self, name: str) -> None:
            """One of the nightly snapshots, to download. Only a name from the list is ever opened."""
            kept = {s["name"]: s for s in backup.snapshots(snapshot_folder)} if snapshot_folder else {}
            if name not in kept:
                return self._error(404, "no such snapshot")
            try:
                with open(Path(snapshot_folder) / name, "rb") as made:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Length", str(os.fstat(made.fileno()).st_size))
                    self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    shutil.copyfileobj(made, self.wfile, 1 << 20)
            except FileNotFoundError:
                self._error(404, "no such snapshot")
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _send(self, status: int, body: bytes, content_type: str = "application/json",
                  cache: str = "no-store", attachment: str | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if attachment:      # a file to keep, under this name; plain ASCII, with the real name beside it
                plain = attachment.encode("ascii", "replace").decode().replace("?", "_").replace('"', "_")
                self.send_header("Content-Disposition",
                                 f"attachment; filename=\"{plain}\"; filename*=UTF-8''{urllib.parse.quote(attachment)}")
            # Nothing here is worth a browser keeping: the page changes with every update of PACh
            # and the rest is live. Without this a phone goes on showing last week's dashboard.
            self.send_header("Cache-Control", cache)
            if self.close_connection:       # said, so that the next request is not sent into a closed door
                self.send_header("Connection", "close")
            try:
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                # The client gave up waiting (a stop button, a timeout). Nothing to send it to.
                print(f"[{time.strftime('%H:%M')}] client disconnected before the reply was sent", flush=True)

        def _json(self, status: int, obj) -> None:
            self._send(status, json.dumps(obj).encode())

        def _error(self, status: int, message: str) -> None:
            self._json(status, {"error": {"message": message, "type": "invalid_request_error"}})

        def _discard(self, length: int) -> None:
            """Read and throw away a body that is not wanted, up to a size, and close afterwards. Left
            unread, closing resets the connection on Windows and the client never sees the answer."""
            self.close_connection = True
            left = min(length, 64_000_000)
            try:
                while left > 0:
                    chunk = self.rfile.read(min(left, 1 << 20))
                    if not chunk:
                        break
                    left -= len(chunk)
            except OSError:
                pass

        def _signed_in(self) -> bool:
            """Whether this browser carries the cookie a sign-in gave it."""
            for part in self.headers.get("Cookie", "").split(";"):
                name, _, value = part.strip().partition("=")
                if name == sessions.name and value and sessions.valid(value, secret()):
                    return True
            return False

        def _allowed(self) -> bool:
            """With a password set, every request must carry it: as the API key (SillyTavern sends
            "Bearer <key>"), as a Basic sign-in (scripts), or as the cookie the sign-in page gave a
            browser. Without it a page request is shown the sign-in page, and anything else is refused."""
            if not locked():
                return True
            kind, _, given = self.headers.get("Authorization", "").partition(" ")
            if kind.lower() == "basic":
                try:
                    given = base64.b64decode(given).decode("utf-8").partition(":")[2]
                except ValueError:
                    given = ""
            elif kind.lower() != "bearer":
                given = ""
            if right(given.strip()) or (not given and self._signed_in()):
                return True
            if given:
                time.sleep(1)                  # a wrong password; make guessing slow
            # Whatever body came with it is read and thrown away, up to a size. Left unread, closing
            # the connection resets it on Windows, and the client sees a dropped line and not this answer.
            self.close_connection = True
            try:
                self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 1_000_000))
            except (ValueError, OSError):
                pass
            path = self.path.split("?")[0]
            if self.command == "GET" and not path.startswith(("/api/", "/v1/")) and path != "/models":
                body, kind = Path(__file__).with_name("login.html").read_bytes(), "text/html; charset=utf-8"
            else:
                body = json.dumps({"error": {"message": "password required", "type": "authentication_error"}}).encode()
                kind = "application/json"
            # No WWW-Authenticate: that would have the browser put up its own box over the page.
            self.send_response(401)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            try:
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return False

        def _sign(self, token: str | None, answer: dict) -> None:
            """Answer with the cookie that signs this browser in, or out."""
            body = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Set-Cookie", sessions.cookie(token))
            if self.close_connection:
                self.send_header("Connection", "close")
            try:
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _login(self) -> None:
            """The sign-in page's button: the password, for a cookie that stands in for it."""
            body = self._object()
            if body is None:
                return
            if not locked():
                return self._json(200, {"signed_in": True})
            word = body.get("password")
            if not isinstance(word, str) or not right(word.strip()):
                time.sleep(1)                  # make guessing slow
                return self._error(401, "that is not the password")
            self._sign(sessions.issue(secret()), {"signed_in": True})

        def do_GET(self):
            path = self.path.split("?")[0].rstrip("/")
            # What makes the page an app a phone or desktop can install, and lets it be woken. A
            # browser fetches these without the sign-in cookie, and there is nothing private in them.
            if path == "/sw.js":
                return self._send(200, Path(__file__).with_name("sw.js").read_bytes(), "text/javascript; charset=utf-8")
            if path == "/manifest.webmanifest":
                return self._send(200, json.dumps(push.MANIFEST).encode(), "application/manifest+json")
            if path in ("/icon-192.png", "/icon-512.png"):
                return self._send(200, push.icon(int(path[6:9])), "image/png", cache="public, max-age=86400")
            if not self._allowed():
                return
            if path == "/api/push":
                return self._json(200, {"key": pusher.public if pusher else None,
                                        "devices": pusher.count() if pusher else 0})
            if path in ("/v1/models", "/models"):
                self._json(200, {"object": "list", "data": [
                    {"id": c["name"], "object": "model", "owned_by": "pach"} for c in store.list_characters()]})
            elif path in ("", "/ui"):
                # Read on every request, so the page can be edited without a restart.
                self._send(200, Path(__file__).with_name("dashboard.html").read_bytes(), "text/html; charset=utf-8")
            elif path == "/api/state":
                waiting = waiting_cards(store, card_folders, card_files)      # also finds files for characters with none
                people = [store.overview(c["id"]) for c in store.list_characters()]
                lives = {cid: {"key": w["key"], "name": w["name"]} for w in written.view(store)["worlds"] for cid in w["people"]}
                ties = [{t["a"], t["b"]} for w in written.view(store)["worlds"] for t in w["bonds"]]
                called_by = {c["id"]: c["name"] for c in people}
                for person in people:
                    # Those they have a bond with: of everyone in their world, the ones they can get in touch with.
                    person["in_touch"] = [n for cid, n in called_by.items() if {person["id"], cid} in ties and cid != person["id"]]
                    person["lives"] = lives.get(person["id"])        # the world the side of the page lists them under
                    # What keeps coming back in her latest lines, to offer for the list of habits to drop.
                    hers = [l["text"] for l in store.lines(person["id"], 60) if l["who"] == "self"]
                    posts = [e["text"] for e in store.events_of_types(person["id"], ("life",), habits.LOOK_BACK)]
                    known, called = habits.parse(person["card"].get("habits")), (person["name"], calls_you())
                    person["habit_ideas"] = habits.suggest(hers, known, called)
                    person["habit_ideas"] += [{**i, "posts": True} for i in habits.suggest(
                        posts, known + [i["phrase"] for i in person["habit_ideas"]], called, 4)]
                    wake = engine.asleep_until(person["id"]) if engine else None
                    person["asleep_until"] = wake.isoformat() if wake else None
                    person["usual"] = engine.usual_part(person["id"]) if engine and not wake else None
                    # Whether an ordinary day is kept at all, and the hours it may cover.
                    person["day"] = {"on": engine.rhythm, "waking": list(engine._waking()),
                                     "today": engine.day_kind(person["id"])} if engine else None
                    if engine:
                        person["presence"] = engine.where(person["id"])     # a visit gone quiet reads as over
                    # The date as they have it today: None when it is the real one, "" when they have none.
                    person["story_date"] = calendar.story_date(store.get_character(person["id"]), store.clock.now())
                    file = card_files.get(person["id"])
                    person["card_file"] = Path(file).name if file else None
                    person["avatar"] = avatars.view(person["id"], file) if avatars else None
                teo = guide_picture()
                self._json(200, {"now": store._now(), "guide_picture": hashlib.sha1(teo).hexdigest()[:12] if teo else None, "version": __version__, "characters": people, "user_name": calls_you(),
                                 "can_upload": bool(uploads), "pictures": bool(talk and talk.painter),
                                 "voice": bool(talk and talk.speaker), "voices": store.setting("voices_known") or [],
                                 "groups": groups.listing() if groups else [],
                                 # The copies made each night, newest first, to download from Settings.
                                 "snapshots": [{"name": s["name"], "day": s["day"].isoformat(), "size": s["size"]}
                                               for s in reversed(backup.snapshots(snapshot_folder))]
                                 if snapshot_folder else None,
                                 "worlds": groups.worlds() if groups else [],
                                 # When the Everyone page was last opened, and the latest morning papers.
                                 "looked": (store.setting("looked") or {}).get("at"),
                                 # The same for one world alone, where that was later: {its key, "" for none: when}.
                                 "looked_in": (store.setting("looked") or {}).get("in") or {},
                                 # Nobody has claimed this PACh yet: the page asks for a name and a password.
                                 "setup": setup_due(),
                                 # New, with no model server and nobody in it: the page starts on the first steps.
                                 "wizard": bool(engine and model_started is not None and not people
                                                and not store.setting("wizard")
                                                and not model_settings(store, model_started)[0]["url"]),
                                 "locked": locked(),      # a password is in force: the page offers to sign out
                                 "password": word_from(),
                                 "papers": store.papers(8),
                                 "cards": [{**{k: v for k, v in card.items() if k != "path"}, "sent": was_sent(card)}
                                           for card in waiting]})
            elif path == "/api/guide-picture":
                raw = guide_picture()
                if not raw:
                    return self._error(404, "no picture")
                self._send(200, raw, "image/png", cache="private, max-age=31536000, immutable")      # its address changes with it
            elif path == "/api/settings":
                self._json(200, self._settings())
            elif path.startswith("/api/characters/") and path.endswith("/chat"):
                cid = path.split("/")[3]
                if not talk or not cid.isdigit() or int(cid) not in {c["id"] for c in store.list_characters()}:
                    return self._error(404, "no such character")
                rev = re.search(r"[?&]rev=([\w.]+)", self.path)
                self._json(200, talk.view(int(cid), rev.group(1) if rev else None))
            elif re.fullmatch(r"/api/groups/\d+", path):
                rev = re.search(r"[?&]rev=([\w.]+)", self.path)
                try:
                    self._json(200, groups.view(int(path.split("/")[3]), rev.group(1) if rev else None))
                except (KeyError, AttributeError):
                    self._error(404, "no such group")
            elif re.fullmatch(r"/api/characters/\d+/pictures/\d+", path):
                found = talk.picture_file(int(path.split("/")[3]), int(path.split("/")[5])) if talk else None
                if not found:
                    return self._error(404, "no such picture")
                # A picture never changes once made (drawn again, it is a new one), so a browser may keep it.
                self._send(200, found[0], found[1], cache="private, max-age=31536000, immutable")
            elif re.fullmatch(r"/api/characters/\d+/avatar", path):
                found = avatars.file(int(path.split("/")[3])) if avatars else None
                if not found:
                    return self._error(404, "no picture of them")
                # Asked for by the version it is: drawn again, it has a new address.
                self._send(200, found[0], found[1], cache="private, max-age=31536000, immutable")
            elif re.fullmatch(r"/api/characters/\d+/voice/\d+", path):
                found = talk.voice_file(int(path.split("/")[3]), int(path.split("/")[5])) if talk else None
                if not found:
                    return self._error(404, "no such voice note")
                self._send(200, found[0], found[1], cache="private, max-age=31536000, immutable")
            elif path == "/api/backup":
                self._backup()
            elif path.startswith("/api/snapshots/"):
                self._snapshot(path.rsplit("/", 1)[1])
            elif path == "/api/people":
                self._json(200, self._people())
            elif path == "/api/worlds":
                self._json(200, self._worlds())
            elif path == "/api/cards/template":
                # A blank card to fill in. It is kept out of the cards folder, where it would wait to be added.
                self._send(200, Path(__file__).with_name("template.json").read_bytes(), "application/json; charset=utf-8",
                           attachment="character-template.json")
            elif re.fullmatch(r"/api/characters/\d+/card\.json", path):
                cid = int(path.split("/")[3])
                if cid not in {c["id"] for c in store.list_characters()}:
                    return self._error(404, "no such character")
                char = store.get_character(cid)
                self._send(200, backup.card_bytes(char), "application/json; charset=utf-8",
                           attachment=backup.file_name(char["name"]) + ".json")
            elif path == "/feed":
                lines = []
                for c in store.list_characters():
                    lines.append(f"== {c['name']} ({c['status']}) ==")
                    lines += [f"{_local(e['ts']):%Y-%m-%d %H:%M}  {e['type']:<11} {e['text']}" for e in store.feed(c["id"])]
                    lines += [f"  wants to bring up: {t['text']}" for t in store.open_topics(c["id"])]
                    rel = store.get_relationship(c["id"], "user")
                    who = store.get_character(c["id"])["config"].user_name
                    lines.append(f"  knows about {who}: {(rel or {}).get('summary') or '(nothing saved yet)'}")
                self._send(200, "\n".join(lines).encode(), "text/plain; charset=utf-8")
            elif path == "/memories":
                lines = []
                for c in store.list_characters():
                    held = store.memories(c["id"])
                    lines.append(f"== {c['name']}: {len(held)} lasting {'memory' if len(held) == 1 else 'memories'} "
                                 "(* = pinned by you) ==")
                    lines += [f"{'*' if m['pinned'] else ' '} {_local(m['created_at']):%Y-%m-%d}  {m['text']}"
                              for m in held]
                lines += ["", "In chat: !remember <fact>   !forget <word or phrase>   !memories   !reflection"]
                self._send(200, "\n".join(lines).encode(), "text/plain; charset=utf-8")
            else:
                self._error(404, "not found")

        def _settings(self) -> dict:
            values, here = picture_settings(store, pictures_started)
            out = {"model": None,           # not offered unless the server was started with its model settings
                   "behaviour": None,
                   "pictures": {"values": values, "set_here": here, "started": pictures_started,
                                "linked": bool(talk and talk.painter), "can_keep": bool(talk and talk.folder)}}
            if talk and talk.voice_folder:
                values, here = voice_settings(store)
                out["voice"] = {"values": values, "set_here": here, "started": VOICE_STARTED,
                                "linked": bool(talk.speaker), "voices": store.setting("voices_known") or []}
            if model_started is not None and engine:
                values, here = model_settings(store, model_started)
                out["model"] = {"values": values, "set_here": here, "started": model_started,
                                "demo": not values["url"], "has_key": bool(api_key),
                                "key_sent": bool(api_key) and same_server(values["url"], model_started["url"])}
            if behaviour_started is not None:
                values, here = behaviour_settings(store, behaviour_started)
                out["behaviour"] = {"values": values, "set_here": here, "started": behaviour_started}
            if notifier:
                values, here = notifier.settings()
                out["notify"] = {"values": values, "set_here": here, "started": notifier.started,
                                 "on": bool(values["url"] and values["topic"]), "has_token": bool(notifier.token),
                                 "token_sent": bool(notifier._token_for(values["url"]))}
            return out

        def _object(self) -> dict | None:
            """The JSON object a Settings button sent, or None once the reason it will not do has been sent."""
            length = int(self.headers.get("Content-Length") or 0)
            if length > 50_000:
                self._discard(length)
                return self._error(413, "too long")
            raw = self.rfile.read(length)
            if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                return self._error(415, "send JSON")
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                return self._error(400, "body must be JSON")
            if not isinstance(body, dict):
                return self._error(400, "body must be a JSON object")
            return body

        def _save_notify(self) -> None:
            """The Settings page's Save on notifications, or its button back to what PACh was started with."""
            body = self._object()
            if body is None:
                return
            if not notifier:
                return self._error(404, "this server sends no notifications")
            if body == {"reset": True}:
                store.set_setting("notify", None)
            else:
                try:
                    typed = check_notify(body)
                except ValueError as e:
                    return self._error(400, str(e))
                keep_settings(store, "notify", notifier.started, check_notify, typed)
            values = notifier.settings()[0]
            print(f"[{time.strftime('%H:%M')}] dashboard  notification settings saved "
                  f"({values['topic'] + ' at ' + values['url'] if values['url'] and values['topic'] else 'none sent'})", flush=True)
            self._json(200, self._settings())

        def _test_notify(self) -> None:
            """The Settings page's Test button: send one notification to the address and topic typed,
            saved or not, so the phone shows whether it arrives."""
            body = self._object()
            if body is None:
                return
            if not notifier:
                return self._error(404, "this server sends no notifications")
            try:
                typed = check_notify({k: body[k] for k in ("url", "topic", "link") if k in body})
            except ValueError as e:
                return self._error(400, str(e))
            values = {**notifier.settings()[0], **{k: v for k, v in typed.items() if v}}
            try:
                notifier.send("PACh can reach you", "This is a test from the Settings page. Notifications will look like this.",
                              "!settings", ["white_check_mark"], values)
                self._json(200, {"ok": True, "url": values["url"], "topic": values["topic"]})
            except NotifyError as e:
                self._json(200, {"ok": False, "url": values["url"], "topic": values["topic"], "error": str(e)})

        def _push(self, what: str) -> None:
            """A browser asking to be told (subscribe), or no longer (unsubscribe); the Settings page's
            test of it; and its service worker, woken, asking what there is to show (pending). Each
            names the browser by the address its push service gave it. JSON only: {"endpoint"}."""
            body = self._object()
            if body is None:
                return
            if not pusher:
                return self._error(404, "this server sends no notifications")
            if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                return self._error(415, "send JSON")
            try:
                endpoint = push.check_endpoint(body.get("endpoint"))
            except ValueError as e:
                return self._error(400, str(e))
            if what == "subscribe":
                origin = self.headers.get("Origin", "")
                pusher.add(endpoint, origin if origin.startswith("https://") and len(origin) <= 200 else "")
                print(f"[{time.strftime('%H:%M')}] dashboard  a browser asked for notifications "
                      f"({urllib.parse.urlsplit(endpoint).hostname}; {pusher.count()} in all)", flush=True)
                return self._json(200, {"devices": pusher.count()})
            if what == "unsubscribe":
                pusher.drop(endpoint)
                return self._json(200, {"devices": pusher.count()})
            if what == "pending":
                return self._json(200, {"notes": pusher.take(endpoint)})
            if not pusher.has(endpoint):
                return self._error(404, "this browser has not asked for notifications")
            wrong = pusher.tell([{"title": "PACh can reach you", "where": "!settings", "tag": "test",
                                  "body": "This is a test from the Settings page. Notifications will look like this."}],
                                only=endpoint)
            self._json(200, {"ok": not wrong, **({"error": wrong[0]} if wrong else {})})

        def _save_pictures(self) -> None:
            """The Settings page's Save on the picture settings, or its button back to what PACh was
            started with. Kept in the record, and in force from the next picture on."""
            body = self._object()
            if body is None:
                return
            if not talk or not talk.folder:
                return self._error(404, "this server keeps no pictures")
            if body == {"reset": True}:
                store.set_setting("pictures", None)
            else:
                try:
                    typed = check_settings(body)
                except ValueError as e:
                    return self._error(400, str(e))
                keep_settings(store, "pictures", pictures_started, check_settings, typed)
            apply_picture_settings(store, talk, pictures_started)
            print(f"[{time.strftime('%H:%M')}] dashboard  picture settings saved "
                  f"({'drawn by ' + talk.painter.url if talk.painter else 'no image server'})", flush=True)
            self._json(200, self._settings())

        def _save_voice(self) -> None:
            """The Settings page's Save on the voice settings, or its button back to what PACh was started with."""
            body = self._object()
            if body is None:
                return
            if not talk or not talk.voice_folder:
                return self._error(404, "this server keeps no voice notes")
            if body == {"reset": True}:
                store.set_setting("voice", None)
            else:
                try:
                    typed = voices.check_settings(body)
                except ValueError as e:
                    return self._error(400, str(e))
                keep_settings(store, "voice", VOICE_STARTED, voices.check_settings, typed)
            apply_voice_settings(store, talk)
            print(f"[{time.strftime('%H:%M')}] dashboard  voice settings saved "
                  f"({'spoken by ' + talk.speaker.url if talk.speaker else 'no voice server'})", flush=True)
            self._json(200, self._settings())

        def _test_voice(self) -> None:
            """The Settings page's Test button: does the voice server at this address answer, and which
            voices does it have? Nothing is spoken. The list is kept, for the Card tab to offer."""
            body = self._object()
            if body is None:
                return
            try:
                url = voices.check_settings({"url": body.get("url", "")})["url"]
            except ValueError as e:
                return self._error(400, str(e))
            url = url or voice_settings(store)[0]["url"]
            if not url:
                return self._error(400, "give the voice server's address first")
            try:
                found = voices.ask_server(url)
                store.set_setting("voices_known", found["voices"][:500])
                self._json(200, {"ok": True, "url": url, **found})
            except voices.VoiceError as e:
                self._json(200, {"ok": False, "url": url, "error": str(e)})

        def _sample_voice(self) -> None:
            """The Card tab's "Hear it": a few words in a voice or a mix, sent back as sound and not kept."""
            body = self._object()
            if body is None:
                return
            if (not talk or set(body) - {"voice", "text", "url", "speed"} or not isinstance(body.get("voice", ""), str)
                    or not isinstance(body.get("text"), str) or len(body["text"]) > 1000):
                return self._error(400, 'send {"voice": "a voice or a mix", "text": "a few words to say"}')
            try:
                # The Settings page sends the address and speed as typed, to hear them before saving.
                typed = voices.check_settings({k: body[k] for k in ("url", "speed") if k in body})
                values = {**voice_settings(store)[0], **{k: v for k, v in typed.items() if v != ""}}
                speaker = voices.Kokoro(values["url"], values["voice"], values["speed"]) if typed and values["url"] else None
                raw, kind = talk.sample(body["text"], body.get("voice", ""), speaker)
            except Unlinked:
                return self._error(409, "no voice server is linked now: give its address on the Settings page")
            except ValueError as e:
                return self._error(400, str(e))
            except voices.VoiceError as e:
                return self._error(502, f"the voice server did not say it: {e}")
            self._send(200, raw, kind, cache="no-store")

        def _speak(self, cid: str, line: str) -> None:
            """The chat page's "Say it aloud" on one of her lines, and "Try again" on a voice note that failed."""
            self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 20_000))
            if (not talk or not cid.isdigit() or not line.isdigit()
                    or int(cid) not in {c["id"] for c in store.list_characters()}):
                return self._error(404, "no such line")
            try:
                self._json(200, talk.speak(int(cid), int(line)))
            except Busy:
                self._error(409, "that is being said already")
            except Unlinked:
                self._error(409, "no voice server is linked now: give its address on the Settings page")
            except ValueError as e:
                self._error(400, str(e))

        def _setup(self) -> None:
            """The first-run page: the name the characters will know the user by, and the password
            every page and chat request must carry from now on. Once, and only while nothing is set."""
            body = self._object()
            if body is None:
                return
            if not setup_due():
                return self._error(409, "this PACh is already set up")
            name = " ".join(str(body.get("name") or "").split())[:60]
            word = body.get("password")
            if not name:
                return self._error(400, "a name, please: it is what the characters will call you")
            if body.get("skip") is True:
                word = None
            elif not isinstance(word, str) or len(word) < 8 or len(word) > 200 or word != word.strip():
                return self._error(400, "a password of at least 8 characters, with no space at either end")
            account.make(name, word)
            if behaviour_started is not None:
                keep_settings(store, "behaviour", behaviour_started, check_behaviour, {"user_name": name})
            print(f"[{time.strftime('%H:%M')}] dashboard  set up for {name}, "
                  f"{'with a password' if word else 'with no password'}", flush=True)
            # Whoever just chose the password is signed in with it, and need not type it again.
            answer = {"name": name, "password": bool(word)}
            self._sign(sessions.issue(secret()), answer) if word else self._json(200, answer)

        def _password(self) -> None:
            """The Settings page's change of password: the one in force now, and the new one. Every other
            browser is signed out by it, and SillyTavern needs the new one as its API key."""
            body = self._object()
            if body is None:
                return
            if word_from() == "start":
                return self._error(409, "this password was set where PACh is started (PACH_PASSWORD): change it there")
            if word_from() is None:
                return self._error(409, "this PACh has no account to change")
            if account.locked and not account.opens(str(body.get("current") or "")):
                time.sleep(1)                  # make guessing slow
                return self._error(403, "that is not the password as it stands")
            word = body.get("new")
            if not isinstance(word, str) or len(word) < 8 or len(word) > 200 or word != word.strip():
                return self._error(400, "a password of at least 8 characters, with no space at either end")
            account.make(account.held["name"], word)
            print(f"[{time.strftime('%H:%M')}] dashboard  the password was changed", flush=True)
            self._sign(sessions.issue(secret()), {"changed": True})      # this browser stays signed in

        def _save_behaviour(self) -> None:
            """The Settings page's Save on how characters behave, or its button back to what PACh was
            started with. In force from each character's next wake-up."""
            body = self._object()
            if body is None:
                return
            if behaviour_started is None:
                return self._error(404, "this server has no characters' lives to set")
            if body == {"reset": True}:
                store.set_setting("behaviour", None)
            else:
                try:
                    typed = check_behaviour(body)
                    meant = {**behaviour_settings(store, behaviour_started)[0], **typed}
                    if meant["arc_from"] > meant["arc_to"]:
                        raise ValueError("the soonest a life moves a step cannot be later than the latest")
                except ValueError as e:
                    return self._error(400, str(e))
                if "user_name" in typed and not typed["user_name"]:
                    typed["user_name"] = behaviour_started["user_name"]
                keep_settings(store, "behaviour", behaviour_started, check_behaviour, typed)
            apply_behaviour(store, engine, behaviour_started)
            print(f"[{time.strftime('%H:%M')}] dashboard  behaviour settings saved", flush=True)
            self._json(200, self._settings())

        def _save_model(self) -> None:
            """The Settings page's Save on the chat model, or its button back to what PACh was started
            with. The next reply and the next wake-up use it. The API key is not among the settings."""
            body = self._object()
            if body is None:
                return
            if model_started is None or not engine:
                return self._error(404, "the model cannot be changed on this server")
            if body == {"reset": True}:
                store.set_setting("model", None)
            else:
                try:
                    typed = check_model_settings(body)
                except ValueError as e:
                    return self._error(400, str(e))
                if "url" in typed and not typed["url"]:
                    typed["url"] = model_started["url"]      # an empty box is the server PACh was started with
                keep_settings(store, "model", model_started, check_model_settings, typed)
            values = apply_model_settings(store, engine, model_started, api_key)
            print(f"[{time.strftime('%H:%M')}] dashboard  model settings saved "
                  f"({values['model'] + ' at ' + values['url'] if values['url'] else 'the built-in demo model'})", flush=True)
            self._json(200, self._settings())

        def _test_model(self) -> None:
            """The Settings page's Test button on the model server: does it answer, and which models
            does it list? Nothing is written by it."""
            body = self._object()
            if body is None:
                return
            if model_started is None:
                return self._error(404, "the model cannot be changed on this server")
            try:
                url = check_model_settings({"url": body.get("url", "")})["url"]
            except ValueError as e:
                return self._error(400, str(e))
            url = url or model_settings(store, model_started)[0]["url"]
            if not url:
                return self._error(400, "give the model server's address first")
            try:
                key = api_key if same_server(url, model_started["url"]) else None
                self._json(200, {"ok": True, "url": url, **ask_model_server(url, key)})
            except ModelError as e:
                self._json(200, {"ok": False, "url": url, "error": str(e)})

        def _test_pictures(self) -> None:
            """The Settings page's Test button: does the image server at this address answer, and what
            does it have? Asks only for its lists; nothing is drawn."""
            body = self._object()
            if body is None:
                return
            try:
                url = check_settings({"url": body.get("url", "")})["url"]
            except ValueError as e:
                return self._error(400, str(e))
            url = url or picture_settings(store, pictures_started)[0]["url"]
            if not url:
                return self._error(400, "give the image server's address first")
            try:
                self._json(200, {"ok": True, "url": url, **ask_server(url)})
            except PictureError as e:
                self._json(200, {"ok": False, "url": url, "error": str(e)})

        def _refresh_lore(self, cid: str) -> None:
            """The dashboard's one button. It takes nothing from the request: the file is the one named
            at start-up, read from this machine's disk."""
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            file = card_files.get(int(cid)) if cid.isdigit() else None
            if not file:
                return self._error(404, "no card file was given for this character when PACh was started")
            try:
                before, after = refresh_lore(store, int(cid), file)
            except Exception as e:      # a missing or broken file must not take the server down
                return self._error(500, f"could not read {Path(file).name}: {type(e).__name__}: {e}")
            name = store.get_character(int(cid))["name"]
            print(f"[{time.strftime('%H:%M')}] dashboard  Refreshed {name}'s lore from {file} "
                  f"({before} -> {after} entries)", flush=True)
            self._json(200, {"before": before, "after": after, "file": Path(file).name})

        def _reimport(self, cid: str) -> None:
            """The dashboard's "read the whole card again" button. Like the lore button, it takes nothing
            from the request: the file is the one named at start-up."""
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            file = card_files.get(int(cid)) if cid.isdigit() else None
            if not file:
                return self._error(404, "no card file was given for this character when PACh was started")
            try:
                changed = reimport_card(store, int(cid), file)
            except Exception as e:      # a missing or broken file must not take the server down
                return self._error(500, f"could not read {Path(file).name}: {type(e).__name__}: {e}")
            name = store.get_character(int(cid))["name"]
            print(f"[{time.strftime('%H:%M')}] dashboard  Read {name}'s card again from {file} "
                  f"(changed: {', '.join(changed) or 'nothing'})", flush=True)
            self._json(200, {"changed": changed, "file": Path(file).name})

        def _edit_card(self, cid: str) -> None:
            """The dashboard's Save on a part of the card. The one button that takes text from the
            request, so it is strict: JSON only (a form on some other web page cannot send that), only
            the card's own text fields, and nothing oversized."""
            length = int(self.headers.get("Content-Length") or 0)
            if length > 200_000:
                self._discard(length)
                return self._error(413, "too long")
            raw = self.rfile.read(length)
            if not cid.isdigit() or int(cid) not in {c["id"] for c in store.list_characters()}:
                return self._error(404, "no such character")
            if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                return self._error(415, "send JSON")
            try:
                body = json.loads(raw)
            except ValueError:
                return self._error(400, "body must be JSON")
            if (not isinstance(body, dict) or not body
                    or any(k not in EDITABLE or not isinstance(v, str) or len(v) > 20_000 for k, v in body.items())):
                return self._error(400, f"give text for one or more of: {', '.join(EDITABLE)} (20,000 characters at most)")
            char = store.get_character(int(cid))
            fields = {k: fill_macros(v, char["name"], char["config"].user_name) for k, v in body.items()}
            if "voice" in fields:
                try:
                    fields["voice"] = voices.check_voice(fields["voice"])
                except ValueError as e:
                    return self._error(400, str(e))
            if "habits" in fields:
                try:
                    fields["habits"] = habits.check(fields["habits"])
                except ValueError as e:
                    return self._error(400, str(e))
            if "pronouns" in fields:
                try:
                    fields["pronouns"] = pronouns.check(fields["pronouns"])
                except ValueError as e:
                    return self._error(400, str(e))
            changed = store.change_card(int(cid), fields, "edited on the dashboard")
            if "world" in changed:
                written.settle(store)
            print(f"[{time.strftime('%H:%M')}] dashboard  {char['name']}'s card edited "
                  f"(changed: {', '.join(changed) or 'nothing'})", flush=True)
            self._json(200, {"changed": changed})

        def _edit_lore(self, cid: str) -> None:
            """The dashboard's Save, Add and Remove on a lorebook entry. JSON only, like the card's text.
            {"content", "keys", "constant"} adds an entry; with "index" it replaces that one; {"index",
            "remove": true} takes it away. "was" is the entry's text as the page had it: if the lorebook
            has changed since (read again from the file, say), nothing is done."""
            length = int(self.headers.get("Content-Length") or 0)
            if length > 50_000:
                self._discard(length)
                return self._error(413, "too long")
            raw = self.rfile.read(length)
            if not cid.isdigit() or int(cid) not in {c["id"] for c in store.list_characters()}:
                return self._error(404, "no such character")
            if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                return self._error(415, "send JSON")
            try:
                body = json.loads(raw)
            except ValueError:
                return self._error(400, "body must be JSON")
            if not isinstance(body, dict) or set(body) - {"index", "was", "remove", "content", "keys", "constant"}:
                return self._error(400, 'give "content", "keys" and "constant", with "index" to change an entry, '
                                        'or "index" and "remove": true')
            char = store.get_character(int(cid))
            lore = [dict(e) for e in char["seed_card"].get("lore", [])]
            at = body.get("index")
            if at is not None:
                if isinstance(at, bool) or not isinstance(at, int) or not 0 <= at < len(lore):
                    return self._error(404, "no such lorebook entry")
                if "was" in body and body["was"] != lore[at]["content"]:
                    return self._error(409, "the lorebook has changed since this page was drawn; nothing was done")
            if body.get("remove") is True and at is not None:
                gone = lore.pop(at)
                what = f"removed: {gone['content'][:100]}"
            else:
                content, keys = body.get("content"), body.get("keys", [])
                if (not isinstance(content, str) or not isinstance(keys, list) or len(keys) > 30
                        or any(not isinstance(k, str) or len(k) > 80 for k in keys)
                        or not isinstance(body.get("constant", False), bool)):
                    return self._error(400, "an entry is its text, a list of the words it comes up with, and "
                                            "whether it is always in view")
                content = fill_macros(" ".join(content.split()), char["name"], char["config"].user_name)
                keys = list(dict.fromkeys(" ".join(k.lower().split()) for k in keys if k.strip()))
                constant = bool(body.get("constant", False))
                if not content or len(content) > 4_000:
                    return self._error(400, "give the entry's text (4,000 characters at most)")
                if not keys and not constant:
                    return self._error(400, "give the words it comes up with, or have it always in view: "
                                            "with neither it would never be seen")
                if at is None and len(lore) >= 500:
                    return self._error(400, "the lorebook is full (500 entries)")
                entry = {"keys": keys, "content": content, "constant": constant}
                if at is None:
                    lore.append(entry)
                else:
                    lore[at] = entry
                what = f"{'added' if at is None else 'changed'}: {content[:100]}"
            changed = store.change_card(int(cid), {"lore": lore}, "edited on the dashboard")
            print(f"[{time.strftime('%H:%M')}] dashboard  {char['name']}'s lorebook, {what}", flush=True)
            self._json(200, {"changed": changed, "entries": len(lore)})

        def _lift_resting(self, cid: str) -> None:
            """The dashboard's "let it back" on a phrase a character is resting. JSON only: {"id"}."""
            raw = self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 1000))
            if not cid.isdigit() or int(cid) not in {c["id"] for c in store.list_characters()}:
                return self._error(404, "no such character")
            if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                return self._error(415, "send JSON")
            try:
                at = json.loads(raw).get("id")
            except (ValueError, AttributeError):
                return self._error(400, "body must be JSON")
            if not isinstance(at, int) or isinstance(at, bool):
                return self._error(400, 'give the "id" of the phrase')
            store.lift_resting(int(cid), at)
            self._json(200, {"resting": len(store.resting(int(cid)))})

        def _edit_things(self, cid: str) -> None:
            """The dashboard's Add, Save and Remove on one of a character's belongings. JSON only.
            {"name", "note", "source"} adds one; with "id" it changes that one; {"id", "remove": true}
            takes it off the record; {"id", "gone": "how"} marks it as no longer hers."""
            length = int(self.headers.get("Content-Length") or 0)
            if length > 10_000:
                self._discard(length)
                return self._error(413, "too long")
            raw = self.rfile.read(length)
            if not cid.isdigit() or int(cid) not in {c["id"] for c in store.list_characters()}:
                return self._error(404, "no such character")
            if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                return self._error(415, "send JSON")
            try:
                body = json.loads(raw)
            except ValueError:
                return self._error(400, "body must be JSON")
            if not isinstance(body, dict) or set(body) - {"id", "name", "note", "source", "remove", "gone"}:
                return self._error(400, 'give "name", with "note" and "source" if you like; "id" changes one')
            c, at = int(cid), body.get("id")
            had = None
            if at is not None:
                had = store.belonging(c, at) if isinstance(at, int) and not isinstance(at, bool) else None
                if not had:
                    return self._error(404, "no such belonging")
            who = store.get_character(c)["name"]
            if had and body.get("remove") is True:
                store.drop_belonging(c, at)
                what = f"removed: {had['name']}"
            elif had and isinstance(body.get("gone"), str):
                store.lose_belonging(c, at, " ".join(body["gone"].split())[:300])
                what = f"no longer has: {had['name']}"
            else:
                if not isinstance(body.get("name"), str) or not isinstance(body.get("note", ""), str):
                    return self._error(400, "give the thing a name")
                source = body.get("source", had["source"] if had else "self")
                if source not in things.SOURCES:
                    return self._error(400, f"where it came from is one of: {', '.join(things.SOURCES)}")
                try:
                    name, note = things.check(body["name"], body.get("note", ""))
                except ValueError as e:
                    return self._error(400, str(e))
                if not had and len(store.belongings(c)) >= things.MOST:
                    return self._error(400, f"{who} has {things.MOST} things already, which is the most kept")
                if had:
                    store.change_belonging(c, at, name, note, source)
                else:
                    store.add_belonging(c, name, note, source)
                what = f"{'changed' if had else 'added'}: {name}"
            print(f"[{time.strftime('%H:%M')}] dashboard  {who}'s belongings, {what}", flush=True)
            self._json(200, {"belongings": len(store.belongings(c))})

        def _day(self, cid: str) -> None:
            """The dashboard's Save on a character's ordinary day or day off, its ticks for which days
            are days off, or its "Write it again". JSON only."""
            raw = self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 10_000))
            if not cid.isdigit() or int(cid) not in {c["id"] for c in store.list_characters()}:
                return self._error(404, "no such character")
            if not engine:
                return self._error(404, "this PACh only shows its records")
            if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                return self._error(415, "send JSON")
            try:
                body = json.loads(raw)
            except ValueError:
                return self._error(400, "body must be JSON")
            name = store.get_character(int(cid))["name"]
            if body == {"again": True}:
                engine.forget_day(int(cid))
                print(f"[{time.strftime('%H:%M')}] dashboard  {name}'s ordinary day is to be written again", flush=True)
                return self._json(200, {"day": []})
            if isinstance(body, dict) and set(body) == {"days_off"}:
                try:
                    days = engine.set_days_off(int(cid), body["days_off"])
                except ValueError as e:
                    return self._error(400, str(e)[0].upper() + str(e)[1:] + ".")
                print(f"[{time.strftime('%H:%M')}] dashboard  {name}'s days off set ({len(days)})", flush=True)
                return self._json(200, {"days_off": days})
            if (not isinstance(body, dict) or not {"text"} <= set(body) <= {"text", "kind"}
                    or not isinstance(body["text"], str) or body.get("kind", "day") not in ("day", "off")):
                return self._error(400, 'give "text", a line for each part of the day (and "kind": "off" for a day '
                                        'off), or "days_off", or "again": true')
            kind = body.get("kind", "day")
            try:
                day = engine.set_day(int(cid), body["text"], kind)
            except ValueError as e:
                return self._error(400, str(e)[0].upper() + str(e)[1:] + ".")
            print(f"[{time.strftime('%H:%M')}] dashboard  {name}'s {'day off' if kind == 'off' else 'ordinary day'} "
                  f"edited ({len(day)} parts)", flush=True)
            self._json(200, {"day": [{"from_hour": h, "doing": d} for h, d in day]})

        def _limits(self, cid: str) -> None:
            """The dashboard's Save on the daily limits: whole numbers, within bounds, as JSON."""
            raw = self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 10_000))
            if not cid.isdigit() or int(cid) not in {c["id"] for c in store.list_characters()}:
                return self._error(404, "no such character")
            if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                return self._error(415, "send JSON")
            try:
                body = json.loads(raw)
            except ValueError:
                return self._error(400, "body must be JSON")
            if not isinstance(body, dict) or not body or any(k not in LIMIT_BOUNDS for k in body):
                return self._error(400, f"give one or more of: {', '.join(LIMIT_BOUNDS)}")
            for k, v in body.items():
                low, high = LIMIT_BOUNDS[k]
                if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not low <= v <= high):
                    return self._error(400, f"{store.LIMITS[k]} must be a whole number from {low:,} to {high:,}, "
                                            "or left empty for no limit")
            changed = store.set_limits(int(cid), body)
            engine.lifted(int(cid))
            name = store.get_character(int(cid))["name"]
            print(f"[{time.strftime('%H:%M')}] dashboard  {name}'s daily limits changed "
                  f"({', '.join(f'{k}={body[k]}' for k in changed) or 'nothing'})", flush=True)
            self._json(200, {"changed": changed})

        def _talk(self, cid: str, what: str, line: str = "") -> None:
            """The chat page: something said, her last reply asked for again, the user's last message
            changed, or one of her lines rewritten. JSON only, like everything else here that takes
            text from the request."""
            length = int(self.headers.get("Content-Length") or 0)
            if length > 100_000:
                self._discard(length)
                return self._error(413, "too long")
            raw = self.rfile.read(length)
            if not talk or not cid.isdigit() or int(cid) not in {c["id"] for c in store.list_characters()}:
                return self._error(404, "no such character")
            if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                return self._error(415, "send JSON")
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                body = None
            if not isinstance(body, dict) or (what not in ("again", "remove") and not isinstance(body.get("text"), str)):
                return self._error(400, 'send JSON: {"text": "..."}')
            try:
                if what == "again":
                    if not (isinstance(body.get("note", ""), str) and isinstance(body.get("keep", False), bool)):
                        return self._error(400, 'send JSON: {"note": "...", "keep": false}, or {}')
                    answer = talk.again(int(cid), body.get("note", ""), body.get("keep", False))
                elif what in ("reword", "remove"):
                    if not line.isdigit():
                        return self._error(404, "no such line")
                    answer = (talk.remove(int(cid), int(line)) if what == "remove"
                              else talk.reword(int(cid), int(line), body["text"]))
                else:
                    answer = (talk.send if what == "send" else talk.edit)(int(cid), body["text"])
            except Busy:
                return self._error(409, "a reply is already being written")
            except ValueError as e:
                return self._error(400, str(e))
            self._json(200, answer)

        def _group(self, parts: list[str]) -> None:
            """A group conversation: one made, something said in it, one of them asked to speak or to
            write their last line again, a line of theirs rewritten, or the group removed. In a world's own
            chat, also somebody brought in or sent away, the place changed, or the scene ended."""
            length = int(self.headers.get("Content-Length") or 0)
            if length > 100_000:
                self._discard(length)
                return self._error(413, "too long")
            raw = self.rfile.read(length)
            if not groups:
                return self._error(404, "no such group")
            if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                return self._error(415, "send JSON")
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                body = None
            if not isinstance(body, dict):
                return self._error(400, "send JSON")
            what = parts[4] if len(parts) > 4 else "say" if len(parts) == 4 else "new"
            text, number = body.get("text"), lambda v: isinstance(v, int) and not isinstance(v, bool)
            guest = lambda v: isinstance(v, str) and bool(re.fullmatch(r"f\d{1,6}", v))        # somebody with a mini card
            try:
                if what == "new" and isinstance(body.get("world"), str):
                    return self._json(200, groups.open(body["world"]))
                if what == "new":
                    members = body.get("members")
                    if (not isinstance(members, list) or not all(number(m) or guest(m) for m in members)
                            or not all(isinstance(body.get(k, ""), str) for k in ("name", "place"))):
                        return self._error(400, 'send JSON: {"members": [1, 2], "name": "...", "place": "..."}')
                    return self._json(200, groups.create(members, body.get("name", ""), body.get("place", "")))
                gid = int(parts[3])
                if what == "say" and isinstance(text, str):
                    answer = groups.send(gid, text)
                elif what == "speak" and (number(body.get("character")) or guest(body.get("character"))):
                    answer = groups.speak(gid, body["character"])
                elif what in ("bring", "dismiss") and (number(body.get("character")) or guest(body.get("character"))):
                    answer = (groups.bring if what == "bring" else groups.dismiss)(gid, body["character"])
                elif what == "place" and isinstance(body.get("place"), str):
                    answer = groups.move(gid, body["place"])
                elif what == "end":
                    answer = groups.end(gid)
                elif what == "again" and isinstance(body.get("note", ""), str) and isinstance(body.get("keep", False), bool):
                    answer = groups.again(gid, body.get("note", ""), body.get("keep", False))
                elif what == "lines" and isinstance(text, str):
                    answer = groups.reword(gid, int(parts[5]), text)
                elif what == "remove":
                    groups.remove(gid)
                    answer = {"removed": gid}
                else:
                    return self._error(400, "send JSON with what this needs")
            except Busy:
                return self._error(409, "a line is already being written")
            except KeyError:
                return self._error(404, "no such group")
            except ValueError as e:
                return self._error(400, str(e))
            self._json(200, answer)

        def _repaint(self, cid: str, pid: str) -> None:
            """The chat page's "Draw it again" on a picture: with no body the same prompt is drawn
            again, with {"prompt": "..."} the user's rewriting of it is drawn in its place."""
            raw = self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 20_000))
            if (not talk or not cid.isdigit() or not pid.isdigit()
                    or int(cid) not in {c["id"] for c in store.list_characters()}):
                return self._error(404, "no such picture")
            prompt = None
            if raw.strip() not in (b"", b"{}"):
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = None
                if not isinstance(body, dict) or set(body) != {"prompt"} or not isinstance(body["prompt"], str):
                    return self._error(400, 'send nothing, or {"prompt": "the words to draw"}')
                prompt = body["prompt"]
            try:
                self._json(200, talk.repaint(int(cid), int(pid), prompt))
                if prompt is not None:
                    print(f"[{time.strftime('%H:%M')}] dashboard  a picture's prompt was rewritten", flush=True)
            except Busy:
                self._error(409, "that picture is still being made")
            except Unlinked:
                self._error(409, "no image server is linked now: give its address on the Settings page")
            except ValueError as e:
                self._error(404 if "no such" in str(e) else 400, str(e))

        def _add_card(self) -> None:
            """The dashboard's Add: import one of the card files that are waiting. The request names the
            file, which must be one of those found on this machine, and what the character calls the user."""
            raw = self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 10_000))
            if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                return self._error(415, "send JSON")
            try:
                asked = json.loads(raw)
            except ValueError:
                asked = None
            if not isinstance(asked, dict):
                return self._error(400, "body must be JSON")
            card = next((c for c in waiting_cards(store, card_folders, card_files) if c["file"] == asked.get("file")), None)
            if not card:
                return self._error(404, "no such card file waiting to be added")
            if "error" in card:
                return self._error(400, f"{card['file']} cannot be read: {card['error']}")
            calls = " ".join(str(asked.get("user_name") or calls_you()).split())[:60] or calls_you()
            calls = card["calls"] or calls
            loaded = load_card(card["path"], calls)
            cid = store.create_character(loaded["name"], loaded, CharacterConfig(user_name=calls))
            card_files[cid] = card["path"]
            if avatars:
                # A .png card is also their picture. Teo's is text, and his picture comes beside the program.
                avatars.from_card(cid, str(GUIDE_PICTURE) if is_guide(loaded, card["path"]) else card["path"])
            written.settle(store)        # they may have been on the list of a world's people without a card
            print(f"[{time.strftime('%H:%M')}] dashboard  Imported {loaded['name']} from {card['path']} "
                  f"({len(loaded['lore'])} lore entries)", flush=True)
            self._json(200, {"id": cid, "name": loaded["name"]})

        def _remove_card(self) -> None:
            """The Add page's Remove: delete a card file that was sent from the browser and that no
            character has been made from. The request names one of the files that are waiting."""
            body = self._object()
            if body is None:
                return
            card = next((c for c in waiting_cards(store, card_folders, card_files) if c["file"] == body.get("file")), None)
            if not card:
                return self._error(404, "no such card file waiting to be added")
            if not was_sent(card):
                return self._error(400, f"{card['file']} is in the cards folder on the server: delete it there")
            try:
                Path(card["path"]).unlink(missing_ok=True)
            except OSError as e:
                return self._error(500, f"{card['file']} could not be deleted: {e.strerror or e}")
            print(f"[{time.strftime('%H:%M')}] dashboard  Card file removed: {card['path']}", flush=True)
            self._json(200, {"removed": card["file"]})

        def _write_card(self) -> None:
            """The Add page's "have the model write one": one part of a new card, written by the model
            from the user's few words and the parts written so far. Nothing is kept here: the page
            holds the card until it is saved, and then sends it as a card file like any other."""
            body = self._object()
            if body is None:
                return
            if not engine or isinstance(engine.main, DemoModel):
                return self._error(409, "no model server is set, and the demo model cannot write a card: "
                                        "give a model server on the Settings page first")
            text = lambda key, most: str(body.get(key) or "").strip()[:most]
            name, part = " ".join(text("name", 60).split()), body.get("part")
            parts = body.get("parts") if isinstance(body.get("parts"), dict) else {}
            if not name:
                return self._error(400, "a name for the character, please")
            user = written.called(store, text("world", 80), calls_you())
            if part == "file":      # the finished card, as the file the upload takes
                if not str(parts.get("description") or "").strip():
                    return self._error(400, "the card needs at least a description")
                return self._json(200, {"card": writer.card_file(name, parts, user, text("world", 80))})
            if part not in writer.PARTS:
                return self._error(400, "no such part of a card")
            so_far = {p: str(parts.get(p) or "")[:6000] for p in writer.PARTS}
            try:
                made = writer.write(engine.main, name, text("idea", 3000), part, so_far, user)
            except (ModelError, ValueError) as e:
                return self._error(502, f"the model did not write it: {e}"[:300])
            print(f"[{time.strftime('%H:%M')}] dashboard  wrote the {writer.PARTS[part][0].lower()} of a card for {name}",
                  flush=True)
            self._json(200, {"part": part, "text": made})

        def _people(self) -> dict:
            """Who the characters have spoken of that has no card yet."""
            waiting = [c.get("name", "") for c in waiting_cards(store, card_folders, card_files)]
            return mentioned.view(store, calls_you(), waiting)

        def _worlds(self) -> dict:
            seen = written.view(store)
            for w in seen["worlds"]:       # what they are called while the user has not said, for the page to show
                w["folk"] = [{**f, "seems": written.folk_called({**f, "pronouns": ""})} for f in w["folk"]]
            return {**seen, "user": calls_you(), "scale": written.SCALE, "steps": written.STEPS, "work": cast.view() if cast else {"busy": False}}

        def _world(self, do: str) -> None:
            """The World page's buttons: Save, Remove for a world nobody lives in, and those of its cast:
            have people proposed, throw the proposals away, write cards for some of them, and stop."""
            body = self._object()
            if body is None:
                return
            if do in ("cast", "cards") and (not cast or isinstance(engine.main, DemoModel)):
                return self._error(409, "no model server is set, and the demo model cannot do this: "
                                        "give a model server on the Settings page first")
            which = str(body.get("key") or "")
            try:
                if do == "cast":
                    count = body.get("count")
                    if type(count) is not int or not 1 <= count <= casting.MOST:
                        raise ValueError(f"from 1 to {casting.MOST} people at a time")
                    cast.suggest(which, count, str(body.get("wish") or "").strip()[:1000])
                    return self._json(200, self._worlds())
                if do == "cards":
                    ids = body.get("ids")
                    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
                        raise ValueError("choose who to write a card for")
                    cast.write(which, ids, body.get("mini") is True)
                    return self._json(200, self._worlds())
                if do == "stop":
                    if cast:
                        cast.stop()
                    return self._json(200, self._worlds())
                if do == "forget-ideas":
                    written.keep_ideas(store, which, None)
                    return self._json(200, self._worlds())
                if do == "remove":
                    name = written.remove(store, str(body.get("key") or ""))
                    print(f"[{time.strftime('%H:%M')}] dashboard  world removed: {name}", flush=True)
                    return self._json(200, self._worlds())
                saved = written.save(store, body)
            except KeyError:
                return self._error(404, "no such world")
            except ValueError as e:
                return self._error(400, str(e))
            except RuntimeError as e:
                return self._error(409, str(e))
            print(f"[{time.strftime('%H:%M')}] dashboard  world saved: {saved}", flush=True)
            self._json(200, {**self._worlds(), "saved": saved})

        def _find_people(self) -> None:
            """The Add page's "Look for people": read one character through for the people they mention.
            One at a time, so the page can say how far it has got."""
            body = self._object()
            if body is None:
                return
            if not engine or isinstance(engine.main, DemoModel):
                return self._error(409, "no model server is set, and the demo model cannot read them: "
                                        "give a model server on the Settings page first")
            cid = body.get("id")
            if type(cid) is not int or cid not in {c["id"] for c in store.list_characters()}:
                return self._error(404, "no such character")
            name = store.get_character(cid)["name"]
            try:
                count = mentioned.find(store, engine.main, cid, calls_you())
            except (ModelError, ValueError) as e:
                return self._error(502, f"{name} could not be read through: {e}"[:300])
            print(f"[{time.strftime('%H:%M')}] dashboard  read {name} through for people they mention: {count}", flush=True)
            self._json(200, self._people())

        def _dismiss_person(self) -> None:
            """The Add page's "Not this one": never suggest this person again from these characters."""
            body = self._object()
            if body is None:
                return
            here = {c["id"] for c in store.list_characters()}
            by = body.get("by") if isinstance(body.get("by"), list) else []
            by = [cid for cid in by if type(cid) is int and cid in here]
            name = " ".join(str(body.get("name") or "").split())[:60]
            if not by or not name:
                return self._error(400, "say who, and who mentioned them")
            mentioned.dismiss(store, by, name)
            self._json(200, self._people())

        def _avatar(self, cid: str) -> None:
            """The Settings tab's buttons for a character's own picture: draw one now, go back to the
            card's, have none, or say whether it is to change with what they have and the time of year.
            A picture file sent in place of JSON becomes their picture, and is left as it is."""
            kind = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if kind.startswith("image/"):
                length = int(self.headers.get("Content-Length") or 0)
                if length > 8_000_000:
                    self._discard(length)
                    return self._error(413, "that picture is over 8 MB")
                raw = self.rfile.read(length)
                if not avatars or not cid.isdigit() or int(cid) not in {c["id"] for c in store.list_characters()}:
                    return self._error(404, "no such character")
                try:
                    avatars.upload(int(cid), raw)
                except (PictureError, OSError):
                    return self._error(400, "that is not a picture PACh can keep: a PNG, JPEG or WebP file, please")
                print(f"[{time.strftime('%H:%M')}] dashboard  a picture of {store.get_character(int(cid))['name']} was sent",
                      flush=True)
                return self._json(200, {"avatar": avatars.view(int(cid), card_files.get(int(cid)))})
            body = self._object()
            if body is None:
                return
            if not avatars or not cid.isdigit() or int(cid) not in {c["id"] for c in store.list_characters()}:
                return self._error(404, "no such character")
            cid, do = int(cid), body.get("do")
            if do == "upload":
                return self._error(400, "send the picture itself, as a PNG, JPEG or WebP file")
            if do == "none":            # no picture at all: their initial, and none drawn in its place
                avatars.forget(cid)
                avatars._keep(cid, auto=False)
            elif do == "draw":
                if not talk.painter:
                    return self._error(409, "no image server is linked: give one on the Settings page")
                if not avatars.draw(cid, _local(store.clock.now()).date(), forced=True):
                    return self._error(409, "a picture of them is already being drawn")
            elif do == "card":
                if not avatars.from_card(cid, card_files.get(cid)):
                    return self._error(409, "their card file is not a picture")
                avatars._keep(cid, auto=False)
            elif do == "auto" and isinstance(body.get("on"), bool):
                avatars._keep(cid, auto=body["on"])
            else:
                return self._error(400, "nothing to do")
            self._json(200, {"avatar": avatars.view(cid, card_files.get(cid))})

        def _upload_card(self) -> None:
            """The dashboard's upload: a card file sent from the browser, kept in the record's own cards
            folder. It only saves the file; the character is added with Add, like any other card file.
            The file's name is made here from the character's name, never taken from the request."""
            kind = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
            length = int(self.headers.get("Content-Length") or 0)
            if length > 8_000_000:
                self._discard(length)
                return self._error(413, "that file is over 8 MB")
            data = self.rfile.read(length)
            ext = next((e for e, k in CARD_KINDS.items() if k == kind), None)
            if not uploads or not ext:
                return self._error(415, "send a character card: a .json or .png file")
            folder = Path(uploads)
            folder.mkdir(parents=True, exist_ok=True)
            incoming = folder / f".incoming-{threading.get_ident()}"
            incoming.write_bytes(data)
            try:
                card = load_card(incoming)
            except Exception as e:
                incoming.unlink(missing_ok=True)
                return self._error(400, f"that is not a character card PACh can read: {type(e).__name__}: {e}"[:300])
            target = card_place(folder, card["name"], ext)
            incoming.replace(target)
            cid = store.find_character(card["name"])
            if cid is not None:
                card_files[cid] = str(target)       # theirs from now on, for reading the card again
            print(f"[{time.strftime('%H:%M')}] dashboard  Card uploaded for {card['name']}: {target}", flush=True)
            self._json(200, {"file": target.name, "name": card["name"], "exists": cid is not None})

        def _remove(self, cid: str) -> None:
            """The dashboard's Remove. It cannot be undone, so the request has to say the character's
            name, as JSON: the name typed into the box, which a stray click or another page cannot send."""
            raw = self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 10_000))
            if not engine or not cid.isdigit() or int(cid) not in {c["id"] for c in store.list_characters()}:
                return self._error(404, "no such character")
            if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                return self._error(415, "send JSON")
            try:
                given = json.loads(raw)
            except ValueError:
                given = None
            name = store.get_character(int(cid))["name"]
            if not isinstance(given, dict) or given.get("name") != name:
                return self._error(400, f"to remove {name}, send their name exactly")
            engine.remove(int(cid))
            mentioned.forget(store, int(cid))
            written.forget(store, int(cid))
            if talk:
                talk.forget(int(cid))
            if avatars:
                avatars.forget(int(cid))
            card_files.pop(int(cid), None)
            print(f"[{time.strftime('%H:%M')}] dashboard  {name} removed for good", flush=True)
            self._json(200, {"removed": name})

        def _start_over(self, cid: str) -> None:
            """The dashboard's Start over. It cannot be undone, so, as with Remove, the request has to
            say the character's name, as JSON. {"name", "keep_pinned"}: pinned memories stay unless
            keep_pinned is false."""
            raw = self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 10_000))
            if not engine or not cid.isdigit() or int(cid) not in {c["id"] for c in store.list_characters()}:
                return self._error(404, "no such character")
            if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                return self._error(415, "send JSON")
            try:
                given = json.loads(raw)
            except ValueError:
                given = None
            name = store.get_character(int(cid))["name"]
            if not isinstance(given, dict) or given.get("name") != name:
                return self._error(400, f"to start {name} over, send their name exactly")
            keep = given.get("keep_pinned", True)
            if not isinstance(keep, bool):
                return self._error(400, '"keep_pinned" is true or false')
            engine.start_over(int(cid), keep)
            mentioned.forget(store, int(cid), dismissed=False)
            if talk:
                talk.forget(int(cid))
            print(f"[{time.strftime('%H:%M')}] dashboard  {name} started over"
                  f"{'' if keep else ', pinned memories included'}", flush=True)
            self._json(200, {"started_over": name, "kept_pinned": keep})

        def _pause(self, cid: str, paused: bool) -> None:
            """The dashboard's pause button. Like the lore button, it takes nothing from the request."""
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if not engine or not cid.isdigit() or int(cid) not in {c["id"] for c in store.list_characters()}:
                return self._error(404, "no such character")
            if engine.set_paused(int(cid), paused):
                name = store.get_character(int(cid))["name"]
                print(f"[{time.strftime('%H:%M')}] dashboard  {name} {'paused' if paused else 'resumed'}", flush=True)
            self._json(200, {"status": store.get_character(int(cid))["status"]})

        def _forget(self, cid: str, what: str, item: str) -> None:
            """The dashboard's forget buttons: one lasting memory, or one of her notes about her day.
            The request names only which one; nothing else is taken from it."""
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if not cid.isdigit() or not item.isdigit() or int(cid) not in {c["id"] for c in store.list_characters()}:
                return self._error(404, "no such character")
            c, n = int(cid), int(item)
            if what == "memories":
                found = next((m for m in store.memories(c) if m["id"] == n), None)
                if found:
                    store.close_memory(c, n, "forgotten")
            elif what == "ahead":
                found = store.drop_ahead(c, n)       # and what it has turned into, if she has not raised it yet
            elif what == "told":
                # Something she said of her own life, no longer held to. The message it was said in stays.
                found = next((t for t in store.told(c) if t["id"] == n), None)
                if found:
                    store.delete_told(c, told_id=n)
            elif what == "dreams":
                found = store.dream(c, n)
                if found:
                    store.delete_dream(c, n)
            else:
                found = store.life_note(c, n)
                if found:
                    store.delete_told(c, event_id=n)      # and her having told the user about it
                    store.delete_life_note(c, n)
            if not found:
                return self._error(404, {"memories": "no such memory", "ahead": "nothing of that number is being kept",
                                         "told": "nothing of that number is being kept"}
                                   .get(what, "no such note"))
            name = store.get_character(c)["name"]
            kind = {"memories": "a memory", "ahead": "something to ask after",
                    "told": "something they had said of their own life", "dreams": "a dream"}.get(what, "a note")
            print(f"[{time.strftime('%H:%M')}] dashboard  {name} forgot {kind}: "
                  f"{found['text'][:120]}", flush=True)
            self._json(200, {"forgotten": found["text"]})

        def _mark(self, cid: str, item: str, mark: str) -> None:
            """The dashboard's "more like this" and "not like this" on something a character wrote.
            The request names only which one and which mark; nothing else is taken from it."""
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if (mark not in ("good", "bad", "none") or not cid.isdigit() or not item.isdigit()
                    or int(cid) not in {c["id"] for c in store.list_characters()}):
                return self._error(404, "no such character or mark")
            found = store.set_mark(int(cid), int(item), None if mark == "none" else mark)
            if not found:
                return self._error(404, "no such note or line of theirs")
            name = store.get_character(int(cid))["name"]
            verdict = {"good": "more like this", "bad": "not like this", "none": "mark removed"}[mark]
            print(f"[{time.strftime('%H:%M')}] dashboard  {name}, {verdict}: {found['text'][:120]}", flush=True)
            self._json(200, {"mark": None if mark == "none" else mark})

        def do_POST(self):
            """Answer a request, and leave nothing of it unread: on a connection that is kept, what is
            left would be taken for the start of the next one."""
            given = self.headers.get("Content-Length") or "0"
            if not given.isdigit():
                self.close_connection = True
                return self._error(400, "how long is it?")
            whole, self.rfile = self.rfile, Body(self.rfile, int(given))
            try:
                if self._from_elsewhere():
                    self._error(403, "that came from another website")
                else:
                    self._post()
            finally:
                left, self.rfile = self.rfile, whole
                if left.left > 64_000_000 or not left.drain():
                    self.close_connection = True

        def _from_elsewhere(self) -> bool:
            """Whether another website, open in the user's browser, is reaching for this PACh. Browsers say
            so themselves on https; on plain http they only name the site. Chat clients say neither."""
            site = self.headers.get("Sec-Fetch-Site", "").lower()
            if site:
                return site == "cross-site"
            origin = self.headers.get("Origin")
            if not origin or secret():      # with a password, the sign-in cookie is not sent for other sites
                return False
            host = lambda s: (urllib.parse.urlsplit(s if "//" in s else "//" + s).hostname or "").lower()
            try:
                return host(origin) not in {host(self.headers.get(h) or "") for h in ("Host", "X-Forwarded-Host")} - {""}
            except ValueError:
                return True

        def _post(self):
            path = self.path.split("?")[0].rstrip("/")
            if path == "/api/login":        # the one thing that may be asked without being signed in
                return self._login()
            if not self._allowed():
                return
            if path == "/api/logout":
                self._discard(0)
                return self._sign(None, {"signed_in": False})
            if path in ("/api/push/subscribe", "/api/push/unsubscribe", "/api/push/test", "/api/push/pending"):
                return self._push(path.rsplit("/", 1)[1])
            parts = path.split("/")
            if (len(parts) == 8 and parts[:3] == ["", "api", "characters"] and parts[4] == "events"
                    and parts[6] == "mark"):
                return self._mark(parts[3], parts[5], parts[7])
            if (len(parts) == 7 and parts[:3] == ["", "api", "characters"] and parts[4] in ("memories", "notes", "ahead", "told", "dreams")
                    and parts[6] == "forget"):
                return self._forget(parts[3], parts[4], parts[5])
            if path.startswith("/api/characters/") and path.endswith(("/pause", "/resume")):
                return self._pause(path.split("/")[3], path.endswith("/pause"))
            if path == "/api/looked":       # the Everyone page has been opened: what is new is new since now
                sent = self.headers.get("Content-Length") or "0"
                body = self._object() if sent.isdigit() and int(sent) else {}
                if body is None:
                    return
                now, which = store._now(), body.get("world")
                looked = {"at": now, "in": {}}
                if isinstance(which, str):      # one world's people only: the news of the others is still news
                    kept, there = store.setting("looked") or {}, {"", *(w["key"] for w in written.view(store)["worlds"])}
                    looked = {"at": kept.get("at") or now, "in": {k: t for k, t in {**(kept.get("in") or {}), which: now}.items() if k in there}}
                store.set_setting("looked", looked)
                return self._json(200, {"looked": looked["at"], "looked_in": looked["in"]})
            if path == "/api/setup":
                return self._setup()
            if path == "/api/wizard":       # the first steps have been gone through, or passed over
                if self._object() is None:
                    return
                store.set_setting("wizard", {"done": True})
                return self._json(200, {"done": True})
            if path == "/api/password":
                return self._password()
            if path == "/api/settings/behaviour":
                return self._save_behaviour()
            if path == "/api/settings/model":
                return self._save_model()
            if path == "/api/settings/model/test":
                return self._test_model()
            if path == "/api/settings/notify":
                return self._save_notify()
            if path == "/api/settings/notify/test":
                return self._test_notify()
            if path == "/api/settings/voice":
                return self._save_voice()
            if path == "/api/settings/voice/test":
                return self._test_voice()
            if path == "/api/voice/sample":
                return self._sample_voice()
            if len(parts) == 7 and parts[:3] == ["", "api", "characters"] and parts[4:6] == ["chat", "voice"]:
                return self._speak(parts[3], parts[6])
            if path == "/api/settings/pictures":
                return self._save_pictures()
            if path == "/api/settings/pictures/test":
                return self._test_pictures()
            if path == "/api/cards/add":
                return self._add_card()
            if path == "/api/cards/upload":
                return self._upload_card()
            if path == "/api/cards/remove":
                return self._remove_card()
            if path == "/api/cards/write":
                return self._write_card()
            if path in ("/api/worlds/save", "/api/worlds/remove", "/api/worlds/cast", "/api/worlds/cards", "/api/worlds/stop",
                        "/api/worlds/forget-ideas"):
                return self._world(path.rsplit("/", 1)[1])
            if path == "/api/people/find":
                return self._find_people()
            if path == "/api/people/dismiss":
                return self._dismiss_person()
            if len(parts) == 5 and parts[:3] == ["", "api", "characters"] and parts[4] == "remove":
                return self._remove(parts[3])
            if len(parts) == 5 and parts[:3] == ["", "api", "characters"] and parts[4] == "avatar":
                return self._avatar(parts[3])
            if (len(parts) == 5 and parts[:3] == ["", "api", "characters"]
                    and parts[4].replace("-", "_") in store.SWITCHES):       # one of their own on-or-off settings
                body, name = self._object(), parts[4].replace("-", "_")
                if body is None:
                    return
                if not parts[3].isdigit() or int(parts[3]) not in {c["id"] for c in store.list_characters()}:
                    return self._error(404, "no such character")
                if not isinstance(body.get("on"), bool):
                    return self._error(400, "on is true or false")
                store.set_switch(int(parts[3]), name, body["on"])
                return self._json(200, {name: body["on"]})
            if len(parts) == 5 and parts[:3] == ["", "api", "characters"] and parts[4] == "reach":
                body = self._object()           # how often they are prompted to write first
                if body is None:
                    return
                if not parts[3].isdigit() or int(parts[3]) not in {c["id"] for c in store.list_characters()}:
                    return self._error(404, "no such character")
                if body.get("how") not in store.REACHES:
                    return self._error(400, f"how is one of: {', '.join(store.REACHES)}")
                store.set_reach(int(parts[3]), body["how"])
                return self._json(200, {"reach": body["how"]})
            if len(parts) == 6 and parts[:3] == ["", "api", "characters"] and parts[4:] == ["chat", "seen"]:
                # The chat page is open and looked at: everything said so far has been seen.
                self._discard(int(self.headers.get("Content-Length") or 0))
                if not parts[3].isdigit() or int(parts[3]) not in {c["id"] for c in store.list_characters()}:
                    return self._error(404, "no such character")
                return self._json(200, {"seen": store.mark_seen(int(parts[3]))["line"]})
            if len(parts) == 5 and parts[:3] == ["", "api", "characters"] and parts[4] == "startover":
                return self._start_over(parts[3])
            if len(parts) == 5 and parts[:3] == ["", "api", "characters"] and parts[4] == "reimport":
                return self._reimport(parts[3])
            if len(parts) == 5 and parts[:3] == ["", "api", "characters"] and parts[4] == "lore":
                return self._edit_lore(parts[3])
            if len(parts) == 5 and parts[:3] == ["", "api", "characters"] and parts[4] == "resting":
                return self._lift_resting(parts[3])
            if len(parts) == 5 and parts[:3] == ["", "api", "characters"] and parts[4] == "belongings":
                return self._edit_things(parts[3])
            if len(parts) == 5 and parts[:3] == ["", "api", "characters"] and parts[4] == "card":
                return self._edit_card(parts[3])
            if len(parts) == 5 and parts[:3] == ["", "api", "characters"] and parts[4] == "day":
                return self._day(parts[3])
            if len(parts) == 5 and parts[:3] == ["", "api", "characters"] and parts[4] == "limits":
                return self._limits(parts[3])
            if len(parts) == 5 and parts[:3] == ["", "api", "characters"] and parts[4] == "chat":
                return self._talk(parts[3], "send")
            if (len(parts) == 6 and parts[:3] == ["", "api", "characters"] and parts[4] == "chat"
                    and parts[5] in ("again", "edit")):
                return self._talk(parts[3], parts[5])
            if len(parts) == 7 and parts[:3] == ["", "api", "characters"] and parts[4:6] == ["chat", "lines"]:
                return self._talk(parts[3], "reword", parts[6])
            if (len(parts) == 8 and parts[:3] == ["", "api", "characters"] and parts[4:6] == ["chat", "lines"]
                    and parts[7] == "remove"):
                return self._talk(parts[3], "remove", parts[6])
            if (len(parts) == 8 and parts[:3] == ["", "api", "characters"] and parts[4:6] == ["chat", "pictures"]
                    and parts[7] == "again"):
                return self._repaint(parts[3], parts[6])
            if (parts[:3] == ["", "api", "groups"] and all(p.isdigit() for p in parts[3:4] + parts[5:6])
                    and (len(parts) in (3, 4) or (len(parts) == 5 and parts[4] in ("speak", "again", "remove", "bring", "dismiss", "place", "end"))
                         or (len(parts) == 6 and parts[4] == "lines"))):
                return self._group(parts)
            if path.startswith("/api/characters/") and path.endswith("/refresh-lore"):
                return self._refresh_lore(path.split("/")[3])
            if path not in ("/v1/chat/completions", "/chat/completions"):
                return self._error(404, "not found")
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            except (ValueError, TypeError):
                return self._error(400, "body must be JSON")
            characters = store.list_characters()
            cid = store.find_character(str(body.get("model", "")))
            if cid is None and len(characters) == 1:   # clients often send a placeholder model name
                cid = characters[0]["id"]
            if cid is None:
                return self._error(404, f"no character named {body.get('model')!r}")
            name = store.get_character(cid)["name"]

            result = engine.chat(cid, body.get("messages") or [])
            if result.outcome == "out_of_budget":
                text = f"({name} has used today's chat budget and will be back after the daily reset.)"
            elif result.outcome != "replied":
                print(f"[{time.strftime('%H:%M')}] chat       {name}: FAILED: {result.error or result.outcome}",
                      flush=True)
                return self._error(502, result.error or "chat failed")
            else:
                text = result.reply or ""
            if not text.startswith(("(PACh:pending", "(PACh:ok")):   # the extension asks every minute
                print(f"[{time.strftime('%H:%M')}] chat       {name}: {text[:90]!r}  ({result.tokens} tok)",
                      flush=True)

            base = {"id": f"chatcmpl-pach-{result.tick_id}", "created": int(time.time()), "model": name}
            if body.get("stream"):
                # The reply is generated whole, then sent as one chunk in the streaming format.
                chunks = [
                    {**base, "object": "chat.completion.chunk", "choices": [
                        {"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]},
                    {**base, "object": "chat.completion.chunk", "choices": [
                        {"index": 0, "delta": {}, "finish_reason": "stop"}]},
                ]
                payload = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
                self._send(200, payload.encode(), "text/event-stream")
            else:
                self._json(200, {**base, "object": "chat.completion", "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": result.tokens}})

    return ThreadingHTTPServer((host, port), Handler)


def run_scheduler(scheduler: Scheduler, stop: threading.Event, interval: float = 20,
                  notifier: Notifier | None = None, nightly=None, avatars: Avatars | None = None,
                  card_files: dict | None = None) -> None:
    while not stop.is_set():
        try:
            made = nightly() if nightly else None      # tonight's snapshot, once it is due
            if made:
                print(f"[{time.strftime('%H:%M')}] snapshot   {made['name']} ({made['size'] / 1_000_000:.1f} MB)"
                      + (f"; let go of {', '.join(made['removed'])}" if made["removed"] else ""), flush=True)
        except Exception as e:      # a full disk must not stop the characters' days
            print(f"snapshot error: {type(e).__name__}: {e}", flush=True)
        try:
            if avatars:             # a picture of each of them, drawn again when what it shows has changed
                avatars.sweep(scheduler.clock.now(), card_files)
        except Exception as e:
            print(f"avatar error: {type(e).__name__}: {e}", flush=True)
        try:
            with background():      # all of it gives way to someone talking, and waits longer for the model
                scheduler.run_due()
                papers = scheduler.engine.write_papers()
            for paper in papers:
                print(f"[{time.strftime('%H:%M')}] paper      {paper['place']}: {paper['headline']}", flush=True)
            if notifier:
                notifier.sweep(papers)
        except Exception as e:  # keep the loop alive; the next pass retries
            print(f"scheduler error: {type(e).__name__}: {e}", flush=True)
        stop.wait(interval)


def import_cards(store: RecordStore, paths: list[str], user_name: str, refresh: bool = False,
                 whole: bool = False) -> dict[int, str]:
    """Import each card whose character is new; with refresh, update the lore of the others; with
    whole, their whole card.

    Returns which file belongs to which character, for refreshing later from the dashboard.
    """
    files: dict[int, str] = {}
    for path in paths:
        card = load_card(path)
        calls = written.called(store, card["world"], user_name)
        card = load_card(path, calls)
        cid = store.find_character(card["name"])
        if cid is None:
            cid = store.create_character(card["name"], card, CharacterConfig(user_name=calls))
            print(f"Imported {card['name']} from {path} ({len(card['lore'])} lore entries)")
        elif whole:
            changed = reimport_card(store, cid, path)
            print(f"Read {card['name']}'s card again from {path} (changed: {', '.join(changed) or 'nothing'})")
        elif refresh:
            before, after = refresh_lore(store, cid, path)
            print(f"Refreshed {card['name']}'s lore from {path} ({before} -> {after} entries)")
        files[cid] = path
    return files


def card_paths(given: list[str]) -> list[str]:
    """The card files named at start-up. Each --card may hold several, separated by commas, because a
    compose file can only pass one value per setting: --card cards/first.json,cards/second.json"""
    return [p.strip() for value in given for p in value.split(",") if p.strip()]


def main() -> None:
    on = lambda name: os.environ.get(name, "").lower() in ("1", "true", "yes")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"PACh {__version__}")
    ap.add_argument("--dir", default="data/live", help="database and workspace folder")
    ap.add_argument("--card", action="append", default=[], help="card to import (JSON or PNG); repeatable, or several separated by commas")
    ap.add_argument("--cards-dir", default="cards", metavar="FOLDER",
                    help="folder of card files (default: cards). The dashboard lists the ones not yet imported, "
                         "to add with a click; nothing in it is imported by itself")
    ap.add_argument("--user-name", default="the user", help="what the character calls you")
    ap.add_argument("--refresh-lore", action="store_true",
                    default=os.environ.get("PACH_REFRESH_LORE", "").lower() in ("1", "true", "yes"),
                    help="for characters already imported, replace their lore entries with the ones in "
                         "the --card file (memories, history and the description are kept); "
                         "also PACH_REFRESH_LORE=1")
    ap.add_argument("--refresh-card", action="store_true", default=on("PACH_REFRESH_CARD"),
                    help="for characters already imported, replace their whole card (description, personality, "
                         "scenario, example lines and lore) with the --card file, overwriting edits made on "
                         "the dashboard; memories and history are kept; also PACH_REFRESH_CARD=1")
    ap.add_argument("--base-url", help="OpenAI-compatible model endpoint; omit to use the demo model")
    ap.add_argument("--model", default="local")
    ap.add_argument("--triage-model", help="defaults to --model")
    ap.add_argument("--api-key")
    ap.add_argument("--model-wait", type=float, metavar="SECONDS",
                    default=float(os.environ.get("PACH_MODEL_WAIT") or 300),
                    help="how long to wait for the model server's reply before giving up (default 300). Raise it "
                         "when the server is shared, since it answers one request at a time. Work a character does "
                         "in their own time waits twice as long. Also the PACH_MODEL_WAIT environment variable.")
    ap.add_argument("--ntfy-url", default=os.environ.get("PACH_NTFY_URL", "").strip() or None, metavar="URL",
                    help="an ntfy server to send notifications through when a character writes first, like "
                         "http://192.168.1.50:8090; also PACH_NTFY_URL. An access token goes in PACH_NTFY_TOKEN")
    ap.add_argument("--ntfy-topic", default=os.environ.get("PACH_NTFY_TOPIC", "").strip() or None, metavar="TOPIC",
                    help="the ntfy topic to publish to, which the phone is subscribed to; also PACH_NTFY_TOPIC")
    ap.add_argument("--public-url", default=os.environ.get("PACH_PUBLIC_URL", "").strip() or None, metavar="URL",
                    help="this PACh's own address as the phone reaches it, so a tap on a notification opens "
                         "the right page; also PACH_PUBLIC_URL")
    ap.add_argument("--chat-params", metavar="JSON",
                    help="extra fields sent with chat requests, e.g. '{\"rep_pen\": 1.15, \"temperature\": 0.9}'")
    ap.add_argument("--json-mode", action="store_true",
                    default=os.environ.get("PACH_JSON_MODE", "").lower() in ("1", "true", "yes"),
                    help="have the server hold wake-up and reflection replies to their JSON shape "
                         "(KoboldCpp, llama.cpp); also PACH_JSON_MODE=1")
    ap.add_argument("--sleep", default="0-7", metavar="FROM-UNTIL",
                    help="hours of this machine's clock when characters nobody is talking to are asleep "
                         "(default 0-7); 'off' for never")
    ap.add_argument("--night-events", type=float, default=0.02, metavar="CHANCE",
                    help="chance, per hour asleep, that something wakes a character (default 0.02; 0 for never)")
    ap.add_argument("--arc-days", default="2-4", metavar="FROM-TO",
                    help="each unfinished thing in a character's life moves a step every so many days "
                         "(default 2-4); 'off' to leave their lives as the card has them")
    ap.add_argument("--peer-messages", type=int, default=int(os.environ.get("PACH_PEER_MESSAGES") or 3), metavar="N",
                    help="characters with a bond in the same world can get in touch with each other, each at "
                         "most this many times a day (default 3); 0 turns it off; also PACH_PEER_MESSAGES")
    ap.add_argument("--meetings", type=int, default=int(os.environ.get("PACH_MEETINGS") or 1), metavar="N",
                    help="characters with a bond can also arrange to meet in person, each at most this many "
                         "times a day (default 1); 0 turns it off; also PACH_MEETINGS")
    ap.add_argument("--no-mood", action="store_true",
                    help="do not ask characters how they feel after something has happened")
    ap.add_argument("--no-visits", action="store_true",
                    help="do not work out from what you say whether you are with a character in person")
    ap.add_argument("--no-rhythm", action="store_true",
                    help="do not give characters an ordinary day (what they are usually doing at each hour)")
    ap.add_argument("--voice-url", default=os.environ.get("PACH_VOICE_URL", "").strip(), metavar="URL",
                    help="a Kokoro text-to-speech server (Kokoro-FastAPI), e.g. http://192.168.1.50:8880: characters "
                         "can then send voice notes on the chat page; also PACH_VOICE_URL")
    ap.add_argument("--image-url", default=os.environ.get("PACH_IMAGE_URL", "").strip() or None, metavar="URL",
                    help="a Stable Diffusion server with the AUTOMATIC1111 API (A1111, Forge, SD.Next, or KoboldCpp "
                         "with an image model), e.g. http://192.168.1.50:7860: characters can then send pictures "
                         "on the chat page; also PACH_IMAGE_URL")
    ap.add_argument("--image-params", default=os.environ.get("PACH_IMAGE_PARAMS", "").strip() or None, metavar="JSON",
                    help="extra fields sent with every picture request, e.g. "
                         "'{\"width\": 832, \"height\": 1216, \"steps\": 28, \"cfg_scale\": 6, "
                         "\"sampler_name\": \"Euler a\"}'; also PACH_IMAGE_PARAMS")
    ap.add_argument("--image-style", default=os.environ.get("PACH_IMAGE_STYLE", ""), metavar="WORDS",
                    help="put in front of every picture's prompt: the look of the pictures, or the quality words "
                         "your image model wants; also PACH_IMAGE_STYLE")
    ap.add_argument("--image-negative", default=os.environ.get("PACH_IMAGE_NEGATIVE") or None, metavar="WORDS",
                    help="the negative prompt sent with every picture, in place of PACh's own; also PACH_IMAGE_NEGATIVE")
    ap.add_argument("--picture-chance", type=float, default=float(os.environ.get("PACH_PICTURE_CHANCE") or 0.25),
                    metavar="CHANCE",
                    help="chance that a message a character starts on her own comes with a picture (default 0.25; "
                         "0 for only when she says she is sending one); also PACH_PICTURE_CHANCE")
    ap.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 to accept other machines; set a password with it")
    ap.add_argument("--password-file", metavar="FILE",
                    help="file holding the password every request must carry: the dashboard asks for it, and "
                         "SillyTavern sends it as the API key. Also the PACH_PASSWORD environment variable.")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--workspace", action="store_true", help="also give characters the file tools")
    args = ap.parse_args()
    print(f"PACh {__version__}", flush=True)

    password = os.environ.get("PACH_PASSWORD", "").strip()
    if args.password_file:
        password = Path(args.password_file).expanduser().read_text("utf-8").strip()
        if not password:
            raise SystemExit(f"{args.password_file} is empty: put the password in it, on one line.")

    root = Path(args.dir)
    root.mkdir(parents=True, exist_ok=True)
    clock = SystemClock()
    store = RecordStore(root / "pach.db", clock)
    card_files = import_cards(store, card_paths(args.card), args.user_name, args.refresh_lore, args.refresh_card)
    card_folders, uploads = [args.cards_dir], root / "cards"
    waiting_cards(store, [uploads, *card_folders], card_files)      # files for characters named in no --card
    if not store.list_characters():
        print("No characters yet. Add one on the dashboard, or start with --card path/to/card.json (or .png).")

    try:
        chat_params = json.loads(args.chat_params) if args.chat_params else {}
        if not isinstance(chat_params, dict):
            raise ValueError("not a JSON object")
    except ValueError as e:
        raise SystemExit(f'--chat-params must be a JSON object, like {{"temperature": 0.9}}: {e}')
    # What the flags and the .env file say about the model; the dashboard's Settings page can change
    # it, and what was saved there is kept in the record and wins. The API key stays a flag.
    model_started = model_from_start(args.base_url, args.model, args.triage_model, args.json_mode, chat_params)
    model_now, _ = model_settings(store, model_started)
    if not 30 <= args.model_wait <= 3600:
        raise SystemExit("--model-wait (PACH_MODEL_WAIT) is a number of seconds from 30 to 3600")
    OpenAICompatBackend.WAIT = args.model_wait
    main_model, triage_model = build_models(model_now, args.api_key, model_started["url"])
    if not model_now["url"]:
        print("No model server is set (--base-url, or the dashboard's Settings page): using the built-in demo model.")
    elif model_now["url"] != model_started["url"] or model_now["model"] != model_started["model"]:
        print(f"Replies come from {model_now['model']} at {model_now['url']}, as saved on the dashboard's Settings page.")
    engine = TickEngine(store, clock, main_model, triage_model, root / "workspaces",
                        default_tools(workspace=args.workspace))

    # What the flags say about how characters behave; the Settings page can change it, as above.
    try:
        behaviour_started = behaviour_from_start(args.sleep, args.night_events, args.arc_days, args.peer_messages,
                                                 not args.no_mood, not args.no_rhythm, not args.no_visits, args.user_name,
                                                 args.meetings)
    except ValueError:
        raise SystemExit("--sleep takes two hours like 0-7 and --arc-days two numbers of days like 2-4, or 'off'")
    apply_behaviour(store, engine, behaviour_started)

    def show(wakeup: dict, r) -> None:
        if r.outcome == "asleep":      # hourly, all night; the feed says when she went to sleep
            return
        name = store.get_character(wakeup["character_id"])["name"]
        line = (f"[{time.strftime('%H:%M')}] {wakeup['trigger']:<10} {name}: {r.outcome} "
                f"{', '.join(r.actions) or '-'}  ({r.tokens} tok)")
        if r.error:
            line += f"\n    {r.error!r}"
        print(line, flush=True)

    # The characters' own time holds off while someone is being answered, or the model server is busy
    # with anyone's request: it may be shared with another person's PACh.
    patience = Patience(lambda: engine.talking, lambda: engine.main,
                        say=lambda line: print(f"[{time.strftime('%H:%M')}] {line}", flush=True))
    scheduler = Scheduler(store, engine, clock, on_tick=show, hold=patience)
    stop = threading.Event()
    # Notifications on the user's phone, by way of an ntfy server. The Settings page can change all but the token.
    try:
        notifier = Notifier(store, notify_from_start(args.ntfy_url, args.ntfy_topic, args.public_url),
                            os.environ.get("PACH_NTFY_TOKEN", "").strip(),
                            lambda line: print(line, flush=True), push.Pusher(store, root / "push.key"))
    except ValueError as e:
        raise SystemExit(f"--ntfy-url, --ntfy-topic or --public-url will not do: {e}")
    engine.hush = lambda hour: is_quiet(notifier.settings()[0], hour)     # nobody is prompted to write in the quiet hours
    # A copy of the record every night, kept beside it: the last three, and one from the week before.
    snapshot_folder = root / "snapshots"
    nightly = lambda: backup.nightly(store, snapshot_folder, clock.now(), engine.workspace_root, root / "avatars")
    try:
        image_params = json.loads(args.image_params) if args.image_params else {}
        if not isinstance(image_params, dict):
            raise ValueError("not a JSON object")
    except ValueError as e:
        raise SystemExit(f"--image-params (PACH_IMAGE_PARAMS) must be a JSON object, like "
                         f'{{"width": 832, "height": 1216}}: {e}')
    # What the flags and the .env file say about pictures; the dashboard's Settings page can change
    # any of it, and what was saved there is kept in the record and wins.
    pictures_started = from_start(args.image_url, image_params, args.image_style, args.image_negative,
                                  args.picture_chance)
    talk = Talk(store, engine, lambda line: print(f"[{time.strftime('%H:%M')}] {line}", flush=True),
                folder=root / "pictures")
    apply_picture_settings(store, talk, pictures_started)
    try:
        VOICE_STARTED["url"] = voices.check_settings({"url": args.voice_url})["url"]
    except ValueError as e:
        raise SystemExit(f"--voice-url (PACH_VOICE_URL): {e}")
    apply_voice_settings(store, talk)
    painter = talk.painter
    avatars = Avatars(store, talk, root / "avatars", lambda line: print(f"[{time.strftime('%H:%M')}] {line}", flush=True))
    threading.Thread(target=run_scheduler, args=(scheduler, stop, 20, notifier, nightly, avatars, card_files),
                     daemon=True).start()
    server = make_server(store, engine, args.host, args.port, card_files, password or None,
                         card_folders, uploads, args.user_name, talk, pictures_started,
                         model_started, args.api_key, behaviour_started, Account(root / "account.json"), notifier,
                         snapshot_folder, avatars)
    names = ", ".join(c["name"] for c in store.list_characters()) or "nobody yet"
    print(f"Serving {names} at http://{args.host}:{args.port}/v1  (dashboard: http://{args.host}:{args.port}/, "
          f"feed: http://{args.host}:{args.port}/feed, memories: http://{args.host}:{args.port}/memories)")
    if painter:
        print(f"Pictures are drawn by {painter.url}")
    if talk.speaker:
        print(f"Voice notes are spoken by {talk.speaker.url}")
    if password:
        print("A password is required: the dashboard asks for it, and SillyTavern sends it as the API key.")
    elif args.host not in ("127.0.0.1", "localhost", "::1"):
        print("No password is set. The dashboard asks whoever opens it first to choose a name and a password, so open "
              "it yourself before anyone else can. To set one from here instead: --password-file FILE, or PACH_PASSWORD.")

    def terminate(*_):   # `docker stop` sends SIGTERM; shut down the same way as Ctrl+C
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, terminate)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        stop.set()
        server.server_close()
        store.close()


if __name__ == "__main__":
    main()
