"""Notifications in the browser: the signing, the list of browsers, and what each is left to show."""

import json
import threading
import urllib.error
import urllib.request

from pach import push
from pach.notify import notify_from_start
from pach.serve import Notifier, make_server
from tests.test_engine import Base

FCM = "https://fcm.googleapis.com/fcm/send/abcdefghijklmnop"
MOZ = "https://updates.push.services.mozilla.com/wpush/v2/abcdefghijklmnop"


class PushTests(Base):
    def setUp(self):
        super().setUp()
        self.knocks, self.failing = [], {}

        def send(endpoint, key, contact, now):
            self.knocks.append((endpoint, contact))
            if endpoint in self.failing:
                raise self.failing[endpoint]

        self.pusher = push.Pusher(self.store, self.root / "push.key", send=send)

    def test_the_signature_is_the_published_one_and_checks_out(self):
        # RFC 6979, A.2.5: P-256 with SHA-256, the message "sample".
        key = 0xC9AFA9D845BA75166B5C215767B1D6934E50C3DB36E89B127B8A622B120F6721
        made = push.sign(key, b"sample")
        self.assertEqual(made.hex().upper(), "EFD48B2AACB6A8FD1140DD9CD45E81D69D2C877B56AAF991C34D0EA84EAF3716"
                                             "F7CB1C942D657C41D436C7A1B6E29F65F3E900DBB9AFF4064DC4AB2F843ACDA8")
        public = push._mul(key)
        self.assertEqual(f"{public[0]:X}", "60FED4BA255A9D31C961EB74C6356D68C049B8923B61FA6CE669622E60F29FB6")
        self.assertTrue(push.verify(public, b"sample", made))
        self.assertFalse(push.verify(public, b"simple", made))
        head, claims, signed = push.token(key, "https://fcm.googleapis.com", "https://pach.test", 1_000_000).split(".")
        pad = lambda s: s + "=" * (-len(s) % 4)
        import base64
        self.assertEqual(json.loads(base64.urlsafe_b64decode(pad(claims))),
                         {"aud": "https://fcm.googleapis.com", "exp": 1_043_200, "sub": "https://pach.test"})
        self.assertTrue(push.verify(public, f"{head}.{claims}".encode(), base64.urlsafe_b64decode(pad(signed))))
        self.assertEqual(len(base64.urlsafe_b64decode(pad(push.public_of(key)))), 65)

    def test_the_key_is_kept_beside_the_record_and_not_in_it(self):
        again = push.Pusher(self.store, self.root / "push.key")
        self.assertEqual(again.public, self.pusher.public)
        self.assertNotIn(f"{self.pusher.key:064x}", json.dumps(self.store.setting("push") or {}))

    def test_only_a_browser_makers_push_service_is_knocked_on(self):
        for fine in (FCM, MOZ, "https://web.push.apple.com/QOabcdefghijklmnop",
                     "https://wns2-by3p.notify.windows.com/w/?token=abcdefghijklmnop"):
            self.assertEqual(push.check_endpoint(fine), fine)
        for bad in ("http://fcm.googleapis.com/fcm/send/abcdefghijklmnop", "https://192.168.1.200:5001/api/whatever",
                    "https://fcm.googleapis.com.evil.example/fcm/send/abcdefgh", "https://localhost/abcdefghijklmnopqrst",
                    "https://user@fcm.googleapis.com/fcm/send/abcdefghijk", "https://fcm.googleapis.com:8443/fcm/send/abcdefg",
                    "https://evilpush.apple.com/abcdefghijklmnopqrstuvwxyz", None, 4, "short"):
            with self.assertRaises(ValueError, msg=bad):
                push.check_endpoint(bad)

    def test_each_browser_is_left_what_to_show_and_knocked_on_once(self):
        cid = self.make()
        n = Notifier(self.store, notify_from_start(link="https://pach.test"), None, lambda line: None, self.pusher)
        self.assertEqual(n.sweep(), 0)                              # the first pass only marks where things stand
        self.pusher.add(FCM, "https://pach.test")
        self.pusher.add(MOZ)
        self.pusher.add(FCM, "https://pach.test")                   # asked twice: still one
        self.assertEqual(self.pusher.count(), 2)
        self.store.add_message(cid, "out", "chat", "A reply.", read=True)
        self.assertEqual((n.sweep(), self.knocks), (0, []))
        self.store.add_message(cid, "out", "initiated", "The lamp glass cracked in the night.")
        self.store.add_message(cid, "out", "initiated", "Come and see?")
        self.assertEqual(n.sweep(), 2)
        self.assertEqual(sorted(self.knocks), [(FCM, "https://pach.test"), (MOZ, "https://pach.test")])     # one each, not one a message
        shown = self.pusher.take(FCM)
        self.assertEqual([(s["title"], s["body"], s["where"]) for s in shown],
                         [("Wren", "The lamp glass cracked in the night.", "wren/chat"), ("Wren", "Come and see?", "wren/chat")])
        self.assertEqual(self.pusher.take(FCM), [])                 # handed over once
        self.assertEqual(len(self.pusher.take(MOZ)), 2)
        self.assertEqual(n.sweep(), 0)

    def test_a_browser_that_has_dropped_out_is_forgotten(self):
        self.pusher.add(FCM)
        self.pusher.add(MOZ)
        self.failing = {FCM: push.PushError("the push service answered 410", gone=True),
                     MOZ: push.PushError("the push service could not be reached (timed out)")}
        wrong = self.pusher.tell([{"title": "Wren", "body": "Hello.", "where": "wren/chat"}])
        self.assertEqual(len(wrong), 2)
        self.assertEqual((self.pusher.has(FCM), self.pusher.has(MOZ)), (False, True))
        for i in range(30):                                         # what is left to show does not pile up
            self.pusher.tell([{"title": "Wren", "body": str(i), "where": ""}])
        self.assertEqual([s["body"] for s in self.pusher.take(MOZ)], [str(i) for i in range(22, 30)])

    def test_the_page_can_be_installed_and_a_browser_turned_on_and_off(self):
        n = Notifier(self.store, notify_from_start(), None, lambda line: None, self.pusher)
        server = make_server(self.store, self.engine, port=0, password="hunter2hunter2", notifier=n)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def ask(path, body=None, signed=True, kind="application/json"):
            headers = {"Authorization": "Bearer hunter2hunter2"} if signed else {}
            if body is not None:
                headers["Content-Type"] = kind
            request = urllib.request.Request(base + path, headers=headers,
                                             data=None if body is None else json.dumps(body).encode())
            try:
                with urllib.request.urlopen(request, timeout=10) as resp:
                    raw = resp.read()
                    return resp.status, resp.headers["Content-Type"], raw
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, e.headers["Content-Type"], e.read()

        try:
            # What a browser fetches to install the page needs no sign-in.
            status, kind, raw = ask("/manifest.webmanifest", signed=False)
            self.assertEqual((status, kind, json.loads(raw)["display"]), (200, "application/manifest+json", "standalone"))
            status, kind, raw = ask("/sw.js", signed=False)
            self.assertEqual((status, kind.split(";")[0]), (200, "text/javascript"))
            self.assertIn(b"api/push/pending", raw)
            status, kind, raw = ask("/icon-192.png", signed=False)
            self.assertEqual((status, kind, raw[:8], raw[16:24]), (200, "image/png", b"\x89PNG\r\n\x1a\n", (192).to_bytes(4, "big") * 2))
            # Everything else about it does.
            self.assertEqual(ask("/api/push", signed=False)[0], 401)
            self.assertEqual(ask("/api/push/subscribe", {"endpoint": FCM}, signed=False)[0], 401)
            self.assertEqual(json.loads(ask("/api/push")[2]), {"key": self.pusher.public, "devices": 0})
            self.assertEqual(ask("/api/push/subscribe", {"endpoint": "https://192.168.1.200:5001/api"})[0], 400)
            self.assertEqual(ask("/api/push/subscribe", {"endpoint": FCM}, kind="text/plain")[0], 415)
            self.assertEqual(ask("/api/push/test", {"endpoint": FCM})[0], 404)          # not asked yet
            self.assertEqual(json.loads(ask("/api/push/subscribe", {"endpoint": FCM})[2]), {"devices": 1})
            self.assertEqual(json.loads(ask("/api/push/test", {"endpoint": FCM})[2]), {"ok": True})
            self.assertEqual(self.knocks, [(FCM, "https://pach.invalid")])
            notes = json.loads(ask("/api/push/pending", {"endpoint": FCM})[2])["notes"]
            self.assertEqual([s["title"] for s in notes], ["PACh can reach you"])
            self.assertEqual(json.loads(ask("/api/push/pending", {"endpoint": FCM})[2]), {"notes": []})
            self.assertEqual(json.loads(ask("/api/push/unsubscribe", {"endpoint": FCM})[2]), {"devices": 0})
        finally:
            server.shutdown()
            server.server_close()
