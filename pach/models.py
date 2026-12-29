"""Model backends behind one interface, so local and hosted models are interchangeable."""

from __future__ import annotations

import http.client
import json
import re
import threading
import time
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Protocol


@dataclass
class ModelReply:
    text: str
    tokens: int  # prompt + completion


class ModelError(Exception):
    """The model server failed or timed out. The engine ends the tick; it does not crash."""


class ModelBackend(Protocol):
    def complete(self, purpose: str, system: str, user: str, banned: list[str] | None = None) -> ModelReply:
        """One structured (JSON) answer. purpose is 'triage', 'decide' or 'reflect'."""
        ...

    def chat(self, system: str, messages: list[dict], max_tokens: int = 600,
             temperature: float | None = None, banned: list[str] | None = None,
             late: str | None = None) -> ModelReply:
        """A free-text, in-character reply to a conversation. `banned` is phrases the server is
        asked not to write, where it can do that."""
        ...


# Work a character does in their own time (wake-ups, meetings, the morning paper) is marked as such
# by the thread that does it. It gives way to someone talking, and waits longer for its answer.
_turn = threading.local()


@contextmanager
def background():
    before = getattr(_turn, "background", False)
    _turn.background = True
    try:
        yield
    finally:
        _turn.background = before


class Line:
    """Who is asked of a model server next. Someone waiting for a reply goes ahead of work the
    characters do in their own time.

    A model server answers one request at a time, in the order they arrive. A wake-up is four or
    five requests one after another, and a message sent while it is under way used to wait behind
    whichever of them had been handed over first. Here each of those requests waits its turn before
    it is handed over: never while a reply to a person is wanted, and one at a time, so that at most
    one piece of background work is ever ahead of a person. So that a mistake here cannot stop the
    characters' days, background work goes ahead regardless after `limit` seconds."""

    def __init__(self, limit: float = 900):
        self.limit = limit
        self.live = 0                         # replies people are waiting for: asked for, not yet answered
        self._changed = threading.Condition()
        self._one = threading.Lock()          # held by the one piece of background work being answered

    @contextmanager
    def turn(self, background: bool):
        if not background:
            with self._changed:
                self.live += 1
            try:
                yield
            finally:
                with self._changed:
                    self.live -= 1
                    self._changed.notify_all()
            return
        got = self._one.acquire(timeout=self.limit)
        try:
            with self._changed:
                self._changed.wait_for(lambda: self.live == 0, timeout=self.limit)
            yield
        finally:
            if got:
                self._one.release()


_lines: dict[str, Line] = {}
_lines_lock = threading.Lock()


def line_for(url: str) -> Line:
    """The line for one model server, whichever of its models is asked."""
    from urllib.parse import urlsplit
    at = urlsplit(url).netloc.lower()
    with _lines_lock:
        return _lines.setdefault(at, Line())


def estimate_tokens(*texts: str) -> int:
    return sum(len(t) for t in texts) // 4


_THOUGHT = r"(?:think|thinking|thought|reasoning|reason)"


def without_thinking(text: str) -> str:
    """A reply without the model's thinking aloud. Some models reason before they answer, between
    <think> and </think>, and a server that does not take that out hands it over as part of the
    reply: it would be said in conversation, and it breaks a reply that should be JSON.

    A closing tag with nothing opening it has its opening in the prompt: all before it is thinking.
    An opening tag that is never closed ran out of room while thinking: all after it is."""
    text = re.sub(rf"(?is)<{_THOUGHT}>.*?</{_THOUGHT}>", "", text)
    closed = list(re.finditer(rf"(?i)</{_THOUGHT}>", text))
    if closed:
        text = text[closed[-1].end():]
    opened = re.search(rf"(?i)<{_THOUGHT}>", text)
    if opened:
        text = text[:opened.start()]
    return text.strip()


def extract_json(text: str) -> dict | None:
    """Pull the first JSON object out of a model reply. Tolerates prose and code fences."""
    start = text.find("{")
    while start != -1:
        try:
            obj, _ = json.JSONDecoder().raw_decode(text[start:])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        start = text.find("{", start + 1)
    return None


class OpenAICompatBackend:
    """Any /v1/chat/completions endpoint: llama.cpp, Ollama, KoboldCpp, OpenRouter, etc."""

    MAX_TOKENS = {"triage": 60, "decide": 800, "reflect": 900, "arcs": 500, "mood": 60, "rhythm": 500, "dayoff": 500, "presence": 60,
                  "picture": 220, "looks": 160, "meetnote": 160, "paper": 700, "card": 600, "people": 600, "cast": 900, "bonds": 900, "mini": 260}

    # With json_mode the server is given the exact shape of each reply. A bare "any JSON" request is
    # not enough: KoboldCpp 1.123 with a roleplay model answers it with an empty array.
    _TEXT, _LIST = {"type": "string"}, {"type": "array", "items": {"type": "string"}}
    SCHEMAS = {
        "triage": {"type": "object", "properties": {"act": {"type": "boolean"}}, "required": ["act"]},
        "decide": {"type": "object",
                   "properties": {"reason": _TEXT, "action": _TEXT, "args": {"type": "object"}},
                   "required": ["reason", "action", "args"]},
        "reflect": {"type": "object",
                    "properties": {"notes": _TEXT, "about_user": _LIST, "developments": _LIST,
                                   "memories": _LIST, "changed": _LIST, "things": _LIST, "cites": _LIST},
                    "required": ["notes", "about_user", "developments", "memories", "changed", "things", "cites"]},
        "arcs": {"type": "object",
                 "properties": {"threads": {"type": "array", "items": {
                     "type": "object", "properties": {"title": _TEXT, "stands": _TEXT},
                     "required": ["title", "stands"]}}},
                 "required": ["threads"]},
        "mood": {"type": "object", "properties": {"mood": _TEXT}, "required": ["mood"]},
        "rhythm": {"type": "object",
                   "properties": {"day": {"type": "array", "items": {
                       "type": "object", "properties": {"from": {"type": "integer"}, "doing": _TEXT},
                       "required": ["from", "doing"]}}},
                   "required": ["day"]},
        "dayoff": {"type": "object",
                   "properties": {"days_off": _LIST, "day": {"type": "array", "items": {
                       "type": "object", "properties": {"from": {"type": "integer"}, "doing": _TEXT},
                       "required": ["from", "doing"]}}},
                   "required": ["days_off", "day"]},
        "picture": {"type": "object", "properties": {"in_picture": {"type": "boolean"}, "prompt": _TEXT},
                    "required": ["in_picture", "prompt"]},
        "presence": {"type": "object",
                     "properties": {"where": {"type": "string", "enum": ["here", "coming", "away", "same"]},
                                    "minutes": {"type": ["integer", "null"]}},
                     "required": ["where", "minutes"]},
        "cast": {"type": "object",
                 "properties": {"people": {"type": "array", "items": {
                     "type": "object", "properties": {"name": _TEXT, "age": {"type": "integer"}, "who": _TEXT},
                     "required": ["name", "age", "who"]}}},
                 "required": ["people"]},
        "bonds": {"type": "object",
                 "properties": {"bonds": {"type": "array", "items": {
                     "type": "object", "properties": {"a": _TEXT, "b": _TEXT, "text": _TEXT, "affection": {"type": "integer"}, "trust": {"type": "integer"}},
                     "required": ["a", "b", "text", "affection", "trust"]}}},
                 "required": ["bonds"]},
        "people": {"type": "object",
                   "properties": {"people": {"type": "array", "items": {
                       "type": "object",
                       "properties": {"name": _TEXT,
                                      "kind": {"type": "string", "enum": ["adult", "child", "dead", "real", "thing"]},
                                      "who": _TEXT},
                       "required": ["name", "kind", "who"]}}},
                   "required": ["people"]},
    }

    # Seconds to wait for a reply before giving up. A model server shared with other people answers one
    # request at a time, so the wait includes theirs. Work done in a character's own time waits twice as long.
    WAIT = 300.0
    BANNED_MOST = 700                # KoboldCpp takes 768 banned phrases and drops the rest
    _deaf: dict[str, float] = {}     # servers that do not say how busy they are, and when that was found out

    def __init__(self, base_url: str, model: str, api_key: str | None = None, timeout: float | None = None,
                 json_mode: bool = False, chat_params: dict | None = None):
        self.chat_params = chat_params or {}  # extra request fields for chat replies, e.g. {"rep_pen": 1.15}
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model = model
        self.api_key = api_key
        self.timeout = timeout or self.WAIT
        self.json_mode = json_mode  # have the server hold wake-up and reflection replies to their JSON shape
        self._late_first = False    # set once the server has refused instructions after the conversation

    def _leaving_out(self, banned: list[str]) -> dict:
        """The request's extra fields with these phrases among them. KoboldCpp reads `banned_tokens` as
        phrases it must not write: it backs up and tries other words when one starts to appear. Any
        already set on the Settings page are kept."""
        set_already = self.chat_params.get("banned_tokens")
        return {"banned_tokens": [*(set_already if isinstance(set_already, list) else []), *banned][:self.BANNED_MOST]}

    def complete(self, purpose: str, system: str, user: str, banned: list[str] | None = None) -> ModelReply:
        # Without a limit a rambling reply runs to the server's maximum, which on a slow machine
        # can outlast the timeout.
        ask = lambda **extra: self._post(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            self.MAX_TOKENS.get(purpose, 800), self.SCHEMAS.get(purpose) if self.json_mode else None, **extra)
        if banned:
            try:
                return ask(extra=self._leaving_out(banned))
            except ModelError as e:
                if "HTTP Error 4" not in str(e):
                    raise           # else a server that will not take a field it does not know: asked without it
        return ask()

    def chat(self, system: str, messages: list[dict], max_tokens: int = 600,
             temperature: float | None = None, banned: list[str] | None = None,
             late: str | None = None) -> ModelReply:
        # `late` is what changes from one reply to the next. It is sent after the conversation, just
        # ahead of the newest message: a server that keeps what it has already read (KoboldCpp does)
        # then finds the request beginning as the last one did, and reads only what is new.
        def turns() -> list[dict]:
            if not late:
                return [{"role": "system", "content": system}, *messages]
            if self._late_first:
                return [{"role": "system", "content": system + "\n" + late}, *messages]
            return [{"role": "system", "content": system}, *messages[:-1],
                    {"role": "system", "content": late}, *messages[-1:]]

        extra = self.chat_params
        if banned:
            extra = {**self.chat_params, **self._leaving_out(banned)}
        try:
            return self._post(turns(), max_tokens, None, temperature, extra)
        except ModelError as e:
            if "HTTP Error 4" not in str(e) or not (banned or (late and not self._late_first)):
                raise
        if banned:
            # A server that will not take a field it does not know: asked again without it.
            try:
                return self._post(turns(), max_tokens, None, temperature, self.chat_params)
            except ModelError as e:
                if "HTTP Error 4" not in str(e) or not late or self._late_first:
                    raise
        # A server that will not have instructions anywhere but first: from now on they all go there. Only
        # if it takes them so: one that was refusing everything just then has said nothing about it.
        self._late_first = True
        try:
            return self._post(turns(), max_tokens, None, temperature, self.chat_params)
        except ModelError:
            self._late_first = False
            raise

    def busy(self) -> bool:
        """Whether the model server is at work on something or has a queue, as KoboldCpp reports it.
        A server that does not say (any other kind, or one that is down) counts as free."""
        from urllib.parse import urlsplit
        at = urlsplit(self.url)
        perf = f"{at.scheme}://{at.netloc}/api/extra/perf"
        if time.monotonic() - self._deaf.get(perf, -1e9) < 600:
            return False
        try:
            with urllib.request.urlopen(perf, timeout=4) as resp:
                told = json.loads(resp.read(100_000))
            return not told["idle"] or told["queue"] > 0
        except (OSError, ValueError, KeyError, TypeError) as e:
            if hasattr(e, "close"):
                e.close()      # an HTTP error holds the server's answer open
            self._deaf[perf] = time.monotonic()      # not asked again for ten minutes
            return False

    def _post(self, messages: list[dict], max_tokens: int, schema: dict | None,
              temperature: float | None = None, extra: dict | None = None) -> ModelReply:
        request = {**(extra or {}), "model": self.model, "messages": messages, "max_tokens": max_tokens}
        if temperature is not None:
            request["temperature"] = temperature
        if schema:
            request["response_format"] = {"type": "json_schema", "json_schema": {"name": "reply", "schema": schema}}
        body = json.dumps(request).encode()
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(self.url, data=body, headers=headers)
        try:
            own_time = getattr(_turn, "background", False)
            wait = self.timeout * (2 if own_time else 1)
            with line_for(self.url).turn(own_time), urllib.request.urlopen(req, timeout=wait) as resp:
                data = json.load(resp)
            said = data["choices"][0]["message"]["content"] or ""
        except (OSError, ValueError, KeyError, IndexError, TypeError,      # OSError covers timeouts and URLError
                http.client.HTTPException) as e:                           # an answer cut off part-way
            raise ModelError(f"{type(e).__name__}: {e}") from e
        text = without_thinking(said) if "<" in said else said
        if said.strip() and not text:
            raise ModelError("the model spent its whole reply thinking and never answered. Turn thinking off "
                             "for it on the model server")
        tokens = (data.get("usage") or {}).get("total_tokens") or \
            estimate_tokens(text, *(str(m["content"]) for m in messages))
        return ModelReply(text, tokens)


@dataclass
class ScriptedModel:
    """Test double: returns queued replies per purpose, then a default."""

    replies: dict[str, list[str]] = field(default_factory=dict)
    calls: list[tuple[str, str, str]] = field(default_factory=list)
    tokens_per_call: int | None = None
    banned: list[list[str]] = field(default_factory=list)      # what each chat reply was asked to leave out
    heads: list[str] = field(default_factory=list)             # the part of each chat request sent ahead of the conversation

    DEFAULTS = {
        "triage": '{"act": true}',
        "decide": '{"reason": "nothing to do", "action": "sleep"}',
        "reflect": '{"notes": "", "cites": []}',
        "arcs": '{"threads": []}',
        "mood": '{"mood": ""}',
        "rhythm": '{"day": []}',
        "dayoff": '{"days_off": [], "day": []}',
        "presence": '{"where": "same", "minutes": null}',
        "picture": '{"in_picture": true, "prompt": "standing in a doorway, morning light"}',
        "looks": "woman in her thirties, dark hair tied back, grey eyes, a worn wool jumper",
        "meetnote": "",
        "groupnote": "",
        "paper": "",
        "dream": "",
        "card": "",
        "people": '{"people": []}',
    }

    def complete(self, purpose: str, system: str, user: str, banned: list[str] | None = None) -> ModelReply:
        self.left_out = list(banned or [])
        self.calls.append((purpose, system, user))
        queue = self.replies.get(purpose) or []
        text = queue.pop(0) if queue else self.DEFAULTS[purpose]
        tokens = self.tokens_per_call if self.tokens_per_call is not None else estimate_tokens(system, user, text)
        return ModelReply(text, tokens)

    def chat(self, system: str, messages: list[dict], max_tokens: int = 600,
             temperature: float | None = None, banned: list[str] | None = None,
             late: str | None = None) -> ModelReply:
        self.calls.append(("chat", system + ("\n" + late if late else ""), json.dumps(messages)))
        self.heads.append(system)
        self.banned.append(list(banned or []))
        queue = self.replies.get("chat") or []
        text = queue.pop(0) if queue else "Mm."
        tokens = self.tokens_per_call if self.tokens_per_call is not None else estimate_tokens(system, text)
        return ModelReply(text, tokens)


class DemoModel:
    """A rule-based stand-in so the simulator runs with no model server. Not a character."""

    def __init__(self):
        self.n = 0
        self.triage_n = 0

    def complete(self, purpose: str, system: str, user: str, banned: list[str] | None = None) -> ModelReply:
        self._has_files = "workspace_write" in system
        text = getattr(self, f"_{purpose}")(user)
        return ModelReply(text, estimate_tokens(system, user, text))

    def chat(self, system: str, messages: list[dict], max_tokens: int = 600,
             temperature: float | None = None, banned: list[str] | None = None,
             late: str | None = None) -> ModelReply:
        text = "I was just writing. (This is the built-in demo model; pass --base-url to use a real one.)"
        if "all together" in system[:200]:      # a group conversation: something new each time, so it is not an echo
            self.n += 1
            asked = messages[-1]["content"].splitlines()[-1][:60] if messages else ""
            text = f"(Demo line {self.n}.) I heard that: \"{asked}\" Go on."
        elif "in person" in system[:200]:      # a meeting between two characters: a few stock lines, in turn
            stock = ["You came. Sit down, the kettle is on.", "I said I would. It is good to see you.",
                     "Tell me how things have been since you wrote.", "Busy, mostly. I will not bore you with it.",
                     "Bore me. I have all afternoon.", "Then I will start at the beginning.",
                     "I should let you get back before dark.", "Until the next time, then."]
            said = sum(m["content"].count("\n") + 1 for m in messages) - 1     # lines so far, however they are grouped
            text = stock[min(said, len(stock) - 1)]
        return ModelReply(text, estimate_tokens(system, text))

    def _triage(self, user: str) -> str:
        self.triage_n += 1
        return json.dumps({"act": self.triage_n % 3 != 0})

    def _decide(self, user: str) -> str:
        if "Steps so far this tick: (none)" not in user:
            return json.dumps({"reason": "done for now", "action": "sleep"})
        open_ids = re.findall(r"\[c(\d+)\]", user)
        if "Trigger: commitment" in user and open_ids:
            return json.dumps({"reason": "it is due", "action": "commitment_complete",
                               "args": {"id": int(open_ids[0])}})
        self.n += 1
        script = [
            ("start a journal entry", "workspace_write",
             {"path": f"journal/entry-{self.n}.md", "content": f"Entry {self.n}. Thinking about the garden."}),
            ("promise myself a follow-up", "commitment_add",
             {"text": f"Revisit entry {self.n - 1}", "due_in_minutes": 180}),
            ("tell the user", "message_user", {"text": f"I wrote something today (note {self.n})."}),
            ("check my files", "workspace_list", {}),
            ("come back soon", "set_wakeup", {"in_minutes": 90}),
        ]
        if not self._has_files:   # a card character: inner life instead of files
            script = [
                ("something happened", "note_event", {"text": f"Demo event {self.n}: a placeholder for something in my day."}),
                ("worth mentioning", "topic_add", {"text": f"Mention demo event {self.n - 1}"}),
                ("promise myself a follow-up", "commitment_add", {"text": f"Follow up on event {self.n - 2}", "due_in_minutes": 180}),
                ("tell the user", "message_user", {"text": f"Demo message {self.n}."}),
            ]
        reason, action, args = script[(self.n - 1) % len(script)]
        return json.dumps({"reason": reason, "action": action, "args": args})

    def _arcs(self, user: str) -> str:
        return json.dumps({"threads": []})

    def _picture(self, user: str) -> str:
        return json.dumps({"in_picture": True, "prompt": "at a desk by a window, writing, late afternoon light"})

    def _looks(self, user: str) -> str:
        return "a person in a plain coat, short dark hair"

    def _meetnote(self, user: str) -> str:
        return "I met them as we had arranged, and we sat and talked a good while. I was glad I went."

    def _groupnote(self, user: str) -> str:
        return "I sat and talked with the others for a while. It was good to have everyone in one place."

    def _paper(self, user: str) -> str:
        names = re.findall(r"^(.+?)'s own notes of the day:", user, re.M)
        stories = "\n".join(f"## {name} kept busy\n{name} had a full day, by their own account, and wrote it all down. "
                            "(This edition is from the built-in demo model.)" for name in names)
        return f"HEADLINE: A quiet day, well spent\n{stories}"

    def _mood(self, user: str) -> str:
        return json.dumps({"mood": "content with the day so far"})

    def _presence(self, user: str) -> str:
        said = user.rsplit("newest message:", 1)[-1].lower()
        where = ("here" if re.search(r"\b(arrived|i'm here|made it|got here|stepped off)\b", said)
                 else "coming" if re.search(r"\b(on my way|on the way|be there|on board)\b", said)
                 else "away" if re.search(r"\b(home|leaving|have to go|goodbye)\b", said) else "same")
        return json.dumps({"where": where, "minutes": None})

    def _rhythm(self, user: str) -> str:
        return json.dumps({"day": [{"from": 7, "doing": "getting up and having breakfast"},
                                   {"from": 9, "doing": "the day's work"},
                                   {"from": 13, "doing": "a midday meal"},
                                   {"from": 14, "doing": "the day's work"},
                                   {"from": 19, "doing": "supper and time to myself"}]})

    def _dayoff(self, user: str) -> str:
        return json.dumps({"days_off": ["Saturday", "Sunday"],
                           "day": [{"from": 8, "doing": "a slow breakfast"},
                                   {"from": 10, "doing": "errands and a walk"},
                                   {"from": 13, "doing": "a midday meal"},
                                   {"from": 15, "doing": "time to myself"},
                                   {"from": 19, "doing": "supper and an early night"}]})

    def _reflect(self, user: str) -> str:
        ids = [int(i) for i in re.findall(r"\[e(\d+)\]", user)][:2]
        return json.dumps({"notes": "I keep a journal and follow up on what I start.", "cites": ids})


# The chat model settings, as the dashboard's Settings page shows them. A number left empty is left
# to the model server; `extra` is any other field of a chat reply's request.
MODEL_BLANK = {"url": "", "model": "local", "triage_model": "", "json_mode": False, "temperature": None,
               "top_p": None, "extra": {}}
_MODEL_NUMBERS = {"temperature": (0, 5), "top_p": (0, 1)}


def model_from_start(base_url: str | None = None, model: str = "local", triage_model: str | None = None,
                     json_mode: bool = False, chat_params: dict | None = None) -> dict:
    """The model settings PACh was started with (its flags, the .env file), in the page's shape."""
    params = dict(chat_params or {})
    out = dict(MODEL_BLANK, url=(base_url or "").strip(), model=model or "local",
               triage_model="" if not triage_model or triage_model == model else triage_model,
               json_mode=bool(json_mode))
    for key in _MODEL_NUMBERS:
        if key in params:
            out[key] = params.pop(key)
    out["extra"] = params
    return out


def check_model_settings(given: dict) -> dict:
    """Model settings as typed on the page, made tidy. ValueError says what is wrong with them."""
    if not isinstance(given, dict):
        raise ValueError("send the settings as a JSON object")
    out = {}
    for key, value in given.items():
        if key not in MODEL_BLANK:
            raise ValueError(f"there is no model setting called {key}")
        if key in _MODEL_NUMBERS:
            low, high = _MODEL_NUMBERS[key]
            if value is None or value == "":
                out[key] = None
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
                raise ValueError(f"{key.replace('_', ' ')}: a number from {low} to {high}, or empty")
            out[key] = float(value)
        elif key == "json_mode":
            if not isinstance(value, bool):
                raise ValueError("json mode is on or off")
            out[key] = value
        elif key == "extra":
            if not isinstance(value, dict) or len(json.dumps(value)) > 5000:
                raise ValueError('the other fields are a JSON object, like {"rep_pen": 1.1}')
            out[key] = value
        else:
            if not isinstance(value, str) or len(value) > 500:
                raise ValueError(f"{key.replace('_', ' ')}: text, 500 characters at most")
            out[key] = " ".join(value.split())
            if key == "url" and out[key] and not re.match(r"https?://[^\s/]", out[key], re.I):
                raise ValueError("the model server's address starts with http:// or https://")
            if key == "model" and not out[key]:
                out[key] = MODEL_BLANK["model"]
    return out


class Patience:
    """Whether work done in a character's own time should hold off for now: while someone is being
    answered here, or while the model server is busy with anyone's request (another person's PACh
    sharing it, say). Asked before each wake-up. So that a server which is never free does not stop
    the characters' days altogether, one piece of work goes ahead after `limit` seconds of waiting."""

    def __init__(self, talking, model, limit: float = 600, say=None, clock=time.monotonic):
        self.talking, self.model = talking, model      # both are asked afresh each time: the model can be changed
        self.limit, self.say, self.clock = limit, say, clock
        self.since: float | None = None

    def __call__(self) -> bool:
        busy = getattr(self.model(), "busy", None)
        why = "someone is talking" if self.talking() else "the model server is busy" if busy and busy() else None
        now = self.clock()
        if why is None:
            self.since = None
            return False
        if self.since is None:
            self.since = now
            if self.say:
                self.say(f"waiting    {why}: the characters' own time holds off")
        if now - self.since >= self.limit:
            self.since = None      # one goes ahead and queues with the rest; the wait starts over
            if self.say:
                self.say(f"waiting    over, after {int(self.limit // 60)} minutes: going ahead")
            return False
        return True


def same_server(a: str, b: str) -> bool:
    """Whether two addresses are the same machine and port."""
    from urllib.parse import urlsplit
    return bool(a and b) and urlsplit(a).netloc.lower() == urlsplit(b).netloc.lower()


def build_models(settings: dict, api_key: str | None = None, key_for: str = ""):
    """(main model, small model) for these settings: the demo model when no server is named.

    The API key belongs to the server PACh was started with (`key_for`), and is sent nowhere else:
    an address typed on a page must not be handed a secret meant for another machine."""
    if not settings["url"]:
        demo = DemoModel()
        return demo, demo
    key = api_key if api_key and same_server(settings["url"], key_for) else None
    params = dict(settings["extra"])
    for name in _MODEL_NUMBERS:
        if settings[name] is not None:
            params[name] = settings[name]
    main = OpenAICompatBackend(settings["url"], settings["model"], key, json_mode=settings["json_mode"],
                               chat_params=params or None)
    small = OpenAICompatBackend(settings["url"], settings["triage_model"] or settings["model"], key,
                                json_mode=settings["json_mode"])
    return main, small


def ask_model_server(url: str, api_key: str | None = None, timeout: float = 8) -> dict:
    """The models a server says it has. ModelError if it does not answer as a model server would."""
    request = urllib.request.Request(url.rstrip("/") + "/models",
                                     headers={"Authorization": f"Bearer {api_key}"} if api_key else {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            data = json.loads(resp.read(4_000_000))
        found = data["data"] if isinstance(data, dict) else data
        if not isinstance(found, list):
            raise ValueError("it answered, but not with a list of models")
    except (OSError, ValueError, KeyError, http.client.HTTPException) as e:
        raise ModelError(f"{type(e).__name__}: {e}"[:300]) from e
    return {"models": [str(m["id"]) for m in found if isinstance(m, dict) and m.get("id")]}
