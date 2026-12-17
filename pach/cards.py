"""Character card import: V1/V2/V3 JSON, or a PNG with the card embedded."""

from __future__ import annotations

import base64
import json
import struct
from pathlib import Path

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
TEXT_FIELDS = ("description", "personality", "scenario", "first_mes", "mes_example")


def load_card(path: str | Path, user_name: str = "the user") -> dict:
    """Read a card file and return the normalized form the engine uses."""
    data = Path(path).read_bytes()
    if data.startswith(PNG_SIGNATURE):
        chunks = _png_text_chunks(data)
        encoded = chunks.get("ccv3") or chunks.get("chara")   # prefer the V3 chunk
        if not encoded:
            raise ValueError(f"{path}: PNG has no embedded character card")
        raw = json.loads(base64.b64decode(encoded).decode("utf-8"))
    else:
        raw = json.loads(data.decode("utf-8-sig"))
    return normalize(raw, user_name)


def _png_text_chunks(data: bytes) -> dict[str, str]:
    chunks, pos = {}, len(PNG_SIGNATURE)
    while pos + 8 <= len(data):
        length, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + length]
        if kind == b"tEXt" and b"\x00" in body:
            key, _, value = body.partition(b"\x00")
            chunks[key.decode("latin-1").lower()] = value.decode("latin-1")
        if kind == b"IEND":
            break
        pos += 12 + length
    return chunks


def fill_macros(text, name: str, user_name: str) -> str:
    """Put the two names in where a card says {{char}} and {{user}}."""
    text = str(text or "")
    for macro, value in (("{{char}}", name), ("<BOT>", name), ("{{user}}", user_name), ("<USER>", user_name)):
        text = text.replace(macro, value).replace(macro.lower(), value).replace(macro.upper(), value)
    return text.strip()


def normalize(raw: dict, user_name: str = "the user") -> dict:
    """Flatten any card version to: name, the text fields, and a list of lore entries."""
    d = raw.get("data") if isinstance(raw.get("data"), dict) else raw   # V2/V3 nest under "data"
    name = str(d.get("name") or raw.get("name") or "").strip()
    if not name:
        raise ValueError("card has no name")

    fill = lambda text: fill_macros(text, name, user_name)

    card = {"name": name, "spec": raw.get("spec", "v1")}
    for f in TEXT_FIELDS:
        card[f] = fill(d.get(f))

    # Not a card field anywhere else: characters whose cards name the same world can reach each other.
    ext = d.get("extensions") if isinstance(d.get("extensions"), dict) else {}
    ours = ext.get("pach") if isinstance(ext.get("pach"), dict) else {}
    card["world"] = str(d.get("world") or ours.get("world") or ext.get("world") or "").strip()
    # Ours too: how the character looks, in the words an image generator takes. Worked out from the
    # description the first time a picture is made, if the card does not say.
    card["looks"] = " ".join(str(ours.get("looks") or "").split())
    # And tags of the user's own that go into every picture this character sends.
    card["picture_tags"] = " ".join(str(ours.get("picture_tags") or "").split())
    # And the voice their voice notes are spoken in, by the voice server's name for it.
    card["voice"] = "".join(str(ours.get("voice") or "").split())
    # And things they have fallen into doing in every message, to be kept out. See habits.py.
    card["habits"] = "\n".join(" ".join(l.split()) for l in str(ours.get("habits") or "").splitlines() if l.strip())
    # And the date in the character's own world, in place of the real one. See calendar.py.
    card["calendar"] = " ".join(str(ours.get("calendar") or "").split())

    book = d.get("character_book") or {}
    entries = book.get("entries") or []
    if isinstance(entries, dict):          # SillyTavern world-info export keys entries by index
        entries = list(entries.values())
    lore = []
    for e in entries:
        if not isinstance(e, dict) or e.get("enabled") is False or e.get("disable") is True:
            continue
        keys = e.get("keys") or e.get("key") or []
        keys = [keys] if isinstance(keys, str) else keys
        content = fill(e.get("content"))
        if content:
            lore.append({"keys": [str(k).lower() for k in keys if k], "content": content,
                         "constant": bool(e.get("constant"))})
    card["lore"] = lore
    return card


def card_block(card: dict, limit: int = 6000) -> str:
    """The card's standing description of the character, for prompts."""
    parts = [card.get("description", "")]
    if card.get("personality"):
        parts.append(f"Personality: {card['personality']}")
    if card.get("scenario"):
        parts.append(f"Situation: {card['scenario']}")
    return "\n".join(p for p in parts if p)[:limit]


def match_lore(card: dict, text: str, limit: int = 1500) -> str:
    """Lore entries whose keys appear in the text (plus any marked constant)."""
    text, out, used = text.lower(), [], 0
    for e in card.get("lore", []):
        if e["constant"] or any(k in text for k in e["keys"]):
            if used + len(e["content"]) > limit:
                break
            out.append("- " + e["content"])
            used += len(e["content"])
    return "\n".join(out)
