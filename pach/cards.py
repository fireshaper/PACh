"""Character card import: V1/V2/V3 JSON, or a PNG with the card embedded."""

from __future__ import annotations

import base64
import json
import re
import struct
import zlib
from pathlib import Path

from . import pronouns

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
TEXT_FIELDS = ("description", "personality", "scenario", "first_mes", "mes_example")


def load_card(path: str | Path, user_name: str = "the user") -> dict:
    """Read a card file and return the normalized form the engine uses."""
    data = Path(path).read_bytes()
    if data.startswith(PNG_SIGNATURE):
        raw = png_card(data)
        if raw is None:
            raise ValueError(f"{path}: PNG has no embedded character card")
    else:
        raw = json.loads(data.decode("utf-8-sig"))
    return normalize(raw, user_name)


def png_card(data: bytes) -> dict | None:
    """The card inside a PNG, or None if it holds none that can be read.

    A card is kept in a text chunk named `ccv3` (the V3 card) or `chara` (V2 and V1), as base64 of
    its JSON. A file can carry both, the older one for programs that do not know the newer: the V3
    one is taken first, and the other if that one will not read."""
    chunks = _png_text_chunks(data)
    for key in ("ccv3", "chara"):
        for encoded in chunks.get(key, []):
            try:
                packed = "".join(encoded.split())
                raw = json.loads(base64.b64decode(packed + "=" * (-len(packed) % 4)).decode("utf-8-sig"))
            except ValueError:      # not base64, not UTF-8, not JSON
                continue
            if isinstance(raw, dict):
                return raw
    return None


def _png_text_chunks(data: bytes) -> dict[str, list[str]]:
    """Every text chunk of a PNG by its keyword, lower-cased: plain (tEXt), compressed (zTXt) and
    international (iTXt, compressed or not). Card files are nearly always tEXt, but an image editor
    that saves one again may write either of the others."""
    chunks: dict[str, list[str]] = {}
    pos = len(PNG_SIGNATURE)
    while pos + 8 <= len(data):
        length, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + length]
        key, _, value = body.partition(b"\x00")
        text = None
        try:
            if kind == b"tEXt":
                text = value.decode("latin-1")
            elif kind == b"zTXt" and value[:1] == b"\x00":
                text = _inflate(value[1:]).decode("latin-1")
            elif kind == b"iTXt" and len(value) >= 2:
                packed, rest = value[0], value[2:]
                rest = rest.split(b"\x00", 2)        # language tag, translated keyword, then the text
                if len(rest) == 3:
                    text = (_inflate(rest[2]) if packed else rest[2]).decode("utf-8")
        except (zlib.error, ValueError):
            text = None
        if text is not None and key:
            chunks.setdefault(key.decode("latin-1").lower(), []).append(text)
        if kind == b"IEND":
            break
        pos += 12 + length
    return chunks


def _inflate(packed: bytes, most: int = 32_000_000) -> bytes:
    """Unpack a compressed chunk, giving up on one that unpacks to more than a card could be."""
    unpacker = zlib.decompressobj()
    out = unpacker.decompress(packed, most)
    if unpacker.unconsumed_tail:
        raise ValueError("too large")
    return out


def fill_macros(text, name: str, user_name: str) -> str:
    """Put the two names in where a card says {{char}} and {{user}}."""
    text = str(text or "")
    for macro, value in (("{{char}}", name), ("<BOT>", name), ("{{user}}", user_name), ("<USER>", user_name)):
        text = re.sub(re.escape(macro), lambda _, value=value: value, text, flags=re.I)     # {{User}} as well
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
    # And what they are called in the third person, where the user has said. See pronouns.py.
    try:
        card["pronouns"] = pronouns.check(ours.get("pronouns") or "")
    except ValueError:
        card["pronouns"] = ""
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


CARD_LIMIT = 6000      # characters of the card's standing text that go into a prompt


def card_block(card: dict, limit: int = CARD_LIMIT) -> str:
    """The card's standing description of the character, for prompts."""
    parts = [card.get("description", "")]
    if card.get("personality"):
        parts.append(f"Personality: {card['personality']}")
    if card.get("scenario"):
        parts.append(f"Situation: {card['scenario']}")
    return "\n".join(p for p in parts if p)[:limit]


def who_block(card: dict, limit: int = CARD_LIMIT) -> str:
    """The same for the character themself, with their pronouns where those are known."""
    return "\n".join(p for p in (pronouns.told([(card.get("name") or "You", pronouns.of(card))]), card_block(card, limit)) if p)


def match_lore(card: dict, text: str, limit: int = 1500, near: list[dict] = (), most: int = 2) -> str:
    """Lore entries whose keys appear in the text (plus any marked constant). One there is no room
    left for is passed over and the next is tried; one too long for the whole is cut to fit. Then, in
    the room that is left, the first `most` of `near`: see everyday.py."""
    text, out, used = text.lower(), [], 0
    named = [e for e in card.get("lore", []) if e["constant"] or any(k in text for k in e["keys"])]
    for e in named + [e for e in near if e not in named][:most]:
        said, room = e["content"], limit - used
        if len(said) > room:
            if len(said) <= limit or room < 200:
                continue
            ends = [m.end() for m in re.finditer(r"[.!?](?=\s)", said[:room])]
            said = said[:ends[-1]] if ends and ends[-1] > room // 2 else said[:room].rsplit(" ", 1)[0]
        out.append("- " + said)
        used += len(said)
    return "\n".join(out)
