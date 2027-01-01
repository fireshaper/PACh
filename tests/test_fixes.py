"""What a read-through of the whole project turned up, each put right and kept so."""
import http.client
import io
import json
import socket
import tempfile
import threading
import time
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pach import backup, serve, world
from pach.avatars import Avatars
from pach.cards import card_block, fill_macros, match_lore
from pach.everyday import near
from pach.clock import iso
from pach.engine import _denied, _has
from pach.models import ModelError, ModelReply, OpenAICompatBackend, ask_model_server
from pach.notify import notify_from_start
from pach.pictures import A1111, PictureError
from pach.serve import address, make_server, refresh_lore
from pach.store import CharacterConfig
from pach.talk import Talk
from tests.test_engine import Base, act

PNG = b"\x89PNG\r\n\x1a\n"


class TopicTests(Base):
    """What she wants to bring up, when a reply is written again or a day comes round."""

    def setUp(self):
        super().setUp()
        self.cid = self.make(user_name="Flynn")
        self.talk = Talk(self.store, self.engine, lambda *_: None)

    def shown(self):
        asked = [c for c in self.model.calls if c[0] == "chat"][-1][1]
        return asked.split("## On your mind")[1].split("##")[0] if "## On your mind" in asked else ""

    def test_editing_a_message_does_not_put_another_topic_in_front_of_her_each_time(self):
        self.store.add_topic(self.cid, "The heron nest on the old slipway collapsed")
        self.store.add_topic(self.cid, "Ask Flynn about the violin recital")
        for n, said in enumerate(["hello there", "what did you eat", "is it cold"]):
            self.script(f"Plain answer {n} about soup.", purpose="chat")
            self.talk.send(self.cid, said)
        self.assertEqual(self.shown(), "")          # one was offered at the first reply; these rest
        for n in range(4):
            self.script(f"Another take {n} on weather.", purpose="chat")
            self.talk.edit(self.cid, f"is it cold {n}")
            self.assertEqual(self.shown(), "")

    def test_a_topic_raised_in_a_reply_that_was_replaced_is_still_to_be_raised(self):
        self.store.add_topic(self.cid, "The heron nest on the old slipway collapsed")
        self.script("The heron nest on the slipway collapsed!", purpose="chat")
        self.talk.send(self.cid, "hello there")
        self.assertEqual(self.store.open_topics(self.cid), [])
        self.script("Nothing much, soup.", purpose="chat")
        self.talk.again(self.cid)
        self.assertIn("heron nest", self.shown())
        self.assertEqual(len(self.store.open_topics(self.cid)), 1)

    def test_what_belongs_to_the_day_goes_before_what_has_waited_longer(self):
        self.engine.holidays = True
        for text in ("Ask about the violin recital", "The heron nest collapsed", "Ask whether the roof got mended"):
            self.store.add_topic(self.cid, text)
        self.clock.set(datetime(2026, 12, 25, 15, tzinfo=timezone.utc))
        self.script("Plain reply on soup.", purpose="chat")
        self.engine.chat(self.cid, "Hello.")
        self.assertIn("Christmas", self.shown())

    def test_not_having_told_is_not_telling(self):
        char = self.store.get_character(self.cid)
        for said in ("I still haven't told Flynn about the letter from the harbour board.",
                     "I should have told Flynn about the letter from the harbour board."):
            self.store.add_topic(self.cid, "The letter from the harbour board")
            self.engine._mark_told(char, said)
            self.assertEqual(len(self.store.open_topics(self.cid)), 1, said)
            self.store.close_topic(self.cid, self.store.open_topics(self.cid)[0]["id"], "x")
        self.store.add_topic(self.cid, "The letter from the harbour board")
        self.engine._mark_told(char, "I told Flynn about the letter from the harbour board.")
        self.assertEqual(self.store.open_topics(self.cid), [])

    def test_a_few_plain_words_in_common_do_not_count_as_raising_it(self):
        char = self.store.get_character(self.cid)
        self.store.add_topic(self.cid, "Today is Christmas Day. Wish Flynn a good one, or ask how they are spending it, "
                                       "if you have not already.")
        self.engine._mark_raised(char, "It's a good day today, the soup is on.")
        self.assertEqual(len(self.store.open_topics(self.cid)), 1)
        self.engine._mark_raised(char, "Happy Christmas, Flynn!")
        self.assertEqual(self.store.open_topics(self.cid), [])


class ReplyTests(Base):
    def test_a_message_refused_for_the_days_limit_is_kept_and_answered_later(self):
        cid = self.make(user_name="Flynn")
        talk = Talk(self.store, self.engine, lambda *_: None)
        self.script("I am called Wren, and I keep the light.", purpose="chat")
        talk.send(cid, "What is your name?")
        self.store.set_limits(cid, {"daily_tokens_chat": 1})
        try:
            talk.send(cid, "And how old are you?")
        except Exception:
            pass
        self.store.set_limits(cid, {"daily_tokens_chat": None})
        self.script("Fifty, near enough.", purpose="chat")
        talk.again(cid)
        said = " ".join(m["text"] for m in self.store.lines(cid))
        for line in ("What is your name?", "I am called Wren", "And how old are you?", "Fifty, near enough."):
            self.assertIn(line, said)

    def test_what_she_remembers_is_found_however_much_has_been_thought_over_since(self):
        cid = self.make(user_name="Flynn")
        self.store.add_event(cid, "chat", "Flynn: my violin recital is at the chapel", importance=.5, provenance="user")
        for n in range(30):
            for i in range(4):
                self.store.add_event(cid, "chat", f"Flynn: errand {n} {i}", importance=.5, provenance="user")
            self.store.add_event(cid, "reflection", f"thought {n}", importance=.6)
        self.script("I remember.", purpose="chat")
        self.engine.chat(cid, "The violin needs new strings.")
        asked = self.model.calls[-1][1]
        self.assertIn("## Things you remember", asked)
        self.assertIn("my violin recital is at the chapel", asked)

    def test_not_having_got_round_to_something_denies_nobody(self):
        has = _has("Wren lives with her sister Anna. Her father keeps bees.")
        for said in ("I haven't got round to calling my sister yet.", "I didn't get to see my father today.",
                     "I don't have the heart to tell my sister."):
            self.assertEqual(_denied(said, has), [], said)
        self.assertTrue(_denied("I don't have a sister.", has))


class WakeUpTests(Base):
    def pending(self):
        return [r["trigger"] for r in self.store._all("SELECT trigger FROM wakeups WHERE fired_at IS NULL")]

    def test_one_that_failed_is_tried_again(self):
        cid = self.make()
        due = self.clock.now() + timedelta(minutes=5)
        promised = self.store.add_commitment(cid, "ring the bell", due_at=due)
        self.store.add_wakeup(cid, due, "commitment", {"commitment_id": promised})
        real = self.model.complete

        def down(*_):
            raise ModelError("down")
        self.model.complete = down
        self.clock.advance(timedelta(minutes=11))
        self.assertIn("error", [r.outcome for r in self.sched.run_due()])
        self.assertIn("commitment", self.pending())
        self.model.complete = real
        self.sched.simulate(self.clock.now() + timedelta(hours=9))
        self.assertNotIn("commitment", self.pending())

    def test_times_she_gives_are_on_the_clock_she_is_shown(self):
        cid = self.make()
        self.clock.advance(timedelta(hours=11))
        when = (self.clock.now().astimezone() + timedelta(hours=3)).replace(second=0, microsecond=0)
        self.script(act("set_wakeup", at=when.strftime("%Y-%m-%dT%H:%M"), note="meet the ferry"))
        self.engine.tick(cid, "timer")
        due = self.store._one("SELECT due_at FROM wakeups WHERE trigger='timer' AND fired_at IS NULL")["due_at"]
        self.assertEqual(due, iso(when.astimezone(timezone.utc)))
        self.script(act("set_wakeup", in_minutes=1e12))
        self.assertNotEqual(self.engine.tick(cid, "timer").outcome, "error")        # refused, not a crash

    def test_two_who_write_to_the_same_one_are_both_answered(self):
        wren, tam, bo = (self.store.create_character(n, {"description": "k", "world": "W"}) for n in ("Wren", "Tam", "Bo"))
        world.save(self.store, {"key": "w", "name": "W", "bonds": [{"a": a, "b": bo, "text": "Friends."} for a in (wren, tam)]})
        self.script(act("message_character", to="Bo", text="Can you lend me the long ladder tomorrow?"))
        self.engine.tick(wren, "timer")
        self.script(act("sleep"), act("message_character", to="Bo", text="Did the ferry bring any post for us?"))
        self.engine.tick(tam, "timer")
        self.engine.tick(tam, "timer")
        self.assertEqual(self.pending().count("peer"), 2)

    def test_a_meeting_a_message_cut_short_is_held_later(self):
        a, b = (self.store.create_character(n, {"description": "k", "world": "W"}) for n in ("Wren", "Tam"))
        m = self.store.add_meeting(a, b, "the pier")
        self.store.set_meeting(m, status="agreed", agreed_at=iso(self.clock.now()))
        real = self.model.chat

        def interrupted(*args, **kw):
            self.engine._chat_waiting[b] = 1
            return real(*args, **kw)
        self.model.chat = interrupted
        self.engine.tick(a, "meeting", {"meeting": m})
        self.assertEqual(self.store.meeting(m)["status"], "agreed")
        self.assertIn("meeting", self.pending())


class NightFixTests(Base):
    """Nights when the model server is off, and with several of them asleep."""

    DREAM = "The lamp room had a door in it I had never seen, and the sea stood level with the sill."

    def setUp(self):
        super().setUp()
        self.engine.sleep_hours = (0, 7)
        self.engine.night_event_chance, self.engine.dream_chance = 0, 1
        self.engine._ripen = lambda char: None
        self.answers = {}
        self.asked = []

        def complete(purpose, system, user):
            self.asked.append(purpose)
            said = self.answers.get(purpose, '{"action": "sleep", "args": {}, "reason": "x"}')
            if said is None:
                raise ModelError("connection refused")
            return ModelReply(said, 10)
        self.model.complete = complete

    def night(self, day, until=8):
        """From just before midnight to `until`, by the clock of this machine."""
        start = datetime(2026, 1, day, 23, 50).astimezone()
        self.clock.set(start.astimezone(timezone.utc))
        self.sched.run_due()
        self.sched.simulate((start + timedelta(hours=until, minutes=10)).astimezone(timezone.utc))

    def dreams(self, cid):
        return len(self.store.events_of_types(cid, ("dream",), 50))

    def test_everyone_dreams_whatever_their_place_in_the_list(self):
        self.answers["dream"] = self.DREAM
        ids = [self.store.create_character(n, {"description": "k"}, CharacterConfig()) for n in ("Ada", "Bo", "Cy", "Dot")]
        for day in range(2, 8):
            self.night(day)
        self.assertEqual([self.dreams(c) for c in ids], [6] * 4)      # none falls between the last look and morning

    def test_a_dream_the_server_did_not_answer_for_comes_later_that_night(self):
        cid = self.make()
        self.answers["dream"] = None
        self.engine.rng = type("Early", (), {"random": lambda self: .1})()
        self.night(2, until=2)
        self.assertEqual(self.dreams(cid), 0)
        told = [e["text"] for e in self.store.feed(cid) if e["text"].startswith("A dream was due")]
        self.assertEqual(told, ["A dream was due, but the model server did not answer."])
        self.answers["dream"] = self.DREAM
        self.sched.simulate(self.clock.now() + timedelta(hours=3))
        self.assertEqual(self.dreams(cid), 1)

    def test_a_server_that_is_off_all_night_is_asked_three_times(self):
        self.make()
        self.answers["dream"] = None
        self.engine.rng = type("Early", (), {"random": lambda self: .1})()
        self.night(2)
        self.assertEqual(self.asked.count("dream"), 3)

    def test_what_wakes_her_waits_for_the_server_too(self):
        cid = self.make()
        self.engine.dream_chance, self.engine.night_event_chance = 0, 1
        self.answers["decide"] = None
        self.night(2, until=1)
        self.assertIn(cid, self.engine._night_owed)
        self.engine.night_event_chance = 1e-9
        self.answers["decide"] = act("note_event", text="A shutter banged and I went down to latch it.")
        self.sched.simulate(self.clock.now() + timedelta(hours=1, minutes=30))
        self.assertIn("A shutter banged and I went down to latch it.", [e["text"] for e in self.store.feed(cid)])


class CardFixTests(Base):
    def test_an_entry_too_long_does_not_hide_the_rest(self):
        lore = [{"keys": ["reef"], "content": "The reef is long. " * 200, "constant": False},
                {"keys": ["bell"], "content": "The bell is cracked.", "constant": False}]
        said = match_lore({"lore": lore}, "the reef and the bell", 1500)
        self.assertIn("The reef is long.", said)
        self.assertLess(len(said), 1700)
        lore = [{"keys": ["reef"], "content": "r" * 1000, "constant": False}, {"keys": ["reef"], "content": "s" * 1000, "constant": False},
                {"keys": ["bell"], "content": "The bell is cracked.", "constant": False}]
        self.assertIn("The bell is cracked.", match_lore({"lore": lore}, "the reef and the bell", 1500))

    LORE = [{"keys": ["callum", "brother"], "content": "Callum is her younger brother. They do not speak.", "constant": False},
            {"keys": ["tam"], "content": "Tam runs the mail boat and brings her supplies on Thursdays.", "constant": False},
            {"keys": ["bishop"], "content": "Bishop is a grey seal with a scar.", "constant": False},
            {"keys": ["skerry"], "content": "Skerry Light was built in 1874.", "constant": False}]

    def test_an_entry_is_found_by_other_words_for_what_it_is_about(self):
        found = lambda asked, lore=self.LORE: [e["content"].split()[0] for e in near({"lore": lore}, asked, "Wren Rory")]
        self.assertEqual(found("Do you have any siblings?"), ["Callum"])
        self.assertEqual(found("How do you get groceries?"), ["Tam"])
        self.assertEqual(found("any animals out there"), ["Bishop"])
        self.assertEqual(found("What's that scar from?"), ["Bishop"])           # the entry's own words
        for said in ("Good morning, Wren!", "How did you sleep?", "Tell me something nice.", "", "Wren?"):
            self.assertEqual(found(said), [], said)
        self.assertEqual(found("Do you have any siblings?", []), [])

    def test_what_the_author_chose_comes_first_and_the_rest_fills_the_room_left(self):
        card = {"lore": self.LORE}
        close = near(card, "Any siblings? Or animals? How do you get groceries?", "Wren")
        self.assertEqual(len(close), 3)
        said = match_lore(card, "how is skerry?", near=close)
        self.assertTrue(said.startswith("- Skerry Light"))
        self.assertEqual(said.count("\n- "), 2)                                 # two at most are added
        self.assertEqual(match_lore(card, "how is skerry?", 40, near=close), "- Skerry Light was built in 1874.")
        self.assertEqual(match_lore(card, "callum", near=close[:1] + self.LORE[:1]).count("Callum"), 1)

    def test_the_end_of_a_card_too_long_for_a_prompt_can_still_come_up(self):
        long = "She walks the wall each day. " * 230 + "Her sister Isla keeps goats at Dunmore."
        self.assertNotIn("Isla", card_block({"description": long}))
        self.assertIn("Isla", " ".join(e["content"] for e in near({"description": long}, "Do you have siblings?", "Wren")))
        self.assertEqual(near({"description": "Her sister Isla keeps goats."}, "Do you have siblings?", "Wren"), [])

    def test_a_reply_is_given_what_the_newest_message_is_about(self):
        cid = self.store.create_character("Wren", {"name": "Wren", "description": "A keeper.", "lore": self.LORE},
                                          CharacterConfig(user_name="Rory"))
        self.engine.chat(cid, [{"role": "user", "content": "Any animals out there?"}, {"role": "assistant", "content": "One."},
                               {"role": "user", "content": "Do you have any siblings?"}])
        asked = next(c[1] for c in self.model.calls if c[0] == "chat")
        self.assertIn("Callum is her younger brother", asked)
        self.assertNotIn("Bishop is a grey seal", asked)

    def test_names_are_filled_in_however_they_are_spelled(self):
        self.assertEqual(fill_macros("{{Char}} met {{USER}}, {{user}} and <user>.", "Wren", r"Fl\1ynn"),
                         r"Wren met Fl\1ynn, Fl\1ynn and Fl\1ynn.")

    def test_lore_is_not_read_from_a_card_that_is_somebody_elses_now(self):
        cid = self.make()
        path = self.root / "wren.json"
        path.write_text(json.dumps({"name": "Bo", "description": "x"}), "utf-8")
        with self.assertRaises(ValueError):
            refresh_lore(self.store, cid, str(path))

    def test_two_whose_names_come_out_alike_have_addresses_of_their_own(self):
        ids = [self.store.create_character(n, {"name": n}, CharacterConfig()) for n in ("Mary Ann", "Mary-Ann", "さくら", "Bo")]
        self.assertEqual([address(self.store, i, self.store.get_character(i)["name"]) for i in ids],
                         [f"mary-ann~{ids[0]}", f"mary-ann~{ids[1]}", f"-~{ids[2]}", "bo"])


class AvatarFixTests(Base):
    def test_a_drawing_that_finishes_too_late_is_dropped(self):
        class Slow:
            def __init__(self):
                self.go, self.started = threading.Event(), threading.Event()

            def make(self, *_):
                self.started.set()
                self.go.wait(10)
                return PNG + b"drawn", "png"

        for what in ("upload", "remove"):
            cid = self.store.create_character("Ada", {"name": "Ada", "looks": "tall"}, CharacterConfig())
            slow, folder = Slow(), Path(tempfile.mkdtemp())
            avatars = Avatars(self.store, Talk(self.store, self.engine, painter=slow, folder=folder / "pictures"), folder / "avatars")
            avatars.draw(cid, self.clock.now().date(), forced=True)
            self.assertTrue(slow.started.wait(5))
            if what == "upload":
                avatars.upload(cid, PNG + b"MINE")
            else:
                self.store.delete_character(cid)
                avatars.forget(cid)
            slow.go.set()
            for _ in range(200):
                if cid not in avatars.making:
                    break
                time.sleep(.02)
            self.assertNotIn(cid, avatars.making)
            if what == "upload":
                self.assertEqual(avatars.file(cid)[0].read_bytes() if isinstance(avatars.file(cid)[0], Path) else avatars.file(cid)[0], PNG + b"MINE")
                self.assertEqual(avatars.meta(cid)["source"], "upload")
                self.store.delete_character(cid)
            else:
                self.assertFalse(avatars.file(cid))

    def test_they_are_in_the_backup_and_one_that_is_lost_can_be_drawn(self):
        cid = self.store.create_character("Ada", {"name": "Ada", "looks": "tall"}, CharacterConfig())
        folder = self.root / "avatars"
        avatars = Avatars(self.store, Talk(self.store, self.engine, folder=self.root / "pictures"), folder)
        avatars.upload(cid, PNG + b"MINE")
        out = io.BytesIO()
        backup.write_backup(self.store, out, self.clock.now(), avatars=folder)
        self.assertTrue([n for n in zipfile.ZipFile(out).namelist() if n.startswith("avatars/")])
        for path in folder.iterdir():
            path.unlink()
        self.assertNotIn("auto", avatars.meta(cid))


class ServerDownTests(unittest.TestCase):
    """Answers that break off, and servers that refuse for a moment."""

    def test_a_refusal_in_passing_changes_nothing_for_good(self):
        model, tried = OpenAICompatBackend("http://127.0.0.1:1/v1", "m"), []

        def post(*_):
            tried.append(1)
            if len(tried) <= 2:
                raise ModelError("HTTPError: HTTP Error 429: Too Many Requests")
            return ModelReply("ok", 1)
        model._post = post
        with self.assertRaises(ModelError):
            model.chat("s", [{"role": "user", "content": "x"}], late="l")
        self.assertFalse(model._late_first)

    def test_an_answer_cut_off_is_an_error_like_any_other(self):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)

        def cut():
            while True:
                try:
                    conn, _ = server.accept()
                except OSError:
                    return
                time.sleep(.2)
                conn.recv(65536)
                conn.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 5000\r\n\r\n{"a":')
                conn.close()
        threading.Thread(target=cut, daemon=True).start()
        base = f"http://127.0.0.1:{server.getsockname()[1]}"
        with self.assertRaises(ModelError):
            OpenAICompatBackend(base + "/v1", "m").chat("s", [{"role": "user", "content": "x"}])
        with self.assertRaises(PictureError):
            A1111(base).make("a lamp")
        with self.assertRaises(ModelError):
            ask_model_server("http://127.0.0.1:50o1/v1")


class RequestTests(Base):
    def serve(self, **more):
        server = make_server(self.store, self.engine, port=0, **more)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        self.port = server.server_address[1]

    def test_another_website_cannot_act_here(self):
        cid = self.make()
        self.serve()

        def pause(**headers):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            conn.request("POST", f"/api/characters/{cid}/pause", headers={k.replace("_", "-"): v for k, v in headers.items()})
            answer = conn.getresponse()
            answer.read()
            conn.close()
            return answer.status
        self.assertEqual(pause(Sec_Fetch_Site="cross-site"), 403)
        self.assertEqual(pause(Origin="http://elsewhere.test"), 403)
        self.assertEqual(pause(Origin="null"), 403)
        self.assertEqual(self.store.get_character(cid)["status"], "active")
        for headers in ({}, {"Origin": f"http://127.0.0.1:{self.port}"}, {"Sec_Fetch_Site": "same-origin", "Origin": "https://pach.test"},
                        {"Origin": "http://pach.test", "X_Forwarded_Host": "pach.test"}):
            self.assertEqual(pause(**headers), 200, headers)

    def test_a_body_nobody_reads_is_not_taken_for_the_next_request(self):
        self.serve()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        for path in ("/api/nothing-here", "/api/logout", "/api/looked"):
            conn.request("POST", path, body=b"x" * 9000, headers={"Content-Type": "application/json"})
            conn.getresponse().read()
            conn.request("GET", "/api/state")
            answer = conn.getresponse()
            answer.read()
            self.assertEqual(answer.status, 200, path)
        conn.close()


class MorningTests(Base):
    """With what is sent caught before it leaves."""

    def setUp(self):
        super().setUp()
        self.got = []
        self.ada = self.store.create_character("Ada Vane", {"name": "Ada Vane"}, CharacterConfig(user_name="Flynn"))
        self.addCleanup(setattr, serve, "publish", serve.publish)
        serve.publish = lambda *args, **kw: self.got.append((args, kw))

    def notifier(self):
        """A fresh one each time, as after a restart."""
        return serve.Notifier(self.store, notify_from_start("http://ntfy.test", "pach-flynn", "http://pach.test"))

    def test_what_was_read_in_the_night_is_not_announced_and_a_restart_loses_nothing(self):
        from pach.engine import _local
        self.notifier().sweep()
        hour = _local(self.clock.now()).hour
        self.store.set_setting("notify", {"quiet": True, "quiet_from": hour, "quiet_until": (hour + 2) % 24})
        self.store.add_message(self.ada, "out", "initiated", "Are you awake?")
        self.notifier().sweep([{"place": "Arlow", "headline": "Fog on the bar", "solo": False}])
        self.clock.advance(timedelta(minutes=5))
        self.store.mark_seen(self.ada)
        self.clock.advance(timedelta(minutes=5))
        self.store.add_message(self.ada, "out", "initiated", "Never mind, go back to sleep.")
        self.clock.advance(timedelta(hours=2))
        self.assertEqual(self.notifier().sweep(), 2)          # another one: PACh was restarted
        self.assertEqual(sorted(m for m in ("Fog on the bar", "Are you awake?", "Never mind, go back to sleep.") if m in str(self.got)), ["Fog on the bar", "Never mind, go back to sleep."])


if __name__ == "__main__":
    unittest.main()
