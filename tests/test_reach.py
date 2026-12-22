"""Writing to the user first: how often she is prompted to, and when she is not."""
import json
import random
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from pach.clock import iso, parse
from pach.models import ModelError, ModelReply
from pach.serve import make_server
from pach.store import CharacterConfig
from tests.test_engine import Base, act

SLEEP = '{"action": "sleep", "args": {}, "reason": "x"}'


class ReachTests(Base):
    def setUp(self):
        super().setUp()
        self.engine.reach = True
        self.engine.beat_minutes = 30
        self.engine._ripen = lambda char: None
        self.engine.rng = random.Random(7)
        self.clock.set(datetime(2026, 1, 5, 9, 0).astimezone().astimezone(timezone.utc))
        self.n, self.asked, self.answer = 0, [], None
        self.model.complete = self.complete

    def complete(self, purpose, system, user):
        """Left alone she sleeps; asked to write first, she does, with something new each time."""
        if purpose != "decide" or "This wake-up is for that" not in user:
            return ModelReply(SLEEP, 10)
        self.asked.append((self.clock.now(), system, user))
        if self.answer is not None:
            if self.answer == "down":
                raise ModelError("connection refused")
            return ModelReply(self.answer, 10)
        self.n += 1
        words = random.Random(self.n).sample("heron lantern kettle ladder anchor biscuit thunder violin meadow copper "
                                             "saddle whistle orchard blanket marble".split(), 6)
        return ModelReply(act("message_user", text=" ".join(words).capitalize() + "."), 10)

    def user_says(self, cid, text="Morning."):
        self.store.add_event(cid, "chat", f"Flynn: {text}", provenance="user")

    def person(self, name="Wren", **cfg):
        cid = self.store.create_character(name, {"description": "A keeper."}, CharacterConfig(user_name="Flynn", **cfg))
        self.user_says(cid)
        return cid

    def sent(self, cid):
        return [m for m in self.store.outbox(cid) if m["kind"] == "initiated"]

    def days(self, n, cids, answering=True):
        """Days go by; the user answers whatever they were sent, a few hours after."""
        for _ in range(n * 4):
            self.sched.simulate(self.clock.now() + timedelta(hours=6))
            for cid in cids if answering else ():
                self.user_says(cid)

    def test_each_setting_keeps_its_own_pace(self):
        self.engine.sleep_hours = (0, 7)
        cids = {how: self.person(how, reach=how) for how in ("off", "rarely", "sometimes", "often")}
        self.days(12, cids.values())
        got = {how: len(self.sent(cid)) for how, cid in cids.items()}
        self.assertEqual(got["off"], 0)
        self.assertTrue(2 <= got["rarely"] <= 4, got)
        self.assertTrue(7 <= got["sometimes"] <= 13, got)
        self.assertTrue(11 <= got["often"] <= 24, got)
        days = {parse(m["ts"]).astimezone().date() for m in self.sent(cids["often"])}
        self.assertGreaterEqual(len(days), 11)

    def test_not_at_night_nor_in_the_users_quiet_hours(self):
        self.engine.sleep_hours = (0, 7)
        self.engine.hush = lambda hour: hour >= 21 or hour < 9
        cid = self.person(reach="often")
        self.days(7, [cid])
        hours = [parse(m["ts"]).astimezone().hour for m in self.sent(cid)]
        self.assertGreaterEqual(len(hours), 6)
        self.assertTrue(all(9 <= h < 21 for h in hours), hours)

    def test_several_overdue_at_once_do_not_all_write_together(self):
        self.engine.sleep_hours = (0, 7)
        cids = [self.person(f"C{i}") for i in range(5)]
        self.store._exec("UPDATE characters SET created_at=?", (iso(self.clock.now() - timedelta(days=30)),))
        self.sched.simulate(self.clock.now() + timedelta(hours=36))
        times = sorted(parse(self.sent(c)[0]["ts"]) for c in cids)
        self.assertGreater(times[-1] - times[0], timedelta(hours=2))

    def test_an_unanswered_message_is_left_at_that(self):
        cid = self.person(reach="often")
        self.days(6, [cid], answering=False)
        self.assertEqual(len(self.sent(cid)), 1)
        self.user_says(cid, "Sorry, busy week.")
        spoke = self.clock.now()
        self.days(2, [cid], answering=False)
        self.assertEqual(len(self.sent(cid)), 2)
        self.assertGreaterEqual(parse(self.sent(cid)[1]["ts"]) - spoke, timedelta(hours=2))      # not on the heels of it

    def test_not_before_they_have_ever_talked_and_not_over_the_limit(self):
        self.store.create_character("New", {"description": "k"}, CharacterConfig(reach="often"))
        self.person("Capped", reach="often", daily_message_cap=0)
        self.days(4, [], answering=False)
        self.assertEqual(self.asked, [])

    def test_not_while_the_user_is_there(self):
        cid = self.person(reach="often")
        self.engine._move(self.store.get_character(cid), "here")
        self.store.set_setting(f"reach:{cid}", {"how": "often", "after": None, "due": iso(self.clock.now())})
        self.clock.advance(timedelta(hours=5))
        self.assertFalse(self.engine._reach_due(self.store.get_character(cid)))
        self.engine._move(self.store.get_character(cid), "away")
        self.assertTrue(self.engine._reach_due(self.store.get_character(cid)))

    def due(self, cid):
        self.store.set_setting(f"reach:{cid}", {"how": "sometimes", "after": None, "due": iso(self.clock.now())})
        self.clock.advance(timedelta(hours=3))

    def test_she_begins_from_her_list_and_what_she_raises_comes_off_it(self):
        cid = self.person()
        self.store.add_topic(cid, "The heron nest on the old slipway collapsed")
        self.due(cid)
        self.answer = act("message_user", text="Flynn, the heron nest on the slipway collapsed last night.")
        self.engine.tick(cid, "heartbeat")
        self.assertEqual(len(self.asked), 1)            # sent, and that was the end of it
        _, system, user = self.asked[0]
        self.assertIn("You have been meaning to bring this up: The heron nest", user)
        self.assertIn("never yet been the one to write first to Flynn", user)
        self.assertIn("- message_user:", system)
        self.assertNotIn("- note_event:", system)
        self.assertEqual(self.store.open_topics(cid), [])
        self.assertEqual(len(self.sent(cid)), 1)

    def test_with_nothing_on_her_list_it_is_her_day_or_a_dream(self):
        cid = self.person()
        self.store.add_event(cid, "life", "The kettle boiled dry.")
        self.due(cid)
        char = self.store.get_character(cid)
        self.assertIn("have not heard from you: The kettle boiled dry.", self.engine._reach_ask(char))
        self.store.add_event(cid, "dream", "A door stood in the sea.")
        self.assertIn("you dreamt: A door stood in the sea.", self.engine._reach_ask(char))
        self.clock.advance(timedelta(days=3))           # old news
        self.assertIn("what you are doing at this hour", self.engine._reach_ask(char))

    def test_nothing_to_say_is_an_answer_and_she_is_asked_again_hours_later(self):
        cid = self.person()
        self.due(cid)
        self.answer = SLEEP
        self.engine.tick(cid, "heartbeat")
        self.assertEqual((len(self.asked), self.sent(cid)), (1, []))
        wait = parse(self.store.setting(f"reach:{cid}")["due"]) - self.clock.now()
        self.assertTrue(timedelta(hours=3) <= wait <= timedelta(hours=6), wait)
        self.answer = act("note_event", text="I polished the lens.")     # what she would rather do is not on offer
        self.clock.advance(wait)
        self.engine.tick(cid, "heartbeat")
        self.assertEqual(self.store.events_of_types(cid, ("life",), 5), [])
        self.assertIn("this wake-up is for writing to Flynn", self.asked[-1][2])

    def test_a_model_server_that_is_off_does_not_use_it_up(self):
        cid = self.person()
        self.due(cid)
        self.answer = "down"
        self.assertEqual(self.engine.tick(cid, "heartbeat").outcome, "error")
        self.answer = None
        self.clock.advance(timedelta(minutes=40))
        self.engine.tick(cid, "heartbeat")
        self.assertEqual(len(self.sent(cid)), 1)

    def test_a_message_taken_back_still_counts_as_having_written(self):
        cid = self.person()
        self.due(cid)
        self.engine.tick(cid, "heartbeat")
        self.store._exec("UPDATE messages SET kind='removed' WHERE character_id=?", (cid,))
        self.clock.advance(timedelta(hours=4))
        self.assertFalse(self.engine._reach_due(self.store.get_character(cid)))

    def test_the_setting_is_kept_and_refuses_nonsense(self):
        cid = self.person()
        self.assertEqual(self.store.overview(cid)["reach"], "sometimes")
        server = make_server(self.store, self.engine, "127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def post(who, body):
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/api/characters/{who}/reach",
                                         json.dumps(body).encode(), {"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, None
        self.assertEqual(post(cid, {"how": "often"}), (200, {"reach": "often"}))
        self.assertEqual(self.store.get_character(cid)["config"].reach, "often")
        self.assertEqual([post(cid, {"how": "hourly"})[0], post(cid, {"how": ["often"]})[0], post(99, {"how": "off"})[0]],
                         [400, 400, 404])


if __name__ == "__main__":
    unittest.main()
