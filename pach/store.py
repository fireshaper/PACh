"""The record store: one SQLite file holding everything a character accumulates."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import pronouns
from .clock import Clock, iso, parse

SCHEMA = """
CREATE TABLE IF NOT EXISTS characters (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    seed_card TEXT NOT NULL,            -- the card as JSON: as imported, or as the user has changed it since
    config TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',  -- active | paused | out_of_budget
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS identity_versions (
    id INTEGER PRIMARY KEY,
    character_id INTEGER NOT NULL REFERENCES characters(id),
    version INTEGER NOT NULL,
    notes TEXT NOT NULL,                -- mutable self-description layered over the seed card
    goals TEXT NOT NULL,                -- JSON list
    cites TEXT NOT NULL,                -- JSON list of event ids backing this version
    author TEXT NOT NULL,               -- seed | reflection | user
    created_at TEXT NOT NULL,
    UNIQUE(character_id, version)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    character_id INTEGER NOT NULL REFERENCES characters(id),
    tick_id INTEGER,
    ts TEXT NOT NULL,
    type TEXT NOT NULL,                 -- chat | life | action | observation | reflection | peer
    text TEXT NOT NULL,
    importance REAL NOT NULL DEFAULT 0.3,
    provenance TEXT NOT NULL DEFAULT 'self',  -- self | user | web | system | peer (another character)
    meta TEXT,
    embedding BLOB,
    mark TEXT                           -- good | bad: what the user thought of something she wrote
);
CREATE INDEX IF NOT EXISTS events_char_ts ON events(character_id, id);
CREATE TABLE IF NOT EXISTS relationships (
    id INTEGER PRIMARY KEY,
    character_id INTEGER NOT NULL REFERENCES characters(id),
    party TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    last_contact TEXT,
    UNIQUE(character_id, party)
);
CREATE TABLE IF NOT EXISTS commitments (
    id INTEGER PRIMARY KEY,
    character_id INTEGER NOT NULL REFERENCES characters(id),
    text TEXT NOT NULL,
    to_party TEXT NOT NULL DEFAULT 'self',
    due_at TEXT,
    status TEXT NOT NULL DEFAULT 'open',  -- open | done | dropped | broken
    source_event_id INTEGER,
    created_at TEXT NOT NULL,
    closed_at TEXT
);
CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY,
    character_id INTEGER NOT NULL REFERENCES characters(id),
    pool TEXT NOT NULL,                 -- auto | chat
    day TEXT NOT NULL,
    amount INTEGER NOT NULL,
    reason TEXT NOT NULL,
    tick_id INTEGER,
    ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ledger_day ON ledger(character_id, pool, day);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    character_id INTEGER NOT NULL REFERENCES characters(id),
    direction TEXT NOT NULL,            -- in (user -> character) | out
    kind TEXT NOT NULL,                 -- chat | initiated
    text TEXT NOT NULL,
    ts TEXT NOT NULL,
    read_at TEXT
);
CREATE TABLE IF NOT EXISTS wakeups (
    id INTEGER PRIMARY KEY,
    character_id INTEGER NOT NULL REFERENCES characters(id),
    due_at TEXT NOT NULL,
    trigger TEXT NOT NULL,              -- heartbeat | timer | commitment | bus | peer
    payload TEXT,
    fired_at TEXT
);
CREATE INDEX IF NOT EXISTS wakeups_due ON wakeups(fired_at, due_at);
CREATE TABLE IF NOT EXISTS topics (
    id INTEGER PRIMARY KEY,
    character_id INTEGER NOT NULL REFERENCES characters(id),
    text TEXT NOT NULL,                 -- something the character wants to bring up with the user
    why TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',  -- open | raised | dropped
    offered INTEGER NOT NULL DEFAULT 0,   -- how many chat replies it has been put in front of
    created_at TEXT NOT NULL,
    closed_at TEXT
);
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY,
    character_id INTEGER NOT NULL REFERENCES characters(id),
    text TEXT NOT NULL,                 -- a lasting fact: the lorebook the character grows herself
    pinned INTEGER NOT NULL DEFAULT 0,  -- added by the user; never replaced by a later reflection
    status TEXT NOT NULL DEFAULT 'active',  -- active | replaced | forgotten
    source TEXT NOT NULL DEFAULT 'reflection',  -- reflection | user
    created_at TEXT NOT NULL,
    closed_at TEXT
);
CREATE TABLE IF NOT EXISTS told (
    id INTEGER PRIMARY KEY,
    character_id INTEGER NOT NULL REFERENCES characters(id),
    event_id INTEGER,                   -- the chat reply it was said in
    text TEXT NOT NULL,                 -- one sentence she said about her own life, in her words
    ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS belongings (
    id INTEGER PRIMARY KEY,
    character_id INTEGER NOT NULL REFERENCES characters(id),
    name TEXT NOT NULL,                 -- the thing, in a few words: "brass compass"
    note TEXT NOT NULL DEFAULT '',      -- what is worth knowing about it
    source TEXT NOT NULL DEFAULT 'self',    -- user (given by them) | self (got, made, found) | card (hers from the start)
    got_at TEXT NOT NULL,
    gone_at TEXT,                       -- set once she no longer has it
    gone_how TEXT,
    raised_at TEXT                      -- when a present was put on her list of things to bring up
);
CREATE TABLE IF NOT EXISTS resting (
    id INTEGER PRIMARY KEY,
    character_id INTEGER NOT NULL REFERENCES characters(id),
    phrase TEXT NOT NULL,               -- words she repeated from one reply to the next
    left INTEGER NOT NULL,              -- replies it is still kept out of
    since TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS arcs (
    id INTEGER PRIMARY KEY,
    character_id INTEGER NOT NULL REFERENCES characters(id),
    title TEXT NOT NULL DEFAULT '',
    stands TEXT NOT NULL DEFAULT '',    -- where it stands: the latest development
    beats INTEGER NOT NULL DEFAULT 0,   -- developments so far
    length INTEGER NOT NULL DEFAULT 4,  -- it is settled at this many
    status TEXT NOT NULL DEFAULT 'open',  -- seed (something new, not begun yet) | open | resolved
    next_at TEXT,                       -- when it next moves
    created_at TEXT NOT NULL,
    closed_at TEXT
);
CREATE TABLE IF NOT EXISTS moods (
    id INTEGER PRIMARY KEY,
    character_id INTEGER NOT NULL REFERENCES characters(id),
    text TEXT NOT NULL,                 -- how she feels and what about; '' once it has passed
    ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rhythm (
    id INTEGER PRIMARY KEY,
    character_id INTEGER NOT NULL REFERENCES characters(id),
    from_hour INTEGER NOT NULL,         -- local hour this part of her ordinary day begins
    doing TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'day'    -- 'day' for an ordinary day, 'off' for a day off
);
CREATE TABLE IF NOT EXISTS days_off (
    character_id INTEGER PRIMARY KEY REFERENCES characters(id),
    days TEXT NOT NULL                  -- JSON list of weekdays, 0 for Monday; no row = not worked out yet
);
CREATE TABLE IF NOT EXISTS ahead (
    id INTEGER PRIMARY KEY,
    character_id INTEGER NOT NULL REFERENCES characters(id),
    text TEXT NOT NULL,                 -- the user's own sentence about something of theirs coming up
    day TEXT NOT NULL,                  -- the local date it is on
    said_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'waiting',  -- waiting | today | asked | missed | dropped
    topic_id INTEGER                    -- the thing to bring up that it has turned into
);
CREATE TABLE IF NOT EXISTS presence (
    id INTEGER PRIMARY KEY,
    character_id INTEGER NOT NULL REFERENCES characters(id),
    state TEXT NOT NULL,                -- away | coming | here: where the user is. The newest row stands
    due_at TEXT,                        -- coming: when they said they would arrive, if they said
    ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lines (
    id INTEGER PRIMARY KEY,
    character_id INTEGER NOT NULL REFERENCES characters(id),
    who TEXT NOT NULL,                  -- user | self | note (PACh's own answer to a command, or a notice)
                                        -- | open (never shown: when the page was first opened for her)
    text TEXT NOT NULL,
    message_id INTEGER,                 -- the message she started on her own, when the line is one
    ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS lines_char ON lines(character_id, id);
CREATE TABLE IF NOT EXISTS pictures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,   -- never given out twice: a browser keeps a picture by its number
    character_id INTEGER NOT NULL REFERENCES characters(id),
    line_id INTEGER NOT NULL,           -- the line of the chat page's transcript it goes with
    prompt TEXT NOT NULL DEFAULT '',    -- what the image server was asked for
    status TEXT NOT NULL,               -- making | done | failed
    file TEXT,                          -- its name in the record's pictures folder, once made
    error TEXT,
    ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS pictures_line ON pictures(character_id, line_id);
CREATE TABLE IF NOT EXISTS voice_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,   -- never given out twice: a browser keeps a voice note by its number
    character_id INTEGER NOT NULL REFERENCES characters(id),
    line_id INTEGER NOT NULL,           -- the line of the chat page's transcript it says aloud
    status TEXT NOT NULL,               -- making | done | failed
    file TEXT,                          -- its name in the record's voice folder, once made
    error TEXT,
    ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS voice_notes_line ON voice_notes(character_id, line_id);
CREATE TABLE IF NOT EXISTS meetings (
    id INTEGER PRIMARY KEY,
    character_id INTEGER NOT NULL,      -- the one who asked
    other_id INTEGER NOT NULL,          -- the one who was asked
    place TEXT NOT NULL,
    status TEXT NOT NULL,               -- asked | agreed | held | lapsed
    lines TEXT,                         -- JSON: what each said and did, in turn, once it is held
    notes TEXT,                         -- JSON: character id -> the note of it in their own record
    asked_at TEXT NOT NULL,
    agreed_at TEXT,
    held_at TEXT
);
CREATE TABLE IF NOT EXISTS group_chats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    place TEXT NOT NULL DEFAULT '',     -- where they all are, if the user said
    members TEXT NOT NULL,              -- JSON: the ids of the characters in it
    noted TEXT,                         -- JSON: character id -> the last line they have kept a note of
    created_at TEXT NOT NULL,
    world TEXT                          -- the key of the world this is the chat of, where people come and go; else none
);
CREATE TABLE IF NOT EXISTS group_lines (
    id INTEGER PRIMARY KEY,
    group_id INTEGER NOT NULL,
    who TEXT NOT NULL,                  -- user | self (one of the characters) | note (a notice from PACh)
                                        -- and in a world's chat: join | leave | place | end (of a scene)
    speaker_id INTEGER,                 -- the character, when it is one of theirs; "f1" for somebody with a mini card
    name TEXT NOT NULL DEFAULT '',      -- their name as it was, so the line reads the same once they are gone
    text TEXT NOT NULL,
    ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS group_lines_group ON group_lines(group_id, id);
CREATE TABLE IF NOT EXISTS papers (
    id INTEGER PRIMARY KEY,
    day TEXT NOT NULL,                  -- the local date it came out on; it tells of the day before
    place TEXT NOT NULL,                -- the world it is the paper of, or the name of a character with none
    body TEXT NOT NULL,                 -- JSON: the headline, the stories, who is in it
    made_at TEXT NOT NULL,
    UNIQUE(day, place)
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,               -- a group of settings changed on the dashboard, e.g. "pictures"
    value TEXT NOT NULL                 -- JSON: only what differs from what PACh was started with
);
CREATE TABLE IF NOT EXISTS ticks (
    id INTEGER PRIMARY KEY,
    character_id INTEGER NOT NULL REFERENCES characters(id),
    trigger TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    outcome TEXT,
    tokens INTEGER NOT NULL DEFAULT 0,
    audit TEXT                          -- JSON: every prompt, response and tool call
);
"""


@dataclass
class CharacterConfig:
    user_name: str = "the user"
    # The four daily limits may each be None: no limit.
    daily_tokens_auto: int | None = 2_000_000   # autonomous pool, weighted tokens per UTC day
    daily_tokens_chat: int | None = 2_000_000   # separate pool so chatting can't starve autonomy
    chat_max_tokens: int = 600
    after_chat_minutes: int = 10         # how long after the last message the character thinks it over
    topic_offers: int = 3                # a topic is retired after being offered in this many replies
    max_open_topics: int = 8
    reflection_reserve: int = 2_000      # slice of the auto pool only reflection may spend
    triage_weight: float = 0.1           # a triage-model token costs this much of a main one
    heartbeat_minutes: int = 60
    max_steps: int = 5                   # bounded action chain per tick
    tick_token_ceiling: int = 8_000
    min_wake_minutes: int = 5
    daily_message_cap: int | None = 10
    daily_picture_cap: int | None = 6    # pictures she sends in a day, asked for or her own idea
    daily_voice_cap: int | None = 10     # voice notes she sends in a day, asked for or her own idea
    hide_pictures: bool = False          # the chat page keeps her pictures covered until the user asks to see one
    notify: bool = True                  # the user is told (phone, browser) when she writes first
    reach: str = "sometimes"             # how often she is prompted to write first: off, rarely, sometimes, often
    reflect_every: int = 12              # ticks
    loop_repeat_limit: int = 3           # an identical action is refused on this occurrence...
    loop_window: int = 6                 # ...within this many recent actions
    workspace_quota_bytes: int = 5_000_000

    @classmethod
    def from_json(cls, s: str) -> "CharacterConfig":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in json.loads(s).items() if k in known})

    def to_json(self) -> str:
        return json.dumps(asdict(self))


class RecordStore:
    def __init__(self, path: str | Path, clock: Clock):
        self.clock = clock
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript(SCHEMA)
        # Added later: when a message she started was handed to the user's chat client. Everything
        # sent before this existed counts as delivered, so an old record does not arrive all at once.
        if "delivered_at" not in {r[1] for r in self._db.execute("PRAGMA table_info(messages)")}:
            self._db.execute("ALTER TABLE messages ADD COLUMN delivered_at TEXT")
            self._db.execute("UPDATE messages SET delivered_at=ts")
            self._db.commit()
        # Added later: a second routine, for days off.
        if "kind" not in {r[1] for r in self._db.execute("PRAGMA table_info(rhythm)")}:
            self._db.execute("ALTER TABLE rhythm ADD COLUMN kind TEXT NOT NULL DEFAULT 'day'")
            self._db.commit()
        # Added later: the user's mark on one of her notes or lines.
        if "mark" not in {r[1] for r in self._db.execute("PRAGMA table_info(events)")}:
            self._db.execute("ALTER TABLE events ADD COLUMN mark TEXT")
            self._db.commit()
        # Added later: the chat each world has, where people come and go.
        if "world" not in {r[1] for r in self._db.execute("PRAGMA table_info(group_chats)")}:
            self._db.execute("ALTER TABLE group_chats ADD COLUMN world TEXT")
            self._db.commit()

    def close(self) -> None:
        self._db.close()

    # -- helpers ---------------------------------------------------------
    def _now(self) -> str:
        return iso(self.clock.now())

    def today(self) -> str:
        return self.clock.now().date().isoformat()

    def _exec(self, sql: str, params: tuple = ()) -> int:
        with self._lock:
            cur = self._db.execute(sql, params)
            self._db.commit()
            return cur.lastrowid

    def _all(self, sql: str, params: tuple = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, params).fetchall()]

    def _one(self, sql: str, params: tuple = ()) -> dict | None:
        rows = self._all(sql, params)
        return rows[0] if rows else None

    # -- characters and identity ----------------------------------------
    def create_character(self, name: str, seed_card: dict, config: CharacterConfig | None = None,
                         goals: list[str] | None = None) -> int:
        cid = self._exec(
            "INSERT INTO characters(name, seed_card, config, created_at) VALUES (?,?,?,?)",
            (name, json.dumps(seed_card), (config or CharacterConfig()).to_json(), self._now()))
        self.add_identity_version(cid, notes="", goals=goals or [], cites=[], author="seed")
        self.add_wakeup(cid, self.clock.now(), "heartbeat")
        return cid

    def snapshot(self, path: str | Path) -> None:
        """Copy the whole record to a new file, in one piece, while it goes on being used."""
        copy = sqlite3.connect(str(path))
        try:
            with self._lock:
                self._db.commit()
                self._db.backup(copy)
        finally:
            copy.close()

    def get_character(self, cid: int) -> dict:
        row = self._one("SELECT * FROM characters WHERE id=?", (cid,))
        if row is None:
            raise KeyError(f"no character {cid}")
        row["seed_card"] = json.loads(row["seed_card"])
        row["config"] = CharacterConfig.from_json(row["config"])
        # Somebody else in the world she lives in (world.py), the user goes by that name to her. What was
        # written before still has the one they were added with, so that is kept to hand.
        here = " ".join(str(row["seed_card"].get("world") or "").lower().split())
        name = (((self.setting("worlds") or {}).get(here) or {}).get("you") or {}).get("name") if here else ""
        row["was_called"] = row["config"].user_name if name and name != row["config"].user_name else ""
        if name:
            row["config"].user_name = name
        return row

    def _own_config(self, cid: int) -> CharacterConfig:
        """Her settings as they are kept, to be changed: the name is the one the user was added with."""
        char = self.get_character(cid)
        char["config"].user_name = char["was_called"] or char["config"].user_name
        return char["config"]

    def replace_lore(self, cid: int, lore: list[dict]) -> int:
        """Swap the card's lore entries for a newer set; returns how many there were before.

        Only the lore changes. The description stays as imported: her story has moved on from it,
        and what she remembers and has lived is kept elsewhere and is not touched.
        """
        card = self.get_character(cid)["seed_card"]
        before = len(card.get("lore", []))
        card["lore"] = lore
        self._exec("UPDATE characters SET seed_card=? WHERE id=?", (json.dumps(card), cid))
        return before

    LIMITS = {"daily_tokens_chat": "chat tokens a day", "daily_tokens_auto": "own-time tokens a day",
              "daily_message_cap": "messages started a day", "daily_picture_cap": "pictures a day",
              "daily_voice_cap": "voice notes a day"}

    SWITCHES = ("hide_pictures", "notify")      # a character's own on-or-off settings

    def set_switch(self, cid: int, name: str, on: bool) -> None:
        """Turn one of a character's own on-or-off settings on or off."""
        if name not in self.SWITCHES:
            raise KeyError(name)
        cfg = self._own_config(cid)
        setattr(cfg, name, bool(on))
        self._exec("UPDATE characters SET config=? WHERE id=?", (cfg.to_json(), cid))

    REACHES = ("off", "rarely", "sometimes", "often")

    def set_reach(self, cid: int, how: str) -> None:
        """How often this character is prompted to write to the user first."""
        if how not in self.REACHES:
            raise ValueError(f"one of: {', '.join(self.REACHES)}")
        cfg = self._own_config(cid)
        cfg.reach = how
        self._exec("UPDATE characters SET config=? WHERE id=?", (cfg.to_json(), cid))

    def last_started(self, cid: int) -> dict | None:
        """The last message she started herself, whether or not the user has taken it back since."""
        return self._one("SELECT id, ts, kind FROM messages WHERE character_id=? AND direction='out'"
                         " AND kind IN ('initiated','removed') ORDER BY id DESC LIMIT 1", (cid,))

    def set_hide_pictures(self, cid: int, on: bool) -> None:
        """Whether the chat page covers the pictures this character sends until asked to show one."""
        self.set_switch(cid, "hide_pictures", on)

    # -- what the user has not seen yet on the chat page ------------------
    def seen(self, cid: int) -> dict | None:
        """How far the user has read: {"line": the last line's id, "at": when}. None if never noted."""
        return self.setting(f"seen:{cid}")

    def mark_seen(self, cid: int) -> dict:
        row = self._one("SELECT COALESCE(MAX(id),0) AS n FROM lines WHERE character_id=?", (cid,))
        seen = {"line": row["n"], "at": self._now()}
        self.set_setting(f"seen:{cid}", seen)
        return seen

    def unread(self, cid: int) -> int:
        """How many of her lines the user has not seen: those on the chat page since they last looked,
        and messages she has started that the page has not taken up yet. The first time it is asked,
        everything so far counts as seen."""
        seen = self.seen(cid)
        if seen is None:
            self.mark_seen(cid)
            return 0
        lines = self._one("SELECT COUNT(*) AS n FROM lines WHERE character_id=? AND who='self' AND id>?",
                          (cid, seen["line"]))["n"]
        waiting = self._one(
            "SELECT COUNT(*) AS n FROM messages m WHERE m.character_id=? AND m.direction='out' AND m.kind='initiated'"
            " AND m.ts>? AND NOT EXISTS (SELECT 1 FROM lines l WHERE l.message_id=m.id)", (cid, seen["at"]))["n"]
        return lines + waiting

    def set_limits(self, cid: int, values: dict) -> list[str]:
        """Change a character's daily limits. Returns the names of those that changed; the feed says what to what."""
        cfg = self._own_config(cid)
        changed = [k for k, v in values.items() if k in self.LIMITS and getattr(cfg, k) != v]
        if changed:
            was = {k: getattr(cfg, k) for k in changed}
            said = lambda v: "no limit" if v is None else f"{v:,}"
            for k in changed:
                setattr(cfg, k, values[k])
            self._exec("UPDATE characters SET config=? WHERE id=?", (cfg.to_json(), cid))
            self.add_event(cid, "observation", "Daily limits changed on the dashboard: " + "; ".join(
                f"{self.LIMITS[k]} {said(was[k])} to {said(values[k])}" for k in changed) + ".",
                importance=0.2, provenance="system", meta={"before": was})
        return changed

    def change_card(self, cid: int, fields: dict, how: str) -> list[str]:
        """Rewrite parts of the card: its text fields, its lore. Returns the names of those that changed.

        Nothing else is touched: memories, notes and history stay. The feed says that it happened, and
        the line keeps the text that was replaced, in case it is wanted back.
        """
        card = self.get_character(cid)["seed_card"]
        before = {k: card.get(k) or ("" if isinstance(v, str) else []) for k, v in fields.items()}
        changed = [k for k, v in fields.items() if before[k] != v]
        if changed:
            card.update({k: fields[k] for k in changed})
            if "calendar" in changed:       # a date of their own counts up from the day it was written down
                card["calendar_set"] = self.clock.now().astimezone().date().isoformat()
            self._exec("UPDATE characters SET seed_card=? WHERE id=?", (json.dumps(card), cid))
            label = {"mes_example": "example lines", "first_mes": "first message", "lore": "lorebook",
                     "looks": "looks (for pictures)", "picture_tags": "picture tags"}       # calendar reads as it is
            self.add_event(cid, "observation",
                           f"The card's {', '.join(label.get(k, k) for k in changed)} changed ({how}).",
                           importance=0.2, provenance="system",
                           meta={"before": {k: before[k] for k in changed if k != "lore"}})
        return changed

    def _leave_groups(self, who) -> None:
        """They leave every group conversation they were in; one left with a single character is over.
        A world's chat stays, and nothing in it is theirs any more: their number may be somebody else's one day."""
        for row in self._db.execute("SELECT id, members, noted, world FROM group_chats").fetchall():
            members = json.loads(row["members"])
            if row["world"] is not None:
                noted = {k: v for k, v in json.loads(row["noted"] or "{}").items() if k != str(who)}
                self._db.execute("UPDATE group_chats SET members=?, noted=? WHERE id=?",
                                 (json.dumps([m for m in members if m != who]), json.dumps(noted), row["id"]))
                self._db.execute("UPDATE group_lines SET speaker_id=NULL WHERE group_id=? AND speaker_id=?", (row["id"], who))
            elif who in members:
                left = [m for m in members if m != who]
                if len(left) < 2 and not any(isinstance(m, str) for m in left):
                    self._db.execute("DELETE FROM group_lines WHERE group_id=?", (row["id"],))
                    self._db.execute("DELETE FROM group_chats WHERE id=?", (row["id"],))
                else:
                    self._db.execute("UPDATE group_chats SET members=? WHERE id=?", (json.dumps(left), row["id"]))

    def leave_groups(self, who) -> None:
        with self._lock:
            self._leave_groups(who)
            self._db.commit()

    def take_seat(self, fid: str, cid: int) -> bool:
        """Somebody known only by a mini card (see world.py) is a character now: what they said in group
        conversations is the character's, and so is their place there. Whether they were in any."""
        found = False
        with self._lock:
            for row in self._db.execute("SELECT id, members FROM group_chats").fetchall():
                members = json.loads(row["members"])
                if fid in members or self._db.execute("SELECT 1 FROM group_lines WHERE group_id=? AND speaker_id=? LIMIT 1",
                                                      (row["id"], fid)).fetchone():
                    found = True
                    members = list(dict.fromkeys(cid if m == fid else m for m in members))
                    self._db.execute("UPDATE group_chats SET members=? WHERE id=?", (json.dumps(members), row["id"]))
            self._db.execute("UPDATE group_lines SET speaker_id=? WHERE speaker_id=?", (cid, fid))
            self._db.commit()
        return found

    def said_in_groups(self, who, limit: int = 10) -> list[str]:
        """The latest things somebody said in group conversations, oldest first."""
        return [r["text"] for r in self._all("SELECT text FROM group_lines WHERE who='self' AND speaker_id=? ORDER BY id DESC LIMIT ?",
                                             (who, limit))][::-1]

    def delete_character(self, cid: int) -> None:
        """Take a character off the record for good: every row that is theirs, in every table, and what
        other characters hold of their exchanges with them. All of it or none of it."""
        with self._lock:
            tables = [r[0] for r in self._db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            try:
                for table in tables:
                    if "character_id" in {r[1] for r in self._db.execute(f"PRAGMA table_info({table})")}:
                        self._db.execute(f"DELETE FROM {table} WHERE character_id=?", (cid,))
                # A later character can be given the same number; they must not inherit these.
                self._db.execute("DELETE FROM meetings WHERE other_id=?", (cid,))
                self._leave_groups(cid)
                for row in self._db.execute("SELECT id, meta FROM events WHERE type='peer'").fetchall():
                    if (json.loads(row["meta"]) if row["meta"] else {}).get("with") == cid:
                        self._db.execute("DELETE FROM events WHERE id=?", (row["id"],))
                self._db.execute("DELETE FROM characters WHERE id=?", (cid,))
                self._db.commit()
            except Exception:
                self._db.rollback()
                raise

    def start_over(self, cid: int, keep_pinned: bool = True) -> None:
        """Put a character back to the day they were added. Kept: the card as it now stands, their
        settings and limits, the group conversations they are in and, unless told otherwise, the
        memories the user pinned. Everything they have lived, said, noted and been told goes, with
        what other characters hold of their exchanges with them. All of it or none of it."""
        with self._lock:
            tables = [r[0] for r in self._db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            try:
                for table in tables:
                    if table == "characters" or "character_id" not in {
                            r[1] for r in self._db.execute(f"PRAGMA table_info({table})")}:
                        continue
                    keep = " AND NOT (pinned=1 AND status='active')" if table == "memories" and keep_pinned else ""
                    self._db.execute(f"DELETE FROM {table} WHERE character_id=?{keep}", (cid,))
                self._db.execute("DELETE FROM meetings WHERE other_id=?", (cid,))
                for row in self._db.execute("SELECT id, meta FROM events WHERE type='peer'").fetchall():
                    if (json.loads(row["meta"]) if row["meta"] else {}).get("with") == cid:
                        self._db.execute("DELETE FROM events WHERE id=?", (row["id"],))
                # Out of limits is a state of the day that has just been wiped; paused is the user's choice.
                self._db.execute("UPDATE characters SET status='active' WHERE id=? AND status='out_of_budget'", (cid,))
                self._db.commit()
            except Exception:
                self._db.rollback()
                raise
        self.add_identity_version(cid, notes="", goals=[], cites=[], author="seed")
        if self.get_character(cid)["status"] != "paused":
            self.add_wakeup(cid, self.clock.now(), "heartbeat")

    # -- other characters in the same world --------------------------------
    def neighbours(self, cid: int) -> list[dict]:
        """The other characters whose cards name the same world as this one's. None if hers names none."""
        world = lambda card: " ".join(str(card.get("world") or "").lower().split())
        mine = world(self.get_character(cid)["seed_card"])
        out = []
        for c in self.list_characters() if mine else []:
            card = self.get_character(c["id"])["seed_card"] if c["id"] != cid else {}
            if world(card) == mine:
                about = re.split(r"(?<=[.!?])\s+", card.get("description") or "")[0][:240]
                out.append({"id": c["id"], "name": c["name"], "status": c["status"], "about": about})
        return out

    def between(self, cid: int, other: int, limit: int = 6) -> list[dict]:
        """What this character and another have said to each other, as she has it; the latest few."""
        return [e for e in self.events_of_types(cid, ("peer",), 300) if e["meta"].get("with") == other][-limit:]

    # -- group conversations: the user and several characters of one world ----
    @staticmethod
    def _group(row: dict | None) -> dict | None:
        if row:
            row["members"] = json.loads(row["members"])
            row["noted"] = {int(k): v for k, v in json.loads(row["noted"] or "{}").items()}
        return row

    def add_group(self, name: str, members: list[int], place: str = "", world: str | None = None) -> int:
        return self._exec("INSERT INTO group_chats(name, place, members, created_at, world) VALUES (?,?,?,?,?)",
                          (name, place, json.dumps(members), self._now(), world))

    def group(self, gid: int) -> dict | None:
        return self._group(self._one("SELECT * FROM group_chats WHERE id=?", (gid,)))

    def groups(self) -> list[dict]:
        return [self._group(r) for r in self._all("SELECT * FROM group_chats ORDER BY id")]

    def set_group_noted(self, gid: int, cid: int, line_id: int) -> None:
        with self._lock:      # read and written in one go: two characters may note the same group at once
            row = self._db.execute("SELECT noted FROM group_chats WHERE id=?", (gid,)).fetchone()
            if row:
                noted = json.loads(row["noted"] or "{}")
                noted[str(cid)] = line_id
                self._db.execute("UPDATE group_chats SET noted=? WHERE id=?", (json.dumps(noted), gid))
                self._db.commit()

    # A world's chat is a group conversation people come into and leave, one scene after another. Who
    # was there for what is kept as lines among the rest, so the same record shows it and answers it.
    def world_chat(self, world: str) -> dict | None:
        return self._group(self._one("SELECT * FROM group_chats WHERE world=?", (world,)))

    def move_world_chat(self, world: str, to: str) -> None:
        """The world goes by another name now."""
        self._exec("UPDATE group_chats SET world=? WHERE world=?", (to, world))

    def scene_start(self, gid: int) -> int:
        """The line the scene that is on began after; 0 for the first."""
        return self._one("SELECT COALESCE(MAX(id), 0) AS n FROM group_lines WHERE group_id=? AND who='end'", (gid,))["n"]

    def scene_ends(self, gid: int) -> list[int]:
        return [r["id"] for r in self._all("SELECT id FROM group_lines WHERE group_id=? AND who='end' ORDER BY id", (gid,))]

    def _spoken_in_scene(self, gid: int) -> bool:
        return bool(self._one("SELECT 1 AS n FROM group_lines WHERE group_id=? AND who IN ('user','self') AND id>? LIMIT 1",
                              (gid, self.scene_start(gid))))

    def scene_join(self, gid: int, who: int | str, name: str) -> None:
        with self._lock:
            members = self.group(gid)["members"]
            if who in members:
                return
            self._exec("UPDATE group_chats SET members=? WHERE id=?", (json.dumps([*members, who]), gid))
            self.add_group_line(gid, "join", f"{name} comes in." if self._spoken_in_scene(gid) else f"{name} is here.", who, name)

    def scene_leave(self, gid: int, who: int | str, name: str) -> None:
        with self._lock:
            members = self.group(gid)["members"]
            if who not in members:
                return
            self._exec("UPDATE group_chats SET members=? WHERE id=?", (json.dumps([m for m in members if m != who]), gid))
            if self._spoken_in_scene(gid):
                self.add_group_line(gid, "leave", f"{name} leaves.", who, name)
            else:         # nothing has happened yet: they were never there
                self._exec("DELETE FROM group_lines WHERE group_id=? AND who='join' AND speaker_id=? AND id>?",
                           (gid, who, self.scene_start(gid)))

    def scene_place(self, gid: int, place: str) -> None:
        with self._lock:
            if place == self.group(gid)["place"]:
                return
            self._exec("UPDATE group_chats SET place=? WHERE id=?", (place, gid))
            if not self._spoken_in_scene(gid):
                self._exec("DELETE FROM group_lines WHERE group_id=? AND who='place' AND id>?", (gid, self.scene_start(gid)))
                if not place:
                    return
            self.add_group_line(gid, "place", f"Now at {place}." if place else "Now somewhere else.", None, place)

    def scene_end(self, gid: int) -> None:
        """Everybody goes, and what is said next is a scene of its own."""
        with self._lock:
            spoken = self._spoken_in_scene(gid)
            self._exec("UPDATE group_chats SET members='[]', place='' WHERE id=?", (gid,))
            if spoken:
                self.add_group_line(gid, "end", "The scene ended.")
            else:
                self._exec("DELETE FROM group_lines WHERE group_id=? AND id>?", (gid, self.scene_start(gid)))

    def _there(self, gid: int) -> dict:
        """Who has been in a world's chat, and from which line up to which: {who: (name, [[from, to], ...])}."""
        out: dict = {}
        for r in self._all("SELECT id, who, speaker_id, name FROM group_lines WHERE group_id=? AND who IN ('join','leave','end')"
                           " ORDER BY id", (gid,)):
            if r["who"] == "join" and r["speaker_id"] is not None:
                out.setdefault(r["speaker_id"], (r["name"], []))[1].append([r["id"], float("inf")])
            for who, (_, spans) in out.items():
                if (r["who"] == "end" or (r["who"] == "leave" and who == r["speaker_id"])) and spans[-1][1] == float("inf"):
                    spans[-1][1] = r["id"]
        return out

    def seated(self, group: dict) -> list:
        """Everybody who may have a note to keep of it: its members, and in a world's chat all who were ever there."""
        return group["members"] if group["world"] is None else list(self._there(group["id"]))

    def heard(self, group: dict, who: int | str, limit: int = 400) -> list[dict]:
        """The latest lines of a group conversation that one of them was there for. In a world's chat that
        leaves out what was said before they came and after they left, and has the comings and goings in it."""
        lines = [l for l in self.group_lines(group["id"], limit) if l["who"] != "note"]
        if group["world"] is None:
            return lines
        spans = self._there(group["id"]).get(who, ("", []))[1]
        return [l for l in lines if any(a <= l["id"] < b for a, b in spans)]

    def company(self, group: dict, who: int | str, lines: list[dict]) -> tuple[list[str], str]:
        """In a world's chat, the others who were there for any of these lines, and where it was at the end of them."""
        first, last = lines[0]["id"], lines[-1]["id"]
        names = [name for other, (name, spans) in self._there(group["id"]).items()
                 if other != who and any(a <= last and b > first for a, b in spans)]
        start = max((e for e in self.scene_ends(group["id"]) if e < first), default=0)
        at = self._one("SELECT name FROM group_lines WHERE group_id=? AND who='place' AND id>? AND id<=? ORDER BY id DESC LIMIT 1",
                       (group["id"], start, last))
        return names, at["name"] if at else ""

    def drop_group(self, gid: int) -> None:
        self._exec("DELETE FROM group_lines WHERE group_id=?", (gid,))
        self._exec("DELETE FROM group_chats WHERE id=?", (gid,))

    def add_group_line(self, gid: int, who: str, text: str, speaker: int | None = None, name: str = "") -> int:
        return self._exec("INSERT INTO group_lines(group_id, who, speaker_id, name, text, ts) VALUES (?,?,?,?,?,?)",
                          (gid, who, speaker, name, text, self._now()))

    def group_lines(self, gid: int, limit: int = 400) -> list[dict]:
        return self._all("SELECT * FROM (SELECT * FROM group_lines WHERE group_id=? ORDER BY id DESC LIMIT ?) ORDER BY id",
                         (gid, limit))

    def group_line(self, gid: int, line_id: int) -> dict | None:
        return self._one("SELECT * FROM group_lines WHERE group_id=? AND id=?", (gid, line_id))

    def group_line_count(self, gid: int) -> int:
        return self._one("SELECT COUNT(*) AS n FROM group_lines WHERE group_id=?", (gid,))["n"]

    def update_group_line(self, line_id: int, text: str) -> None:
        self._exec("UPDATE group_lines SET text=? WHERE id=?", (text, line_id))

    # -- meeting in person -------------------------------------------------
    def add_meeting(self, cid: int, other: int, place: str) -> int:
        return self._exec("INSERT INTO meetings(character_id, other_id, place, status, asked_at) VALUES (?,?,?,?,?)",
                          (cid, other, place, "asked", self._now()))

    @staticmethod
    def _meeting(row: dict | None) -> dict | None:
        if row:
            row["lines"] = json.loads(row["lines"]) if row["lines"] else []
            row["notes"] = json.loads(row["notes"]) if row["notes"] else {}
        return row

    def meeting(self, mid: int) -> dict | None:
        return self._meeting(self._one("SELECT * FROM meetings WHERE id=?", (mid,)))

    def open_meeting(self, cid: int, other: int) -> dict | None:
        """The meeting these two have asked for or agreed on and not yet had, whoever asked."""
        return self._meeting(self._one(
            "SELECT * FROM meetings WHERE status IN ('asked','agreed') AND ((character_id=? AND other_id=?)"
            " OR (character_id=? AND other_id=?)) ORDER BY id DESC LIMIT 1", (cid, other, other, cid)))

    def set_meeting(self, mid: int, **fields) -> None:
        for key in ("lines", "notes"):
            if key in fields:
                fields[key] = json.dumps(fields[key])
        self._exec(f"UPDATE meetings SET {', '.join(k + '=?' for k in fields)} WHERE id=?", (*fields.values(), mid))

    def meetings_today(self, cid: int) -> int:
        """Meetings this character has agreed to today, held or still to come."""
        return self._one("SELECT COUNT(*) AS n FROM meetings WHERE status IN ('agreed','held')"
                         " AND (character_id=? OR other_id=?) AND substr(agreed_at,1,10)=?",
                         (cid, cid, self.today()))["n"]

    def meetings_held(self, cid: int, limit: int = 8) -> list[dict]:
        """The meetings this character has had, newest first."""
        return [self._meeting(r) for r in self._all(
            "SELECT * FROM meetings WHERE status='held' AND (character_id=? OR other_id=?) ORDER BY id DESC LIMIT ?",
            (cid, cid, limit))]

    def peer_sent_today(self, cid: int) -> int:
        return self._one("SELECT COUNT(*) AS n FROM events WHERE character_id=? AND type='peer'"
                         " AND provenance='self' AND substr(ts,1,10)=?", (cid, self.today()))["n"]

    def find_character(self, name: str) -> int | None:
        row = self._one("SELECT id FROM characters WHERE lower(name)=lower(?) ORDER BY id LIMIT 1", (name,))
        return row["id"] if row else None

    def list_characters(self) -> list[dict]:
        return self._all("SELECT id, name, status FROM characters ORDER BY id")

    def set_status(self, cid: int, status: str) -> None:
        self._exec("UPDATE characters SET status=? WHERE id=?", (status, cid))

    def identity(self, cid: int) -> dict:
        row = self._one(
            "SELECT * FROM identity_versions WHERE character_id=? ORDER BY version DESC LIMIT 1", (cid,))
        row["goals"] = json.loads(row["goals"])
        row["cites"] = json.loads(row["cites"])
        return row

    def add_identity_version(self, cid: int, notes: str, goals: list[str], cites: list[int],
                             author: str) -> int:
        prev = self._one("SELECT MAX(version) AS v FROM identity_versions WHERE character_id=?", (cid,))
        version = (prev["v"] or 0) + 1
        self._exec(
            "INSERT INTO identity_versions(character_id, version, notes, goals, cites, author, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (cid, version, notes, json.dumps(goals), json.dumps(cites), author, self._now()))
        return version

    # -- events ----------------------------------------------------------
    def add_event(self, cid: int, type: str, text: str, tick_id: int | None = None,
                  importance: float = 0.3, provenance: str = "self", meta: dict | None = None) -> int:
        return self._exec(
            "INSERT INTO events(character_id, tick_id, ts, type, text, importance, provenance, meta)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (cid, tick_id, self._now(), type, text, importance, provenance,
             json.dumps(meta) if meta else None))

    def recent_events(self, cid: int, limit: int = 10) -> list[dict]:
        rows = self._all("SELECT * FROM events WHERE character_id=? ORDER BY id DESC LIMIT ?", (cid, limit))
        return rows[::-1]

    def important_events(self, cid: int, limit: int = 5, before_id: int | None = None) -> list[dict]:
        """Placeholder retrieval: importance then recency. Embedding similarity comes later."""
        return self._all(
            "SELECT * FROM events WHERE character_id=? AND id < ? ORDER BY importance DESC, id DESC LIMIT ?",
            (cid, before_id if before_id is not None else 1 << 62, limit))

    def events_of_types(self, cid: int, types: tuple[str, ...], limit: int) -> list[dict]:
        marks = ",".join("?" * len(types))
        rows = self._all(
            f"SELECT * FROM events WHERE character_id=? AND type IN ({marks}) ORDER BY id DESC LIMIT ?",
            (cid, *types, limit))
        for r in rows:
            r["meta"] = json.loads(r["meta"]) if r["meta"] else {}
        return rows[::-1]

    def life_note(self, cid: int, event_id: int) -> dict | None:
        return self._one("SELECT * FROM events WHERE character_id=? AND id=? AND type='life'", (cid, event_id))

    def dream(self, cid: int, event_id: int) -> dict | None:
        return self._one("SELECT * FROM events WHERE character_id=? AND id=? AND type='dream'", (cid, event_id))

    def delete_dream(self, cid: int, event_id: int) -> None:
        self._exec("DELETE FROM events WHERE character_id=? AND id=? AND type='dream'", (cid, event_id))

    def delete_life_note(self, cid: int, event_id: int) -> None:
        """Take one of her own notes about her day off the record: it said something that never happened."""
        self._exec("DELETE FROM events WHERE character_id=? AND id=? AND type='life'", (cid, event_id))

    def update_event_text(self, event_id: int, text: str) -> None:
        # Different words now, so whatever the user thought of the old ones no longer applies.
        self._exec("UPDATE events SET text=?, mark=NULL WHERE id=?", (text, event_id))

    def set_mark(self, cid: int, event_id: int, mark: str | None) -> dict | None:
        """The user's verdict on one thing she wrote: a note about her day, or a line she said to them.
        Returns the event, or None if there is no such thing of hers."""
        found = self._one("SELECT id, type, text FROM events WHERE character_id=? AND id=? AND"
                          " (type='life' OR (type='chat' AND provenance='self'))", (cid, event_id))
        if found:
            self._exec("UPDATE events SET mark=? WHERE id=?", (mark, event_id))
        return found

    def marked(self, cid: int, type: str | None = None, mark: str | None = None, limit: int = 60) -> list[dict]:
        """What the user has marked, oldest first; the latest `limit` of them."""
        return self._all(
            "SELECT id, ts, type, text, mark FROM events WHERE character_id=? AND mark IS NOT NULL"
            " AND (? IS NULL OR type=?) AND (? IS NULL OR mark=?) ORDER BY id DESC LIMIT ?",
            (cid, type, type, mark, mark, limit))[::-1]

    def events_after(self, cid: int, event_id: int) -> list[dict]:
        return self._all("SELECT * FROM events WHERE character_id=? AND id>? ORDER BY id", (cid, event_id))

    def last_event_of_type(self, cid: int, type: str) -> dict | None:
        return self._one(
            "SELECT * FROM events WHERE character_id=? AND type=? ORDER BY id DESC LIMIT 1", (cid, type))

    def recent_action_signatures(self, cid: int, n: int) -> list[str]:
        rows = self._all(
            "SELECT meta FROM events WHERE character_id=? AND type='action' ORDER BY id DESC LIMIT ?", (cid, n))
        return [json.loads(r["meta"]).get("sig", "") if r["meta"] else "" for r in rows]

    # -- commitments -----------------------------------------------------
    def add_commitment(self, cid: int, text: str, to_party: str = "self", due_at: datetime | None = None,
                       source_event_id: int | None = None) -> int:
        return self._exec(
            "INSERT INTO commitments(character_id, text, to_party, due_at, source_event_id, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (cid, text, to_party, iso(due_at) if due_at else None, source_event_id, self._now()))

    def get_commitment(self, commitment_id: int) -> dict | None:
        return self._one("SELECT * FROM commitments WHERE id=?", (commitment_id,))

    def open_commitments(self, cid: int) -> list[dict]:
        return self._all(
            "SELECT * FROM commitments WHERE character_id=? AND status='open' ORDER BY due_at IS NULL, due_at",
            (cid,))

    def close_commitment(self, cid: int, commitment_id: int, status: str) -> bool:
        row = self.get_commitment(commitment_id)
        if not row or row["character_id"] != cid or row["status"] != "open":
            return False
        self._exec("UPDATE commitments SET status=?, closed_at=? WHERE id=?",
                   (status, self._now(), commitment_id))
        return True

    def overdue_commitments(self, cutoff: datetime) -> list[dict]:
        return self._all(
            "SELECT * FROM commitments WHERE status='open' AND due_at IS NOT NULL AND due_at<=?",
            (iso(cutoff),))

    # -- topics: things the character wants to bring up -------------------
    # -- memories --------------------------------------------------------
    def add_memory(self, cid: int, text: str, pinned: bool = False, source: str = "reflection") -> int:
        return self._exec("INSERT INTO memories(character_id, text, pinned, source, created_at) VALUES (?,?,?,?,?)",
                          (cid, text, int(pinned), source, self._now()))

    def memories(self, cid: int) -> list[dict]:
        return self._all("SELECT * FROM memories WHERE character_id=? AND status='active' ORDER BY id", (cid,))

    def close_memory(self, cid: int, mid: int, status: str) -> None:
        self._exec("UPDATE memories SET status=?, closed_at=? WHERE character_id=? AND id=? AND status='active'",
                   (status, self._now(), cid, mid))

    def add_topic(self, cid: int, text: str, why: str = "") -> int:
        return self._exec("INSERT INTO topics(character_id, text, why, created_at) VALUES (?,?,?,?)",
                          (cid, text, why, self._now()))

    def open_topics(self, cid: int) -> list[dict]:
        return self._all("SELECT * FROM topics WHERE character_id=? AND status='open' ORDER BY id", (cid,))

    def recent_topics(self, cid: int, limit: int = 12) -> list[dict]:
        """Latest topics in any state, so a dropped or already-raised one is not queued again."""
        return self._all("SELECT * FROM topics WHERE character_id=? ORDER BY id DESC LIMIT ?", (cid, limit))

    def close_topic(self, cid: int, topic_id: int, status: str) -> bool:
        row = self._one("SELECT * FROM topics WHERE id=? AND character_id=? AND status='open'", (topic_id, cid))
        if row:
            self._exec("UPDATE topics SET status=?, closed_at=? WHERE id=?", (status, self._now(), topic_id))
        return bool(row)

    def reopen_topic(self, cid: int, topic_id: int) -> None:
        """Put back what a reply had brought up: the reply is being written again."""
        self._exec("UPDATE topics SET status='open', closed_at=NULL WHERE id=? AND character_id=? AND status='raised'",
                   (topic_id, cid))

    def offer_topics(self, cid: int, topic_ids: list[int], retire_after: int) -> None:
        """Count a chat reply in which these topics were put in front of the character."""
        for tid in topic_ids:
            self._exec("UPDATE topics SET offered=offered+1 WHERE id=?", (tid,))
            row = self._one("SELECT offered FROM topics WHERE id=?", (tid,))
            if row and row["offered"] >= retire_after:
                self.close_topic(cid, tid, "raised")

    def drop_stale_topics(self, cid: int, why: tuple[str, ...], before: str) -> None:
        """Things to bring up that were only true of a day now past."""
        marks = ",".join("?" * len(why))
        self._exec(f"UPDATE topics SET status='dropped', closed_at=? WHERE character_id=? AND status='open'"
                   f" AND why IN ({marks}) AND created_at < ?", (self._now(), cid, *why, before))

    # -- what the user has coming up --------------------------------------
    def add_ahead(self, cid: int, text: str, day: str) -> int | None:
        """Keep something the user said is coming up. None if it is already kept, or was taken off."""
        if self._one("SELECT id FROM ahead WHERE character_id=? AND text=? AND day=?", (cid, text, day)):
            return None
        return self._exec("INSERT INTO ahead(character_id, text, day, said_at) VALUES (?,?,?,?)",
                          (cid, text, day, self._now()))

    def ahead(self, cid: int) -> list[dict]:
        """What is still to come, or still to be asked after, soonest first."""
        return self._all("SELECT * FROM ahead WHERE character_id=? AND status IN ('waiting', 'today')"
                         " ORDER BY day, id", (cid,))

    def set_ahead(self, aid: int, status: str, topic_id: int | None = None) -> None:
        self._exec("UPDATE ahead SET status=?, topic_id=COALESCE(?, topic_id) WHERE id=?", (status, topic_id, aid))

    def drop_ahead(self, cid: int, aid: int) -> dict | None:
        row = self._one("SELECT * FROM ahead WHERE character_id=? AND id=? AND status IN ('waiting', 'today')", (cid, aid))
        if row:
            self.set_ahead(aid, "dropped")
            if row["topic_id"]:
                self.close_topic(cid, row["topic_id"], "dropped")
        return row

    def first_chat(self, cid: int) -> str | None:
        """When the user and the character first spoke."""
        return self._one("SELECT MIN(ts) AS ts FROM events WHERE character_id=? AND type='chat'", (cid,))["ts"]

    # -- relationships ---------------------------------------------------
    def get_relationship(self, cid: int, party: str) -> dict | None:
        return self._one("SELECT * FROM relationships WHERE character_id=? AND party=?", (cid, party))

    def upsert_relationship(self, cid: int, party: str, summary: str | None = None,
                            touch: bool = False) -> None:
        self._exec("INSERT OR IGNORE INTO relationships(character_id, party) VALUES (?,?)", (cid, party))
        if summary is not None:
            self._exec("UPDATE relationships SET summary=? WHERE character_id=? AND party=?", (summary, cid, party))
        if touch:
            self._exec("UPDATE relationships SET last_contact=? WHERE character_id=? AND party=?",
                       (self._now(), cid, party))

    # -- budget ----------------------------------------------------------
    def charge(self, cid: int, pool: str, amount: int, reason: str, tick_id: int | None = None) -> None:
        self._exec(
            "INSERT INTO ledger(character_id, pool, day, amount, reason, tick_id, ts) VALUES (?,?,?,?,?,?,?)",
            (cid, pool, self.today(), amount, reason, tick_id, self._now()))

    def spent(self, cid: int, pool: str, day: str | None = None) -> int:
        row = self._one(
            "SELECT COALESCE(SUM(amount),0) AS s FROM ledger WHERE character_id=? AND pool=? AND day=?",
            (cid, pool, day or self.today()))
        return row["s"]

    # -- messages --------------------------------------------------------
    def add_message(self, cid: int, direction: str, kind: str, text: str, read: bool = False) -> int:
        now = self._now()
        return self._exec(
            "INSERT INTO messages(character_id, direction, kind, text, ts, read_at) VALUES (?,?,?,?,?,?)",
            (cid, direction, kind, text, now, now if read else None))

    def initiated_after(self, message_id: int) -> list[dict]:
        """Messages characters started on their own since this one, oldest first, with who wrote each."""
        return self._all(
            "SELECT m.id, m.text, m.ts, m.character_id, c.name FROM messages m JOIN characters c ON c.id=m.character_id"
            " WHERE m.id>? AND m.direction='out' AND m.kind='initiated' ORDER BY m.id", (message_id,))

    def last_message_id(self) -> int:
        return self._one("SELECT COALESCE(MAX(id),0) AS n FROM messages")["n"]

    def undelivered(self, cid: int) -> list[dict]:
        """Messages she started that the user's chat client has not yet confirmed showing."""
        return self._all(
            "SELECT id, text, ts FROM messages WHERE character_id=? AND direction='out' AND kind='initiated'"
            " AND delivered_at IS NULL ORDER BY id", (cid,))

    def mark_delivered(self, cid: int, ids: list[int]) -> int:
        done = 0
        for mid in ids:
            with self._lock:
                cur = self._db.execute(
                    "UPDATE messages SET delivered_at=? WHERE id=? AND character_id=? AND delivered_at IS NULL",
                    (self._now(), mid, cid))
                self._db.commit()
                done += cur.rowcount
        return done

    def take_unread_inbox(self, cid: int) -> list[dict]:
        rows = self._all(
            "SELECT * FROM messages WHERE character_id=? AND direction='in' AND read_at IS NULL ORDER BY id",
            (cid,))
        if rows:
            self._exec(
                "UPDATE messages SET read_at=? WHERE character_id=? AND direction='in' AND read_at IS NULL",
                (self._now(), cid))
        return rows

    def initiated_messages_today(self, cid: int) -> int:
        row = self._one(
            "SELECT COUNT(*) AS n FROM messages WHERE character_id=? AND direction='out'"
            " AND kind='initiated' AND substr(ts,1,10)=?", (cid, self.today()))
        return row["n"]

    def take_undelivered_initiated(self, cid: int) -> list[dict]:
        """Messages the character sent on its own that have not yet been shown in a chat."""
        rows = self._all(
            "SELECT * FROM messages WHERE character_id=? AND direction='out' AND kind='initiated'"
            " AND read_at IS NULL ORDER BY id", (cid,))
        if rows:
            self._exec(
                "UPDATE messages SET read_at=? WHERE character_id=? AND direction='out'"
                " AND kind='initiated' AND read_at IS NULL", (self._now(), cid))
        return rows

    def outbox(self, cid: int) -> list[dict]:
        return self._all("SELECT * FROM messages WHERE character_id=? AND direction='out' ORDER BY id", (cid,))

    # -- the chat page's transcript ----------------------------------------
    # A chat client such as SillyTavern keeps its own transcript and sends all of it each time. The
    # chat page on the dashboard has none of its own: these lines are it.
    def add_line(self, cid: int, who: str, text: str, message_id: int | None = None, ts: str | None = None) -> int:
        return self._exec("INSERT INTO lines(character_id, who, text, message_id, ts) VALUES (?,?,?,?,?)",
                          (cid, who, text, message_id, ts or self._now()))

    def lines(self, cid: int, limit: int = 400) -> list[dict]:
        """The latest lines of the chat page's transcript, oldest first."""
        return self._all("SELECT * FROM lines WHERE character_id=? AND who != 'open' ORDER BY id DESC LIMIT ?",
                         (cid, limit))[::-1]

    def line_count(self, cid: int) -> int:
        return self._one("SELECT COUNT(*) AS n FROM lines WHERE character_id=? AND who != 'open'", (cid,))["n"]

    def chat_opened(self, cid: int) -> str | None:
        """When the chat page was first opened for this character, if it has been."""
        return self._one("SELECT MIN(ts) AS ts FROM lines WHERE character_id=? AND who='open'", (cid,))["ts"]

    def update_line(self, line_id: int, text: str) -> None:
        self._exec("UPDATE lines SET text=?, ts=? WHERE id=?", (text, self._now(), line_id))

    def reword_line(self, line_id: int, text: str) -> None:
        """Other words for a line, which stays where and when it was."""
        self._exec("UPDATE lines SET text=? WHERE id=?", (text, line_id))

    def reword_said(self, cid: int, name: str, old: str, new: str, message_id: int | None = None) -> int | None:
        """Something she said is given other words wherever it is on record: the message, and the
        event it was said in. Returns that event's id, if it was found."""
        if message_id:
            self._exec("UPDATE messages SET text=? WHERE character_id=? AND id=?", (new, cid, message_id))
        else:
            self._exec("UPDATE messages SET text=? WHERE id=(SELECT MAX(id) FROM messages WHERE character_id=?"
                       " AND direction='out' AND text=?)", (new, cid, old))
        said = self._one("SELECT id, text FROM events WHERE character_id=? AND provenance='self' AND text IN (?, ?)"
                         " ORDER BY id DESC LIMIT 1", (cid, old, f"{name}: {old}"))
        if not said:
            return None
        self.update_event_text(said["id"], f"{name}: {new}" if said["text"].startswith(f"{name}: ") else new)
        return said["id"]

    def drop_line(self, cid: int, line_id: int) -> None:
        self._exec("DELETE FROM lines WHERE character_id=? AND id=?", (cid, line_id))

    def withdraw_message(self, cid: int, message_id: int) -> None:
        """A message she started is taken back by the user. It stops being something she sent: it is
        not shown again, not counted, and not on her record of what she has done. The words are kept
        only so that she is refused if she goes to send the same thing again."""
        sent = self._one("SELECT * FROM messages WHERE character_id=? AND id=? AND kind='initiated'", (cid, message_id))
        if not sent:
            return
        self._exec("UPDATE messages SET kind='removed' WHERE id=?", (message_id,))
        until = iso(parse(sent["ts"]) + timedelta(minutes=2))
        for e in self._all("SELECT id, meta FROM events WHERE character_id=? AND type='action' AND ts>=? AND ts<=?"
                           " ORDER BY id", (cid, sent["ts"], until)):
            if (json.loads(e["meta"]) if e["meta"] else {}).get("tool") == "message_user":
                self._exec("DELETE FROM events WHERE id=?", (e["id"],))
                break

    def started_not_shown(self, cid: int, since: str) -> list[dict]:
        """Messages she started after `since` that are not in the chat page's transcript yet."""
        return self._all(
            "SELECT id, text, ts FROM messages WHERE character_id=? AND direction='out' AND kind='initiated'"
            " AND ts > ? AND id NOT IN (SELECT message_id FROM lines WHERE character_id=? AND message_id IS NOT NULL)"
            " ORDER BY id", (cid, since, cid))

    def line(self, cid: int, line_id: int) -> dict | None:
        return self._one("SELECT * FROM lines WHERE character_id=? AND id=?", (cid, line_id))

    # -- pictures that go with lines of the chat page ------------------------
    def add_picture(self, cid: int, line_id: int, prompt: str = "") -> int:
        return self._exec("INSERT INTO pictures(character_id, line_id, prompt, status, ts) VALUES (?,?,?,'making',?)",
                          (cid, line_id, prompt, self._now()))

    def set_picture(self, pid: int, status: str, file: str | None = None, error: str | None = None,
                    prompt: str | None = None) -> None:
        self._exec("UPDATE pictures SET status=?, file=COALESCE(?, file), error=?, prompt=COALESCE(?, prompt) WHERE id=?",
                   (status, file, error, prompt, pid))

    def picture(self, cid: int, pid: int) -> dict | None:
        return self._one("SELECT * FROM pictures WHERE character_id=? AND id=?", (cid, pid))

    def line_pictures(self, cid: int) -> dict[int, dict]:
        """The picture that goes with each line that has one: the newest, if it was drawn more than once."""
        return {p["line_id"]: p for p in self._all("SELECT * FROM pictures WHERE character_id=? ORDER BY id", (cid,))}

    def drop_pictures(self, cid: int, line_id: int | None = None, pid: int | None = None) -> list[dict]:
        """Take pictures off the record: a line's, or one. Returns them, so their files can go too."""
        gone = [p for p in self._all("SELECT * FROM pictures WHERE character_id=?", (cid,))
                if (line_id is not None and p["line_id"] == line_id) or (pid is not None and p["id"] == pid)]
        for p in gone:
            self._exec("DELETE FROM pictures WHERE id=?", (p["id"],))
        return gone

    def pictures_today(self, cid: int) -> int:
        return self._one("SELECT COUNT(*) AS n FROM pictures WHERE character_id=? AND status != 'failed'"
                         " AND substr(ts,1,10)=?", (cid, self.today()))["n"]

    # -- settings changed on the dashboard -------------------------------
    # -- the morning paper ----------------------------------------------
    def add_paper(self, day: str, place: str, body: dict) -> int:
        return self._exec("INSERT OR REPLACE INTO papers(day, place, body, made_at) VALUES (?,?,?,?)",
                          (day, place, json.dumps(body), self._now()))

    def paper(self, day: str, place: str) -> dict | None:
        row = self._one("SELECT * FROM papers WHERE day=? AND place=?", (day, place))
        return {**row, "body": json.loads(row["body"])} if row else None

    def papers(self, limit: int = 10) -> list[dict]:
        """The latest editions of each world's paper, newest first; `limit` is for each."""
        return [{"id": r["id"], "day": r["day"], "place": r["place"], "made_at": r["made_at"], **json.loads(r["body"])}
                for r in self._all(
                    "SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY lower(place) ORDER BY day DESC, id DESC) AS n "
                    "FROM papers) WHERE n<=? ORDER BY day DESC, id DESC", (limit,))]

    def events_between(self, cid: int, type: str, start: str, end: str) -> list[dict]:
        return self._all("SELECT * FROM events WHERE character_id=? AND type=? AND ts>=? AND ts<? ORDER BY id",
                         (cid, type, start, end))

    def setting(self, key: str, default=None):
        row = self._one("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(row["value"]) if row else default

    def set_setting(self, key: str, value) -> None:
        """Keep a group of settings; None forgets it."""
        if value is None:
            self._exec("DELETE FROM settings WHERE key=?", (key,))
        else:
            self._exec("INSERT INTO settings(key, value) VALUES(?, ?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))

    def fail_unfinished_pictures(self, why: str) -> None:
        self._exec("UPDATE pictures SET status='failed', error=? WHERE status='making'", (why,))

    # -- voice notes that say lines of the chat page aloud --------------------
    def add_voice(self, cid: int, line_id: int) -> int:
        return self._exec("INSERT INTO voice_notes(character_id, line_id, status, ts) VALUES (?,?,'making',?)",
                          (cid, line_id, self._now()))

    def set_voice(self, vid: int, status: str, file: str | None = None, error: str | None = None) -> None:
        self._exec("UPDATE voice_notes SET status=?, file=COALESCE(?, file), error=? WHERE id=?",
                   (status, file, error, vid))

    def voice(self, cid: int, vid: int) -> dict | None:
        return self._one("SELECT * FROM voice_notes WHERE character_id=? AND id=?", (cid, vid))

    def line_voices(self, cid: int) -> dict[int, dict]:
        """The voice note that goes with each line that has one: the newest, if it was said more than once."""
        return {v["line_id"]: v for v in self._all("SELECT * FROM voice_notes WHERE character_id=? ORDER BY id", (cid,))}

    def drop_voices(self, cid: int, line_id: int) -> list[dict]:
        """Take a line's voice notes off the record. Returns them, so their files can go too."""
        gone = self._all("SELECT * FROM voice_notes WHERE character_id=? AND line_id=?", (cid, line_id))
        self._exec("DELETE FROM voice_notes WHERE character_id=? AND line_id=?", (cid, line_id))
        return gone

    def voices_today(self, cid: int) -> int:
        return self._one("SELECT COUNT(*) AS n FROM voice_notes WHERE character_id=? AND status != 'failed'"
                         " AND substr(ts,1,10)=?", (cid, self.today()))["n"]

    def fail_unfinished_voices(self, why: str) -> None:
        self._exec("UPDATE voice_notes SET status='failed', error=? WHERE status='making'", (why,))

    # -- wakeups ---------------------------------------------------------
    def add_wakeup(self, cid: int, due_at: datetime, trigger: str, payload: dict | None = None) -> int:
        return self._exec(
            "INSERT INTO wakeups(character_id, due_at, trigger, payload) VALUES (?,?,?,?)",
            (cid, iso(due_at), trigger, json.dumps(payload) if payload else None))

    def replace_heartbeat(self, cid: int, due_at: datetime) -> None:
        self._exec("DELETE FROM wakeups WHERE character_id=? AND trigger='heartbeat' AND fired_at IS NULL",
                   (cid,))
        self.add_wakeup(cid, due_at, "heartbeat")

    def replace_pending(self, cid: int, trigger: str, due_at: datetime, payload: dict | None = None) -> None:
        """Keep at most one pending wake-up of this kind for the character."""
        self._exec("DELETE FROM wakeups WHERE character_id=? AND trigger=? AND fired_at IS NULL", (cid, trigger))
        self.add_wakeup(cid, due_at, trigger, payload)

    def has_pending(self, cid: int, trigger: str) -> bool:
        return bool(self._one("SELECT id FROM wakeups WHERE character_id=? AND trigger=? AND fired_at IS NULL LIMIT 1",
                              (cid, trigger)))

    def replace_peer(self, cid: int, sender: int, due_at: datetime) -> None:
        """Wake a character for what another has said to them: once for each who has."""
        for w in self._all("SELECT id, payload FROM wakeups WHERE character_id=? AND trigger='peer' AND fired_at IS NULL",
                           (cid,)):
            if (json.loads(w["payload"]) if w["payload"] else {}).get("from") == sender:
                self._exec("DELETE FROM wakeups WHERE id=?", (w["id"],))
        self.add_wakeup(cid, due_at, "peer", {"from": sender})

    def clear_pending(self, cid: int, trigger: str) -> None:
        self._exec("DELETE FROM wakeups WHERE character_id=? AND trigger=? AND fired_at IS NULL", (cid, trigger))

    def replace_timer(self, cid: int, due_at: datetime, payload: dict | None = None) -> None:
        self.replace_pending(cid, "timer", due_at, payload)

    def timers_since(self, cid: int, since: datetime) -> list[dict]:
        """The wake-ups she set herself that have come and gone since then: when, and what for."""
        rows = self._all(
            "SELECT due_at, payload FROM wakeups WHERE character_id=? AND trigger='timer'"
            " AND fired_at IS NOT NULL AND due_at>=? ORDER BY due_at", (cid, iso(since)))
        return [{"due_at": r["due_at"], "note": (json.loads(r["payload"]) if r["payload"] else {}).get("note", "")}
                for r in rows]

    def pending_timer(self, cid: int) -> str | None:
        row = self._one(
            "SELECT MIN(due_at) AS d FROM wakeups WHERE character_id=? AND trigger='timer' AND fired_at IS NULL",
            (cid,))
        return row["d"]

    def recover(self) -> list[int]:
        """Repair what a crash mid-tick leaves behind. Returns characters given a new heartbeat.

        A crashed tick has already consumed its wake-up but never scheduled the next heartbeat,
        which would leave the character asleep forever.
        """
        for row in self._all("SELECT id FROM ticks WHERE ended_at IS NULL"):
            self.end_tick(row["id"], "error", 0, {"error": "interrupted"})
        return self.rescue()

    def rescue(self, after: timedelta = timedelta(0)) -> list[int]:
        """Give a heartbeat, this long from now, to every character who is not paused and has none
        waiting. Returns who they were. Whatever a wake-up ran into, nobody stays without a next one."""
        stranded = self._all(
            "SELECT id FROM characters WHERE status != 'paused' AND id NOT IN"
            " (SELECT character_id FROM wakeups WHERE trigger='heartbeat' AND fired_at IS NULL)")
        for row in stranded:
            self.add_wakeup(row["id"], self.clock.now() + after, "heartbeat")
        return [r["id"] for r in stranded]

    def due_wakeups(self, now: datetime) -> list[dict]:
        rows = self._all(
            # Heartbeats sort last: any other tick reschedules the heartbeat, so it never doubles up.
            "SELECT * FROM wakeups WHERE fired_at IS NULL AND due_at<=?"
            " ORDER BY trigger='heartbeat', due_at, id", (iso(now),))
        for r in rows:
            r["payload"] = json.loads(r["payload"]) if r["payload"] else None
        return rows

    def next_wakeup_at(self) -> str | None:
        row = self._one("SELECT MIN(due_at) AS d FROM wakeups WHERE fired_at IS NULL")
        return row["d"]

    def mark_fired(self, wakeup_id: int) -> None:
        self._exec("UPDATE wakeups SET fired_at=? WHERE id=?", (self._now(), wakeup_id))

    # -- ticks -----------------------------------------------------------
    def start_tick(self, cid: int, trigger: str) -> int:
        return self._exec("INSERT INTO ticks(character_id, trigger, started_at) VALUES (?,?,?)",
                          (cid, trigger, self._now()))

    def end_tick(self, tick_id: int, outcome: str, tokens: int, audit: Any) -> None:
        self._exec("UPDATE ticks SET ended_at=?, outcome=?, tokens=?, audit=? WHERE id=?",
                   (self._now(), outcome, tokens, json.dumps(audit), tick_id))

    def close_open_tick(self, cid: int, outcome: str, audit: Any) -> int | None:
        row = self._one(
            "SELECT id FROM ticks WHERE character_id=? AND ended_at IS NULL ORDER BY id DESC LIMIT 1", (cid,))
        if row:
            self.end_tick(row["id"], outcome, 0, audit)
        return row["id"] if row else None

    def latest_time(self) -> str | None:
        """The latest timestamp anywhere in the record, for resuming a simulated clock."""
        row = self._one("SELECT MAX(t) AS t FROM (SELECT MAX(ts) AS t FROM events"
                        " UNION ALL SELECT MAX(started_at) FROM ticks)")
        return row["t"]

    def get_tick(self, tick_id: int) -> dict:
        row = self._one("SELECT * FROM ticks WHERE id=?", (tick_id,))
        row["audit"] = json.loads(row["audit"]) if row["audit"] else None
        return row

    def last_tick_end(self, cid: int) -> str | None:
        row = self._one("SELECT MAX(ended_at) AS t FROM ticks WHERE character_id=?", (cid,))
        return row["t"]

    def last_own_tick(self, cid: int) -> str | None:
        """When she last did something with her own time: a wake-up that got as far as the model."""
        row = self._one("SELECT MAX(ended_at) AS t FROM ticks WHERE character_id=? AND outcome IN"
                        " ('acted','idle','triaged_out') AND trigger NOT IN ('chat','group','after_chat')", (cid,))
        return row["t"]

    def decided_tick_count(self, cid: int) -> int:
        row = self._one(
            "SELECT COUNT(*) AS n FROM ticks WHERE character_id=? AND outcome IN ('acted','replied','idle')",
            (cid,))
        return row["n"]

    # -- what she has told the user about her own life --------------------
    def add_told(self, cid: int, event_id: int | None, text: str) -> int:
        return self._exec("INSERT INTO told(character_id, event_id, text, ts) VALUES (?,?,?,?)",
                          (cid, event_id, text, self._now()))

    def told(self, cid: int, limit: int = 3000) -> list[dict]:
        return self._all("SELECT * FROM told WHERE character_id=? ORDER BY id DESC LIMIT ?", (cid, limit))[::-1]

    def delete_told(self, cid: int, told_id: int | None = None, event_id: int | None = None) -> None:
        self._exec("DELETE FROM told WHERE character_id=? AND (id=? OR event_id=?)", (cid, told_id, event_id))

    # -- belongings: the things she has ------------------------------------
    def belongings(self, cid: int, gone: bool = False) -> list[dict]:
        """What she has, oldest first; or, with `gone`, what she has had and no longer does."""
        return self._all(f"SELECT * FROM belongings WHERE character_id=? AND gone_at IS {'NOT ' if gone else ''}NULL"
                         " ORDER BY id", (cid,))

    def belonging(self, cid: int, item: int) -> dict | None:
        return self._one("SELECT * FROM belongings WHERE character_id=? AND id=?", (cid, item))

    def add_belonging(self, cid: int, name: str, note: str = "", source: str = "self") -> int:
        return self._exec("INSERT INTO belongings(character_id, name, note, source, got_at) VALUES (?,?,?,?,?)",
                          (cid, name, note, source, self._now()))

    def change_belonging(self, cid: int, item: int, name: str, note: str, source: str) -> None:
        self._exec("UPDATE belongings SET name=?, note=?, source=? WHERE character_id=? AND id=?",
                   (name, note, source, cid, item))

    def lose_belonging(self, cid: int, item: int, how: str = "") -> None:
        self._exec("UPDATE belongings SET gone_at=?, gone_how=? WHERE character_id=? AND id=?",
                   (self._now(), how, cid, item))

    def drop_belonging(self, cid: int, item: int) -> None:
        self._exec("DELETE FROM belongings WHERE character_id=? AND id=?", (cid, item))

    def raise_belonging(self, item: int) -> None:
        self._exec("UPDATE belongings SET raised_at=? WHERE id=?", (self._now(), item))

    # -- phrases resting: repeated lately, and kept out of her next few replies --
    def resting(self, cid: int) -> list[dict]:
        return self._all("SELECT * FROM resting WHERE character_id=? AND left>0 ORDER BY id", (cid,))

    def rest_phrases(self, cid: int, phrases: list[str], replies: int) -> None:
        """Put phrases to rest for so many replies. One already resting starts its count again."""
        for phrase in phrases:
            had = self._one("SELECT id FROM resting WHERE character_id=? AND lower(phrase)=lower(?)", (cid, phrase))
            if had:
                self._exec("UPDATE resting SET left=? WHERE id=?", (replies, had["id"]))
            else:
                self._exec("INSERT INTO resting(character_id, phrase, left, since) VALUES (?,?,?,?)",
                           (cid, phrase, replies, self._now()))

    def a_reply_rested(self, cid: int) -> None:
        """One more reply has gone by: every resting phrase is one nearer to being let back."""
        self._exec("UPDATE resting SET left=left-1 WHERE character_id=?", (cid,))
        self._exec("DELETE FROM resting WHERE character_id=? AND left<=0", (cid,))

    def lift_resting(self, cid: int, item: int | None = None, phrase: str | None = None) -> None:
        self._exec("DELETE FROM resting WHERE character_id=? AND (id=? OR lower(phrase)=lower(?))",
                   (cid, item, phrase or ""))

    # -- story arcs: the unfinished things in her life, and how far along each is --
    def add_arc(self, cid: int, title: str, stands: str, length: int, next_at: datetime,
                status: str = "open") -> int:
        return self._exec("INSERT INTO arcs(character_id, title, stands, length, status, next_at, created_at)"
                          " VALUES (?,?,?,?,?,?,?)", (cid, title, stands, length, status, iso(next_at), self._now()))

    def arcs(self, cid: int) -> list[dict]:
        return self._all("SELECT * FROM arcs WHERE character_id=? ORDER BY id", (cid,))

    def update_arc(self, arc_id: int, **fields: Any) -> None:
        if fields.get("status") == "resolved":
            fields["closed_at"] = self._now()
        if isinstance(fields.get("next_at"), datetime):
            fields["next_at"] = iso(fields["next_at"])
        self._exec(f"UPDATE arcs SET {', '.join(k + '=?' for k in fields)} WHERE id=?", (*fields.values(), arc_id))

    # -- mood: how she feels right now. It fades by itself ---------------
    def set_mood(self, cid: int, text: str) -> None:
        self._exec("INSERT INTO moods(character_id, text, ts) VALUES (?,?,?)", (cid, text, self._now()))

    def mood(self, cid: int, lasts: timedelta = timedelta(hours=8)) -> dict | None:
        row = self._one("SELECT text, ts FROM moods WHERE character_id=? ORDER BY id DESC LIMIT 1", (cid,))
        return row if row and row["text"] and self.clock.now() - parse(row["ts"]) < lasts else None

    # -- rhythm: the parts of her ordinary day, in order -----------------
    def set_rhythm(self, cid: int, parts: list[tuple[int, str]], kind: str = "day") -> None:
        self._exec("DELETE FROM rhythm WHERE character_id=? AND kind=?", (cid, kind))
        for hour, doing in parts:
            self._exec("INSERT INTO rhythm(character_id, from_hour, doing, kind) VALUES (?,?,?,?)",
                       (cid, hour, doing, kind))

    def rhythm(self, cid: int, kind: str = "day") -> list[dict]:
        return self._all("SELECT from_hour, doing FROM rhythm WHERE character_id=? AND kind=? ORDER BY id", (cid, kind))

    def days_off(self, cid: int) -> list[int] | None:
        """The weekdays (0 for Monday) that are days off for her. None while that is not worked out."""
        row = self._one("SELECT days FROM days_off WHERE character_id=?", (cid,))
        return json.loads(row["days"]) if row else None

    def set_days_off(self, cid: int, days: list[int] | None) -> None:
        self._exec("DELETE FROM days_off WHERE character_id=?", (cid,))
        if days is not None:
            self._exec("INSERT INTO days_off(character_id, days) VALUES (?,?)", (cid, json.dumps(sorted(set(days)))))

    # -- presence: whether the user is with her in person ----------------
    def set_presence(self, cid: int, state: str, due_at: datetime | None = None) -> None:
        self._exec("INSERT INTO presence(character_id, state, due_at, ts) VALUES (?,?,?,?)",
                   (cid, state, iso(due_at) if due_at else None, self._now()))

    def presence(self, cid: int) -> dict:
        row = self._one("SELECT state, due_at, ts FROM presence WHERE character_id=? ORDER BY id DESC LIMIT 1", (cid,))
        return row or {"state": "away", "due_at": None, "ts": None}

    # -- the dashboard ---------------------------------------------------
    def overview(self, cid: int, events: int = 400) -> dict:
        """Everything the dashboard page shows for one character, as plain JSON-ready values."""
        char = self.get_character(cid)
        cfg, card, ident = char["config"], char["seed_card"], self.identity(cid)
        rel = self.get_relationship(cid, "user") or {}
        nxt = self._one("SELECT due_at, trigger FROM wakeups WHERE character_id=? AND fired_at IS NULL"
                        " ORDER BY due_at LIMIT 1", (cid,))
        rows = self._all("SELECT id, ts, type, text, provenance, mark FROM events WHERE character_id=?"
                         " ORDER BY id DESC LIMIT ?", (cid, events))
        pick = lambda row, keys: {k: row[k] for k in keys}
        return {
            "id": cid, "name": char["name"], "status": char["status"], "user": cfg.user_name,
            "created_at": char["created_at"],
            "neighbours": [n["name"] for n in self.neighbours(cid)],
            "hide_pictures": cfg.hide_pictures,
            "notify": cfg.notify,
            "reach": cfg.reach,
            "unread": self.unread(cid),
            "card": {**{k: card.get(k) or "" for k in ("description", "personality", "scenario", "mes_example",
                                                       "world", "looks", "picture_tags", "calendar", "voice",
                                                       "habits", "pronouns")},
                     "lore": [{"keys": e.get("keys") or [], "content": e.get("content") or "",
                               "constant": bool(e.get("constant"))}
                              for e in card.get("lore", [])]},
            "pronouns": pronouns.of(card),       # as they are used: set on the card, or worked out from it
            "identity": pick(ident, ("version", "notes", "goals", "created_at")),
            "about_user": {"summary": rel.get("summary") or "", "last_contact": rel.get("last_contact")},
            "budget": {"auto": {"spent": self.spent(cid, "auto"), "cap": cfg.daily_tokens_auto},
                       "chat": {"spent": self.spent(cid, "chat"), "cap": cfg.daily_tokens_chat},
                       "messages": {"spent": self.initiated_messages_today(cid), "cap": cfg.daily_message_cap},
                       "pictures": {"spent": self.pictures_today(cid), "cap": cfg.daily_picture_cap},
                       "voice": {"spent": self.voices_today(cid), "cap": cfg.daily_voice_cap}},
            "next_wakeup": nxt,
            "topics": [pick(t, ("id", "text", "why", "offered", "created_at")) for t in self.open_topics(cid)],
            "commitments": [pick(c, ("id", "text", "to_party", "due_at", "created_at"))
                            for c in self.open_commitments(cid)],
            "memories": [pick(m, ("id", "text", "pinned", "source", "created_at")) for m in self.memories(cid)],
            "told": [pick(t, ("id", "text", "ts")) for t in self.told(cid)],
            "resting": [pick(r, ("id", "phrase", "left")) for r in self.resting(cid)],
            "belongings": [pick(b, ("id", "name", "note", "source", "got_at")) for b in self.belongings(cid)],
            "gone": [pick(b, ("id", "name", "source", "gone_at", "gone_how")) for b in self.belongings(cid, gone=True)][-10:],
            "arcs": [pick(a, ("id", "title", "stands", "beats", "status", "next_at", "created_at", "closed_at"))
                     for a in self.arcs(cid) if a["status"] != "seed"],
            "mood": self.mood(cid),
            "meetings": self._meetings_shown(cid),
            "rhythm": self.rhythm(cid),
            "rhythm_off": self.rhythm(cid, "off"),
            "days_off": self.days_off(cid),
            "ahead": [pick(a, ("id", "text", "day", "said_at", "status")) for a in self.ahead(cid)],
            "presence": self.presence(cid),
            "events": rows[::-1],
            "marked": self.marked(cid, limit=200),
            "events_total": self._one("SELECT COUNT(*) AS n FROM events WHERE character_id=?", (cid,))["n"],
        }

    def _meetings_shown(self, cid: int) -> list[dict]:
        """Her latest meetings with other characters, for the dashboard: who, where, and what was said."""
        names = {c["id"]: c["name"] for c in self.list_characters()}
        return [{"id": m["id"], "with": names.get(m["other_id"] if m["character_id"] == cid else m["character_id"], "?"),
                 "place": m["place"], "held_at": m["held_at"], "event_id": m["notes"].get(str(cid)),
                 "lines": [{"name": names.get(l["who"], "?"), "own": l["who"] == cid, "text": l["text"]}
                           for l in m["lines"]]} for m in self.meetings_held(cid)]

    # -- feed ------------------------------------------------------------
    def feed(self, cid: int, after_event_id: int = 0) -> list[dict]:
        return self.events_after(cid, after_event_id)
