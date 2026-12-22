"""Notifications on the user's phone, sent by way of an ntfy server (https://ntfy.sh, or one of your own).

PACh publishes to one topic; the ntfy app on the phone is subscribed to it. What is sent is a title
and a line of text, so the server it goes to should be one the user trusts with that.
"""

from __future__ import annotations

import http.client
import json
import re
import urllib.error
import urllib.request
from urllib.parse import urlsplit

# The notification settings, as the dashboard's Settings page shows them.
NOTIFY_BLANK = {"url": "", "topic": "", "link": "", "first": True, "paper": True,
                "quiet": False, "quiet_from": 22, "quiet_until": 7}       # hours with no notifications
_TOPIC = re.compile(r"[A-Za-z0-9_-]{1,64}")


class NotifyError(Exception):
    """The ntfy server could not be reached, or would not take the message."""


def _address(value, what: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{what}: an address")
    value = value.strip().rstrip("/")
    if value:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.netloc or len(value) > 300:
            raise ValueError(f"{what}: an address that starts with http:// or https://")
    return value


def check_notify(given: dict) -> dict:
    """Notification settings as typed on the page, made tidy. ValueError says what is wrong with them."""
    if not isinstance(given, dict):
        raise ValueError("send the settings as a JSON object")
    out = {}
    for key, value in given.items():
        if key not in NOTIFY_BLANK:
            raise ValueError(f"there is no notification setting called {key}")
        if key == "url":
            out[key] = _address(value, "the ntfy server")
        elif key == "link":
            out[key] = _address(value, "this PACh's own address")
        elif key == "topic":
            if not isinstance(value, str) or (value.strip() and not _TOPIC.fullmatch(value.strip())):
                raise ValueError("the topic: letters, numbers, - and _ only, 64 at most")
            out[key] = value.strip()
        elif key in ("quiet_from", "quiet_until"):
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 23:
                raise ValueError("quiet hours: an hour from 0 to 23")
            out[key] = value
        else:
            if not isinstance(value, bool):
                raise ValueError(f"{key}: on or off")
            out[key] = value
    return out


def is_quiet(values: dict, hour: int) -> bool:
    """Whether this hour of the day is one of the quiet ones. From 22 until 7 runs over midnight."""
    start, end = values["quiet_from"], values["quiet_until"]
    if not values["quiet"] or start == end:
        return False
    return start <= hour < end if start < end else hour >= start or hour < end


def notify_from_start(url: str | None = None, topic: str | None = None, link: str | None = None) -> dict:
    """The notification settings PACh was started with (its flags, the .env file), in the page's shape."""
    return {**NOTIFY_BLANK, **check_notify({"url": url or "", "topic": topic or "", "link": link or ""})}


def publish(url: str, topic: str, title: str, text: str, token: str | None = None, click: str | None = None,
            tags: list[str] | None = None, timeout: float = 10) -> None:
    """Send one notification. Raises NotifyError with the reason if it did not go."""
    body = {"topic": topic, "title": title[:200], "message": text[:1500]}
    if click:
        body["click"] = click
    if tags:
        body["tags"] = tags
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read()
    except urllib.error.HTTPError as e:
        e.close()
        why = {401: "it wants an access token, or the one given is wrong",
               403: "the token may not publish to that topic",
               404: "nothing there takes notifications; check the address"}.get(e.code, e.reason)
        raise NotifyError(f"the ntfy server answered {e.code}: {why}") from e
    except (OSError, ValueError, http.client.HTTPException) as e:      # OSError covers refused connections and timeouts
        raise NotifyError(f"the ntfy server could not be reached ({getattr(e, 'reason', None) or e})") from e
