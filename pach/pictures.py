"""Pictures: a link to a Stable Diffusion server, and the words a picture is asked for with.

The server is anything that answers the AUTOMATIC1111 web API (`/sdapi/v1/txt2img`): AUTOMATIC1111
itself, Forge, SD.Next, or KoboldCpp with an image model loaded. PACh writes the prompt, the server
draws, and the file is kept in the record's own folder.
"""

from __future__ import annotations

import base64
import json
import re
import urllib.request

from .models import extract_json

NEGATIVE = "lowres, blurry, jpeg artifacts, bad anatomy, deformed hands, extra fingers, extra limbs, text, watermark, signature"
KINDS = ((b"\x89PNG\r\n\x1a\n", "png", "image/png"), (b"\xff\xd8\xff", "jpg", "image/jpeg"),
         (b"RIFF", "webp", "image/webp"))
MAX_BYTES = 30_000_000

# The user asking for a picture, and her saying she is sending one. Matched in code: a small model
# cannot be relied on to say when a picture is wanted.
_THING = r"(?:picture|photo(?:graph)?|pic|selfie|snapshot|snap|image|drawing|sketch|painting|portrait)s?"
ASKED = re.compile(
    rf"\b(?:send|show|take|snap|draw|paint|sketch|share|text|post)\b[^.?!\n]{{0,60}}\b{_THING}\b"
    rf"|\b(?:can|could|may|let|want|wanna|like|love)\b[^.?!\n]{{0,30}}\bsee\b[^.?!\n]{{0,40}}\b{_THING}\b"
    rf"|\b{_THING}\s*(?:please|pls)\b|\b{_THING}\s*\?\s*$", re.I)
SENT = re.compile(
    rf"\b(?:sends?|sending|sent|attach(?:es|ed|ing)?|snaps?|snapped|takes?|took|taking|shares?|sharing|shared"
    rf"|draws?|drew|sketch(?:es|ed)?|holds? up|here(?:'s| is))\b[^.?!\n]{{0,60}}\b{_THING}\b", re.I)

PROMPT_SYSTEM = (
    "You write the prompt for an image generator (Stable Diffusion). You are given a moment from a "
    "conversation and answer with what one picture of it shows, as short phrases separated by commas: "
    "the subject, what they are doing, what they wear, the place, the light, the framing. No names, no "
    "sentences, no story, nothing a camera could not see. Say whether {name} is in the picture: a picture "
    "of a place or a thing they are showing does not have them in it.\n"
    'Answer with JSON only: {{"in_picture": true or false, "prompt": "phrase, phrase, phrase"}}')
LOOKS_SYSTEM = (
    "From a character's description, list how they look, for an image generator: gender and apparent age, "
    "hair, eyes, skin, build, and what they usually wear. Short phrases separated by commas, on one line, "
    "only what the description says or plainly implies. No name, no personality, no sentences.")


class PictureError(Exception):
    """The image server failed, timed out or sent back something that is not a picture."""


def one_line(text: str, limit: int = 500) -> str:
    """A model's answer as one line of prompt: the first line with anything on it, unquoted, cut to size."""
    line = next((l for l in (text or "").splitlines() if l.strip(" -*#`\"'")), "")
    line = re.sub(r"^\s*(?:[-*#]+\s*|(?:prompt|appearance|looks)\s*:\s*)", "", line, flags=re.I)
    line = " ".join(line.replace("`", "").split()).strip("\"' ")
    return line[:limit].rsplit(",", 1)[0].strip() if len(line) > limit else line


def read_prompt(text: str) -> tuple[bool, str]:
    """What the model said the picture shows: (whether she is in it, the phrases)."""
    found = extract_json(text or "")
    if found and isinstance(found.get("prompt"), str) and found["prompt"].strip():
        return found.get("in_picture") is not False, one_line(found["prompt"])
    return True, one_line(re.sub(r"[{}]", "", text or ""))


class A1111:
    """A Stable Diffusion server behind the AUTOMATIC1111 web API."""

    def __init__(self, base_url: str, params: dict | None = None, timeout: float = 600):
        base = re.sub(r"/(sdapi(/v1(/txt2img)?)?|v1)?/*$", "", base_url.strip())
        self.url = base + "/sdapi/v1/txt2img"
        self.params = {"steps": 25, **(params or {})}     # anything else is left to the server's own settings
        self.timeout = timeout

    def make(self, prompt: str, negative: str = "") -> tuple[bytes, str]:
        """Draw one picture. Returns (the file's bytes, its extension)."""
        body = json.dumps({**self.params, "prompt": prompt, "negative_prompt": negative,
                           "batch_size": 1, "n_iter": 1}).encode()
        request = urllib.request.Request(self.url, data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                data = json.loads(resp.read(MAX_BYTES * 2))
            image = data["images"][0]
            raw = base64.b64decode(image.split(",", 1)[-1])       # some servers send a data: address
        except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
            raise PictureError(f"{type(e).__name__}: {e}"[:300]) from e
        return raw, kind_of(raw)[0]


def kind_of(raw: bytes) -> tuple[str, str]:
    """(extension, content type) of a picture's bytes. Anything else is refused."""
    if not 0 < len(raw) <= MAX_BYTES:
        raise PictureError("the image server sent back nothing" if not raw else "the picture is too large to keep")
    for magic, ext, kind in KINDS:
        if raw.startswith(magic):
            return ext, kind
    raise PictureError("the image server sent back something that is not a picture")
