"""Tools: a function, a schema the model sees, and a gate. Adding one does not touch the engine."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from . import calendar, habits, memory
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
    name: str = ""        # her own name, so a note about "Teo" in the third person can be told from hers
    heard: bool = False   # the user has said something to her in the last two days
    waking: bool = False  # this wake-up is her being woken, in the night or for the day
    about: str = ""       # the unfinished thing this wake-up moves on, if any: its title and where it stands
    others: dict | None = None    # name -> id of the other characters in her world
    bonded: dict | None = None    # the same for those she has a bond with, the only ones she can get in touch with
    peer_cap: int = 0     # how many times a day she may say something to them; 0 for never
    meet_cap: int = 0     # how many times a day she may meet one of them in person; 0 for never
    owed: int | None = None       # the character who wrote to her first and is owed an answer this wake-up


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


def _on(ctx: ToolContext, ts: str) -> str:
    """When something of hers happened, as she is told dates: "on 10 December", or "yesterday"."""
    return calendar.on(ctx.store.get_character(ctx.character_id), ts, ctx.clock.now())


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


def _said_before(new: str, old: str) -> bool:
    """True if `new` is a message she has sent before: the same, a near copy, or the same thing reworded.

    Stricter than _contained, which needs long identical runs and so lets through a short message
    with one word changed ("Thinking of you today." / "Thinking of you tonight.").
    """
    squash = lambda s: " ".join(re.findall(r"[a-z0-9']+", s.lower()))
    a, b = squash(new), squash(old)
    if not a or not b:
        return False
    if a == b or _contained(new, old, 0.6) or difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.8:
        return True
    mine = _words(new)
    return len(mine) >= 4 and len(mine & _words(old)) / len(mine) >= 0.6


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


def _unheard(text: str, user: str) -> bool:
    """True if a note has word arriving from the user: a message, a reply, a call."""
    name = re.escape(user)
    kinds = r"(?:messages?|repl(?:y|ies)|letters?|notes?|calls?|word|news|updates?|transmissions?|mail)"
    return bool(re.search(
        rf"(?i)\b{kinds}\b[^.!?]{{0,40}}\bfrom {name}\b|\b(?:heard|hear|hearing) (?:back )?from {name}\b"
        rf"|\b{name}(?:'s)? (?:messag\w*|repl\w*|wr[io]te\w*|sent|sends|called|calls|answer\w*)\b", text))


_AHEAD = re.compile(r"(?i)\b(will|won't|going to|gonna|tomorrow|plan(?:s|ned|ning)? to|hop(?:e|es|ing)|want(?:s|ed)? to"
                    r"|would like|should|might|maybe|looking forward|can't wait|cannot wait|wish|wonder(?:ed|ing)?"
                    r"|next (?:week|time|month)|some ?day|one day|soon|ought to|need to|if only|thinking (?:of|about)"
                    r"|thought (?:of|about)|miss(?:ed|ing)?|remember(?:ed|ing)?|used to|years? ago|last (?:year|month))\b")
SEEN_KEPT = timedelta(days=2)        # how long after a meeting or an exchange a note may still speak of it


def _company(text: str, name: str) -> str | None:
    """Whether a note has her with this person: "met" in person, "talked" from a distance, or neither.

    Read a sentence at a time, and only where it tells of something that happened: what she plans,
    hopes for or remembers from long ago is hers to write.
    """
    n = re.escape(name)
    met = (rf"\b(?:met|meet|meeting|saw|seeing|visit\w*|ran into|bumped into|called on|dropped in on)\b"
           rf"(?: up)?(?: with)?[^.!?]{{0,15}}\b{n}\b"
           rf"|\b(?:had|spent|shared|went|walk\w*|ate|dined|lunch\w*|sat|hung out|hanging out|caught up"
           rf"|catching up|worked|fun|time|afternoon|morning|evening|day)\b[^.!?]{{0,50}}\bwith {n}\b"
           rf"|\b{n} and I\b|\bI and {n}\b"
           rf"|\b{n} (?:came|stopped by|dropped (?:by|in)|visited|joined me|showed up|turned up|met me)\b")
    talked = (rf"\b(?:talk\w*|spoke|spoken|speaking|chatt\w*|called|phoned|rang|texted|messaged|wrote to|heard from"
              rf"|heard back from)\b[^.!?]{{0,25}}\b{n}\b"
              rf"|\b(?:messages?|repl(?:y|ies)|letters?|notes?|calls?|word|news) from {n}\b"
              rf"|\b{n}(?:'s)? (?:messag\w*|repl\w*|wr[io]te\w*|sent|called|rang|phoned|texted|told|said|answer\w*)\b")
    apart = r"(?i)\b(?:talk\w*|chat\w*|call\w*|phone\w*|conversation|word|letter|messag\w*)\b"
    found = None
    for s in re.split(r"(?<=[.!?])\s+", text):
        if not re.search(rf"(?i)\b{n}\b", s) or _AHEAD.search(s):
            continue
        if re.search("(?i)" + talked, s) or (re.search("(?i)" + met, s) and re.search(apart, s)):
            found = "talked"
        elif re.search("(?i)" + met, s):
            return "met"
    return found


def _unmet(ctx: "ToolContext", text: str) -> str | None:
    """Why a note may not be written: it has her with someone in her world she has not been with."""
    now, me = ctx.clock.now(), ctx.character_id
    fresh = lambda ts: bool(ts) and now - parse(ts) <= SEEN_KEPT
    for name, other in (ctx.others or {}).items():
        if name.lower() in (ctx.config.user_name.lower(), ctx.name.lower()):
            continue
        kind = _company(text, name)
        if not kind:
            continue
        together = any(fresh(m["held_at"]) for m in ctx.store.meetings_held(me, 20)
                       if other in (m["character_id"], m["other_id"]))
        together = together or any(
            me in g["members"] and other in g["members"]
            and any(fresh(l["ts"]) for l in ctx.store.group_lines(g["id"], 1)) for g in ctx.store.groups() if g["world"] is None)
        # In a world's chat people come and go: only what was said while both were there counts.
        for g in ctx.store.groups():
            if not together and g["world"] is not None:
                theirs = {l["id"] for l in ctx.store.heard(g, other)}
                together = any(l["id"] in theirs and fresh(l["ts"]) for l in ctx.store.heard(g, me) if l["who"] in ("user", "self"))
        if together or (kind == "talked" and any(fresh(e["ts"]) for e in ctx.store.between(me, other, 2))):
            continue
        if kind == "met":
            ask = (f" If you want to see {name}, ask with meet_character: it is for {name} to say yes or no."
                   if ctx.meet_cap > 0 and name in (ctx.bonded or {}) else "")
            return (f"you and {name} have not met: nothing of the kind is on your record, and {name} knows nothing "
                    f"of it.{ask} Note something from your own day, or sleep")
        ask = f" To reach {name}, use message_character." if name in (ctx.bonded or {}) else ""
        return (f"you and {name} have not been in touch lately, so there is nothing {name} said to note.{ask} "
                f"Note something from your own day, or sleep")
    return None


_SEALED = re.compile(r"(?i)\b(spaceship|starship|space station|airlock|in orbit|settled systems|star systems?"
                     r"|interstellar|freight hauler|hull-crawler|micrometeor\w*|submarine)\b")
_OUTDOORS = re.compile(r"(?i)\b(rain\w*|lightning|thunder\w*|snow\w*|hail(?:stones?|ing)?|howling winds?"
                       r"|winds? (?:whistl|howl)\w*|weather forecasts?|(?:storm|dark) clouds?|traffic)\b")


# A sentence in one of her notes that says something ended. The engine keeps these in front of her,
# because the note itself scrolls out of view in a day and the card still says the plant is alive.
ENDED = re.compile(r"(?i)\b(died|is dead|dead (?:plant|battery)|has (?:now )?been delivered|was delivered"
                   r"|have delivered|has failed|is over now|threw (?:it|them) (?:out|away)|sold (?:it|the)"
                   r"|signed the|turned (?:it|them|the offer) down|gave up on)\b")
_ANEW = re.compile(r"(?i)\b(another|replacement|fourth|fifth|new (?:seeds?|seedlings?|batch|attempt|plants?|one))\b")


def sealed(card: str) -> bool:
    """True if the card describes a life lived shut in, aboard a ship or a station: no weather, no streets."""
    return len({m.lower() for m in _SEALED.findall(card)}) >= 2


def _part_of_day(hour: int) -> str:
    return ("the middle of the night" if hour < 5 else "morning" if hour < 12 else "afternoon" if hour < 17
            else "evening" if hour < 21 else "late evening")


def _wrong_hour(text: str, hour: int, waking: bool) -> str | None:
    """Why a note does not fit the clock, if it has her waking up, or in the morning, at the wrong hour."""
    now = f"it is {_part_of_day(hour)}"
    if not waking and not 5 <= hour < 10 and re.search(r"(?i)\b(?:wake|wakes|woke|woken|waking)\b", text):
        return (f"you have not just woken up: {now} and you have been up for hours. Note what you did at this "
                "hour, without waking up in it, or sleep")
    if hour >= 15 and re.search(r"(?i)\b(?:this morning|(?:first|early) part of the morning|after breakfast)\b", text):
        return f"{now}, not morning. Note what you did at this hour, or sleep"
    if not waking and 7 <= hour < 21 and re.search(r"(?i)\bmiddle of the night\b", text):
        return f"{now}, not the middle of the night. Note what you did at this hour, or sleep"
    if 5 <= hour < 15 and re.search(r"(?i)\b(?:this evening|tonight)\b", text) and not re.search(
            r"(?i)\b(?:will|later|plan\w*|going to)\b", text):
        return f"{now}, not evening. Note what you did at this hour, or sleep"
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
    # A small model reaches for this to write to someone else in her world, and the user then finds a
    # message to them in their own conversation. Who it is written to is read from how it opens, and
    # from a "to" it was not asked for.
    user = ctx.config.user_name
    own = habits.own_words(text, ctx.name, [user])      # no "Ada:" in front of it, and nothing under the user's name
    if not own:
        raise ToolError(f"that is written as {user}'s words, under their name. Write what you say to {user}, as yourself")
    text = own
    named = str(args.get("to") or args.get("recipient") or "").strip().lower()
    for name in ctx.others or {}:
        if name.lower() == user.lower():
            continue
        opens = re.match(rf"(?i)\W*(?:(?:hey|hi|hello|dear|oh|so|well|listen|(?:good )?(?:morning|afternoon|evening))"
                         rf"[\s,]+)?{re.escape(name)}\s*[,:;!.?\u2014\u2013-]", text)
        if named == name.lower() or (opens and not re.search(rf"(?i)\b{re.escape(user)}\b", text[:80])):
            raise ToolError(f"that is written to {name}, and this goes to {user}. Nothing sent."
                            + (f" To reach {name}, use message_character" if name in (ctx.bonded or {})
                               else f" You and {name} are not in touch"))
    cap = ctx.config.daily_message_cap
    if cap is not None and ctx.store.initiated_messages_today(ctx.character_id) >= cap:
        raise ToolError("daily message cap reached")
    # Phrases she has just repeated from one reply to the next are resting, and are cut from this
    # as they are from a reply. With little else in it she is told, and can write it again.
    # So is a stock feeling that is in something else she said or posted lately.
    resting = [r["phrase"] for r in ctx.store.resting(ctx.character_id)]
    sent = [m["text"] for m in ctx.store.outbox(ctx.character_id) if m["kind"] != "removed"][-habits.LOOK_BACK + 1:]
    posts = [e["text"] for e in ctx.store.events_of_types(ctx.character_id, ("life",), habits.POSTS)]
    stale = habits.stock(posts, (ctx.name, user), [*sent, text])
    if resting or stale:
        cut = habits.strip(text, stale, resting)
        if cut != text and len(cut) < 20:
            raise ToolError("you have said this too often lately: \"" + "\", \"".join(
                [p for p in resting if habits.strip(text, [], [p]) != text]
                + [p for p in stale if habits.strip(text, [p]) != text]) + "\". Nothing sent. Write it again "
                "in other words, or sleep")
        text = cut
    sent = ctx.store.outbox(ctx.character_id)
    if any(_contained(text, m["text"]) for m in sent[-5:]):
        raise ToolError("you already told the user almost exactly this; nothing sent")
    # Her own earlier messages are held to a stricter test, and looked for further back: replies in
    # a conversation push them out of the last few, and a small model left alone sends the same
    # thought again in slightly different words for days.
    for m in [m for m in sent if m["kind"] in ("initiated", "removed")][-10:]:
        if _said_before(text, m["text"]):
            raise ToolError(f"you already sent this {_on(ctx, m['ts'])}, in nearly the same "
                            f"words: \"{m['text'][:120]}\". Nothing sent. Say something that has happened "
                            "since, or sleep")
    ctx.store.add_message(ctx.character_id, "out", "initiated", text)
    habits.rest(ctx.store, ctx.character_id, text, [m["text"] for m in sent if m["kind"] != "removed"],
                (ctx.name, user))
    # Push notification (ntfy etc.) hooks in here.
    return "sent"


PEER_WAIT = timedelta(hours=12)       # having spoken, she waits this long for an answer before speaking again
PEER_DELAY = timedelta(minutes=10)    # how soon the other is woken to hear it


def _said_between(text: str, thread: list[dict]) -> bool:
    """Whether this has already been said between the two of them, by either. A model shown what the
    other wrote hands it back as its own answer."""
    return any(_contained(text, e["text"].partition(": ")[2]) or _same_subject(text, e["text"].partition(": ")[2], 0.8)
               for e in thread)


# Words that can come or go without a sentence saying anything else, and words that change what it says.
_FILLER = frozenset("hey hi hello so then just well and ok okay oh".split())
_TELLING = frozenset("i you he she we they me my your his her our their not no never".split())


def _sentence(text: str, names: tuple[str, ...]) -> tuple[list[str], set[str]]:
    """A sentence as its plain words, and those of them (with any figures) that must agree for two to be the same."""
    text = re.sub(r"n't\b", " not", text.lower().replace("\u2019", "'").replace("can't", "can not").replace("won't", "will not"))
    for short, full in (("'ll", " will"), ("'m", " am"), ("'re", " are"), ("'ve", " have")):
        text = text.replace(short, full)
    called = {w for n in names for w in n.lower().split()}
    words = [w for w in re.findall(r"[^\W_]+", text) if w not in _FILLER and w not in called]
    return words, {w for w in words if w in _TELLING or any(c.isdigit() for c in w)} | ({"?"} if "?" in text else set())


def _own_part(text: str, thread: list[dict], names: tuple[str, ...]) -> str:
    """What is left of a message once the sentences already said between the two of them are taken out.
    A small model answers "I'll see you there at 11!" in its own words and then says that back as well.
    A few words, such as "Take care", are anybody's to say again."""
    split = lambda t: re.split(r"(?<=[.!?])\s+", t.strip())
    said = [_sentence(s, names) for e in thread for s in split(e["text"].partition(": ")[2])]

    def lifted(sentence: str) -> bool:
        words, telling = _sentence(sentence, names)
        return len(words) >= 4 and any(
            telling == t and difflib.SequenceMatcher(None, words, w, autojunk=False).ratio() >= 0.85 for w, t in said)

    kept = [s for s in split(text) if not lifted(s)]
    # "Hey Noah!" alone is not a message.
    return " ".join(kept) if any(_sentence(s, names)[0] for s in kept) else ""


def said_back(text: str, lines: list[str]) -> bool:
    """Whether any sentence of this is one of these lines handed back, whoever said it. What was done
    around the words ("*smiles*") may have been left off."""
    lines = [l for l in lines if l.strip()]
    lines += [re.sub(r"\*[^*]*\*", " ", l) for l in lines if "*" in l]
    text = " ".join(re.sub(r"\*[^*]*\*", " ", text).split())
    return (_own_part(text, [{"text": f": {l}"} for l in lines], ()) != text
            or any(len(l) >= 20 and _contained(text, l, 0.6) for l in lines))


def spoken(text: str, lines: list[str]) -> bool:
    """Whether what should be a note of a conversation is a piece of it instead: a line that was said,
    or a new one said to somebody. A note for one's own record has no "you" in it, unless it is quoted."""
    told = re.sub(r"[\"\u201c][^\"\u201d]*[\"\u201d]", " ", text)
    return (text.lstrip().startswith("*") or bool(re.search(r"(?i)\b(?:you|your|yours|y'all)\b", told))
            or said_back(text, lines))


def message_character(ctx: ToolContext, args: dict) -> str:
    """Say something to another character in the same world. Every limit on it is here, in code: it is
    two models talking to each other, and nothing else would stop them."""
    others = ctx.bonded or {}
    if not others or ctx.peer_cap <= 0:
        raise ToolError("there is nobody you can reach that way")
    to = str(args.get("to", "")).strip().lower()
    found = ([n for n in others if n.lower() == to] or [n for n in others if to and (to in n.lower() or n.lower() in to)]
             or (list(others) if not to and len(others) == 1 else []))
    if not found:
        raise ToolError(f"'to' must be one of: {', '.join(others)}")
    name, other = found[0], others[found[0]]
    text = " ".join(re.split(r"(?<=[.!?])\s+", str(args.get("text", "")).strip())[:5])[:800]
    if len(text) < 2:
        raise ToolError("text is required: what you say to them")
    if ctx.store.get_character(other)["status"] == "paused":
        raise ToolError(f"{name} cannot be reached at the moment. Leave it for another day")
    # An answer to something they began always goes, though it counts towards the day like any other.
    reply = other == ctx.owed
    if not reply and ctx.store.peer_sent_today(ctx.character_id) >= ctx.peer_cap:
        raise ToolError("you have been in touch with people enough for one day. Leave it until tomorrow")
    thread = ctx.store.between(ctx.character_id, other, 8)
    if thread and thread[-1]["provenance"] == "self" and ctx.clock.now() - parse(thread[-1]["ts"]) < PEER_WAIT:
        raise ToolError(f"you have said your piece to {name} and they have not answered yet. Wait for them")
    text = "" if _said_between(text, thread) else _own_part(text, thread, (ctx.name, name))
    if not text:
        raise ToolError(f"that has already been said between you and {name}; nothing sent. Say something new, or sleep")
    kind = {"reply": True} if reply else {}
    ctx.store.add_event(ctx.character_id, "peer", f"To {name}: {text}", ctx.tick_id, importance=0.5,
                        meta={"with": other, **kind})
    ctx.store.add_event(other, "peer", f"{ctx.name}: {text}", importance=0.5, provenance="peer",
                        meta={"with": ctx.character_id, **kind})
    ctx.store.replace_peer(other, ctx.character_id, ctx.clock.now() + PEER_DELAY)
    asked = ctx.store.open_meeting(ctx.character_id, other)
    if asked and asked["status"] == "asked" and asked["character_id"] == other:
        ctx.store.set_meeting(asked["id"], status="lapsed")     # they asked to meet, and this is the answer
    return f"said to {name}. They will answer in their own time; do not wait up for it"


MEET_DELAY = timedelta(minutes=15)    # once both have agreed, how soon they are together
MEET_KEEP = timedelta(hours=24)       # an invitation nobody took up, or a meeting that could not be had, lapses


def meet_character(ctx: ToolContext, args: dict) -> str:
    """Ask another character in the same world to meet in person, or say yes to their asking. The
    meeting itself is played out by the engine once both have agreed. As with messages, every limit
    is here in code."""
    others = ctx.bonded or {}
    if not others or ctx.meet_cap <= 0:
        raise ToolError("there is nobody you can meet that way")
    to = str(args.get("to", "")).strip().lower()
    found = ([n for n in others if n.lower() == to] or [n for n in others if to and (to in n.lower() or n.lower() in to)]
             or (list(others) if not to and len(others) == 1 else []))
    if not found:
        raise ToolError(f"'to' must be one of: {', '.join(others)}")
    name, other = found[0], others[found[0]]
    if ctx.store.get_character(other)["status"] == "paused":
        raise ToolError(f"{name} cannot be reached at the moment. Leave it for another day")
    now = ctx.clock.now()
    had = ctx.store.open_meeting(ctx.character_id, other)
    if had and had["status"] == "asked" and now - parse(had["asked_at"]) > MEET_KEEP:
        ctx.store.set_meeting(had["id"], status="lapsed")       # nobody took it up
        had = None
    if had and had["status"] == "agreed":
        raise ToolError(f"you and {name} have already agreed to meet at {had['place']}. It will happen shortly; sleep")
    if had and had["character_id"] == ctx.character_id:
        raise ToolError(f"you have asked {name} to meet at {had['place']} and they have not answered yet. Wait for them")
    for who, whose in ((ctx.character_id, "you have"), (other, f"{name} has")):
        if ctx.store.meetings_today(who) >= ctx.meet_cap:
            raise ToolError(f"{whose} already met someone today. Leave it until tomorrow")
    text = " ".join(re.split(r"(?<=[.!?])\s+", str(args.get("text", "")).strip())[:3])[:500]
    if had:      # they asked: this is yes
        # Their own asking handed back is not an answer; the yes still goes, in plain words.
        before = ctx.store.between(ctx.character_id, other, 8)
        fresh = "" if len(text) < 2 or _said_between(text, before) else _own_part(text, before, (ctx.name, name))
        said = fresh or f"Yes. I will see you at {had['place']}."
        meta = {"reply": True, "meeting": had["id"]}
        ctx.store.add_event(ctx.character_id, "peer", f"To {name}: {said}", ctx.tick_id, importance=0.5,
                            meta={"with": other, **meta})
        ctx.store.add_event(other, "peer", f"{ctx.name}: {said}", importance=0.5, provenance="peer",
                            meta={"with": ctx.character_id, **meta})
        ctx.store.set_meeting(had["id"], status="agreed", agreed_at=iso(now))
        ctx.store.add_wakeup(had["character_id"], now + MEET_DELAY, "meeting", {"meeting": had["id"]})
        return f"agreed. You and {name} will meet at {had['place']} shortly; sleep now"
    place = " ".join(str(args.get("place", "")).split()).strip(" .")[:120]
    if len(place) < 2:
        raise ToolError("place is required: where the two of you would meet, in a few words")
    if len(text) < 2:
        raise ToolError("text is required: what you say to them in asking")
    if other != ctx.owed and ctx.store.peer_sent_today(ctx.character_id) >= ctx.peer_cap:
        raise ToolError("you have been in touch with people enough for one day. Leave it until tomorrow")
    thread = ctx.store.between(ctx.character_id, other, 8)
    if thread and thread[-1]["provenance"] == "self" and now - parse(thread[-1]["ts"]) < PEER_WAIT:
        raise ToolError(f"you have said your piece to {name} and they have not answered yet. Wait for them")
    text = "" if _said_between(text, thread) else _own_part(text, thread, (ctx.name, name))
    if not text:
        raise ToolError(f"that has already been said between you and {name}; nothing sent. Ask in new words, or sleep")
    mid = ctx.store.add_meeting(ctx.character_id, other, place)
    ctx.store.add_event(ctx.character_id, "peer", f"To {name}: {text}", ctx.tick_id, importance=0.5,
                        meta={"with": other, "meeting": mid})
    ctx.store.add_event(other, "peer", f"{ctx.name}: {text}", importance=0.5, provenance="peer",
                        meta={"with": ctx.character_id, "meeting": mid})
    ctx.store.replace_peer(other, ctx.character_id, now + PEER_DELAY)
    return f"asked {name} to meet at {place}. They will answer in their own time; do not wait up for it"


# -- inner life -----------------------------------------------------------
def _stale(store: RecordStore, cid: int, names: tuple[str, ...], posts: list[str]) -> list[str]:
    """Stock feelings two of these posts share, or one of them and something she has said lately."""
    said = [m["text"] for m in store.outbox(cid) if m["kind"] != "removed"][-habits.LOOK_BACK:]
    return list(dict.fromkeys(habits.stock(posts, names) + (habits.stock(posts, names, said) if said else [])))


def worn(store: RecordStore, cid: int, user: str) -> tuple[list[str], list[str], list[str]]:
    """What is to be kept out of her next post: phrases to be found loosely (her habits to drop, and the
    stock feelings her latest posts share), phrases to be found word for word (those resting from her
    replies), and all of them as a model server is asked not to write them."""
    char = store.get_character(cid)
    posts = [e["text"] for e in store.events_of_types(cid, ("life",), habits.POSTS)]
    loose = habits.parse(char["seed_card"].get("habits")) + _stale(store, cid, (char["name"], user), posts)
    resting = [r["phrase"] for r in store.resting(cid)][-habits.RESTING:]
    return loose, resting, list(dict.fromkeys([*resting, *loose, *habits.forms(posts, loose)]))


def fresh(store: RecordStore, cid: int, user: str, text: str) -> str:
    """A post without what she has written too often lately, a stock feeling her last posts had included.
    Nothing, if that was all there was to it."""
    char = store.get_character(cid)
    loose, resting, _ = worn(store, cid, user)
    posts = [e["text"] for e in store.events_of_types(cid, ("life",), habits.POSTS - 1)]
    return habits.lean(text, loose + _stale(store, cid, (char["name"], user), [*posts, text]), resting)


def note_event(ctx: ToolContext, args: dict) -> str:
    text = str(args.get("text", "")).strip()
    if len(text) < 15:
        raise ToolError("text is required: a sentence or two about what happened or what you thought")
    # Asked for one to three sentences; a small model will write a page and wander off the facts.
    text = " ".join(re.split(r"(?<=[.!?])\s+", text)[:4])[:600]
    user = ctx.config.user_name
    # Her heart flutters with excitement in one post, and then, shown that post, in every one after it.
    lean = fresh(ctx.store, ctx.character_id, user, text)
    if len(lean) < 15:
        raise ToolError("that is a feeling you have written of in the same words lately, and nothing else. Note what "
                        "happened, plainly: what you did, saw or heard, or sleep")
    text = lean
    why = _speaks_for(text, user, ctx.visit == "here")
    if why:
        raise ToolError(why)
    # Alone for days, a small model gives itself company: "I received a message from Flynn, thanking me".
    if ctx.visit != "here" and not ctx.heard and _unheard(text, user):
        raise ToolError(f"{user} has not written or spoken to you since your last conversation, so there is "
                        f"no message, reply or call from {user} to note. Note something from your own day, or sleep")
    # Nor does she give herself an afternoon with someone else in her world: they have a say in that.
    why = _unmet(ctx, text)
    if why:
        raise ToolError(why)
    if ctx.name and re.search(rf"\b{re.escape(ctx.name)}\b(?!')", text) and not re.search(r"\b(?:I|my|me)\b", text):
        raise ToolError(f"that is written about {ctx.name} from outside. You are {ctx.name}: write it as \"I\"")
    why = _wrong_hour(text, ctx.clock.now().astimezone().hour, ctx.waking)
    if why:
        raise ToolError(why)
    if _OUTDOORS.search(text) and sealed(ctx.card):
        raise ToolError(f"there is no '{_OUTDOORS.search(text).group(0)}' where you live: you are shut in, and "
                        "whatever happened came from the place itself and the people in it. Note that, or sleep")
    # A wake-up that moves one unfinished thing on has to be about that thing.
    plain = lambda t: _words(t.replace("'s", ""))
    if ctx.about and not plain(text) & plain(ctx.about):
        raise ToolError("that is about something else. This wake-up is for the one thing named at the end of "
                        "your situation: note what happened with that")
    # Asked what has happened, a small model reads a line of its card back ("I received a sealed
    # crate in hold three"). That is how things already were, not something new.
    if _restates(text, ctx.card):
        raise ToolError("that is how things already were, not something that has happened since; note "
                        "something new that happened today, or sleep")
    # The user's "not like this" on a note holds for good, however far back the note now is.
    for e in ctx.store.marked(ctx.character_id, "life", "bad"):
        if _same_subject(text, e["text"], 0.6 if ctx.story else 0.45):
            raise ToolError(f"{user} did not care for the note like this that you wrote "
                            f"{_on(ctx, e['ts'])}. Note something of a different kind, from a "
                            "different part of your life, or sleep")
    recent = ctx.store.events_of_types(ctx.character_id, ("life",), 12)
    # A lower bar than elsewhere: a note that opens with the same sentences as an earlier one is that note again.
    # A step in a story arc is about the same letter or the same crate as the last one, in many of the
    # same words; there only a near copy is refused.
    if any(_contained(text, e["text"], 0.7 if ctx.story else 0.4)
           or (_same_subject(text, e["text"]) and not ctx.story) for e in recent):
        raise ToolError("you already noted this, in nearly the same words; note something that has "
                        "actually happened since, about a different part of your life, or sleep")
    # Further back than that she no longer sees her notes, and writes one again nearly word for word
    # days later: the same system set up a third time, the same delivery planned a seventh.
    for e in ctx.store.events_of_types(ctx.character_id, ("life",), 150)[:-12]:
        if _same_subject(text, e["text"], 0.85 if ctx.story else 0.6):
            raise ToolError(f"you already noted this {_on(ctx, e['ts'])}, in nearly the same "
                            "words. That is done and behind you: note what has happened since, or something "
                            "from a different part of your life, or sleep")
    # What ended stays ended: the plant thrown out on Sunday has not grown taller on Monday.
    mine = _words(text)
    for e in ctx.store.events_of_types(ctx.character_id, ("life",), 150):
        ending = next((s for s in re.split(r"(?<=[.!?])\s+", e["text"]) if ENDED.search(s)), None)
        shared = mine & _words(e["text"])
        if (ending and not ENDED.search(text) and not _ANEW.search(text) and len(shared) >= 3
                and len(shared) / len(mine) >= 0.2):
            raise ToolError(f"that is over. {_on(ctx, e['ts'])[:1].upper() + _on(ctx, e['ts'])[1:]} you noted: \"{ending.strip()[:200]}\" "
                            "It cannot be going on as before. Note something else, or if something new has "
                            "begun in its place, say plainly that it is another one")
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
    # Nor is what the user said to her, or anything said in a group she was in.
    heard = [e["text"] for e in ctx.store.events_of_types(ctx.character_id, ("chat",), 12) if e["provenance"] == "user"]
    heard += [l["text"] for g in ctx.store.groups() if ctx.character_id in ctx.store.seated(g)
              for l in ctx.store.heard(g, ctx.character_id)[-40:] if l["who"] in ("user", "self")]
    if said_back(text, heard):
        raise ToolError("that is what was said in a conversation, not something that has happened since; "
                        "note something new from your own day, or sleep")
    ctx.store.add_event(ctx.character_id, "life", text, ctx.tick_id, importance=0.5)
    return "noted"


def topic_add(ctx: ToolContext, args: dict) -> str:
    text = str(args.get("text", "")).strip()
    if not text:
        raise ToolError("text is required")
    topics = ctx.store.open_topics(ctx.character_id)
    skip = memory.names(ctx.name, ctx.config.user_name)
    mine = memory.subject(text, skip)
    for t in ctx.store.recent_topics(ctx.character_id):
        # The same thing in other words is the same thing: "my new crush on the boy in my class",
        # then "my new feelings for the boy in my class". Listed twice, it is brought up twice.
        again = len(mine) >= 3 and len(mine & memory.subject(t["text"], skip)) / len(mine) >= 0.6
        if _contained(text, t["text"]) or again:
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
        except (TypeError, ValueError, OverflowError):
            raise ToolError(f"{in_key} must be a number")
    if args.get(at_key):
        try:
            # She is told the time by the clock on the wall, so that is what a time of hers means.
            return datetime.fromisoformat(str(args[at_key]).strip()).astimezone()
        except (ValueError, OverflowError, OSError):
            raise ToolError(f"{at_key} must be an ISO 8601 time")
    return None


def _clock(when: datetime) -> str:
    """A time as she is told it: by the clock on the wall, in the shape she gives one in."""
    return when.astimezone().strftime("%Y-%m-%dT%H:%M")


def commitment_add(ctx: ToolContext, args: dict) -> str:
    text = str(args.get("text", "")).strip()
    if not text:
        raise ToolError("text is required")
    due = _when(ctx, args, "due_at", "due_in_minutes")
    cid = ctx.store.add_commitment(ctx.character_id, text, str(args.get("to", "self")), due)
    if due:
        ctx.store.add_wakeup(ctx.character_id, max(due, ctx.clock.now()), "commitment", {"commitment_id": cid})
    return f"commitment c{cid} added" + (f", due {_clock(due)}" if due else "")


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
WAKE_AGAIN = timedelta(hours=12)     # how long before a wake-up may be set for the same thing again


def set_wakeup(ctx: ToolContext, args: dict) -> str:
    when = _when(ctx, args, "at", "in_minutes")
    if when is None:
        raise ToolError("give 'in_minutes' or 'at'")
    earliest = ctx.clock.now() + timedelta(minutes=ctx.config.min_wake_minutes)
    if when < earliest:
        raise ToolError(f"earliest allowed wake-up is {_clock(earliest)}")
    routine = ctx.clock.now() + timedelta(minutes=ctx.config.heartbeat_minutes)
    if abs(when - routine) <= timedelta(minutes=10):
        raise ToolError(f"you are woken around {_clock(routine)} anyway; only set a wake-up for a different time")
    note = str(args.get("note", ""))[:200]
    # A wake-up for what an earlier one was already for only puts the same thing off again.
    mine = memory.stems(note)
    for old in ctx.store.timers_since(ctx.character_id, ctx.clock.now() - WAKE_AGAIN) if len(mine) >= 2 else []:
        theirs = memory.stems(old["note"])
        if theirs and len(mine & theirs) / min(len(mine), len(theirs)) >= 0.6:
            raise ToolError(f"you already set a wake-up for that ({old['note'][:80]}) and its time has come and "
                            "gone. Do not put it off again: if it happened, say so with note_event, in the past "
                            "tense; otherwise sleep")
    ctx.store.replace_timer(ctx.character_id, when, {"note": note})
    return f"wake-up set for {_clock(when)} (replaces any earlier one)"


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
        Tool("message_character", "Get in touch with someone else who lives in your world, the way the two of you "
             "would: say one thing to them. Only when there is something real to tell or ask them; most days "
             "there is not. Once per wake-up.", {"to": "their name", "text": "what you say, a sentence or three"},
             message_character, blocked_after_taint=True, max_per_tick=1, silent=True),
        Tool("meet_character", "Ask someone else who lives in your world to meet you in person, or say yes when "
             "they have asked you. Only when there is a real reason to see them face to face; most days there "
             "is not. Once per wake-up.",
             {"to": "their name", "place": "where you would meet, in a few words",
              "text": "what you say to them, a sentence or two"},
             meet_character, blocked_after_taint=True, max_per_tick=1, silent=True),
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
