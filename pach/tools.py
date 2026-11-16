"""Tools: a function, a schema the model sees, and a gate. Adding one does not touch the engine."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Callable

from .clock import Clock, iso, parse
from .store import CharacterConfig, RecordStore


class ToolError(Exception):
    """Raised by a tool or its gate. The message is shown to the model as the result."""


@dataclass
class ToolContext:
    store: RecordStore
    clock: Clock
    character_id: int
    config: CharacterConfig
    tick_id: int
    workspace: Path
    story: bool = False   # this wake-up moves one of her story arcs on: the subject is meant to come up again
    card: str = ""        # what the card says about her, so a note cannot be the card said back
    visit: str = "away"   # away | coming | here: whether the user is with her in person


@dataclass
class Tool:
    name: str
    description: str
    schema: dict                     # arg name -> short type/description
    fn: Callable[[ToolContext, dict], str]
    taints: bool = False             # returns untrusted content (web pages, foreign files)
    blocked_after_taint: bool = False  # unavailable for the rest of a tick once tainted
    repeatable: bool = False         # identical calls across ticks are normal (e.g. an hourly wake-up)
    # At most one call per wake-up for each key this returns (e.g. one write per file path).
    tick_limit_key: Callable[[dict], str] | None = None
    max_per_tick: int | None = None  # successful calls allowed per wake-up
    silent: bool = False             # the tool writes its own event; the engine adds no 'action' entry


# -- workspace ------------------------------------------------------------
def _resolve(ctx: ToolContext, rel: str) -> Path:
    root = ctx.workspace.resolve()
    if not rel or Path(rel).is_absolute():
        raise ToolError("path must be relative to your workspace")
    target = (root / rel).resolve()
    if not target.is_relative_to(root):
        raise ToolError("path escapes your workspace")
    return target


def _usage(root: Path) -> int:
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file()) if root.exists() else 0


def workspace_write(ctx: ToolContext, args: dict) -> str:
    target = _resolve(ctx, str(args.get("path", "")))
    content = str(args.get("content", ""))
    append = str(args.get("mode", "append")).lower() != "overwrite"
    old = target.read_text("utf-8", errors="replace") if target.is_file() else ""
    # Refuse to write what is already there: small models happily rewrite the same entry forever.
    if _contained(content, old):
        raise ToolError(f"{args['path']} already contains almost exactly this text; nothing written. "
                        "Write something new, or sleep.")
    # Same check against other recent files, so a new filename is not a way round it.
    root = ctx.workspace.resolve()
    others = [p for p in root.rglob("*") if p.is_file() and p != target] if root.exists() else []
    for other in sorted(others, key=lambda p: p.stat().st_mtime, reverse=True)[:10]:
        if _contained(content, other.read_text("utf-8", errors="replace")):
            raise ToolError(f"you already wrote almost exactly this in {other.relative_to(root).as_posix()}; "
                            "nothing written. Write something new, or sleep.")
    if append and old:
        content = old + ("" if old.endswith("\n") else "\n") + content
    data = content.encode("utf-8")
    if _usage(ctx.workspace) - len(old.encode("utf-8")) + len(data) > ctx.config.workspace_quota_bytes:
        raise ToolError("workspace quota exceeded")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return f"{'appended to' if append else 'wrote'} {args['path']} (now {len(data)} bytes)"


def _contained(new: str, old: str, threshold: float = 0.85) -> bool:
    """True if most of `new` already appears in `old` as substantial runs of identical text."""
    new, old = new[:4000], old[-8000:]
    if not new or not old:
        return False
    if new in old:
        return True
    # Whole sentences lifted from `old`. Counted per sentence so a passage repeated twice in `new`
    # still counts in full; the block match below can only use each stretch of `old` once.
    squash = lambda s: " ".join(s.split()).lower()
    source = squash(old)
    sentences = [s for s in re.split(r"(?<=[.!?])\s+|\n+", new) if len(s.strip()) >= 20]
    if sum(len(s) for s in sentences if squash(s) in source) / len(new) >= threshold:
        return True
    blocks = difflib.SequenceMatcher(None, new, old, autojunk=False).get_matching_blocks()
    return sum(b.size for b in blocks if b.size >= 20) / len(new) >= threshold


_COMMON = set("""about after again also another been before being could from have into just keep more might much
next only perhaps really should some still than that their them then there these they thing think this those
through time what when where which while will with without would your""".split())


def _same_subject(new: str, old: str, threshold: float = 0.6) -> bool:
    """True if `new` is `old` reworded: most of its distinctive words already appear there."""
    mine = _words(new)
    return len(mine) >= 6 and len(mine & _words(old)) / len(mine) >= threshold


def _restates(text: str, source: str) -> bool:
    """True if most of `text` is sentences that say what one passage of `source` already says.

    Measured sentence against passage, not against the whole source: a new event is made of the
    card's own words (the crate, hold three) and must not be refused for that.
    """
    from .memory import stems     # memory imports this module
    passages = [stems(p) for p in re.split(r"(?<=[.!?])\s+|\n+", source)]
    passages = [a | b for a, b in zip(passages, passages[1:] + [set()])]   # a fact can straddle two sentences
    total = known = 0
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        mine = stems(sentence)
        if len(mine) < 4:
            continue
        total += len(mine)
        if any(len(mine & p) / len(mine) >= 0.8 for p in passages):
            known += len(mine)
    return total > 0 and known / total >= 0.6


def _speaks_for(text: str, user: str, here: bool) -> str | None:
    """Why a note cannot stand, if it has the user doing or saying things. None if it is hers alone.

    Left to herself after "come in, have some tea", a small model carries the scene on alone: shows the
    user round, climbs the tower with them, has them ask questions. Only the user can say what they did.
    """
    name = re.escape(user)
    if here:
        if re.search(rf"(?i)\b{name}\b|\b(?:we|us|our|together)\b", text):
            return (f"{user} is here, and what the two of you do happens in your conversation with them, not in "
                    f"your notes: you cannot write what {user} said or did. If there is something you want to do "
                    "with them, queue it as a thing to bring up; otherwise note something that is yours alone, or sleep")
        return None
    doing = re.search(rf"\b{name}\b(?!')\s+(?:and I\b|(?:is|was|has|had|will|would|can|could|also|then|just)\b"
                      rf"|[a-z]+(?:s|ed)\b)", text)
    done_to = re.search(rf"(?i)\b(?:with|greet\w*|lead\w*|led|show(?:s|ed|ing)?|took|take|taking|hand(?:s|ed|ing)?"
                        rf"|invit\w*|offer(?:s|ed|ing)?|pour\w*|welcom\w*|join\w*) {name}\b", text)
    if doing or done_to:
        return (f"{user} is not with you, so you cannot have done that with them, and you cannot write what "
                f"{user} said or did. Note something from your own day, or sleep")
    return None


def _words(text: str) -> set[str]:
    """The distinctive words of a text: four letters or more, minus the commonest."""
    return {w for w in re.findall(r"[a-z0-9']{4,}", text.lower()) if w not in _COMMON}


def workspace_read(ctx: ToolContext, args: dict) -> str:
    target = _resolve(ctx, str(args.get("path", "")))
    if not target.is_file():
        raise ToolError("no such file")
    return target.read_text("utf-8", errors="replace")[:20_000]


def workspace_list(ctx: ToolContext, args: dict) -> str:
    root = ctx.workspace.resolve()
    files = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()) if root.exists() else []
    return "\n".join(files) or "(empty)"


# -- messaging ------------------------------------------------------------
def message_user(ctx: ToolContext, args: dict) -> str:
    text = str(args.get("text", "")).strip()
    if not text:
        raise ToolError("text is required")
    if ctx.store.initiated_messages_today(ctx.character_id) >= ctx.config.daily_message_cap:
        raise ToolError("daily message cap reached")
    if any(_contained(text, m["text"]) for m in ctx.store.outbox(ctx.character_id)[-5:]):
        raise ToolError("you already told the user almost exactly this; nothing sent")
    ctx.store.add_message(ctx.character_id, "out", "initiated", text)
    # Push notification (ntfy etc.) hooks in here.
    return "sent"


# -- inner life -----------------------------------------------------------
def note_event(ctx: ToolContext, args: dict) -> str:
    text = str(args.get("text", "")).strip()
    if len(text) < 15:
        raise ToolError("text is required: a sentence or two about what happened or what you thought")
    # Asked for one to three sentences; a small model will write a page and wander off the facts.
    text = " ".join(re.split(r"(?<=[.!?])\s+", text)[:4])[:600]
    why = _speaks_for(text, ctx.config.user_name, ctx.visit == "here")
    if why:
        raise ToolError(why)
    # Asked what has happened, a small model reads a line of its card back ("I received a sealed
    # crate in hold three"). That is how things already were, not something new.
    if _restates(text, ctx.card):
        raise ToolError("that is how things already were, not something that has happened since; note "
                        "something new that happened today, or sleep")
    recent = ctx.store.events_of_types(ctx.character_id, ("life",), 12)
    # A lower bar than elsewhere: a note that opens with the same sentences as an earlier one is that note again.
    # A step in a story arc is about the same letter or the same crate as the last one, in many of the
    # same words; there only a near copy is refused.
    if any(_contained(text, e["text"], 0.7 if ctx.story else 0.4)
           or (_same_subject(text, e["text"]) and not ctx.story) for e in recent):
        raise ToolError("you already noted this, in nearly the same words; note something that has "
                        "actually happened since, about a different part of your life, or sleep")
    # Reworded further, the same subject still comes round every few hours (the tomato plant thriving,
    # then twice as tall, then drooping). A lower bar for the notes just before this one.
    mine = _words(text)
    if not ctx.story and len(mine) >= 6 and any(
            len(mine & _words(e["text"])) / len(mine) >= 0.4 for e in recent[-6:]):
        raise ToolError("you wrote about this only a little while ago; note something from a different "
                        "part of your life, or sleep")
    # After a conversation a small model "notes" what it just said in it. That is not a new event.
    said = [e["text"] for e in ctx.store.events_of_types(ctx.character_id, ("chat",), 6) if e["provenance"] == "self"]
    if any(_contained(text, s, 0.4) or _same_subject(text, s) for s in said):
        raise ToolError("that is what you said in conversation, not something that has happened since; "
                        "note something new from your own day, or sleep")
    ctx.store.add_event(ctx.character_id, "life", text, ctx.tick_id, importance=0.5)
    return "noted"


def topic_add(ctx: ToolContext, args: dict) -> str:
    text = str(args.get("text", "")).strip()
    if not text:
        raise ToolError("text is required")
    topics = ctx.store.open_topics(ctx.character_id)
    for t in ctx.store.recent_topics(ctx.character_id):
        if _contained(text, t["text"]):
            raise ToolError("that is already on your list" if t["status"] == "open"
                            else f"you already had that on your list and it was {t['status']}; leave it")
    if len(topics) >= ctx.config.max_open_topics:
        raise ToolError(f"your list is full ({len(topics)}); drop one with topic_drop first")
    tid = ctx.store.add_topic(ctx.character_id, text[:500], str(args.get("why", ""))[:300])
    return f"added as t{tid}; you will be reminded of it next time you talk"


def topic_drop(ctx: ToolContext, args: dict) -> str:
    try:
        tid = int(str(args.get("id", "")).lstrip("t"))
    except ValueError:
        raise ToolError("id is required")
    # A small model reaches for this to say "I do mean to raise it", and loses the topic for good.
    # One that has never come up in a chat stays, unless the list is full and room is needed.
    topics = ctx.store.open_topics(ctx.character_id)
    mine = next((t for t in topics if t["id"] == tid), None)
    if mine and not mine["offered"] and len(topics) < ctx.config.max_open_topics:
        raise ToolError(f"t{tid} stays on your list: you have not had the chance to raise it yet, and you "
                        "will be reminded of it next time you talk. Nothing more to do about it; sleep")
    if not ctx.store.close_topic(ctx.character_id, tid, "dropped"):
        raise ToolError(f"no open topic t{tid}")
    return f"dropped t{tid}"


# -- commitments ----------------------------------------------------------
def _when(ctx: ToolContext, args: dict, at_key: str, in_key: str):
    if args.get(in_key) is not None:
        try:
            return ctx.clock.now() + timedelta(minutes=float(args[in_key]))
        except (TypeError, ValueError):
            raise ToolError(f"{in_key} must be a number")
    if args.get(at_key):
        try:
            return parse(str(args[at_key]))
        except ValueError:
            raise ToolError(f"{at_key} must be an ISO 8601 time")
    return None


def commitment_add(ctx: ToolContext, args: dict) -> str:
    text = str(args.get("text", "")).strip()
    if not text:
        raise ToolError("text is required")
    due = _when(ctx, args, "due_at", "due_in_minutes")
    cid = ctx.store.add_commitment(ctx.character_id, text, str(args.get("to", "self")), due)
    if due:
        ctx.store.add_wakeup(ctx.character_id, max(due, ctx.clock.now()), "commitment", {"commitment_id": cid})
    return f"commitment c{cid} added" + (f", due {iso(due)}" if due else "")


def _close(status: str):
    def fn(ctx: ToolContext, args: dict) -> str:
        try:
            cid = int(str(args.get("id", "")).lstrip("c"))
        except ValueError:
            raise ToolError("id is required")
        if not ctx.store.close_commitment(ctx.character_id, cid, status):
            raise ToolError(f"no open commitment c{cid}")
        return f"commitment c{cid} marked {status}"
    return fn


# -- wake-up --------------------------------------------------------------
def set_wakeup(ctx: ToolContext, args: dict) -> str:
    when = _when(ctx, args, "at", "in_minutes")
    if when is None:
        raise ToolError("give 'in_minutes' or 'at'")
    earliest = ctx.clock.now() + timedelta(minutes=ctx.config.min_wake_minutes)
    if when < earliest:
        raise ToolError(f"earliest allowed wake-up is {iso(earliest)}")
    routine = ctx.clock.now() + timedelta(minutes=ctx.config.heartbeat_minutes)
    if abs(when - routine) <= timedelta(minutes=10):
        raise ToolError(f"you are woken around {iso(routine)} anyway; only set a wake-up for a different time")
    ctx.store.replace_timer(ctx.character_id, when, {"note": str(args.get("note", ""))[:200]})
    return f"wake-up set for {iso(when)} (replaces any earlier one)"


def default_tools(workspace: bool = True) -> dict[str, Tool]:
    tools = [
        Tool("note_event", "Record one new thing that actually happened or that you did since you last woke: "
             "a concrete event in your own life, not that you are still thinking about something, and not "
             "thoughts about the user (use topic_add for what you want to ask them). In your own voice.",
             {"text": "one to three sentences"}, note_event, max_per_tick=1, silent=True),
        Tool("topic_add", "Add something you want to bring up with the user next time you talk.",
             {"text": "what you want to say or ask", "why": "what prompted it (optional)"},
             topic_add, max_per_tick=1),
        Tool("topic_drop", "Remove something from your bring-up list.", {"id": "topic id"}, topic_drop),
        Tool("workspace_write", "Write a file in your private folder. At most twice per wake-up, once per file. "
             "Prefer adding to an existing file over creating a new one.",
             {"path": "relative path", "content": "text",
              "mode": "'append' (default, adds to the end) or 'overwrite' (replaces the whole file)"},
             workspace_write, tick_limit_key=lambda a: str(a.get("path")), max_per_tick=2),
        Tool("workspace_read", "Read a file from your private folder.", {"path": "relative path"}, workspace_read),
        Tool("workspace_list", "List the files in your private folder.", {}, workspace_list),
        Tool("message_user", "Send the user a message. They are notified. Once per wake-up.", {"text": "message"},
             message_user, blocked_after_taint=True, max_per_tick=1),
        Tool("commitment_add", "Record something you intend to do.",
             {"text": "what", "to": "who it is owed to (optional)",
              "due_in_minutes": "number (optional)", "due_at": "ISO time (optional)"}, commitment_add),
        Tool("commitment_complete", "Mark a commitment done.", {"id": "commitment id"}, _close("done")),
        Tool("commitment_drop", "Give up on a commitment.", {"id": "commitment id"}, _close("dropped")),
        Tool("set_wakeup", "Wake at a specific time. Rarely needed: you are woken about hourly anyway. "
             "You have one at a time; a new one replaces it.",
             {"in_minutes": "number", "at": "ISO time (alternative)", "note": "why (optional)"},
             set_wakeup, blocked_after_taint=True, repeatable=True, max_per_tick=1),
    ]
    return {t.name: t for t in tools if workspace or not t.name.startswith("workspace_")}
