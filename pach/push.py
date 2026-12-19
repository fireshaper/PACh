"""Notifications in the browser itself, and in PACh installed as an app, by Web Push.

A browser that has been asked gives an address at its maker's push service (Google's, Mozilla's,
Apple's, Microsoft's). PACh knocks there, and the browser wakes the page's service worker even when
PACh is closed. The knock carries no words: the service worker then asks this PACh what there is to
show. So nothing a character wrote passes through the push service, and none of the payload
encryption Web Push otherwise needs is needed here.

The push service only takes a knock signed by the key the browser subscribed with (VAPID, RFC 8292):
an ES256 token. Python's standard library has no elliptic-curve signing, and PACh takes on no other
library, so the P-256 arithmetic is here. It signs a short token now and then; speed does not matter.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
import urllib.error
import urllib.request
import zlib
from pathlib import Path
from urllib.parse import urlsplit

# -- P-256 (secp256r1) ----------------------------------------------------
_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
      0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5)


def _add(p, q):
    if p is None:
        return q
    if q is None:
        return p
    (x1, y1), (x2, y2) = p, q
    if x1 == x2:
        if (y1 + y2) % _P == 0:
            return None
        m = (3 * x1 * x1 - 3) * pow(2 * y1, -1, _P) % _P
    else:
        m = (y2 - y1) * pow(x2 - x1, -1, _P) % _P
    x3 = (m * m - x1 - x2) % _P
    return x3, (m * (x1 - x3) - y1) % _P


def _mul(k: int, point=_G):
    out = None
    while k:
        if k & 1:
            out = _add(out, point)
        point = _add(point, point)
        k >>= 1
    return out


def _nonce(key: int, digest: bytes) -> int:
    """The per-signature secret, made from the key and the message (RFC 6979), so that it never
    depends on how good the machine's random numbers are."""
    x, h = key.to_bytes(32, "big"), (int.from_bytes(digest, "big") % _N).to_bytes(32, "big")
    v, k = b"\x01" * 32, b"\x00" * 32
    k = hmac.new(k, v + b"\x00" + x + h, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    k = hmac.new(k, v + b"\x01" + x + h, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    while True:
        v = hmac.new(k, v, hashlib.sha256).digest()
        found = int.from_bytes(v, "big")
        if 1 <= found < _N:
            return found
        k = hmac.new(k, v + b"\x00", hashlib.sha256).digest()
        v = hmac.new(k, v, hashlib.sha256).digest()


def sign(key: int, message: bytes) -> bytes:
    """An ES256 signature of the message: r and s, 32 bytes each."""
    digest = hashlib.sha256(message).digest()
    z = int.from_bytes(digest, "big")
    k = _nonce(key, digest)
    r = _mul(k)[0] % _N
    s = pow(k, -1, _N) * (z + r * key) % _N
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def verify(public: tuple[int, int], message: bytes, signature: bytes) -> bool:
    r, s = int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big")
    if len(signature) != 64 or not (1 <= r < _N and 1 <= s < _N):
        return False
    z, w = int.from_bytes(hashlib.sha256(message).digest(), "big"), pow(s, -1, _N)
    point = _add(_mul(z * w % _N), _mul(r * w % _N, public))
    return point is not None and point[0] % _N == r


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def public_of(key: int) -> str:
    """The public half as browsers want it: the uncompressed point, base64url."""
    x, y = _mul(key)
    return b64(b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big"))


def token(key: int, audience: str, contact: str, now: float, hours: float = 12) -> str:
    """The signed token that tells a push service whose knock this is."""
    head = b64(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    claims = b64(json.dumps({"aud": audience, "exp": int(now + hours * 3600), "sub": contact},
                            separators=(",", ":")).encode())
    return f"{head}.{claims}.{b64(sign(key, f'{head}.{claims}'.encode()))}"


# -- the push services ----------------------------------------------------
# PACh sends a request to whatever address it is given here, so only the push services of the
# browser makers are taken: Chrome and its kin, Firefox, Edge, Safari.
SERVICES = ("fcm.googleapis.com", ".push.services.mozilla.com", ".notify.windows.com", ".push.apple.com")
DEVICES_MOST = 20
QUEUE_MOST = 8


class PushError(Exception):
    """The push service could not be reached, or would not take the knock. `gone`: the browser has
    dropped the subscription, or it was made with another key, and it is no use keeping."""

    def __init__(self, why: str, gone: bool = False):
        super().__init__(why)
        self.gone = gone


def check_endpoint(value) -> str:
    """A browser's push address, if it is one of a known push service. ValueError says what is wrong."""
    if not isinstance(value, str) or not 20 <= len(value) <= 2000:
        raise ValueError("give the browser's push address")
    parts = urlsplit(value)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or parts.username or parts.port not in (None, 443) or not any(
            host == s or (s.startswith(".") and host.endswith(s)) for s in SERVICES):
        raise ValueError("that is not the address of a browser's push service")
    return value


def knock(endpoint: str, key: int, contact: str, now: float, timeout: float = 10) -> None:
    """Wake the browser behind this address. No words go with it."""
    parts = urlsplit(endpoint)
    headers = {"TTL": "86400", "Urgency": "high", "Content-Length": "0",
               "Authorization": f"vapid t={token(key, f'{parts.scheme}://{parts.netloc}', contact, now)}, k={public_of(key)}"}
    request = urllib.request.Request(endpoint, data=b"", headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read()
    except urllib.error.HTTPError as e:
        said = e.read(300).decode("utf-8", "replace").strip()
        e.close()
        gone = e.code in (403, 404, 410) or (e.code == 400 and "VapidPkHashMismatch" in said)
        raise PushError(f"the push service answered {e.code}" + (f": {said[:200]}" if said else ""), gone) from e
    except (OSError, ValueError) as e:
        raise PushError(f"the push service could not be reached ({getattr(e, 'reason', None) or e})") from e


class Pusher:
    """The browsers that asked to be told, and what each has yet to be shown.

    The signing key is kept in a file beside the record, not in it: a backup of the record, restored
    somewhere else, does not carry the key that lets that place knock on these browsers."""

    def __init__(self, store, key_file: Path | None = None, send=knock, log=print, clock=time.time):
        self.store, self.send, self.log, self.clock = store, send, log, clock
        self._lock = threading.Lock()
        self.key = self._key(key_file)
        self.public = public_of(self.key)

    @staticmethod
    def _key(path: Path | None) -> int:
        if path and path.exists():
            try:
                found = int(path.read_text(encoding="ascii").strip(), 16)
                if 1 <= found < _N:
                    return found
            except ValueError:
                pass
        key = secrets.randbelow(_N - 1) + 1
        if path:
            path.write_text(f"{key:064x}\n", encoding="ascii")
            try:
                path.chmod(0o600)
            except OSError:
                pass
        return key

    def _devices(self) -> list[dict]:
        kept = self.store.setting("push") or {}
        return [d for d in kept.get("devices", []) if isinstance(d, dict) and isinstance(d.get("endpoint"), str)]

    def _keep(self, devices: list[dict]) -> None:
        self.store.set_setting("push", {"devices": devices} if devices else None)

    def count(self) -> int:
        return len(self._devices())

    def has(self, endpoint: str) -> bool:
        return any(d["endpoint"] == endpoint for d in self._devices())

    def add(self, endpoint: str, origin: str = "") -> None:
        endpoint = check_endpoint(endpoint)
        with self._lock:
            devices = [d for d in self._devices() if d["endpoint"] != endpoint]
            devices.append({"endpoint": endpoint, "origin": origin, "queue": []})
            self._keep(devices[-DEVICES_MOST:])

    def drop(self, endpoint: str) -> bool:
        with self._lock:
            devices = self._devices()
            left = [d for d in devices if d["endpoint"] != endpoint]
            self._keep(left)
            return len(left) != len(devices)

    def take(self, endpoint: str) -> list[dict]:
        """What this browser has yet to show. Handed over once."""
        with self._lock:
            devices = self._devices()
            mine = next((d for d in devices if d["endpoint"] == endpoint), None)
            if not mine or not mine.get("queue"):
                return []
            notes, mine["queue"] = mine["queue"], []
            self._keep(devices)
            return notes

    def tell(self, notes: list[dict], only: str | None = None, contact: str = "") -> list[str]:
        """Leave these for every browser (or the one named) and knock once on each. Returns what
        went wrong, if anything; a browser that has dropped its subscription is forgotten."""
        if not notes:
            return []
        with self._lock:
            devices = self._devices()
            for d in devices:
                if only is None or d["endpoint"] == only:
                    d["queue"] = ((d.get("queue") or []) + notes)[-QUEUE_MOST:]
            self._keep(devices)
            asked = [d for d in devices if only is None or d["endpoint"] == only]
        wrong, gone = [], []
        for d in asked:
            # The push service is told who to write to about this sender: this PACh's own address.
            who = contact or d.get("origin") or "https://pach.invalid"
            try:
                self.send(d["endpoint"], self.key, who, self.clock())
            except PushError as e:
                wrong.append(str(e))
                if e.gone:
                    gone.append(d["endpoint"])
        for endpoint in gone:
            self.drop(endpoint)
        return wrong


# -- the app's icon ---------------------------------------------------------
_icons: dict[int, bytes] = {}


def icon(size: int) -> bytes:
    """PACh's icon as a PNG: a lit ring with a dot in it, on the page's dark ground. Drawn here so
    that there is no picture file to ship."""
    if size not in _icons:
        ground, lit = (22, 23, 26), (143, 160, 224)
        c, outer, inner, dot = (size - 1) / 2, size * 0.33, size * 0.25, size * 0.11
        rows = bytearray()
        for y in range(size):
            rows.append(0)
            for x in range(size):
                d = ((x - c) ** 2 + (y - c) ** 2) ** 0.5
                # How much of this pixel is lit: inside the ring's band or the dot, soft at the edges.
                a = max(min(1.0, outer - d + 0.5, d - inner + 0.5), min(1.0, dot - d + 0.5), 0.0)
                rows += bytes(round(g + (l - g) * a) for g, l in zip(ground, lit))
        chunk = lambda kind, data: (len(data).to_bytes(4, "big") + kind + data
                                    + zlib.crc32(kind + data).to_bytes(4, "big"))
        _icons[size] = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", size.to_bytes(4, "big") * 2 + b"\x08\x02\x00\x00\x00")
                        + chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + chunk(b"IEND", b""))
    return _icons[size]


MANIFEST = {"name": "PACh", "short_name": "PACh", "start_url": ".", "scope": ".", "display": "standalone",
            "background_color": "#16171a", "theme_color": "#16171a",
            "icons": [{"src": "icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
                      {"src": "icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}]}
