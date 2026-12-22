"""Voice notes: a link to a Kokoro text-to-speech server, and which of her words are said aloud.

The server is Kokoro-FastAPI, or anything else that answers the OpenAI speech API
(`/v1/audio/speech`). PACh works out the words, the server speaks them, and the file is kept in the
record's own folder.
"""

from __future__ import annotations

import http.client
import json
import re
import urllib.request

MAX_BYTES = 40_000_000
MAX_SPOKEN = 2_000        # characters said aloud in one voice note; a longer reply is cut at a sentence
KINDS = ((b"ID3", "mp3", "audio/mpeg"), (b"\xff\xfb", "mp3", "audio/mpeg"), (b"\xff\xf3", "mp3", "audio/mpeg"),
         (b"\xff\xf2", "mp3", "audio/mpeg"), (b"RIFF", "wav", "audio/wav"), (b"OggS", "ogg", "audio/ogg"),
         (b"fLaC", "flac", "audio/flac"))

# The user asking for a voice note, and her saying she is sending one. Matched in code, as for pictures.
_THING = r"(?:voice ?(?:note|message|memo|mail|clip)|voicemail|audio(?: (?:note|message|clip))?|recording)s?"
ASKED = re.compile(
    rf"\b(?:send|leave|record|give|share|drop)\b[^.?!\n]{{0,40}}\b{_THING}\b"
    rf"|\b(?:can|could|may|let|want|wanna|like|love|wish)\b[^.?!\n]{{0,30}}\bhear\b[^.?!\n]{{0,30}}\b(?:you|your voice)\b"
    rf"|\b{_THING}\s*(?:please|pls)\b|\b{_THING}\s*\?\s*$|\bsay (?:it|that|this) out loud\b", re.I)
SENT = re.compile(
    rf"\b(?:sends?|sending|sent|records?|recording|recorded|leaves?|leaving|left|here(?:'s| is))\b[^.?!\n]{{0,40}}\b{_THING}\b",
    re.I)


class VoiceError(Exception):
    """The voice server failed, timed out or sent back something that is not sound."""


def kind_of(raw: bytes) -> tuple[str, str]:
    """(file extension, content type) of a sound file, by how it begins."""
    for start, ext, mime in KINDS:
        if raw.startswith(start):
            return ext, mime
    raise VoiceError("the voice server sent back something that is not a sound file")


def spoken(text: str) -> str:
    """The part of a line that is said aloud. What she does (*smiles*) is not said; where the line
    is told like a story, with her words in quotation marks, only those words are."""
    said = re.sub(r"\*[^*\n]{0,400}\*", " ", text or "")              # *actions*
    said = re.sub(r"\([^()\n]{0,200}\)|\[[^\[\]\n]{0,200}\]", " ", said)      # (asides) and [notes]
    said = re.sub(r"https?://\S+", " ", said)
    quoted = re.findall(r"[\"“]([^\"“”]{2,})[\"”]", said)
    plain = " ".join(said.split())
    if quoted and (len(quoted) > 1 or sum(len(q) for q in quoted) >= 0.4 * len(plain)):
        said = " ".join(q.strip() for q in quoted)
    said = re.sub(r"[*_~`#>|]+", " ", said)
    said = " ".join(said.replace("“", "").replace("”", "").replace('"', "").split())
    if len(said) > MAX_SPOKEN:
        cut = said[:MAX_SPOKEN]
        ends = [m.end() for m in re.finditer(r"[.!?](?=\s)", cut)]
        said = cut[:ends[-1]] if ends else cut.rsplit(" ", 1)[0]
    return said if re.search(r"[^\W\d_]{2,}", said) else ""


class Kokoro:
    """A text-to-speech server behind the OpenAI speech API, as Kokoro-FastAPI offers it."""

    def __init__(self, base_url: str, voice: str = "af_heart", speed: float = 1.0, timeout: float = 300):
        self.base = re.sub(r"/(v1(/audio(/speech|/voices)?)?)?/*$", "", base_url.strip())
        self.url = self.base + "/v1/audio/speech"
        self.voice, self.speed, self.timeout = voice, speed, timeout

    def say(self, text: str, voice: str | None = None) -> tuple[bytes, str]:
        """Speak the words. Returns (the file's bytes, its extension)."""
        body = json.dumps({"model": "kokoro", "input": text, "voice": voice or self.voice,
                           "response_format": "mp3", "speed": self.speed, "stream": False}).encode()
        request = urllib.request.Request(self.url, data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                raw = resp.read(MAX_BYTES)
        except (OSError, ValueError, http.client.HTTPException) as e:
            if hasattr(e, "read"):          # the server's own words on what was wrong: an unknown voice, say
                try:
                    told = e.read(2_000).decode("utf-8", "replace")
                    raise VoiceError(f"{e}: {' '.join(told.split())}"[:300]) from e
                except OSError:
                    pass
            raise VoiceError(f"{type(e).__name__}: {e}"[:300]) from e
        return raw, kind_of(raw)[0]


# The voice settings, as the dashboard's Settings page shows them.
BLANK = {"url": "", "voice": "af_heart", "speed": 1.0, "chance": 0.15}


def check_settings(given: dict) -> dict:
    """Voice settings as typed on the page, made tidy. ValueError says what is wrong with them."""
    if not isinstance(given, dict):
        raise ValueError("send the settings as a JSON object")
    out = {}
    for key, value in given.items():
        if key not in BLANK:
            raise ValueError(f"there is no voice setting called {key}")
        if key in ("speed", "chance"):
            low, high = (0.5, 2.0) if key == "speed" else (0, 1)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
                raise ValueError(f"the {key} is a number from {low} to {high}")
            out[key] = float(value)
        else:
            if not isinstance(value, str) or len(value) > 300:
                raise ValueError(f"{key}: text, 300 characters at most")
            out[key] = " ".join(value.split())
            if key == "url" and out[key] and not re.match(r"https?://[^\s/]", out[key], re.I):
                raise ValueError("the voice server's address starts with http:// or https://")
            if key == "voice" and not out[key]:
                out[key] = BLANK["voice"]
    return out


def check_voice(name: str) -> str:
    """A voice's name as typed on a card: one voice, or a mix such as af_bella(2)+af_sky(1)."""
    name = "".join(str(name or "").split())
    if name and not re.fullmatch(r"[\w.-]+(?:\(\d+(?:\.\d+)?\))?(?:\+[\w.-]+(?:\(\d+(?:\.\d+)?\))?)*", name):
        raise ValueError("a voice is a name from the voice server's list, like af_bella, or a mix like af_bella+af_sky")
    return name[:200]


def ask_server(url: str, timeout: float = 8) -> dict:
    """What a voice server says it has: its voices. VoiceError if it does not answer as one would."""
    at = Kokoro(url).base + "/v1/audio/voices"
    try:
        with urllib.request.urlopen(at, timeout=timeout) as resp:
            told = json.loads(resp.read(2_000_000))
        listed = told["voices"] if isinstance(told, dict) else told
        if not isinstance(listed, list):
            raise ValueError("it answered, but not with a list of voices")
    except (OSError, ValueError, KeyError, http.client.HTTPException) as e:
        raise VoiceError(f"{type(e).__name__}: {e}"[:300]) from e
    names = [str(v.get("id") or v.get("name") or "") if isinstance(v, dict) else str(v) for v in listed]
    return {"voices": sorted(n for n in names if n)}
