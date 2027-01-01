"""A backup of everything PACh keeps, as one zip file, and a character's card as a JSON file.

The zip holds:

- `pach.db`: the whole record (characters, conversations, notes, memories, settings), copied in one
  piece while PACh goes on running;
- `pictures/`, `voice/` and `workspaces/`: the pictures and voice notes characters have sent and the files
  they keep;
- `cards/<name>.json`: each character's card as it stands now, edits made on the dashboard included,
  as a character card file (V2 JSON) that SillyTavern and PACh both read;
- `README.txt`: how to put it back.

The password, the API key and the rest of the `.env` file are not in it.
"""

from __future__ import annotations

import json
import re
import tempfile
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

from .cards import TEXT_FIELDS

SNAPSHOT = re.compile(r"^pach-(\d{4})-(\d\d)-(\d\d)\.zip$")
SNAPSHOT_HOUR = 3            # made at the first chance after this hour, by the machine's own clock

OURS = ("world", "looks", "picture_tags", "calendar", "voice", "habits", "pronouns")      # kept under extensions.pach in a card file

README = """PACh backup, made {when}.

To put it back:
1. Stop PACh.
2. In PACh's data folder, delete pach.db-wal and pach.db-shm if they are there. They belong to the old
   pach.db, and left in place they would put what was in it back over this one.
3. Copy pach.db, and the avatars, pictures, voice and workspaces folders if they are here, into PACh's
   data folder, in place of what is there.
4. Start PACh.

The cards folder holds each character's card as it stood when the backup was made, as a JSON
character card (V2). They are for reading, for SillyTavern, or for adding the character to another
PACh; step 2 already brings the cards back, since they are also inside pach.db. Where a card said
{{{{user}}}} or {{{{char}}}}, the names are written out.

Not in this file: the password, the API key and the other settings of the .env file.
"""


def card_json(char: dict) -> dict:
    """A character's card as it stands now, in the V2 card format."""
    card = char["seed_card"]
    book = [{"keys": list(e.get("keys", [])), "content": e.get("content", ""), "enabled": True,
             "constant": bool(e.get("constant")), "insertion_order": i, "extensions": {}}
            for i, e in enumerate(card.get("lore", []))]
    data = {"name": char["name"], **{f: card.get(f, "") for f in TEXT_FIELDS},
            "creator_notes": "", "system_prompt": "", "post_history_instructions": "", "alternate_greetings": [],
            "tags": [], "creator": "", "character_version": "",
            "extensions": {"pach": {k: card[k] for k in OURS if card.get(k)}}}
    if book:
        data["character_book"] = {"name": f"{char['name']}'s lorebook", "entries": book, "extensions": {}}
    return {"spec": "chara_card_v2", "spec_version": "2.0", "data": data}


def card_bytes(char: dict) -> bytes:
    return (json.dumps(card_json(char), ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def file_name(name: str) -> str:
    """A character's name as a file name that any system will take."""
    safe = re.sub(r"[^\w .-]+", "_", name, flags=re.UNICODE).strip(" .")[:60].rstrip(" .")
    return safe if re.search(r"[^\W_]", safe) else "character"


def _add_folder(z: zipfile.ZipFile, folder: Path | None, under: str) -> int:
    count = 0
    if not folder or not Path(folder).is_dir():
        return 0
    for path in sorted(Path(folder).rglob("*")):
        try:
            if path.is_file() and not path.is_symlink():
                # Pictures are compressed already; the rest is small.
                z.write(path, f"{under}/{path.relative_to(folder).as_posix()}", zipfile.ZIP_STORED)
                count += 1
        except OSError:
            continue        # removed while the backup was being made
    return count


def write_backup(store, out, now: datetime, pictures: Path | None = None, workspaces: Path | None = None,
                 voice: Path | None = None, avatars: Path | None = None) -> dict:
    """Write the backup zip to the open binary file `out`. Returns what went into it."""
    with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        copy = Path(tmp) / "pach.db"
        store.snapshot(copy)
        z.write(copy, "pach.db")
        names: set[str] = set()
        people = store.list_characters()
        for person in people:
            char = store.get_character(person["id"])
            name = file_name(char["name"])
            if name.lower() in names:
                name = f"{name}-{char['id']}"
            names.add(name.lower())
            z.writestr(f"cards/{name}.json", card_bytes(char))
        z.writestr("README.txt", README.format(when=f"{now.astimezone():%d %B %Y, %H:%M}"))
        _add_folder(z, voice, "voice")
        _add_folder(z, avatars, "avatars")
        return {"characters": len(people), "pictures": _add_folder(z, pictures, "pictures"),
                "files": _add_folder(z, workspaces, "workspaces")}


# -- snapshots: a copy made every night, kept on the server -------------------
def snapshots(folder: Path) -> list[dict]:
    """The snapshots kept, oldest first: {"name", "day", "size"}."""
    found = []
    for path in Path(folder).glob("pach-*.zip") if Path(folder).is_dir() else []:
        m = SNAPSHOT.match(path.name)
        try:
            found.append({"name": path.name, "day": date(*map(int, m.groups())), "size": path.stat().st_size})
        except (AttributeError, ValueError, OSError):
            continue        # not one of ours, or gone meanwhile
    return sorted(found, key=lambda s: s["day"])


def to_keep(days: list[date], daily: int = 3) -> set[date]:
    """Which snapshots stay: the last three, and one from the week before them.

    The weekly one is the first snapshot of a week (Sunday's, or the next there is if PACh was off
    that day), and the latest such that is not among the last three. So there is always a copy
    between three and nine days old, for the mistake that was not noticed the day it was made."""
    days = sorted(set(days))
    keep = set(days[-daily:])
    week = lambda d: d - timedelta(days=(d.weekday() + 1) % 7)       # the Sunday it belongs to
    firsts = {}
    for d in days:
        firsts.setdefault(week(d), d)
    older = [d for d in firsts.values() if d not in keep]
    return keep | set(older[-1:])


def nightly(store, folder: Path, now: datetime, workspaces: Path | None = None,
            avatars: Path | None = None) -> dict | None:
    """Make today's snapshot if it is due and not made yet, and let go of those no longer kept.
    Returns what was made, or None when there was nothing to do.

    A snapshot is the record, the cards, and the characters' files and their own pictures (one each).
    The pictures and voice notes of the chat are left out: they are large, never change once made, and four copies of them would fill the disk. The
    backup downloaded from the Settings page has them."""
    folder, today = Path(folder), now.astimezone().date()
    if now.astimezone().hour < SNAPSHOT_HOUR:
        return None
    path = folder / f"pach-{today:%Y-%m-%d}.zip"
    if path.exists():
        return None
    folder.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".part")
    try:
        with open(part, "wb") as out:
            held = write_backup(store, out, now, workspaces=workspaces, avatars=avatars)
        part.replace(path)       # whole, or not there at all
    finally:
        part.unlink(missing_ok=True)
    kept = snapshots(folder)
    staying = to_keep([s["day"] for s in kept])
    gone = [s["name"] for s in kept if s["day"] not in staying]
    for name in gone:
        (folder / name).unlink(missing_ok=True)
    return {"name": path.name, "size": path.stat().st_size, "characters": held["characters"], "removed": gone}
