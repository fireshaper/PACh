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
from datetime import datetime
from pathlib import Path

from .cards import TEXT_FIELDS

OURS = ("world", "looks", "picture_tags", "calendar", "voice", "habits")      # kept under extensions.pach in a card file

README = """PACh backup, made {when}.

To put it back:
1. Stop PACh.
2. Copy pach.db, and the pictures, voice and workspaces folders if they are here, into PACh's data folder,
   in place of what is there.
3. Start PACh.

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
                 voice: Path | None = None) -> dict:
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
        return {"characters": len(people), "pictures": _add_folder(z, pictures, "pictures"),
                "files": _add_folder(z, workspaces, "workspaces")}
