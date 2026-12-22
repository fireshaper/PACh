"""A picture of each character: the one on their card, or one drawn by the image server.

A drawn one is of them as they are now. It is drawn again when what they would be seen wearing
changes (a scarf they were given, a hat they have lost) and at the turn of the season or the
approach of a holiday. A card's own picture is left alone unless the user asks for a drawn one.

What decides a drawing is worked out here, in code, from the record: no model is asked, and the
picture is only made again when that changes. One file per character is kept, in the avatars
folder beside the record; what it was drawn from is kept in the record's settings.
"""

from __future__ import annotations

import hashlib
import re
import threading
from datetime import date, timedelta
from pathlib import Path

from . import holidays
from .cards import PNG_SIGNATURE
from .models import ModelError, background
from .pictures import KINDS, PictureError, kind_of

FRAMING = "portrait, head and shoulders, looking at viewer, face in focus, one person"
RETRY = timedelta(hours=2)        # after a drawing that failed, before the same one is tried again

# Things that show on someone in a head-and-shoulders picture. Anything else they own is not in it.
WORN = re.compile(r"(?i)\b(hat|cap|beanie|beret|bonnet|hood|hoodie|scarf|shawl|necklace|pendant|locket|chain|choker|"
                  r"earrings?|ear ?studs?|glasses|spectacles|sunglasses|goggles|jacket|coat|parka|cardigan|sweater|jumper|"
                  r"pullover|shirt|blouse|dress|tie|bow ?tie|collar|bandana|headband|hair ?(?:clip|pin|band|ribbon)|ribbon|"
                  r"tiara|crown|circlet|headphones|brooch|badge|pin|cloak|cape|vest|waistcoat|uniform|kimono|veil|mask|"
                  r"eyepatch|helmet|flower crown)\b")

# How a holiday shows in a picture, and for how many days before it. The day itself always counts.
OCCASIONS = [
    (r"christmas", 10, "Christmas", "santa hat, christmas lights in the background, festive"),
    (r"new year", 2, "New Year", "party hat, fireworks in the night sky behind, celebration"),
    (r"halloween", 6, "Halloween", "halloween costume, jack-o'-lanterns in the background, night"),
    (r"valentine", 3, "Valentine's Day", "holding a red rose, soft pink light, hearts in the background"),
    (r"st patrick", 2, "St Patrick's Day", "wearing green, shamrock pin"),
    (r"easter", 4, "Easter", "spring flowers, pastel colours, soft morning light"),
    (r"fourth of july", 2, "the Fourth of July", "fireworks in the evening sky behind, summer night"),
    (r"thanksgiving", 3, "Thanksgiving", "autumn leaves, warm candlelight, harvest table behind"),
    (r"birthday", 1, "a birthday", "party hat, balloons in the background, birthday"),
]
SEASONS = {"winter": "winter, snow falling, cold light", "spring": "spring, blossom in the background",
           "summer": "summer, bright sunlight", "autumn": "autumn, falling leaves, golden light"}


def occasion(today: date, own: list | None = None, south: bool = False, on: bool = True) -> tuple[str, str]:
    """(what the time of year is called, how it shows in a picture). A holiday that is near, else the season."""
    if on:
        for days, name in holidays.near(today, own):
            for pattern, before, called, tags in OCCASIONS:
                if re.search(pattern, name, re.I) and 0 <= days <= before:
                    return called, tags
    season = holidays.season(today, south)
    return season, SEASONS[season]


def worn(belongings: list[dict], most: int = 3) -> list[str]:
    """The things they have that would show on them, newest first."""
    return [b["name"] for b in reversed(belongings) if WORN.search(b["name"])][:most]


class Avatars:
    """Keeps each character's picture. `talk` has the image server and knows how a character looks."""

    def __init__(self, store, talk, folder, log=None):
        self.store, self.talk, self.folder = store, talk, Path(folder)
        self.log = log or (lambda line: None)
        self.making: set[int] = set()
        self._lock = threading.RLock()
        self._chosen: dict[int, int] = {}      # goes up each time the user settles it: a drawing begun before is too late

    # -- what is kept -------------------------------------------------------
    def meta(self, cid: int) -> dict:
        """What is kept about their picture. One whose file is gone (the record put back from a
        backup without it) counts as none, so it is found or drawn again."""
        meta = self.store.setting(f"avatar:{cid}") or {}
        if meta.get("file") and not (self.folder / meta["file"]).is_file():
            # Left alone because it was the user's own, or the card's: that went with the picture.
            meta = {k: v for k, v in meta.items() if k == "auto" and meta.get("source") == "drawn"}
        return meta

    def _keep(self, cid: int, **changes) -> dict:
        meta = {**self.meta(cid), **changes}
        self.store.set_setting(f"avatar:{cid}", meta)
        self.talk._touch()          # the pages are told there is something new to show
        return meta

    def file(self, cid: int) -> tuple[bytes, str] | None:
        """Their picture: (its bytes, its content type)."""
        name = self.meta(cid).get("file")
        try:
            raw = (self.folder / name).read_bytes() if name else b""
            return (raw, kind_of(raw)[1]) if raw else None
        except (OSError, PictureError):
            return None

    def _write(self, cid: int, raw: bytes, **meta) -> dict:
        ext = kind_of(raw)[0]
        self.folder.mkdir(parents=True, exist_ok=True)
        for _, other, _ in KINDS:
            (self.folder / f"{cid}.{other}").unlink(missing_ok=True)
        (self.folder / f"{cid}.{ext}").write_bytes(raw)
        return self._keep(cid, file=f"{cid}.{ext}", v=hashlib.sha1(raw).hexdigest()[:12],
                          made_at=self.store._now(), error=None, **meta)

    def forget(self, cid: int) -> None:
        with self._lock:
            self._chosen[cid] = self._chosen.get(cid, 0) + 1
            for path in self.folder.glob(f"{cid}.*") if self.folder.is_dir() else []:
                path.unlink(missing_ok=True)
            self.store.set_setting(f"avatar:{cid}", None)

    # -- the card's own picture ----------------------------------------------
    def from_card(self, cid: int, card_path: str | None) -> bool:
        """Take the picture a .png card file is, as theirs. False if the card is not a picture."""
        try:
            raw = Path(card_path).read_bytes() if card_path and str(card_path).lower().endswith(".png") else b""
        except OSError:
            raw = b""
        if not raw.startswith(PNG_SIGNATURE):
            return False
        try:
            with self._lock:
                self._write(cid, raw, source="card", key=None, prompt=None, wearing=[], occasion=None,
                            auto=self.meta(cid).get("auto", False))
                self._chosen[cid] = self._chosen.get(cid, 0) + 1
        except (PictureError, OSError):
            return False
        return True

    def upload(self, cid: int, raw: bytes) -> dict:
        """A picture the user sent is theirs from now on, and is left as it is. PictureError if it
        is not a picture."""
        with self._lock:
            meta = self._write(cid, raw, source="upload", key=None, prompt=None, wearing=[], occasion=None, auto=False)
            self._chosen[cid] = self._chosen.get(cid, 0) + 1
            return meta

    # -- a drawn one -----------------------------------------------------------
    def wanted(self, char: dict, today: date) -> dict:
        """What a drawing of them would show today, and the key it is known by. No model is asked."""
        engine = self.talk.engine
        own_calendar = bool((char["seed_card"].get("calendar") or "").strip())      # a world with its own dates
        called, tags = occasion(today, engine.own_days, engine.south, engine.holidays and not own_calendar)
        wearing = worn(self.store.belongings(char["id"]))
        looks = (char["seed_card"].get("looks") or "").strip()
        basis = "|".join([looks, ",".join(w.lower() for w in wearing), called,
                          self.talk.style, char["seed_card"].get("picture_tags") or ""])
        return {"key": hashlib.sha1(basis.encode()).hexdigest()[:12], "wearing": wearing, "occasion": called, "tags": tags}

    def prompt(self, char: dict, want: dict) -> str:
        looks = self.talk._looks(char)       # worked out from the description once, if the card does not say
        tags = " ".join((char["seed_card"].get("picture_tags") or "").split())
        wearing = ", ".join(f"wearing {w}" for w in want["wearing"])
        return ", ".join(p.strip(" ,") for p in (self.talk.style, tags, FRAMING, looks, wearing, want["tags"])
                         if p and p.strip(" ,"))

    def draw(self, cid: int, today: date, forced: bool = False) -> bool:
        """Start a drawing of them as they are today. False if there is no image server, or one is
        already being made. Runs on its own thread, one picture at a time with the chat's pictures."""
        if not self.talk.painter:
            return False
        with self._lock:
            if cid in self.making:
                return False
            self.making.add(cid)
            chosen = self._chosen.get(cid, 0)
        self.talk._touch()

        def wanted_still() -> bool:
            """Whether nothing has been settled about it since: a picture sent, none wanted, the
            character removed. Asked with the lock held, along with what is then kept."""
            return self._chosen.get(cid, 0) == chosen and any(c["id"] == cid for c in self.store.list_characters())

        def work():
            try:
                with background(), self.talk._easel:
                    char = self.store.get_character(cid)
                    want = self.wanted(char, today)
                    prompt = self.prompt(char, want)
                    # Looks worked out just now are part of the key: read it again so it is not drawn twice.
                    want = self.wanted(self.store.get_character(cid), today)
                    raw, _ = self.talk.painter.make(prompt, self.talk.negative)
                    with self._lock:
                        if not wanted_still():
                            return
                        self._write(cid, raw, source="drawn", key=want["key"], prompt=prompt, wearing=want["wearing"],
                                    occasion=want["occasion"], auto=True if forced else self.meta(cid).get("auto", True))
                    self.log(f"avatar     {char['name']}: {prompt[:110]!r}")
            except (PictureError, ModelError, OSError) as e:
                with self._lock:
                    if wanted_still():
                        self._keep(cid, error=str(e)[:300], tried_at=self.store._now(),
                                   tried=self.wanted(self.store.get_character(cid), today)["key"])
                self.log(f"avatar     FAILED: {e}")
            except KeyError:
                pass                    # the character was removed meanwhile
            finally:
                with self._lock:
                    self.making.discard(cid)
                self.talk._touch()

        self.talk._spawn(work)
        return True

    def due(self, char: dict, now) -> bool:
        """Whether their picture should be drawn again: they have one that changes, or none at all,
        and what it would show is no longer what it shows."""
        meta, cid = self.meta(char["id"]), char["id"]
        if not self.talk.painter or cid in self.making:
            return False
        if not meta.get("auto", meta.get("source") in (None, "drawn")):
            return False                # a picture that is to be left as it is, or none wanted
        key = self.wanted(char, now.astimezone().date())["key"]
        if meta.get("file") and meta.get("key") == key:
            return False
        if meta.get("tried") == key and meta.get("tried_at"):
            from .clock import parse
            if now - parse(meta["tried_at"]) < RETRY:
                return False
        return True

    def sweep(self, now, card_files: dict | None = None) -> int | None:
        """Called every little while. Gives a character with no picture their card's, and starts at
        most one drawing that is due. Returns the id of the character being drawn, if any."""
        for person in self.store.list_characters():
            cid = person["id"]
            meta = self.meta(cid)
            if not meta.get("file") and "auto" not in meta and card_files and self.from_card(cid, card_files.get(cid)):
                continue                # never asked about: the card's own picture, if it is one
            if self.talk.painter and not self.making and getattr(self.talk, "portraits", True):
                char = self.store.get_character(cid)
                if self.due(char, now) and self.draw(cid, now.astimezone().date()):
                    return cid
        return None

    def view(self, cid: int, card_file: str | None = None) -> dict:
        """What the pages are told about their picture."""
        meta = self.meta(cid)
        return {"v": meta.get("v") if meta.get("file") else None, "source": meta.get("source"),
                "making": cid in self.making, "error": meta.get("error"),
                "auto": bool(meta.get("auto", meta.get("source") in (None, "drawn"))),
                "unasked": bool(getattr(self.talk, "portraits", True)),      # the Settings page's switch for all of them
                "wearing": meta.get("wearing") or [], "occasion": meta.get("occasion"), "prompt": meta.get("prompt"),
                "card": bool(card_file and str(card_file).lower().endswith(".png")),
                "can_draw": bool(self.talk.painter)}
