import base64
import json
import struct
import threading
import time
import urllib.error
import urllib.request
from datetime import timedelta
from pathlib import Path

from pach import __version__, world
from pach.cards import load_card
from pach.clock import iso, parse
from pach.models import ModelReply
from pach.serve import import_cards, make_server
from pach.store import CharacterConfig
from pach.tools import _own_part
from tests.test_engine import Base, act

WREN = Path(__file__).parent / "samples" / "wren.json"


class CardTests(Base):
    def test_v2_json_card(self):
        card = load_card(WREN, user_name="Rory")
        self.assertEqual(card["name"], "Wren")
        self.assertEqual(len(card["lore"]), 5)
        self.assertIn("Rory is a friend", card["scenario"])
        self.assertNotIn("{{", json.dumps(card))

    def test_png_card_prefers_v3_chunk(self):
        def chunk(kind, body):
            return struct.pack(">I", len(body)) + kind + body + b"\x00\x00\x00\x00"

        def text(key, name):
            raw = {"spec": "chara_card_v3", "data": {"name": name, "description": "{{char}} keeps bees."}}
            return chunk(b"tEXt", key + b"\x00" + base64.b64encode(json.dumps(raw).encode()))

        path = self.root / "card.png"
        path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", b"\x00" * 13) + text(b"chara", "Old")
                         + text(b"ccv3", "Ada") + chunk(b"IEND", b""))
        card = load_card(path)
        self.assertEqual((card["name"], card["description"]), ("Ada", "Ada keeps bees."))

    def test_a_png_card_is_read_from_any_kind_of_text_chunk(self):
        import zlib
        chunk = lambda kind, body: struct.pack(">I", len(body)) + kind + body + b"\x00\x00\x00\x00"
        packed = lambda name: base64.b64encode(json.dumps({"data": {"name": name, "description": "Keeps bees."}}).encode())
        png = lambda *chunks: b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", b"\x00" * 13) + b"".join(chunks) + chunk(b"IEND", b"")
        path = self.root / "card.png"
        for name, made in (
                ("Compressed", chunk(b"zTXt", b"chara\x00\x00" + zlib.compress(packed("Compressed")))),
                ("International", chunk(b"iTXt", b"Chara\x00\x00\x00\x00\x00" + packed("International"))),
                ("Both", chunk(b"iTXt", b"ccv3\x00\x01\x00en\x00\x00" + zlib.compress(packed("Both")))),
                # A V3 chunk that will not read does not hide the older one beside it.
                ("Older", chunk(b"tEXt", b"ccv3\x00not base64 at all") + chunk(b"tEXt", b"chara\x00" + packed("Older"))),
                ("Unpadded", chunk(b"tEXt", b"chara\x00" + packed("Unpadded").rstrip(b"=") + b"\n"))):
            path.write_bytes(png(made))
            self.assertEqual(load_card(path)["name"], name)
        path.write_bytes(png(chunk(b"tEXt", b"comment\x00a picture of a cat")))
        with self.assertRaises(ValueError):
            load_card(path)


    def test_refresh_lore_updates_an_existing_character_and_nothing_else(self):
        def card(description, entries):
            path = self.root / "ada.json"
            path.write_text(json.dumps({"spec": "chara_card_v2", "data": {
                "name": "Ada", "description": description, "character_book": {"entries": entries}}}))
            return str(path)

        hive = {"keys": ["hive"], "content": "Ada has four hives."}
        import_cards(self.store, [card("Ada keeps bees.", [hive])], "Rory")
        cid = self.store.find_character("Ada")
        self.store.add_memory(cid, "Rory is allergic to bee stings.", pinned=True)

        edited = card("Ada keeps goats.", [hive, {"keys": ["queen"], "content": "{{user}} named the queen Maud."}])
        import_cards(self.store, [edited], "the user")                      # without the flag: untouched
        self.assertEqual(len(self.store.get_character(cid)["seed_card"]["lore"]), 1)

        import_cards(self.store, [edited], "the user", refresh=True)
        seed = self.store.get_character(cid)["seed_card"]
        self.assertEqual([e["content"] for e in seed["lore"]], ["Ada has four hives.", "Rory named the queen Maud."])
        self.assertEqual(seed["description"], "Ada keeps bees.")
        self.assertEqual([m["text"] for m in self.store.memories(cid)], ["Rory is allergic to bee stings."])
        self.assertEqual(len(self.store.list_characters()), 1)

    def test_the_dashboard_button_refreshes_lore_from_the_file_given_at_start_up(self):
        path = self.root / "ada.json"

        def write(entries):
            path.write_text(json.dumps({"spec": "chara_card_v2", "data": {
                "name": "Ada", "description": "Ada keeps bees.", "character_book": {"entries": entries}}}))

        hive = {"keys": ["hive"], "content": "Ada has four hives."}
        write([hive])
        files = import_cards(self.store, [str(path)], "Rory")
        cid = self.store.find_character("Ada")
        self.assertEqual(files, {cid: str(path)})
        other = self.store.create_character("Bo", {"description": "A cooper."}, CharacterConfig())
        write([hive, {"keys": ["queen"], "content": "{{user}} named the queen Maud."}])
        server = make_server(self.store, None, port=0, card_files=files)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def press(who):
            try:
                with urllib.request.urlopen(urllib.request.Request(
                        f"{base}/api/characters/{who}/refresh-lore", data=b"", method="POST"), timeout=10) as resp:
                    return resp.status, json.load(resp)
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, json.load(e)

        try:
            with urllib.request.urlopen(base + "/api/state") as resp:
                self.assertEqual([c["card_file"] for c in json.load(resp)["characters"]], ["ada.json", None])
            self.assertEqual(press(cid), (200, {"before": 1, "after": 2, "file": "ada.json"}))
            self.assertEqual(press(other)[0], 404)             # no file was given for Bo
            self.assertEqual(press("x")[0], 404)
            path.write_text("not a card")
            status, answer = press(cid)
            self.assertEqual(status, 500)
            self.assertIn("could not read ada.json", answer["error"]["message"])
        finally:
            server.shutdown()
            server.server_close()
        seed = self.store.get_character(cid)["seed_card"]
        self.assertEqual([e["content"] for e in seed["lore"]], ["Ada has four hives.", "Rory named the queen Maud."])
        self.assertEqual(seed["description"], "Ada keeps bees.")


class SameWorldTests(Base):
    """Two characters whose cards name the same world can get in touch, within limits kept in code."""

    HELLO = "The mail boat brought your parcel of clock oil. Shall I send it on with Tam on Thursday?"
    REPLY = "Send it with Tam, and tell him the gear he cut for me runs true at last."

    def setUp(self):
        super().setUp()
        self.ada = self.person("Ada", "Ada keeps the light on Skerry.", "The Arlow coast")
        self.bo = self.person("Bo", "Bo mends clocks in Arlow harbour. He is 60.", "the arlow  coast")
        self.eve = self.person("Eve", "Eve flies cargo between stations.", "The Belt")
        self.bond(self.ada, self.bo)

    def bond(self, *pairs):
        """Have the first know each of the others, and nobody else know anybody."""
        world.save(self.store, {"key": "the arlow coast", "name": "The Arlow coast", "about": "", "places": [],
                                "bonds": [{"a": pairs[0], "b": b, "text": "Old friends."} for b in pairs[1:]]})

    def test_those_with_no_bond_do_not_write_or_meet(self):
        cy = self.person("Cy", "Cy runs the ferry.", "The Arlow coast")
        self.engine.tick(cy, "timer")                                                      # knows nobody: nothing is offered
        self.assertNotIn("message_character", self.model.calls[-1][1])
        self.assertNotIn("meet_character", self.model.calls[-1][1])
        self.assertNotIn("Between you and", self.model.calls[-1][2])
        self.say(self.ada, "Cy", self.HELLO)
        self.assertIn("'to' must be one of: Bo", self.model.calls[-1][2])
        self.assertNotIn("Between you and Cy", self.model.calls[-1][2])
        self.assertIn("'to' must be one of: Bo", self.meet(self.ada, "Cy", "the slip", "Come down to the slip at noon?"))
        # A message meant for Cy does not go to the user instead, and she is not told of a way to send it.
        self.script(act("message_user", text="Cy, the gear you cut for the lamp runs true."))
        self.engine.tick(self.ada, "timer")
        self.assertIn("Nothing sent. You and Cy are not in touch", self.model.calls[-1][2])
        self.assertEqual((self.store.outbox(self.ada), self.between(cy, self.ada)), ([], []))
        # A bond is all it takes, and what was said stays hers to tell when it is gone again.
        self.bond(self.ada, self.bo, cy)
        self.say(self.ada, "Cy", self.HELLO)
        self.assertEqual(self.between(cy, self.ada), ["Ada: " + self.HELLO])
        self.bond(self.ada, self.bo)
        self.clock.advance(timedelta(minutes=11))
        self.assertEqual(self.engine.tick(cy, "peer", {"from": self.ada}).outcome, "idle")
        self.script("Quiet.", purpose="chat")
        self.engine.chat(self.ada, "Any news?")
        self.assertIn("Lately between you and Cy", "\n".join(map(str, next(c for c in reversed(self.model.calls) if c[0] == "chat")[1:])))

    def person(self, name, description, world):
        return self.store.create_character(name, {"name": name, "description": description, "world": world,
                                                  "lore": [{"keys": ["bo"], "content": "Bo taught Ada to oil a clock.",
                                                            "constant": False}]},
                                           CharacterConfig(user_name="Rory"))

    def say(self, who, to, text, trigger="timer", payload=None):
        """Have one try to say this to another. Returns what they were told afterwards."""
        self.script(act("message_character", to=to, text=text))
        self.engine.tick(who, trigger, payload)
        return self.model.calls[-1][2]

    def between(self, a, b):
        return [e["text"] for e in self.store.between(a, b, 20)]

    def due(self, who, minutes):
        return [w["trigger"] for w in self.store.due_wakeups(self.clock.now() + timedelta(minutes=minutes))
                if w["character_id"] == who and w["trigger"] == "peer"]

    def test_only_characters_in_the_same_world_can_reach_each_other(self):
        self.assertEqual([n["name"] for n in self.store.neighbours(self.ada)], ["Bo"])     # however it is spaced
        self.assertEqual(self.store.neighbours(self.eve), [])
        self.assertEqual(self.store.neighbours(self.person("Cy", "Cy.", "")), [])          # no world, no one
        self.engine.tick(self.eve, "timer")
        self.assertNotIn("message_character", self.model.calls[-1][1])                     # not offered to her
        self.say(self.eve, "Bo", self.HELLO)
        self.assertEqual(self.between(self.bo, self.eve), [])
        self.say(self.ada, "Eve", self.HELLO)
        self.assertIn("'to' must be one of: Bo", self.model.calls[-1][2])
        self.engine.peer_cap = 0                                                           # turned off
        self.say(self.ada, "Bo", self.HELLO)
        self.assertEqual(self.between(self.bo, self.ada), [])

    def test_what_is_written_to_another_character_does_not_reach_the_user(self):
        for text in ("Bo, the mail boat brought your parcel of clock oil.",
                     "Hey Bo! Shall I send the clock oil on with Tam on Thursday?",
                     "Good morning, Bo. The lamp glass cracked in the night."):
            self.script(act("message_user", text=text))
            self.engine.tick(self.ada, "timer")
            self.assertIn("that is written to Bo, and this goes to Rory. Nothing sent. To reach Bo, use "
                          "message_character", self.model.calls[-1][2], text)
        self.script(act("message_user", to="Bo", text="The mail boat brought your parcel of clock oil."))
        self.engine.tick(self.ada, "timer")
        self.assertEqual(self.store.outbox(self.ada), [])
        # Told what to use, she uses it, and it goes where it was meant.
        self.script(act("message_user", text="Bo, the gear you cut for the lamp runs true."),
                    act("message_character", to="Bo", text="The gear you cut for the lamp runs true."))
        self.engine.tick(self.ada, "timer")
        self.assertEqual(self.between(self.bo, self.ada), ["Ada: The gear you cut for the lamp runs true."])
        self.assertEqual(self.store.outbox(self.ada), [])
        # Telling the user about Bo is another thing, and so is a message that names them both.
        for text in ("Bo came by with the clock oil today, and stayed for tea.",
                     "Bo, Rory. Bo is the one who mends the clocks; I thought you should know his name."):
            self.script(act("message_user", text=text))
            self.engine.tick(self.ada, "timer")
            self.clock.advance(timedelta(hours=2))
        self.assertEqual(len(self.store.outbox(self.ada)), 2)

    def test_one_says_something_and_the_other_is_woken_to_answer(self):
        self.engine.tick(self.ada, "timer")
        first = self.model.calls[-1]
        self.assertIn("message_character", first[1])
        self.assertIn("## Between you and Bo\nBo lives in the same world as you and can be reached with "
                      "message_character. What anyone would know of them: Bo mends clocks in Arlow harbour.", first[2])
        self.assertIn("You have not been in touch yet.", first[2])
        self.assertIn("Bo taught Ada to oil a clock.", first[2])       # what her own card says of him

        self.say(self.ada, "bo", self.HELLO)
        self.assertEqual(self.between(self.ada, self.bo), ["To Bo: " + self.HELLO])
        self.assertEqual(self.between(self.bo, self.ada), ["Ada: " + self.HELLO])
        self.assertEqual((self.due(self.bo, 9), self.due(self.bo, 11)), ([], ["peer"]))

        # She does not say more until he has answered.
        self.clock.advance(timedelta(minutes=5))
        told = self.say(self.ada, "Bo", "And another thing, the lamp glass wants replacing before winter.")
        self.assertIn("they have not answered yet", told)
        self.assertEqual(len(self.between(self.bo, self.ada)), 1)

        # His wake-up is about answering her, and nothing else.
        self.clock.advance(timedelta(minutes=6))
        self.script(act("note_event", text="Ada wrote to me about the clock oil and I was glad of it."),
                    act("message_character", to="Ada", text=self.REPLY))
        calls = len(self.model.calls)
        self.sched.run_due()
        asked = self.model.calls[calls]
        self.assertNotIn("note_event", asked[1])
        self.assertIn("- (" , asked[2])
        self.assertIn("Ada: " + self.HELLO, asked[2])
        self.assertIn("Ada spoke last and has not had an answer.", asked[2])
        self.assertIn("Ada has been in touch and is waiting to hear back", asked[2])
        self.assertEqual(self.store.events_of_types(self.bo, ("life",), 5), [])
        self.assertEqual(self.between(self.ada, self.bo), ["To Bo: " + self.HELLO, "Bo: " + self.REPLY])
        self.assertEqual(self.due(self.ada, 11), ["peer"])

        # A wake-up for something already answered costs nothing.
        calls = len(self.model.calls)
        self.assertEqual(self.engine.tick(self.bo, "peer", {"from": self.ada}).outcome, "idle")
        self.assertEqual(len(self.model.calls), calls)

    def test_an_answer_does_not_hand_back_a_sentence_of_what_it_answers(self):
        self.say(self.ada, "Bo", "Hey Bo, I'm headed to the library now. I'll see you there at 11am!")
        # Nothing of his own in it: he is told, and can write it again.
        told = self.say(self.bo, "Ada", "Hey Ada! I will see you there at 11am.", "peer", {"from": self.ada})
        self.assertIn("already been said", told)
        self.say(self.bo, "Ada", "I'm all set for our study session at the library. I\u2019ll see you there at 11am!",
                 "peer", {"from": self.ada})
        self.assertEqual(self.between(self.ada, self.bo)[1:], ["Bo: I'm all set for our study session at the library."])

    def test_only_what_says_the_same_is_taken_out(self):
        thread = [{"text": "Bo: I can take the early shift. I'll see you there at 11am! Take care."}]
        left = lambda text: _own_part(text, thread, ("Ada", "Bo"))
        for own in ("I'll see you there at 10am!", "I can't take the early shift.", "You can take the early shift.",
                    "Can I take the early shift?", "Take care.", "Yes, 11am suits me."):
            self.assertEqual(left(own), own)
        self.assertEqual(left("Good. So I can take the early shift, Bo."), "Good.")
        self.assertEqual(left("Hey Bo! I'll see you there at 11am."), "")

    def test_there_is_a_limit_a_day_and_nothing_is_said_twice(self):
        self.engine.peer_cap = 1
        self.say(self.ada, "Bo", self.HELLO)
        self.say(self.bo, "Ada", self.REPLY, "peer", {"from": self.ada})
        told = self.say(self.ada, "Bo", "I will tell him so. He will be unbearable about it for a week.",
                        "peer", {"from": self.bo})
        self.assertIn("enough for one day", told)
        self.assertEqual(len(self.between(self.ada, self.bo)), 2)
        self.clock.advance(timedelta(days=1))
        told = self.say(self.ada, "Bo", "Your parcel of clock oil came on the mail boat. Shall I send it on with "
                                        "Tam on Thursday?")
        self.assertIn("that has already been said between you and Bo", told)
        self.say(self.ada, "Bo", "I will tell him so. He will be unbearable about it for a week.")
        self.assertEqual(len(self.between(self.bo, self.ada)), 3)

    def test_something_they_began_is_answered_and_their_answer_need_not_be(self):
        self.say(self.ada, "Bo", self.HELLO)
        # He goes to sleep on it and is told to answer first.
        self.clock.advance(timedelta(minutes=11))
        self.script(act("sleep"), act("message_character", to="Ada", text=self.REPLY))
        self.sched.run_due()
        self.assertTrue(any("Ada wrote to you and is waiting. Answer them with message_character" in c[2]
                            for c in self.model.calls))
        self.assertEqual(self.between(self.ada, self.bo), ["To Bo: " + self.HELLO, "Bo: " + self.REPLY])
        # She hears his answer, may leave it there, and is not pressed.
        self.clock.advance(timedelta(minutes=11))
        calls = len(self.model.calls)
        self.sched.run_due()
        heard = [c for c in self.model.calls[calls:] if c[0] == "decide" and "What do you, Ada, do next" in c[2]]
        self.assertEqual(len(heard), 1)
        self.assertIn("Bo has answered you", heard[0][2])
        self.assertIn("If it needs no answer, sleep", heard[0][2])
        self.assertEqual(len(self.between(self.ada, self.bo)), 2)

    def test_an_answer_goes_even_when_the_day_is_used_up(self):
        cy = self.person("Cy", "Cy runs the Arlow ferry.", "The Arlow coast")
        self.bond(self.bo, self.ada, cy)
        self.engine.peer_cap = 1
        self.say(self.bo, "Cy", "The ferry clock is ready. Come by for it when the tide lets you.")
        self.assertEqual(len(self.between(cy, self.bo)), 1)
        self.say(self.ada, "Bo", self.HELLO)
        self.say(self.bo, "Ada", self.REPLY, "peer", {"from": self.ada})
        self.assertEqual(self.between(self.ada, self.bo), ["To Bo: " + self.HELLO, "Bo: " + self.REPLY])
        # Anything he starts himself still waits for tomorrow.
        self.clock.advance(timedelta(minutes=30))
        told = self.say(self.bo, "Ada", "One more thing: the lamp glass wants replacing before winter.")
        self.assertIn("enough for one day", told)

    def meet(self, who, to, place="", text="", trigger="timer", payload=None):
        """Have one ask another to meet, or say yes to them. Returns what they were told afterwards."""
        self.script(act("meet_character", to=to, place=place, text=text))
        self.engine.tick(who, trigger, payload)
        return self.model.calls[-1][2]

    def note(self, who, text):
        """Have one try to note this. Returns (whether it was kept, what they were told)."""
        self.script(act("note_event", text=text))
        r = self.engine.tick(who, "timer")
        return r.actions == ["note_event"], self.model.calls[-1][2] if len(self.model.calls) else ""

    def test_a_note_cannot_give_her_a_meeting_the_other_never_agreed_to(self):
        refused = lambda text: self.store.get_tick(self.engine.tick(self.ada, "timer").tick_id)["audit"]
        for text in ("I had fun meeting up with Bo today.", "Bo and I walked the harbour wall this afternoon.",
                     "Bo came by with a tin of oil and stayed for tea.", "I spent the afternoon with Bo at his shop."):
            self.script(act("note_event", text=text))
            said = " ".join(a.get("result", "") for a in refused(text))
            self.assertIn("you and Bo have not met", said, text)
            self.assertIn("ask with meet_character", said)
        self.script(act("note_event", text="Bo told me the mainspring finally held."))
        self.assertIn("have not been in touch lately", " ".join(a.get("result", "") for a in refused("")))
        self.assertEqual(self.store.events_of_types(self.ada, ("life",), 9), [])
        # What she plans or hopes for, what only mentions him, and people outside PACh are hers to write.
        for text in ("I hope to see Bo at the harbour next week.",
                     "I oiled the lamp gears the way Bo taught me years ago.",
                     "I had lunch with Tam from the mail boat on the quay."):
            self.assertTrue(self.note(self.ada, text)[0], text)
            self.clock.advance(timedelta(hours=5))

    def test_once_they_have_written_or_met_a_note_may_say_so(self):
        self.say(self.ada, "Bo", self.HELLO)
        self.assertTrue(self.note(self.bo, "Ada wrote to say the clock oil has come in.")[0])
        self.assertFalse(self.note(self.bo, "Ada and I shared a pot of tea at the shop.")[0])     # written, not met
        mid = self.store.add_meeting(self.ada, self.bo, "the harbour wall")
        self.store.set_meeting(mid, status="held", agreed_at=iso(self.clock.now()), held_at=iso(self.clock.now()))
        self.assertTrue(self.note(self.bo, "Ada and I shared a pot of tea at the shop.")[0])
        self.clock.advance(timedelta(days=3))
        self.assertFalse(self.note(self.bo, "I walked the quay with Ada this morning.")[0])       # that was days ago

    ASK = "Come down to the harbour wall on Thursday? I have the oil for you."

    def test_her_asking_handed_back_is_not_his_answer(self):
        self.meet(self.ada, "Bo", "the harbour wall", self.ASK)
        self.clock.advance(timedelta(minutes=11))
        # He says yes in her words: the yes goes, the words do not.
        self.script(act("meet_character", to="Ada", text="Hey Ada, " + self.ASK))
        self.sched.run_due()
        self.assertEqual(self.store.open_meeting(self.ada, self.bo)["status"], "agreed")
        self.assertEqual(self.between(self.ada, self.bo)[-1], "Bo: Yes. I will see you at the harbour wall.")
        # Nor is an asking sent that only says again what one of them has said.
        cy = self.store.create_character("Cy", {"description": "A ferryman.", "world": self.store.get_character(self.ada)["seed_card"].get("world", "")},
                                         self.store.get_character(self.ada)["config"])
        self.bond(self.ada, self.bo, cy)
        self.say(self.ada, "Cy", "The tide is late today and the ferry with it.")
        self.clock.advance(timedelta(hours=2))
        self.engine.meet_cap = 3
        told = self.meet(cy, "Ada", "the slip", "The tide is late today and the ferry with it.")
        self.assertIn("already been said between you and Ada", told)

    def test_two_agree_to_meet_and_the_meeting_is_played_a_line_each_in_turn(self):
        self.engine.meet_lines = 6
        self.engine.tick(self.ada, "timer")
        self.assertIn("meet_character", self.model.calls[-1][1])
        self.assertIn("asked Bo to meet at the harbour wall", self.meet(self.ada, "Bo", "the harbour wall.", self.ASK))
        self.assertEqual(self.between(self.bo, self.ada), ["Ada: " + self.ASK])
        self.assertEqual(self.store.open_meeting(self.bo, self.ada)["status"], "asked")
        self.clock.advance(timedelta(minutes=5))
        self.assertIn("they have not answered yet", self.meet(self.ada, "Bo", "the quay", "Or the quay?"))

        # His wake-up is about her asking: going is one of the two answers.
        self.clock.advance(timedelta(minutes=6))
        self.script(act("meet_character", to="Ada", text="I will be there."))
        calls = len(self.model.calls)
        self.sched.run_due()
        asked = self.model.calls[calls]
        self.assertIn("meet_character", asked[1])
        self.assertNotIn("note_event", asked[1])
        self.assertIn("Ada has asked you to meet in person at the harbour wall. To go, use meet_character", asked[2])
        self.assertIn('To go, call meet_character with to "Ada"', asked[2])
        self.assertEqual(self.store.open_meeting(self.ada, self.bo)["status"], "agreed")
        self.assertEqual(self.between(self.ada, self.bo)[-1], "Bo: I will be there.")
        self.engine.tick(self.ada, "timer")
        self.assertIn("You and Bo have agreed to meet in person at the harbour wall.", self.model.calls[-1][2])

        # A quarter of an hour on they are together, and each speaks only for themselves.
        said = ["*Ada sets the tin of oil on the wall.* There. It came on the mail boat.",
                "Bo: You carried it all this way. *He turns the tin over.* It is the good kind.",
                "Tam says the gear he cut for you runs true now.",
                "It does. I will show you the clock when it is back together.",
                "I should get back before the lamp wants lighting.",
                "Go on, then. Thank you for the oil, Ada."]
        self.script(*said, purpose="chat")
        self.script("I met Bo at the harbour wall and gave him the oil. He was pleased with it.",
                    "Bo was glad of the oil.", purpose="meetnote")
        self.clock.advance(timedelta(minutes=16))
        calls = len(self.model.calls)
        results = self.sched.run_due()
        self.assertIn(["meeting"], [r.actions for r in results])
        held = self.store.meetings_held(self.bo)[0]
        self.assertEqual([l["who"] for l in held["lines"]], [self.ada, self.bo] * 3)
        self.assertEqual(held["lines"][1]["text"], "You carried it all this way. *He turns the tin over.* It is the good kind.")
        turns = [c for c in self.model.calls[calls:] if c[0] == "chat"]
        self.assertEqual(len(turns), 6)
        self.assertIn("You are Ada. You are with Bo in person, at the harbour wall", turns[0][1])
        self.assertIn("Ada keeps the light on Skerry.", turns[0][1])
        self.assertNotIn("nearly time to part", turns[0][1])
        self.assertIn("You are Bo. You are with Ada in person", turns[1][1])
        # Of the other, each has what anyone would know and what their own card says; not the other's card.
        self.assertIn("## What you know of Bo\nBo mends clocks in Arlow harbour.", turns[0][1])
        self.assertNotIn("He is 60.", turns[0][1])
        self.assertIn("It came on the mail boat.", turns[1][2])
        self.assertIn("nearly time to part", turns[4][1])
        # Each keeps a note of it in their own words; one that is not theirs to say is put plainly.
        mine = self.store.events_of_types(self.ada, ("life",), 1)[-1]
        self.assertEqual(mine["text"], "I met Bo at the harbour wall and gave him the oil. He was pleased with it.")
        self.assertEqual(self.store.events_of_types(self.bo, ("life",), 1)[-1]["text"],
                         "I met Ada at the harbour wall, as we had arranged.")
        self.assertTrue(self.store.spent(self.ada, "auto") and self.store.spent(self.bo, "auto"))
        # The dashboard has what was said, and she can tell the user about it.
        shown = self.store.overview(self.ada)["meetings"][0]
        self.assertEqual((shown["with"], shown["place"], shown["event_id"], len(shown["lines"]), shown["lines"][0]["own"]),
                         ("Bo", "the harbour wall", mine["id"], 6, True))
        self.script("Bo and I met at the harbour wall.", purpose="chat")
        self.engine.chat(self.ada, "Anything new?")
        system = next(c for c in reversed(self.model.calls) if c[0] == "chat")[1]
        self.assertIn("## When you met Bo in person", system)
        self.assertIn("- Bo: Go on, then. Thank you for the oil, Ada.", system)
        self.assertIn("Rory was not there and has not heard about it.", system)
        # Once a day is enough.
        self.assertIn("already met someone today", self.meet(self.bo, "Ada", "the quay", "Again tomorrow?"))

    def test_a_meeting_waits_for_the_user_and_is_let_go_if_it_cannot_be_had(self):
        self.meet(self.ada, "Bo", "the harbour wall", self.ASK)
        self.assertIn("agreed", self.meet(self.bo, "Ada", text="Yes.", trigger="peer", payload={"from": self.ada}))
        waiting = lambda: [w for w in self.store.due_wakeups(self.clock.now() + timedelta(days=2))
                           if w["trigger"] == "meeting"]
        self.assertEqual([w["character_id"] for w in waiting()], [self.ada])
        # The user is talking to him when the time comes: the meeting is put off, not held around them.
        self.clock.advance(timedelta(minutes=16))
        self.script("Good morning, Rory.", purpose="chat")
        self.engine.chat(self.bo, "Good morning, Bo.")
        self.engine.tick(self.ada, "meeting", {"meeting": self.store.open_meeting(self.ada, self.bo)["id"]})
        self.assertEqual((self.store.open_meeting(self.ada, self.bo)["status"], self.store.meetings_held(self.ada)), ("agreed", []))
        self.assertTrue(waiting())
        # Paused, he cannot go at all, and she is told it did not happen.
        self.engine.set_paused(self.bo, True)
        self.engine.tick(self.ada, "meeting", {"meeting": self.store.open_meeting(self.ada, self.bo)["id"]})
        self.assertIsNone(self.store.open_meeting(self.ada, self.bo))
        self.assertIn("The meeting with Bo at the harbour wall did not happen after all.",
                      [e["text"] for e in self.store.events_of_types(self.ada, ("observation",), 5)])

    def test_saying_no_in_words_closes_the_invitation_and_it_can_be_turned_off(self):
        self.meet(self.ada, "Bo", "the harbour wall", self.ASK)
        self.say(self.bo, "Ada", "Not this week, the shop is full of clocks. After the fair.", "peer", {"from": self.ada})
        self.assertIsNone(self.store.open_meeting(self.ada, self.bo))
        self.assertEqual(self.store.meetings_today(self.ada), 0)
        self.engine.meet_cap = 0
        self.engine.tick(self.ada, "timer")
        self.assertNotIn("meet_character", self.model.calls[-1][1])
        self.clock.advance(timedelta(hours=13))
        self.assertIn("nobody you can meet", self.meet(self.ada, "Bo", "the quay", "Then after the fair?"))

    def test_a_paused_character_is_not_reached(self):
        self.engine.set_paused(self.bo, True)
        self.assertIn("Bo cannot be reached at the moment", self.say(self.ada, "Bo", self.HELLO))
        self.assertEqual(self.between(self.bo, self.ada), [])

    def test_she_can_tell_the_user_what_passed_between_them(self):
        self.say(self.ada, "Bo", self.HELLO)
        self.say(self.bo, "Ada", self.REPLY, "peer", {"from": self.ada})
        self.script("Morning, Rory.", purpose="chat")
        self.engine.chat(self.ada, "Good morning, Ada. Any news?")
        system = next(c[1] for c in self.model.calls if "## Who you are" in c[1] and c[0] == "chat")
        self.assertIn("## Lately between you and Bo", system)
        self.assertIn("You: " + self.HELLO, system)
        self.assertIn("Bo: " + self.REPLY, system)
        self.assertIn("Rory was not part of this", system)
        # None of it is taken for something the user said.
        self.assertEqual(len(self.store.events_of_types(self.ada, ("chat",), 9)), 2)

    def test_a_card_names_its_world_and_a_file_without_one_leaves_it_alone(self):
        from pach.cards import normalize
        from pach.serve import reimport_card
        self.assertEqual(normalize({"name": "Ada", "world": " The Arlow coast "})["world"], "The Arlow coast")
        self.assertEqual(normalize({"data": {"name": "Ada", "extensions": {"pach": {"world": "Arlow"}}}})["world"], "Arlow")
        self.assertEqual(normalize({"data": {"name": "Ada"}})["world"], "")
        path = self.root / "ada.json"
        path.write_text(json.dumps({"data": {"name": "Ada", "description": "Ada keeps goats now."}}))
        reimport_card(self.store, self.ada, str(path))
        card = self.store.get_character(self.ada)["seed_card"]
        self.assertEqual((card["description"], card["world"]), ("Ada keeps goats now.", "The Arlow coast"))
        path.write_text(json.dumps({"data": {"name": "Ada", "description": "Ada keeps goats now.", "world": "The Belt"}}))
        reimport_card(self.store, self.ada, str(path))
        self.assertEqual([n["name"] for n in self.store.neighbours(self.ada)], ["Eve"])


class InAWorld:
    """Three characters in one world, one in none, and a server to ask."""

    def setUp(self):
        super().setUp()
        person = lambda name, about, lives: self.store.create_character(
            name, {"name": name, "description": about, "world": lives, "lore": []}, CharacterConfig(user_name="Rory"))
        self.ada = person("Ada", "Ada keeps the light.", "The Arlow coast")
        self.bo = person("Bo", "Bo mends clocks.", "the arlow  coast")
        self.cy = person("Cy", "Cy sells rope.", "The Arlow coast")
        self.eve = person("Eve", "Eve flies cargo.", "")
        self.server = make_server(self.store, self.engine, port=0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def ask(self, path, body=None):
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.load(e)

    def save(self, **more):
        body = {"key": "the arlow coast", "name": "The Arlow coast", "about": "A cold coast. {{user}} rents a room there.",
                "places": [{"name": "The Gull", "about": "A pub with a bad stove."}, {"name": "Skerry", "about": "A rock with a light."}],
                "bonds": [{"a": self.ada, "b": self.bo, "text": "Bo is Ada's older brother."}]}
        return self.ask("/api/worlds/save", {**body, **more})

    def lives(self, cid):
        return self.store.get_character(cid)["seed_card"]["world"]


class WorldPageTests(InAWorld, Base):
    """What the user writes down about a world, and which of its people are told what."""

    def test_a_world_named_on_cards_is_there_to_be_written_about(self):
        _, seen = self.ask("/api/worlds")
        self.assertEqual([(w["name"], w["people"], w["about"]) for w in seen["worlds"]],
                         [("The Arlow coast", [self.ada, self.bo, self.cy], "")])
        status, seen = self.save()
        self.assertEqual((status, seen["saved"]), (200, "the arlow coast"))
        self.assertEqual(seen["worlds"][0]["bonds"], [{"a": self.ada, "b": self.bo, "text": "Bo is Ada's older brother."}])
        self.assertEqual(self.lives(self.bo), "The Arlow coast")          # spelled one way from now on

    def test_everyone_is_told_of_the_world_and_a_bond_only_to_the_two_it_is_between(self):
        self.save()
        for cid, told in ((self.ada, True), (self.bo, True), (self.cy, False)):
            self.script("Quiet enough.", purpose="chat")
            self.engine.chat(cid, "How is the Gull these days?")
            said = next(c for c in reversed(self.model.calls) if c[0] == "chat")
            text = "\n".join(map(str, said[1:]))
            self.assertIn("A cold coast. Rory rents a room there.", text)
            self.assertIn("The Gull; Skerry", text)
            self.assertIn("The Gull: A pub with a bad stove.", text)
            self.assertNotIn("A rock with a light.", text)                 # nobody spoke of it
            self.assertEqual("Bo is Ada's older brother." in text, told)
            self.assertEqual("Bo is Ada's older brother." in self.engine._perceive(self.store.get_character(cid), "timer", {}), told)
        self.assertNotIn("Where you live", self.engine._perceive(self.store.get_character(self.eve), "timer", {}))
        meet = self.engine._meet_system(self.store.get_character(self.ada), self.store.get_character(self.bo), "the Gull", False)
        self.assertIn("You and Bo: Bo is Ada's older brother.", meet)
        self.assertIn("A pub with a bad stove.", meet)

    def test_a_group_knows_the_world(self):
        from pach.group import Groups
        self.save()
        groups = Groups(self.store, self.engine)
        self.assertEqual(groups.worlds()[0]["places"], ["The Gull", "Skerry"])
        gid = groups.create([self.ada, self.cy], place="the Gull")["id"]
        self.script("The stove is out again.", purpose="chat")
        groups.send(gid, "Evening, Ada.")
        self.assertIn("A pub with a bad stove.", next(c for c in reversed(self.model.calls) if c[0] == "chat")[1])

    def test_the_user_can_be_somebody_else_in_a_world(self):
        from pach.group import Groups
        self.script("Evening.", purpose="chat")
        self.engine.chat(self.ada, "I am home.")
        me = {"name": "Dr. Vale", "about": "{{user}} is the new doctor."}
        self.assertEqual(self.save(you=me)[1]["worlds"][0]["you"], me)
        self.save()                                             # a page that knows nothing of it leaves it alone
        name = lambda cid: self.store.get_character(cid)["config"].user_name
        self.assertEqual([name(c) for c in (self.ada, self.bo, self.eve)], ["Dr. Vale", "Dr. Vale", "Rory"])
        self.script("Good evening, doctor.", purpose="chat")
        self.engine.chat(self.ada, "How is the light?")
        said = next(c for c in reversed(self.model.calls) if c[0] == "chat")[1]
        self.assertIn("You are Ada, talking with Dr. Vale.", said)
        self.assertIn("conversation\nTheir name is Dr. Vale. Dr. Vale is the new doctor.", said)
        # What was said and noted under the other name is about the same person, and is shown that way.
        self.store.add_event(self.ada, "life", "Rory's boots are by the door.", None)
        seen = lambda: self.engine._perceive(self.store.get_character(self.ada), "timer", {})
        self.assertIn("## Who Dr. Vale is", seen())
        self.script("Mind the boots.", purpose="chat")
        self.engine.chat(self.ada, [{"role": "user", "content": "Rory here."}, {"role": "assistant", "content": "Come in, Rory."},
                                    {"role": "user", "content": "Is it wet out?"}])
        call = next(c for c in reversed(self.model.calls) if c[0] == "chat")
        self.assertIn("Dr. Vale's boots are by the door.", call[1])
        self.assertIn("Come in, Dr. Vale.", str(call[2]))
        self.assertIn("Rory here.", str(call[2]))                # their own words stay as they wrote them
        # Where somebody else there has that name, it is explained and not swapped.
        self.assertNotIn('is who "Rory" means', seen())
        self.save(folk=[{"id": "f9", "name": "Rory Finn", "about": ""}])
        self.assertIn('Dr. Vale is who "Rory" means', seen())
        self.save(folk=[])
        self.assertNotIn("Vale", self.engine._perceive(self.store.get_character(self.eve), "timer", {}))
        # Changing one of her settings does not write the name down as the one she was added with.
        self.store.set_reach(self.ada, "often")
        self.store.set_switch(self.ada, "notify", False)
        self.store.change_card(self.ada, {"world": ""}, "by hand")
        self.assertEqual((name(self.ada), self.store.get_character(self.ada)["config"].reach), ("Rory", "often"))
        self.store.change_card(self.ada, {"world": "The Arlow coast"}, "by hand")
        # Somebody with a mini card knows it too, with nobody else there to say.
        self.save(folk=[{"id": "f1", "name": "Odran Pike", "about": "Sells rope to {{user}}.", "mini": "Loud."}])
        groups = Groups(self.store, self.engine)
        groups.user = lambda: "Rory"
        gid = groups.create(["f1"])["id"]
        self.script("Rope, doctor?", purpose="chat")
        groups.send(gid, "Evening.")
        said = next(c for c in reversed(self.model.calls) if c[0] == "chat")[1]
        self.assertIn("Dr. Vale is the new doctor.", said)
        self.assertNotIn("Rory", said)
        # It goes with the world's name, and with an empty box.
        self.save(name="Arlow", folk=[])
        self.assertEqual(name(self.bo), "Dr. Vale")
        self.save(key="arlow", name="Arlow", you={"name": "", "about": ""})
        self.assertEqual(name(self.bo), "Rory")
        self.assertNotIn("you", self.store.setting("worlds")["arlow"])
        for bad in ({"name": "Bo"}, {"name": "x" * 61}, {"about": "x" * 601}, "Vale"):
            self.assertEqual(self.save(key="arlow", name="Arlow", you=bad)[0], 400, bad)

    def test_a_card_added_to_a_world_where_the_user_is_somebody_calls_them_that(self):
        folder = Path(self.enterContext(__import__("tempfile").TemporaryDirectory()))
        card = {"spec": "chara_card_v2", "data": {"name": "Fen", "description": "Fen is a friend of {{user}}.",
                                                  "extensions": {"pach": {"world": "the arlow coast"}}}}
        (folder / "fen.json").write_text(json.dumps(card), "utf-8")
        self.save(you={"name": "Dr. Vale", "about": ""})
        server = make_server(self.store, self.engine, port=0, card_folders=[folder])
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        self.base = f"http://127.0.0.1:{server.server_address[1]}"
        self.assertEqual(self.ask("/api/state")[1]["cards"][0]["calls"], "Dr. Vale")
        cid = self.ask("/api/cards/add", {"file": "fen.json", "user_name": "Rory"})[1]["id"]
        char = self.store.get_character(cid)
        self.assertEqual((char["seed_card"]["description"], char["was_called"]), ("Fen is a friend of Dr. Vale.", ""))
        # And a card written on the page is written about them by that name.
        self.script("Gil owes Dr. Vale money.", purpose="card")
        self.assertEqual(self.ask("/api/cards/write", {"name": "Gil", "part": "description", "idea": "", "parts": {},
                                                       "world": "The Arlow coast"})[0], 200)
        self.assertIn("Dr. Vale", str(self.model.calls[-1]))

    def test_people_are_moved_in_and_out(self):
        self.save(join=[self.eve], bonds=[{"a": self.eve, "b": self.cy, "text": "Eve owes Cy money."}], leave=[self.bo])
        self.assertEqual((self.lives(self.eve), self.lives(self.bo)), ("The Arlow coast", ""))
        status, seen = self.save(leave=[self.cy], bonds=[{"a": self.eve, "b": self.cy, "text": "Eve owes Cy money."}])
        self.assertEqual(status, 400)
        self.assertIn("Cy has a bond here", seen["error"]["message"])
        self.assertEqual(self.lives(self.cy), "The Arlow coast")           # none of it was done

    def test_a_new_name_goes_on_every_card(self):
        self.save()
        self.assertEqual(self.save(name="Arlow")[1]["saved"], "arlow")
        self.assertEqual({self.lives(c) for c in (self.ada, self.bo, self.cy)}, {"Arlow"})
        self.assertEqual([w["key"] for w in self.ask("/api/worlds")[1]["worlds"]], ["arlow"])
        self.assertEqual(self.ask("/api/worlds/save", {"name": "ARLOW"})[0], 400)          # there is one already
        self.assertEqual(self.save()[0], 400)                                              # and the old one is gone

    def test_a_bond_rests_while_one_of_them_is_away_and_goes_when_one_is_removed(self):
        from pach import world
        self.save()
        self.store.change_card(self.bo, {"world": "The Belt"}, "by hand")
        self.assertEqual(world.bonds(self.store, self.store.get_character(self.ada)), [])
        self.save(bonds=[])                                                 # the page did not show it
        self.store.change_card(self.bo, {"world": "The Arlow coast"}, "by hand")
        self.assertEqual([t["name"] for t in world.bonds(self.store, self.store.get_character(self.ada))], ["Bo"])
        self.assertEqual(self.ask(f"/api/characters/{self.bo}/remove", {"name": "Bo"})[0], 200)
        self.assertEqual(self.store.setting("worlds")["the arlow coast"]["bonds"], [])

    def test_a_world_is_removed_only_when_nobody_lives_there(self):
        self.save()
        self.assertEqual(self.ask("/api/worlds/remove", {"key": "the arlow coast"})[0], 400)
        self.save(leave=[self.ada, self.bo, self.cy], bonds=[])
        self.assertEqual(self.ask("/api/worlds/remove", {"key": "the arlow coast"})[1]["worlds"], [])
        self.assertEqual(self.ask("/api/worlds/remove", {"key": "the arlow coast"})[0], 404)

    def test_what_will_not_do_is_said_and_nothing_is_kept(self):
        for bad in ({"name": " "}, {"about": "x" * 2001}, {"places": "Skerry"}, {"places": [{"name": "", "about": "A pub."}]},
                    {"places": [{"name": "The Gull"}, {"name": "gull"}]}, {"places": [{"name": f"p{i}"} for i in range(31)]},
                    {"bonds": [{"a": self.ada, "b": self.ada, "text": "Herself."}]}, {"bonds": [{"a": self.ada, "b": 99, "text": "Who?"}]},
                    {"bonds": [{"a": self.ada, "text": "Nobody."}]}, {"join": [99]}, {"join": [True]}, {"key": "nowhere"}):
            self.assertEqual(self.save(**bad)[0], 400, bad)
        self.assertIsNone(self.store.setting("worlds"))

    def test_in_a_full_world_the_ones_last_spoken_to_come_first_and_somebody_new_is_always_there(self):
        more = [self.store.create_character(n, {"name": n, "world": "The Arlow coast"}) for n in ("Di", "Fay", "Gus")]
        known = [self.bo, self.cy, *more]
        self.save(join=[], bonds=[{"a": self.ada, "b": b, "text": "Known for years."} for b in known])
        def near():
            her = self.store.get_character(self.ada)
            return [n["name"] for n in self.engine._near(her, 4, world.in_touch(self.store, her))]
        for cid in (self.bo, self.cy, more[0], more[1]):
            self.store.add_event(self.ada, "peer", "To them: Hello.", meta={"with": cid})
        self.assertEqual(near(), ["Fay", "Di", "Cy", "Gus"])


class CastTests(InAWorld, Base):
    """People with no card, people proposed by the model, and cards written for them."""

    ODRAN = {"id": "f1", "name": "Odran Pike", "about": "Sells rope and talks too much."}
    BOND = {"b": "f1", "text": "Odran owes Ada forty pounds."}

    def setUp(self):
        super().setUp()
        self.server.shutdown()
        self.server.server_close()
        self.uploads = self.root / "live-cards"
        self.server = make_server(self.store, self.engine, port=0, uploads=self.uploads, user_name="Rory")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def folk(self, **more):
        return self.save(**{"folk": [self.ODRAN], "bonds": [{"a": self.ada, **self.BOND}], **more})

    def one(self):
        return self.ask("/api/worlds")[1]["worlds"][0]

    def finished(self):
        for _ in range(200):
            work = self.ask("/api/worlds")[1]["work"]
            if not work["busy"]:
                return work
            time.sleep(0.02)
        self.fail("the work never ended")

    def suggest(self, people, bonds=(), **body):
        self.script(json.dumps({"people": people}), purpose="cast")
        self.script(json.dumps({"bonds": list(bonds)}), purpose="bonds")
        self.assertEqual(self.ask("/api/worlds/cast", {"key": "the arlow coast", "count": 4, "wish": "A publican.", **body})[0], 200)
        return self.finished()

    def write(self, *ids):
        return self.ask("/api/worlds/cards", {"key": "the arlow coast", "ids": list(ids)})

    def parts(self):
        self.script("Odran Pike is 44 and sells rope.", "Loud.", "Odran sold Rory a boat.", "Rory! Come in.",
                    "<START>\nRory: Morning.\nOdran Pike: Is it?", purpose="card")

    def test_somebody_with_no_card_is_known_of_but_cannot_be_reached(self):
        self.folk()
        told = self.engine._perceive(self.store.get_character(self.ada), "timer", {})
        self.assertIn("Others who live there: Odran Pike.", told)
        self.assertIn("You and Odran Pike: Odran owes Ada forty pounds.", told)
        self.assertNotIn("forty pounds", self.engine._perceive(self.store.get_character(self.cy), "timer", {}))
        self.assertIn("talks too much", self.engine._background(self.store.get_character(self.cy), "have you seen odran today?"))
        self.assertNotIn("Odran Pike", [n["name"] for n in self.store.neighbours(self.ada)])

    def test_people_are_proposed_and_nobody_hears_of_them_until_they_are_accepted(self):
        self.save()
        self.suggest([{"name": "Maud Finch", "age": 61, "who": "Runs the Gull. Is selling up."},
                      {"name": "Tim Finch", "age": 9, "who": "Maud's grandson."}, {"name": "Rory", "age": 30, "who": "A lodger."},
                      {"name": "Ada Brown", "age": 30, "who": "Another Ada."}, {"name": "Lew Dunn", "who": "No age."},
                      {"name": "Joss Reed", "age": "35", "who": "New in town, 35, mends engines."}],
                     [{"a": "Maud Finch", "b": "Ada", "text": "Maud taught Ada to swim."}, {"a": "Joss Reed", "b": "Maud Finch", "text": "They do not speak."},
                      {"a": "Ada", "b": "Bo", "text": "Ada and Bo are married."}, {"a": "Maud Finch", "b": "Nobody", "text": "Who?"}])
        ideas = self.one()["ideas"]
        self.assertEqual([(p["name"], p["about"]) for p in ideas["people"]],
                         [("Maud Finch", "Runs the Gull. Is selling up. Aged 61."), ("Joss Reed", "New in town, 35, mends engines.")])
        self.assertEqual([t["text"] for t in ideas["bonds"]],            # nothing new between those who were there before
                         ["Maud taught Ada to swim.", "Joss Reed and Maud Finch: They do not speak."])
        asked = next(c for c in self.model.calls if c[0] == "cast")
        for there in ("A cold coast. Rory rents", "- Ada: Ada keeps the light.", "A publican.", "The Gull (A pub with a bad stove.)"):
            self.assertIn(there, asked[2])
        self.assertNotIn("Maud", self.engine._perceive(self.store.get_character(self.ada), "timer", {}))
        self.save()                                                      # saving something else does not lose them
        self.assertIn("ideas", self.one())
        self.folk(settled=True)
        self.assertNotIn("ideas", self.one())

    def test_proposals_can_be_thrown_away_and_an_empty_answer_is_said(self):
        self.assertEqual(self.suggest([{"name": "Maud Finch", "age": 61, "who": "Runs the Gull."}])["failed"], None)
        self.assertEqual(self.one()["ideas"]["people"][0]["name"], "Maud Finch")       # a world with nothing written of it yet
        self.assertNotIn("ideas", self.ask("/api/worlds/forget-ideas", {"key": "the arlow coast"})[1]["worlds"][0])
        self.assertIn("anybody new", self.suggest([])["failed"])
        for bad in ({"count": 0}, {"count": 9}, {"count": True}):
            self.assertEqual(self.ask("/api/worlds/cast", {"key": "the arlow coast", **bad})[0], 400)
        self.assertEqual(self.ask("/api/worlds/cast", {"key": "nowhere", "count": 2})[0], 404)

    def test_a_card_is_written_and_they_become_a_character_with_their_bonds(self):
        self.folk()
        self.parts()
        self.assertEqual(self.write("f1")[0], 200)
        work = self.finished()
        self.assertEqual((work["failed"], [m["name"] for m in work["made"]]), (None, ["Odran Pike"]))
        cid = work["made"][0]["id"]
        w = self.one()
        self.assertEqual((w["folk"], w["bonds"]), ([], [{"a": self.ada, "b": cid, "text": "Odran owes Ada forty pounds."}]))
        card = self.store.get_character(cid)["seed_card"]
        self.assertEqual((card["world"], card["scenario"]), ("The Arlow coast", "Odran sold Rory a boat."))
        self.assertIn("{{user}}", (self.uploads / "odran-pike.json").read_text("utf-8"))
        self.assertIn("Odran Pike", [n["name"] for n in self.store.neighbours(self.ada)])
        asked = next(c for c in self.model.calls if c[0] == "card")[2]
        for known in ("Sells rope and talks too much.", "- with Ada: Odran owes Ada forty pounds.", "A cold coast."):
            self.assertIn(known, asked)
        # The page was open all the while, and still has him on its list: he is not there twice.
        self.assertEqual(self.folk()[0], 200)
        self.assertEqual((self.one()["folk"], self.one()["bonds"][0]["b"]), ([], cid))

    def test_a_bond_has_scores_told_in_words_and_can_be_with_the_user(self):
        pair = {"a": self.ada, "b": self.bo, "text": "Bo is Ada's older brother"}
        seen = self.save(bonds=[{**pair, "affection": 80, "trust": 20}, {"a": "you", "b": self.ada, "text": "Rory once lost Ada's boat.", "trust": 0},
                                {"a": self.cy, "b": "you", "text": "", "affection": 100}])[1]
        self.assertEqual(seen["worlds"][0]["bonds"][0], {**pair, "affection": 80, "trust": 20})
        self.assertEqual(seen["user"], "Rory")
        told = lambda cid: self.engine._perceive(self.store.get_character(cid), "timer", {})
        ada = told(self.ada)
        self.assertIn("- You and Rory: Rory once lost Ada's boat. Between you there is no trust at all.\n"
                      "- You and Bo: Bo is Ada's older brother. Between you there is real fondness and little trust.", ada)
        self.assertIn("- You and Rory: Between you there is deep affection.", told(self.cy))
        self.assertNotIn("Rory once lost", told(self.bo))
        # What the scores mean for how she behaves comes last, and only of whoever she is with.
        self.script("Evening.", purpose="chat")
        self.engine.chat(self.ada, "Evening.")
        said = "\n".join(map(str, next(c for c in reversed(self.model.calls) if c[0] == "chat")[1:]))
        self.assertIn("You do not trust Rory at all.", said[said.index("## Before you answer"):])
        self.assertNotIn("You are fond of Bo", said)
        ada, bo = self.store.get_character(self.ada), self.store.get_character(self.bo)
        self.assertTrue(self.engine._meet_system(ada, bo, "the Gull", False).endswith(
            "## How you are with Bo\nYou are fond of Bo, and glad to see them. Whatever else you feel, you do not quite trust Bo. "
            "Asked for a favour or a loan, you do not agree: you ask what it is for, or find a reason not to. You keep private things to yourself."))
        gid = self.ask("/api/groups", {"members": [self.ada, self.bo]})[1]["id"]
        self.script("Evening, both.", purpose="chat")
        self.engine.group_say(self.ada, gid)
        said = str(next(c for c in reversed(self.model.calls) if c[0] == "chat")[1])
        for one in ("You do not trust Rory at all.", "You are fond of Bo"):
            self.assertIn(one, said)
        for bad in ({**pair, "trust": 101}, {**pair, "trust": -1}, {**pair, "affection": "80"}, {**pair, "affection": True}, {**pair, "trust": 4.5},
                    {"a": "you", "b": "you", "text": "Alone."}):
            self.assertEqual(self.save(bonds=[bad])[0], 400, bad)
        self.assertIn("two bonds", self.save(bonds=[pair, {"a": self.bo, "b": self.ada, "text": "Again."}])[1]["error"]["message"])
        self.assertEqual(len(self.one()["bonds"]), 3)

    def test_what_was_written_as_ties_is_kept_as_bonds(self):
        self.save()
        kept = self.store.setting("worlds")
        w = kept["the arlow coast"]
        w["ties"], w["ideas"] = w.pop("bonds"), {"people": [], "ties": []}
        self.store.set_setting("worlds", kept)
        self.assertEqual(self.one()["bonds"][0]["text"], "Bo is Ada's older brother.")
        self.assertEqual(self.one()["ideas"], {"people": [], "bonds": []})
        self.assertIn("You and Bo: Bo is Ada's older brother.\n", self.engine._perceive(self.store.get_character(self.ada), "timer", {}))
        status, said = self.save(ties=[])                 # a page opened before the update would lose what it does not know of
        self.assertEqual((status, "Reload the page" in said["error"]["message"]), (400, True))

    def test_a_bond_with_the_user_goes_with_somebody_from_mini_card_to_character(self):
        bond = {"a": "you", "b": "f1", "text": "Odran taught Rory to sail.", "affection": 70, "trust": 90}
        self.folk(bonds=[bond])
        self.script("Looks: Forty.\nManner: Loud.", "Looks: Fifty.\nManner: Loud.", purpose="mini")
        for bonds, stranger in (([bond], False), ([], True)):
            self.folk(bonds=bonds)
            self.ask("/api/worlds/cards", {"key": "the arlow coast", "ids": ["f1"], "mini": True})
            self.finished()
            asked = next(c for c in reversed(self.model.calls) if c[0] == "mini")
            self.assertEqual("does not know much of" in asked[1], stranger)
            self.assertEqual("- with Rory: Odran taught Rory to sail. Between them there is real fondness and complete trust." in asked[2], not stranger)
        self.folk(bonds=[bond])
        self.parts()
        self.write("f1")
        cid = self.finished()["made"][0]["id"]
        self.assertEqual(self.one()["bonds"], [{**bond, "b": cid}])
        self.store.delete_character(cid)

    def test_proposed_bonds_come_with_scores(self):
        self.save()
        self.suggest([{"name": "Maud Finch", "age": 61, "who": "Runs the Gull."}],
                     [{"a": "Maud Finch", "b": "Ada", "text": "Maud taught Ada to swim.", "affection": 140, "trust": 30},
                      {"a": "Maud Finch", "b": "Bo", "text": "Maud barred Bo.", "affection": "low"}])
        self.assertEqual([(b.get("affection"), b.get("trust")) for b in self.one()["ideas"]["bonds"]], [(100, 30), (None, None)])

    MINI = "Looks: Forty, red beard.\nManner: Loud and kind.\nTalks: In sales patter.\nSays: \"Rope?\" \"Always rope.\""

    def seat(self, *members, mini=None):
        """Odran with a mini card, and a group he is in. Returns the group's number."""
        self.folk(folk=[{**self.ODRAN, "mini": mini or self.MINI}])
        status, view = self.ask("/api/groups", {"members": [*members, "f1"], "place": "the Gull"})
        self.assertEqual(status, 200, view)
        return view["id"]

    def said(self, gid, text=None, speak=None):
        path, body = (f"/api/groups/{gid}/speak", {"character": speak}) if speak else (f"/api/groups/{gid}", {"text": text})
        status, view = self.ask(path, body)
        self.assertEqual(status, 200, view)
        for _ in range(200):
            view = self.ask(f"/api/groups/{gid}")[1]
            if not view["writing"]:
                return view
            time.sleep(0.02)

    def test_the_page_is_told_which_world_each_character_lives_in(self):
        self.folk()
        self.store.create_character("Loner", {"name": "Loner"}, CharacterConfig())
        lives = {c["name"]: c["lives"] for c in self.ask("/api/state")[1]["characters"]}
        self.assertEqual(lives["Ada"]["key"], "the arlow coast")
        self.assertEqual(lives["Ada"]["name"], self.one()["name"])
        self.assertIsNone(lives["Loner"])

    def test_a_mini_card_is_written_in_one_go_and_opens_group_chats_to_them(self):
        self.folk()
        worlds = lambda: self.ask("/api/state")[1]["worlds"][0]["members"]
        self.assertNotIn("Odran Pike", [m["name"] for m in worlds()])
        self.assertEqual(self.ask("/api/groups", {"members": [self.ada, "f1"]})[0], 400)          # nothing to speak from yet
        self.script("Here it is:\n\n**Looks:** Forty.\n**Manner:** Loud.", purpose="mini")
        self.assertEqual(self.ask("/api/worlds/cards", {"key": "the arlow coast", "ids": ["f1"], "mini": True})[0], 200)
        self.assertIsNone(self.finished()["failed"])
        self.assertEqual(self.one()["folk"][0]["mini"], "Looks: Forty.\nManner: Loud.")
        self.assertIsNone(self.store.find_character("Odran Pike"))                                 # not a character for that
        self.assertIn({"id": "f1", "name": "Odran Pike", "mini": True}, worlds())
        self.folk()                       # the page was opened before it was written, and does not send it
        self.assertEqual(self.one()["folk"][0]["mini"], "Looks: Forty.\nManner: Loud.")
        self.folk(folk=[{**self.ODRAN, "mini": ""}])
        self.assertNotIn("mini", self.one()["folk"][0])

    def test_somebody_with_a_mini_card_speaks_in_a_group(self):
        gid = self.seat(self.ada)
        self.script("Rope, Rory? I have miles of it.", purpose="chat")
        view = self.said(gid, "Evening, Odran.")
        self.assertEqual([(l["name"], l["speaker"], l["text"]) for l in view["lines"] if l["who"] == "self"],
                         [("Odran Pike", "f1", "Rope, Rory? I have miles of it.")])
        system = next(c for c in reversed(self.model.calls) if c[0] == "chat")[1]
        for told in ("You are Odran Pike.", "Loud and kind.", "Sells rope and talks too much.", "A cold coast. Rory rents", "A pub with a bad stove.",
                     "You and Ada: Odran owes Ada forty pounds.", "Ada keeps the light."):
            self.assertIn(told, system)
        self.assertNotIn("Others who live there: Odran", system)
        self.script("You still owe me forty pounds.", purpose="chat")
        self.said(gid, speak=self.ada)
        system = next(c for c in reversed(self.model.calls) if c[0] == "chat")[1]
        self.assertIn("## What you know of Odran Pike\nSells rope", system)
        self.assertNotIn("Loud and kind.", system)                      # how he is, she finds out by talking to him
        self.engine._group_note(self.ada)
        self.assertEqual([w["character_id"] for w in self.store.due_wakeups(self.clock.now() + timedelta(hours=1)) if w["trigger"] == "group_note"], [self.ada])

    def test_somebody_without_a_card_has_pronouns_too(self):
        self.folk(folk=[{**self.ODRAN, "mini": "Looks: Forty.", "pronouns": "He / Him"}])
        self.assertEqual(self.one()["folk"][0]["pronouns"], "he/him")
        self.folk(folk=[dict(self.ODRAN)])                  # a page that does not send it leaves it
        self.assertEqual(self.one()["folk"][0]["pronouns"], "he/him")
        from pach import world
        self.assertEqual(world.guest(self.store, "f1", "Rory")["seed_card"]["pronouns"], "he/him")
        self.assertIn("- You and Odran Pike (he/him):", "\n".join(world.block(self.store, self.store.get_character(self.ada))))
        self.folk(folk=[{**self.ODRAN, "pronouns": ""}])
        self.assertNotIn("pronouns", self.one()["folk"][0])

    def test_somebody_with_a_mini_card_takes_a_note_but_cannot_keep_it(self):
        gid = self.seat()
        self.script("No children, me.", "My son minds the shop.", purpose="chat")
        self.said(gid, "Family, Odran?")
        self.assertEqual(self.ask(f"/api/groups/{gid}/again", {"note": "Odran has a son", "keep": True})[0], 400)
        self.assertEqual(self.ask(f"/api/groups/{gid}/again", {"note": "Odran has a son"})[0], 200)
        for _ in range(100):
            view = self.ask(f"/api/groups/{gid}")[1]
            if not view["writing"]:
                break
            time.sleep(0.05)
        self.assertEqual(view["lines"][-1]["text"], "My son minds the shop.")
        self.assertIn("Odran has a son", next(c for c in reversed(self.model.calls) if c[0] == "chat")[2])

    def test_you_can_be_alone_with_one_of_them_but_not_with_a_character(self):
        gid = self.seat()
        self.script("Just us, then.", purpose="chat")
        self.assertEqual(self.said(gid, "Quiet tonight.")["lines"][-1]["text"], "Just us, then.")
        self.assertIn("You are in a conversation with Rory at the Gull.", next(c for c in reversed(self.model.calls) if c[0] == "chat")[1])
        for bad in ([self.ada], ["f9"], ["f1", self.eve], [{"id": 1}]):
            self.assertEqual(self.ask("/api/groups", {"members": bad})[0], 400, bad)

    def test_made_a_full_character_they_keep_their_seat_and_remember_it(self):
        gid = self.seat(self.ada)
        self.script("I was born on Skerry, you know.", purpose="chat")
        self.said(gid, "Evening, Odran.")
        self.parts()
        self.write("f1")
        cid = self.finished()["made"][0]["id"]
        asked = next(c for c in self.model.calls if c[0] == "card")[2]
        self.assertIn("Loud and kind.", asked)
        self.assertIn("- I was born on Skerry, you know.", asked)
        view = self.ask(f"/api/groups/{gid}")[1]
        self.assertEqual([m["id"] for m in view["members"]], [self.ada, cid])
        self.assertEqual(view["lines"][-1]["speaker"], cid)
        self.clock.advance(timedelta(minutes=20))
        self.script("I told Rory at the Gull that I was born on Skerry.", purpose="groupnote")
        self.engine._group_note(cid)
        self.assertIn("I told Rory at the Gull that I was born on Skerry.", [e["text"] for e in self.store.events_of_types(cid, ("life",), 5)])

    def test_a_card_added_by_hand_takes_their_seat_as_well(self):
        from pach import world
        gid = self.seat(self.ada)
        cid = self.store.create_character("Odran Pike", {"name": "Odran Pike", "world": "The Arlow coast"})
        world.settle(self.store)
        self.assertEqual(self.store.group(gid)["members"], [self.ada, cid])
        self.assertEqual(self.store.setting("worlds")["the arlow coast"]["folk"], [])

    def test_taken_off_the_list_they_leave_their_groups(self):
        both, alone = self.seat(self.ada, self.bo), self.ask("/api/groups", {"members": ["f1"]})[1]["id"]
        self.save(folk=[], bonds=[])
        self.assertEqual(self.store.group(both)["members"], [self.ada, self.bo])
        self.assertIsNone(self.store.group(alone))

    def test_no_two_worlds_number_somebody_the_same(self):
        self.folk()
        self.assertEqual(self.ask("/api/worlds/save", {"name": "The Belt", "folk": [self.ODRAN]})[0], 400)
        self.assertEqual(self.ask("/api/worlds/save", {"name": "The Belt", "folk": [{**self.ODRAN, "id": "f2"}]})[0], 200)
        self.assertEqual(self.folk(folk=[{**self.ODRAN, "mini": "x" * 1201}])[0], 400)

    def test_a_heading_is_not_part_of_the_card(self):
        from pach.writer import tidy
        self.assertEqual(tidy("# Situation\nRory rents a room.", "scenario", "Odran", "Rory"), "Rory rents a room.")
        self.assertEqual(tidy("Situation: Rory rents a room.", "scenario", "Odran", "Rory"), "Rory rents a room.")

    def test_a_card_added_by_hand_takes_over_from_the_line_about_them(self):
        self.folk()
        cid = self.store.create_character("Odran Pike", {"name": "Odran Pike", "world": "The Arlow coast"})
        self.assertEqual((self.one()["folk"], self.one()["bonds"][0]["b"]), ([], cid))
        told = self.engine._perceive(self.store.get_character(self.ada), "timer", {})
        self.assertNotIn("Others who live there", told)
        self.assertIn("You and Odran Pike: Odran owes Ada", told)

    def test_a_card_that_fails_leaves_them_as_they_were(self):
        self.folk()
        self.script("Odran Pike is 44.", "", purpose="card")
        self.write("f1")
        self.assertIn("wrote nothing", self.finished()["failed"])
        self.assertEqual([f["name"] for f in self.one()["folk"]], ["Odran Pike"])
        self.assertIsNone(self.store.find_character("Odran Pike"))
        self.assertEqual(self.write("f9")[0], 400)
        self.assertEqual(self.write()[0], 400)
        self.store.create_character("Odran Pike", {"name": "Odran Pike", "world": "The Belt"})
        self.assertIn("already a character called", self.write("f1")[1]["error"]["message"])

    def test_one_job_at_a_time_and_it_can_be_stopped(self):
        self.folk()
        asked, go = threading.Event(), threading.Event()
        def slow(purpose, system, user):
            asked.set()
            go.wait(10)
            return ModelReply("Odran Pike is 44.", 5)
        self.model.complete = slow
        self.write("f1")
        self.assertTrue(asked.wait(10))
        self.assertEqual(self.write("f1")[0], 409)
        self.assertTrue(self.ask("/api/worlds/stop", {})[1]["work"]["stopping"])
        go.set()
        work = self.finished()
        self.assertEqual((work["stopped"], work["made"]), (True, []))
        self.assertIsNone(self.store.find_character("Odran Pike"))

    def test_a_list_of_people_that_will_not_do(self):
        for bad in ([{"id": "f1", "name": "", "about": "Who?"}], [self.ODRAN, self.ODRAN], [{**self.ODRAN, "id": 1}],
                    [self.ODRAN, {**self.ODRAN, "id": "f2"}], "Odran"):
            self.assertEqual(self.folk(folk=bad)[0], 400, bad)
        self.assertEqual(self.folk(folk=[])[0], 400)                    # a bond with somebody no longer on it


class RemoveTests(Base):
    """Removing a character for good, from the dashboard."""

    def test_everything_of_theirs_goes_and_nothing_of_anyone_elses(self):
        person = lambda name: self.store.create_character(
            name, {"name": name, "description": f"{name}.", "world": "Arlow", "lore": []}, CharacterConfig(user_name="Rory"))
        ada, bo = person("Ada"), person("Bo")
        for cid in (ada, bo):
            self.store.add_memory(cid, "Rory mends clocks.")
            self.store.add_event(cid, "life", "Trimmed the wick.")
            self.store.add_topic(cid, "The gull", "it was odd")
            self.store.set_mood(cid, "pleased")
        self.script(act("message_character", to="Bo", text="The mail boat is late again, have you seen Tam?"))
        self.engine.tick(ada, "timer")
        self.engine.chat(ada, "Hello Ada.")
        (self.root / "ws" / str(ada)).mkdir(parents=True)
        (self.root / "ws" / str(ada) / "journal.md").write_text("mine")
        server = make_server(self.store, self.engine, port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def press(who, body, kind="application/json"):
            request = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/api/characters/{who}/remove",
                                             data=json.dumps(body).encode(), method="POST", headers={"Content-Type": kind})
            try:
                with urllib.request.urlopen(request, timeout=10) as resp:
                    return resp.status
            except urllib.error.HTTPError as e:
                with e:
                    return e.code

        try:
            self.assertEqual(press(ada, {}), 400)                       # the name has to be given
            self.assertEqual(press(ada, {"name": "Bo"}), 400)
            self.assertEqual(press(ada, {"name": "ada"}), 400)          # exactly
            self.assertEqual(press(ada, {"name": "Ada"}, "text/plain"), 415)
            self.assertEqual(press(999, {"name": "Ada"}), 404)
            self.assertEqual([c["name"] for c in self.store.list_characters()], ["Ada", "Bo"])
            self.assertEqual(press(ada, {"name": "Ada"}), 200)
            self.assertEqual(press(ada, {"name": "Ada"}), 404)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual([c["name"] for c in self.store.list_characters()], ["Bo"])
        left = lambda table: self.store._one(f"SELECT COUNT(*) AS n FROM {table} WHERE character_id=?", (ada,))["n"]
        for table in ("events", "memories", "topics", "moods", "wakeups", "ticks", "messages", "ledger",
                      "identity_versions", "relationships"):
            self.assertEqual(left(table), 0, table)
        self.assertFalse((self.root / "ws" / str(ada)).exists())
        # Bo keeps his own record, but not his side of the exchange: a new character could get Ada's number.
        self.assertEqual([m["text"] for m in self.store.memories(bo)], ["Rory mends clocks."])
        self.assertEqual([e["text"] for e in self.store.events_of_types(bo, ("life",), 5)], ["Trimmed the wick."])
        self.assertEqual(self.store.events_of_types(bo, ("peer",), 5), [])
        self.assertEqual(self.store.neighbours(bo), [])
        # A wake-up of hers that was already queued does nothing, and she can be imported afresh.
        self.assertEqual(self.engine.tick(ada, "timer").outcome, "idle")
        again = person("Ada")
        self.assertEqual(self.store.memories(again), [])
        self.assertEqual(self.store.between(bo, again), [])


class AddCardTests(Base):
    """Adding a character from the dashboard: from a file in the cards folder, or one sent from the browser."""

    def setUp(self):
        super().setUp()
        self.folder, self.uploads = self.root / "cards", self.root / "live-cards"
        self.folder.mkdir()
        self.write("ada.json", "Ada", "{{char}} keeps bees. {{user}} is a neighbour.")
        self.write("bo.json", "Bo", "Bo mends clocks.")
        (self.folder / "broken.json").write_text('{"data": {"name": "Cy" "description": "no comma"}}')
        (self.folder / "notes.txt").write_text("not a card")
        self.store.create_character("Bo", {"name": "Bo", "description": "Bo mends clocks."})
        self.files = {}
        self.server = make_server(self.store, self.engine, port=0, card_files=self.files,
                                  card_folders=[self.folder], uploads=self.uploads, user_name="Rory")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def card(self, name, description):
        return json.dumps({"spec": "chara_card_v2", "data": {"name": name, "description": description}}).encode()

    def write(self, file, name, description):
        (self.folder / file).write_bytes(self.card(name, description))

    def post(self, path, body, kind="application/json"):
        request = urllib.request.Request(self.base + path, data=body, method="POST", headers={"Content-Type": kind})
        try:
            with urllib.request.urlopen(request, timeout=10) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.load(e)

    def state(self):
        with urllib.request.urlopen(self.base + "/api/state") as resp:
            return json.load(resp)

    def test_teo_is_there_to_give_the_tour(self):
        # The page knows him by his file, name and world: with one of them changed, the tour is never offered.
        root = Path(__file__).parent.parent
        page = (root / "pach" / "dashboard.html").read_text("utf-8")
        card = load_card(str(root / "cards" / "teo.json"), "Flynn")
        self.assertIn(f"const GUIDE = {{ file: 'teo.json', name: '{card['name']}', world: '{card['world'].lower()}' }}", page)

    def test_teos_picture_is_shown_and_becomes_his(self):
        from unittest import mock
        from types import SimpleNamespace
        picture = self.root / "teo.png"
        given = []
        avatars = SimpleNamespace(from_card=lambda cid, path: given.append(Path(path).name), view=lambda cid, file: None,
                                  folder=self.root / "avatars")
        self.write("teo.json", "Teo", "Somebody else.")
        with mock.patch("pach.serve.GUIDE_PICTURE", picture):
            self.assertIsNone(self.state()["guide_picture"])                      # PACh works without one
            with self.assertRaises(urllib.error.HTTPError) as none:
                urllib.request.urlopen(self.base + "/api/guide-picture")
            none.exception.close()
            self.assertEqual(none.exception.code, 404)
            picture.write_bytes(b"\x89PNG\r\n\x1a\nteo")
            self.assertRegex(self.state()["guide_picture"], r"^[0-9a-f]{12}$")
            with urllib.request.urlopen(self.base + "/api/guide-picture") as resp:
                self.assertEqual((resp.read(), resp.headers["Content-Type"]), (picture.read_bytes(), "image/png"))
            server = make_server(self.store, self.engine, port=0, card_files={}, card_folders=[self.folder],
                                 uploads=self.uploads, avatars=avatars)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            mine, self.base = self.base, f"http://127.0.0.1:{server.server_address[1]}"
            try:
                add = lambda: self.post("/api/cards/add", json.dumps({"file": "teo.json"}).encode())
                status, other = add()
                self.assertEqual((status, given), (200, ["teo.json"]))            # another Teo does not get his face
                self.store.delete_character(other["id"])
                shipped = Path(__file__).parent.parent / "cards" / "teo.json"
                (self.folder / "teo.json").write_bytes(shipped.read_bytes())
                self.assertEqual((add()[0], given), (200, ["teo.json", "teo.png"]))
            finally:
                server.shutdown()
                server.server_close()
                self.base = mine

    def test_the_page_is_told_the_version(self):
        self.assertRegex(__version__, r"^\d+\.\d+\.\d+(-dev)?$")
        self.assertEqual(self.state()["version"], __version__)

    def test_card_files_wait_until_added(self):
        state = self.state()
        self.assertEqual([c["name"] for c in state["characters"]], ["Bo"])            # nothing imports itself
        waiting = {c["file"]: c for c in state["cards"]}
        self.assertEqual(sorted(waiting), ["ada.json", "broken.json"])                # Bo has his character already
        self.assertEqual((waiting["ada.json"]["name"], waiting["ada.json"]["lore"]), ("Ada", 0))
        self.assertIn("JSONDecodeError", waiting["broken.json"]["error"])
        self.assertNotIn("path", waiting["ada.json"])
        self.assertEqual(state["characters"][0]["card_file"], "bo.json")              # and the file became his

        add = lambda body, kind="application/json": self.post("/api/cards/add", json.dumps(body).encode(), kind)
        self.assertEqual(add({"file": "broken.json"})[0], 400)
        self.assertEqual(add({"file": "bo.json"})[0], 404)                            # already someone
        self.assertEqual(add({"file": "../pach.db"})[0], 404)                         # only files that are waiting
        self.assertEqual(add({"file": "notes.txt"})[0], 404)
        self.assertEqual(add({"file": "ada.json"}, "text/plain")[0], 415)
        status, answer = add({"file": "ada.json", "user_name": "  Flynn  "})
        self.assertEqual((status, answer["name"]), (200, "Ada"))
        ada = self.store.get_character(answer["id"])
        self.assertEqual(ada["seed_card"]["description"], "Ada keeps bees. Flynn is a neighbour.")
        self.assertEqual(ada["config"].user_name, "Flynn")
        self.assertEqual(add({"file": "ada.json"})[0], 404)                           # not twice
        self.assertEqual([c["file"] for c in self.state()["cards"]], ["broken.json"])
        self.assertEqual(self.files[answer["id"]], str(self.folder / "ada.json"))
        self.assertTrue(self.store.due_wakeups(self.clock.now()))                     # and she is due a first wake-up

    def test_a_card_sent_from_the_browser_is_kept_and_then_added(self):
        upload = lambda body, kind="application/json": self.post("/api/cards/upload", body, kind)
        self.assertEqual(upload(b"hello")[0], 400)
        self.assertEqual(upload(self.card("Dee", "Dee."), "text/plain")[0], 415)
        self.assertEqual(upload(b"x" * 8_000_001)[0], 413)
        self.assertEqual(list(self.uploads.iterdir()) if self.uploads.exists() else [], [])
        status, answer = upload(self.card("Dee O'Hara / ../x", "Dee sails. {{user}} crews for her."))
        self.assertEqual((status, answer), (200, {"file": "dee-o-hara-x.json", "name": "Dee O'Hara / ../x", "exists": False}))
        self.assertEqual([p.name for p in self.uploads.iterdir()], ["dee-o-hara-x.json"])     # named here, kept inside
        self.assertEqual(len(self.store.list_characters()), 1)                                # saved, not yet added
        self.assertIn("dee-o-hara-x.json", [c["file"] for c in self.state()["cards"]])
        status, answer = self.post("/api/cards/add", json.dumps({"file": "dee-o-hara-x.json"}).encode())
        self.assertEqual(status, 200)
        self.assertEqual(self.store.get_character(answer["id"])["seed_card"]["description"], "Dee sails. Rory crews for her.")
        # A newer card for someone already here becomes their file, to read again when the user chooses.
        status, answer = upload(self.card("Bo", "Bo mends clocks and is 60."))
        self.assertEqual((status, answer["exists"]), (200, True))
        bo = self.store.find_character("Bo")
        self.assertEqual(self.store.get_character(bo)["seed_card"]["description"], "Bo mends clocks.")
        self.assertEqual(self.post(f"/api/characters/{bo}/reimport", b"")[1]["changed"], ["description"])
        self.assertEqual(self.store.get_character(bo)["seed_card"]["description"], "Bo mends clocks and is 60.")

    def test_a_card_sent_from_the_browser_can_be_removed_until_somebody_is_made_from_it(self):
        remove = lambda body, kind="application/json": self.post("/api/cards/remove", json.dumps(body).encode(), kind)
        for name in ("Dee", "Eve"):
            self.assertEqual(self.post("/api/cards/upload", self.card(name, "Sails."))[0], 200)
        self.assertEqual({c["file"]: c["sent"] for c in self.state()["cards"]},
                         {"dee.json": True, "eve.json": True, "ada.json": False, "broken.json": False})
        self.assertEqual(remove({"file": "dee.json"}, "text/plain")[0], 415)
        self.assertEqual(remove({"file": "../pach.db"})[0], 404)
        self.assertEqual(remove({})[0], 404)
        status, answer = remove({"file": "ada.json"})               # the user's own file, in the cards folder
        self.assertEqual(status, 400)
        self.assertIn("delete it there", answer["error"]["message"])
        self.assertTrue((self.folder / "ada.json").exists())
        self.assertEqual(remove({"file": "dee.json"}), (200, {"removed": "dee.json"}))
        self.assertEqual([p.name for p in self.uploads.iterdir()], ["eve.json"])
        self.assertEqual(remove({"file": "dee.json"})[0], 404)
        self.assertEqual(self.post("/api/cards/add", json.dumps({"file": "eve.json"}).encode())[0], 200)
        self.assertEqual(remove({"file": "eve.json"})[0], 404)      # somebody's card now
        self.assertTrue((self.uploads / "eve.json").exists())

    def people(self):
        with urllib.request.urlopen(self.base + "/api/people") as resp:
            return json.load(resp)["people"]

    def look(self, cid, *found):
        self.script(json.dumps({"people": [{"name": n, "who": w, "kind": b} for n, w, b in found]}), purpose="people")
        return self.post("/api/people/find", json.dumps({"id": cid}).encode())

    def test_people_the_characters_mention_are_suggested_as_new_cards(self):
        bo = self.store.find_character("Bo")
        self.store.change_card(bo, {"world": "Skerry"}, "test")
        lore = [{"keys": ["dale"], "constant": False, "content":
                 "Dale Voss, 63, runs the boatyard. He is stubborn. Bo has not told him about the letter. After the storm he took Bo in."}]
        eve = self.store.create_character("Eve", {"name": "Eve", "description": "Eve sails. Her rival is Dale. Tam is his boy.", "world": "Skerry",
                                                  "lore": lore}, CharacterConfig(user_name="Rory"))
        self.store.add_memory(eve, "Rory's older sister Hannah is getting married.")
        secret = self.store.add_memory(eve, "Eve owes money to Lyle Pruitt.")
        self.store.add_memory(bo, "Dale lent Bo a lathe.")
        self.assertEqual(self.people(), [])
        self.script(json.dumps({"people": [{"name": "Dale Voss", "kind": "adult", "who": "Runs the boatyard."}]}), purpose="people")
        status, answer = self.look(eve, ("Lyle Pruitt", "A lender.", "adult"),
                                   ("Hannah", "A sister.", "adult"),        # the model got this wrong: she is real
                                   ("Tam", "Dale's son, aged four.", "child"), ("Omar", "Nobody said this.", "adult"), ("Bo", "Has a card.", "adult"),
                                   ("Ada", "Has a card waiting.", "adult"), ("Rory", "The user.", "adult"), ("Eve", "Herself.", "adult"))
        self.assertEqual(status, 200)
        (card, rest) = [c[2] for c in self.model.calls if c[0] == "people"][-2:]     # read apart: see find
        self.assertIn("Dale Voss, 63", card)
        self.assertNotIn("Lyle", card)
        self.assertIn("Rory's older sister", rest)
        self.assertIn("Listed already, leave out", rest)
        self.assertEqual([p["name"] for p in answer["people"]], ["Dale Voss", "Lyle Pruitt"])
        # Somebody two characters of one world speak of is one person.
        self.assertTrue(answer["people"][1]["heard"])
        dale, lyle = self.look(bo, ("Dale", "A friend.", "adult"))[1]["people"]
        self.assertEqual((dale["name"], [b["name"] for b in dale["by"]], dale["world"], dale["private"]),
                         ("Dale Voss", ["Bo", "Eve"], "Skerry", False))
        # The card is started from the card and lorebook, less what he has not been told. Memories stay out of it.
        self.assertIn("After the storm he took Bo in.", dale["idea"])
        self.assertNotIn("letter", dale["idea"])
        self.assertNotIn("lathe", dale["idea"])
        self.assertTrue(lyle["private"])
        self.assertNotIn("A lender", lyle["idea"])
        self.assertNotIn("owes", lyle["idea"])
        self.assertIn("owes", lyle["lines"][0]["text"])
        # Nor does who somebody is, where that was read in a memory, even if a card names them in passing.
        self.store.change_card(eve, {"personality": "Wary of Lyle."}, "test")
        lyle = next(p for p in self.people() if p["name"] == "Lyle Pruitt")
        self.assertFalse(lyle["private"])
        self.assertNotIn("A lender", lyle["idea"])
        self.assertIn("Wary of Lyle", lyle["idea"])
        self.store.change_card(eve, {"personality": ""}, "test")
        # A memory that is gone is not quoted, and one the user turned down is not brought up again.
        self.store.close_memory(eve, secret, "forgotten")
        self.assertEqual([p["name"] for p in self.people()], ["Dale Voss"])
        dismiss = lambda **body: self.post("/api/people/dismiss", json.dumps(body).encode())
        self.assertEqual(dismiss(name="Dale Voss", by=[99])[0], 400)
        self.assertEqual(dismiss(name="Dale Voss", by=[bo, eve])[1]["people"], [])
        self.assertEqual(self.look(eve, ("Dale Voss", "Runs the boatyard.", "adult"))[1]["people"], [])
        self.assertEqual(self.post("/api/people/find", b'{"id": 99}')[0], 404)
        self.script("I would rather not.", "Nor again.", purpose="people")
        self.assertEqual(self.post("/api/people/find", json.dumps({"id": eve}).encode())[0], 502)

    def test_a_list_of_people_is_read_with_care(self):
        eve = self.store.create_character("Eve", {"name": "Eve", "description": "Evelyn Marsh sails with Dale and Tam for Halvern.", "lore": []})
        self.look(eve, ("Evelyn Marsh", "A sailor.", "adult"), ("Halvern", "Eve's employer, the freight company", "adult"),
                  ("Tam", "Runs the company", "adult"))
        self.assertEqual([p["name"] for p in self.people()], ["Tam"])
        # One that ran out of room part-way keeps everybody written out before it did.
        self.script('{"people": [{"name": "Dale", "kind": "adult", "who": "Mate."}, {"name": "Tam", "who": "Co', purpose="people")
        self.assertEqual(self.post("/api/people/find", json.dumps({"id": eve}).encode())[0], 200)
        self.assertEqual([p["name"] for p in self.people()], ["Dale"])

    def test_nothing_is_kept_of_who_a_removed_character_mentioned(self):
        eve = self.store.create_character("Eve", {"name": "Eve", "description": "Eve sails with Dale and Tam.", "lore": []})
        self.look(eve, ("Dale", "", "adult"), ("Tam", "", "adult"))
        self.post("/api/people/dismiss", json.dumps({"name": "Tam", "by": [eve]}).encode())
        self.assertEqual([p["name"] for p in self.people()], ["Dale"])
        self.assertEqual(self.post(f"/api/characters/{eve}/remove", json.dumps({"name": "Eve"}).encode())[0], 200)
        self.assertEqual(self.store.setting("people"), {"found": {}, "gone": []})

    def test_a_card_begun_from_a_mention_is_of_the_same_world(self):
        body = {"name": "Dale", "part": "file", "parts": {"description": "Dale builds boats."}, "world": "Skerry"}
        card = self.post("/api/cards/write", json.dumps(body).encode())[1]["card"]
        self.assertEqual(self.post("/api/cards/upload", json.dumps(card).encode())[0], 200)
        status, answer = self.post("/api/cards/add", json.dumps({"file": "dale.json"}).encode())
        self.assertEqual(self.store.get_character(answer["id"])["seed_card"]["world"], "Skerry")

    def test_the_model_writes_a_card_a_part_at_a_time_and_it_is_added_like_any_other(self):
        write = lambda **body: self.post("/api/cards/write", json.dumps(body).encode())
        self.assertEqual(write(name="", part="description")[0], 400)
        self.assertEqual(write(name="Dee", part="lore")[0], 400)
        self.assertEqual(write(name="Dee", part="description")[0], 502)        # the model wrote nothing
        self.script("**Description:** Dee is 54 and keeps the light on Skerry. Rory is an old friend.", purpose="card")
        status, answer = write(name="Dee", idea="a lighthouse keeper, dry, kind", part="description")
        self.assertEqual((status, answer["text"]), (200, "Dee is 54 and keeps the light on Skerry. Rory is an old friend."))
        system, said = self.model.calls[-1][1:]
        self.assertIn("The character is Dee", system)
        self.assertIn("a lighthouse keeper, dry, kind", said)
        self.assertNotIn("Already written", said)
        parts = {"description": answer["text"]}
        # The next part is written from the one before it, as the user left it.
        self.script("<START>\nRory: Busy?\nDee: Always. Sit down.\nHope that helps!\n<START>\nRory: And the boat?\nDee: Still afloat.",
                    purpose="card")
        status, answer = write(name="Dee", part="mes_example", parts=parts)
        self.assertEqual(answer["text"], "<START>\nRory: Busy?\nDee: Always. Sit down.\n<START>\nRory: And the boat?\nDee: Still afloat.")
        self.assertIn("# Already written\n## Description\nDee is 54", self.model.calls[-1][2])
        parts["mes_example"] = answer["text"]
        self.script('Dee: "You took your time."\nRory: Sorry!', purpose="card")
        self.assertEqual(write(name="Dee", part="first_mes", parts=parts)[1]["text"], "You took your time.")
        self.script("Looks: woman, mid fifties,\ngrey cropped hair, oilskin jacket.", purpose="card")
        parts["looks"] = write(name="Dee", part="looks", parts=parts)[1]["text"]
        self.assertEqual(parts["looks"], "woman, mid fifties, grey cropped hair, oilskin jacket")
        # Saved as a card file, the user is {{user}}: whoever adds her is called by their own name.
        self.assertEqual(write(name="Dee", part="file", parts={})[0], 400)
        card = write(name="Dee", part="file", parts=parts)[1]["card"]
        self.assertEqual(card["data"]["description"], "Dee is 54 and keeps the light on Skerry. {{user}} is an old friend.")
        self.assertEqual(self.post("/api/cards/upload", json.dumps(card).encode())[0], 200)
        status, answer = self.post("/api/cards/add", json.dumps({"file": "dee.json", "user_name": "Flynn"}).encode())
        seed = self.store.get_character(answer["id"])["seed_card"]
        self.assertEqual(seed["description"], "Dee is 54 and keeps the light on Skerry. Flynn is an old friend.")
        self.assertEqual((seed["looks"], seed["mes_example"].count("Flynn:")), (parts["looks"], 2))

    def test_the_template_can_be_downloaded_filled_in_and_sent(self):
        with urllib.request.urlopen(self.base + "/api/cards/template") as resp:
            self.assertIn('filename="character-template.json"', resp.headers["Content-Disposition"])
            card = json.load(resp)
        upload = lambda: self.post("/api/cards/upload", json.dumps(card).encode())
        status, answer = upload()                                   # not filled in: nobody is made from it
        self.assertEqual(status, 400)
        self.assertIn("card has no name", answer["error"]["message"])
        self.assertNotIn("character-template.json", [c["file"] for c in self.state()["cards"]])
        card["data"]["name"] = "Dee"
        self.assertEqual(upload()[0], 200)
        status, answer = self.post("/api/cards/add", json.dumps({"file": "dee.json"}).encode())
        self.assertEqual(status, 200)
        seed = self.store.get_character(answer["id"])["seed_card"]
        self.assertIn("How Dee and Rory know each other", seed["scenario"])
        self.assertEqual(len(seed["lore"]), 1)
        self.assertEqual([seed[k] for k in ("world", "looks", "picture_tags", "calendar")], [""] * 4)   # optional, so left empty
        self.assertNotIn("HOW TO USE", json.dumps(seed))            # the instructions never reach a character


class StartUpTests(Base):
    def test_one_card_setting_can_name_several_files(self):
        from pach.serve import card_paths
        self.assertEqual(card_paths(["cards/wren.json, cards/teo.json,", "cards/nkechi.json"]),
                         ["cards/wren.json", "cards/teo.json", "cards/nkechi.json"])
        self.assertEqual(card_paths([]), [])
        cards = Path(__file__).parent / "samples"
        import_cards(self.store, card_paths([f"{cards / 'teo.json'},{cards / 'nkechi.json'}"]), "Flynn")
        self.assertEqual([c["name"] for c in self.store.list_characters()], ["Teo", "Nkechi"])
        self.assertEqual([n["name"] for n in self.store.neighbours(self.store.find_character("Teo"))], ["Nkechi"])


class CardEditTests(Base):
    """Changing who a character is after they were imported: from the file, or on the dashboard."""

    def setUp(self):
        super().setUp()
        self.path = self.root / "ada.json"
        self.write("Ada keeps bees.", "{{user}} is a neighbour.")
        self.files = import_cards(self.store, [str(self.path)], "Rory")
        self.cid = self.store.find_character("Ada")
        self.store.add_memory(self.cid, "Rory is allergic to bee stings.", pinned=True)

    def write(self, description, scenario, name="Ada"):
        self.path.write_text(json.dumps({"spec": "chara_card_v2", "data": {
            "name": name, "description": description, "scenario": scenario,
            "character_book": {"entries": [{"keys": ["hive"], "content": "Ada has four hives."}]}}}))

    def card(self):
        return self.store.get_character(self.cid)["seed_card"]

    def post(self, server, path, body=b"", kind=None):
        request = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/api/characters/{path}",
                                         data=body, method="POST", headers={"Content-Type": kind} if kind else {})
        try:
            with urllib.request.urlopen(request, timeout=10) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.load(e)

    def test_the_whole_card_is_read_again_only_when_asked(self):
        self.write("Ada is 41 and keeps goats.", "{{user}} is 34, a neighbour.")
        import_cards(self.store, [str(self.path)], "the user")                      # an ordinary start: untouched
        import_cards(self.store, [str(self.path)], "the user", refresh=True)        # lore only
        self.assertEqual(self.card()["description"], "Ada keeps bees.")
        import_cards(self.store, [str(self.path)], "the user", whole=True)
        self.assertEqual((self.card()["description"], self.card()["scenario"]),
                         ("Ada is 41 and keeps goats.", "Rory is 34, a neighbour."))   # the name she knows, kept
        self.assertEqual([m["text"] for m in self.store.memories(self.cid)], ["Rory is allergic to bee stings."])
        line = self.store.events_of_types(self.cid, ("observation",), 1)[0]
        self.assertEqual(line["text"], "The card's description, scenario changed (read again from ada.json).")
        self.assertEqual(line["meta"]["before"]["description"], "Ada keeps bees.")

    def test_the_dashboard_changes_the_daily_limits(self):
        server = make_server(self.store, self.engine, port=0, card_files=self.files)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        save = lambda body, kind="application/json": self.post(server, f"{self.cid}/limits", json.dumps(body).encode(), kind)
        try:
            self.assertEqual(save({"daily_tokens_chat": 50_000, "daily_message_cap": 0}),
                             (200, {"changed": ["daily_tokens_chat", "daily_message_cap"]}))
            cfg = self.store.get_character(self.cid)["config"]
            self.assertEqual((cfg.daily_tokens_chat, cfg.daily_tokens_auto, cfg.daily_message_cap, cfg.user_name),
                             (50_000, 2_000_000, 0, "Rory"))
            self.assertEqual(self.store.overview(self.cid)["budget"]["chat"]["cap"], 50_000)
            self.assertEqual(self.store.events_of_types(self.cid, ("observation",), 1)[0]["text"],
                             "Daily limits changed on the dashboard: chat tokens a day 2,000,000 to 50,000; "
                             "messages started a day 10 to 0.")
            self.assertEqual(save({"daily_tokens_chat": 50_000})[1], {"changed": []})
            for bad in ({"daily_tokens_chat": 100}, {"daily_tokens_auto": "lots"}, {"daily_message_cap": 51},
                        {"daily_tokens_chat": True}, {"max_steps": 50}, {"user_name": "Eve"}, {}):
                self.assertEqual(save(bad)[0], 400, bad)
            self.assertEqual(save({"daily_message_cap": 2}, "text/plain")[0], 415)
            self.assertEqual(self.post(server, "999/limits", b'{"daily_message_cap": 2}', "application/json")[0], 404)
            # The new limit is the one that stops her.
            self.store.charge(self.cid, "chat", 50_000, "chat", None)
            self.assertEqual(self.engine.chat(self.cid, "Hello?").outcome, "out_of_budget")
            save({"daily_tokens_chat": 90_000})
            self.script("Morning.", purpose="chat")
            self.assertEqual(self.engine.chat(self.cid, "Hello?").reply, "Morning.")
            # Sent as null, a limit is lifted: nothing used counts against it.
            self.assertEqual(save({"daily_tokens_chat": None, "daily_tokens_auto": None, "daily_message_cap": None}),
                             (200, {"changed": ["daily_tokens_chat", "daily_tokens_auto", "daily_message_cap"]}))
            self.assertEqual(self.store.events_of_types(self.cid, ("observation",), 1)[0]["text"],
                             "Daily limits changed on the dashboard: chat tokens a day 90,000 to no limit; "
                             "own-time tokens a day 2,000,000 to no limit; messages started a day 0 to no limit.")
            self.assertIsNone(self.store.overview(self.cid)["budget"]["chat"]["cap"])
            self.store.charge(self.cid, "chat", 5_000_000, "chat", None)
            self.store.charge(self.cid, "auto", 5_000_000, "decide", None)
            self.script("Still here.", purpose="chat")
            self.assertEqual(self.engine.chat(self.cid, "Hello?").reply, "Still here.")
            things = ("The bees swarmed at noon.", "A gull stole my lunch.", "Rain filled the water butt.",
                      "The ladder needs a new rung.", "Honey jars arrived cracked.", "Fog hid the far hives.",
                      "A fox dug under the fence.", "The smoker ran out of fuel.", "Clover is flowering early.",
                      "Wax moths got into box four.", "The queen in hive two is laying.", "Frost split the old trough.")
            for text in things:
                self.script(act("message_user", text=text))
                self.engine.tick(self.cid, "timer")
                self.clock.advance(timedelta(minutes=5))
            self.assertGreater(len(self.store.outbox(self.cid)), 10)
            self.assertEqual(save({"daily_message_cap": 3})[1], {"changed": ["daily_message_cap"]})     # and set again
        finally:
            server.shutdown()
            server.server_close()

    def test_the_dashboard_reads_the_card_again_or_saves_an_edit(self):
        other = self.store.create_character("Bo", {"name": "Bo", "description": "Bo."})
        server = make_server(self.store, self.engine, port=0, card_files=self.files)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        edit = lambda who, body, kind="application/json": self.post(server, f"{who}/card", json.dumps(body).encode(), kind)
        try:
            self.assertEqual(edit(self.cid, {"scenario": "{{user}} is 34 and lives next door to {{char}}."}),
                             (200, {"changed": ["scenario"]}))
            self.assertEqual(self.card()["scenario"], "Rory is 34 and lives next door to Ada.")
            self.assertEqual(self.card()["description"], "Ada keeps bees.")
            self.assertEqual(edit(self.cid, {"scenario": "Rory is 34 and lives next door to Ada."})[1], {"changed": []})
            self.assertEqual(edit(self.cid, {"name": "Eve"})[0], 400)               # not a part that can be edited
            self.assertEqual(edit(self.cid, {"lore": []})[0], 400)
            self.assertEqual(edit(self.cid, {"description": 5})[0], 400)
            self.assertEqual(edit(self.cid, {"description": "x" * 20_001})[0], 400)
            self.assertEqual(edit(self.cid, {})[0], 400)
            self.assertEqual(edit(self.cid, {"description": "Hm."}, "text/plain")[0], 415)   # what a web form sends
            self.assertEqual(edit(999, {"description": "Hm."})[0], 404)
            self.assertEqual(self.card()["description"], "Ada keeps bees.")
            with urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/api/state") as resp:
                shown = json.load(resp)["characters"][0]["card"]
            self.assertEqual(shown["scenario"], "Rory is 34 and lives next door to Ada.")
            self.assertIn("mes_example", shown)

            self.write("Ada is 41 and keeps goats.", "{{user}} is a neighbour.")
            status, answer = self.post(server, f"{self.cid}/reimport")
            self.assertEqual((status, answer), (200, {"changed": ["description", "scenario"], "file": "ada.json"}))
            self.assertEqual(self.card()["scenario"], "Rory is a neighbour.")       # the edit is overwritten
            self.assertEqual(self.post(server, f"{other}/reimport")[0], 404)        # no file was given for Bo
            self.write("Eve keeps goats.", "", name="Eve")
            status, answer = self.post(server, f"{self.cid}/reimport")
            self.assertEqual(status, 500)
            self.assertIn("it is now a card for Eve, not Ada", answer["error"]["message"])
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(self.card()["description"], "Ada is 41 and keeps goats.")
        self.assertEqual([m["text"] for m in self.store.memories(self.cid)], ["Rory is allergic to bee stings."])

    def test_lorebook_entries_are_added_changed_and_removed_on_the_dashboard(self):
        server = make_server(self.store, self.engine, port=0, card_files=self.files)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        lore = lambda body, kind="application/json": self.post(server, f"{self.cid}/lore", json.dumps(body).encode(), kind)
        held = lambda: self.card()["lore"]
        try:
            before = held()
            status, answer = lore({"content": "  {{char}}'s neighbour Tam brings the post\n on Thursdays. ",
                                   "keys": ["Tam", " the  Post ", "tam", ""], "constant": False})
            self.assertEqual((status, answer), (200, {"changed": ["lore"], "entries": len(before) + 1}))
            self.assertEqual(held()[-1], {"keys": ["tam", "the post"], "constant": False,
                                          "content": "Ada's neighbour Tam brings the post on Thursdays."})
            self.assertEqual(held()[:-1], before)
            at = len(before)
            # Changed in place; one with no words has to be always in view, or it would never be seen.
            self.assertEqual(lore({"index": at, "was": held()[at]["content"], "content": "Tam brings the post on Fridays.",
                                   "keys": [], "constant": True})[0], 200)
            self.assertEqual(held()[at], {"keys": [], "content": "Tam brings the post on Fridays.", "constant": True})
            self.assertEqual(lore({"content": "Nobody would ever see this.", "keys": [], "constant": False})[0], 400)
            self.assertEqual(lore({"content": "   ", "keys": ["tam"]})[0], 400)
            self.assertEqual(lore({"content": "x" * 4001, "keys": ["tam"]})[0], 400)
            self.assertEqual(lore({"content": "Fine.", "keys": "tam"})[0], 400)
            self.assertEqual(lore({"content": "Fine.", "keys": ["tam"], "name": "Eve"})[0], 400)
            self.assertEqual(lore({"content": "Fine.", "keys": ["tam"]}, "text/plain")[0], 415)
            self.assertEqual(lore({"index": 99, "content": "Fine.", "keys": ["tam"]})[0], 404)
            # The page was drawn before the lorebook changed: nothing is done.
            self.assertEqual(lore({"index": at, "was": "Something else.", "remove": True})[0], 409)
            self.assertEqual(len(held()), at + 1)
            # She is shown it, and the page is told whether it is always in view.
            self.script("Morning.", purpose="chat")
            self.engine.chat(self.cid, "Good morning, Ada.")
            self.assertIn("Tam brings the post on Fridays.", next(c[1] for c in self.model.calls if "## Who you are" in c[1]))
            with urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/api/state") as resp:
                self.assertEqual(json.load(resp)["characters"][0]["card"]["lore"][at],
                                 {"keys": [], "content": "Tam brings the post on Fridays.", "constant": True})
            self.assertEqual(lore({"index": at, "was": "Tam brings the post on Fridays.", "remove": True})[1],
                             {"changed": ["lore"], "entries": at})
            self.assertEqual(held(), before)
        finally:
            server.shutdown()
            server.server_close()

    def test_an_edited_card_is_what_she_answers_from(self):
        self.store.change_card(self.cid, {"description": "Ada is 41 and keeps goats."}, "edited on the dashboard")
        self.script("Morning.", purpose="chat")
        self.engine.chat(self.cid, "Good morning, Ada.")
        system = next(c[1] for c in self.model.calls if "## Who you are" in c[1])
        self.assertIn("Ada is 41 and keeps goats.", system)
        self.assertNotIn("keeps bees", system)


class ChatTests(Base):
    def wren(self, **cfg):
        card = load_card(WREN, user_name="Rory")
        return self.store.create_character("Wren", card, CharacterConfig(user_name="Rory", **cfg))

    def system_prompt(self):
        return self.model.calls[-1][1]

    def test_a_sentence_the_reply_says_twice_is_kept_once(self):
        cid = self.wren()
        ask = [{"role": "user", "content": "How is the lamp?"}]
        once = "The lamp is trimmed. Come up at dusk and see it lit."
        self.script(once + " Come up at dusk and see it lit.", purpose="chat")
        self.assertEqual(self.engine.chat(cid, ask).reply, once)
        # On its own line, and cut off by the token limit.
        self.script(once + "\n\nCome up at dusk and see", purpose="chat")
        self.assertEqual(self.engine.chat(cid, ask).reply, once)
        # Inside quotation marks, with more after it.
        said = '*She wipes her hands.* "Come up at dusk and see it lit." "Come up at dusk and see it lit." *She nods.*'
        self.script(said, purpose="chat")
        self.assertEqual(self.engine.chat(cid, ask).reply,
                         '*She wipes her hands.* "Come up at dusk and see it lit." *She nods.*')
        # Short repeats are said on purpose.
        self.script("No. No. Not while the glass is cracked.", purpose="chat")
        self.assertEqual(self.engine.chat(cid, ask + [{"role": "assistant", "content": once},
                                                      {"role": "user", "content": "Can I light it?"}]).reply,
                         "No. No. Not while the glass is cracked.")

    def test_she_does_not_send_the_same_message_again(self):
        cid = self.wren(daily_message_cap=10)

        def send(text):
            self.clock.advance(timedelta(hours=5))
            self.script(act("message_user", text=text), act("sleep"))
            return self.engine.tick(cid, "timer").actions

        def sent():
            return [m["text"] for m in self.store.outbox(cid) if m["kind"] == "initiated"]

        self.assertEqual(send("Thinking of you today."), ["message_user"])
        self.assertEqual(send("The gear came from Arlow. Forty-one teeth, not forty-two, so it goes back."),
                         ["message_user"])
        # Replies in a conversation used to push her own messages out of what was compared.
        for n in range(6):
            self.script(f"Reply number {n}, about nothing much at all.", purpose="chat")
            self.engine.chat(cid, f"Question number {n}?")
        self.assertNotIn("message_user", send("Thinking of you today."))                 # the same
        self.assertNotIn("message_user", send("Thinking of you tonight."))               # one word changed
        self.assertNotIn("message_user", send("That gear from Arlow came with forty-one teeth, not "
                                              "forty-two. It goes back."))               # reworded
        self.assertEqual(len(sent()), 2)
        # Something new about the same thing still goes.
        self.assertEqual(send("Tam took the gear back on the morning boat. A week, they say, for the right one."),
                         ["message_user"])
        self.assertEqual(len(sent()), 3)

    def test_reply_draws_on_card_lore_and_offscreen_life(self):
        cid = self.wren()
        self.script(act("note_event", text="Tam brought the gear from Arlow. Forty-one teeth, not forty-two."),
                    act("topic_add", text="Tell Rory the gear came and it is wrong", why="the gear"))
        self.assertEqual(self.engine.tick(cid, "timer").actions, ["note_event", "topic_add"])
        self.script("The seal is fine. The gear is not.", purpose="chat")
        r = self.engine.chat(cid, [{"role": "system", "content": "You are a pirate."},
                                   {"role": "user", "content": "How is Bishop?"}])
        self.assertEqual(r.reply, "The seal is fine. The gear is not.")
        prompt = self.system_prompt()
        self.assertIn("last keeper of Skerry Light", prompt)          # card
        self.assertIn("bull grey seal", prompt)                       # lore matched on "Bishop"
        self.assertNotIn("Edmund Vane", prompt)                       # unrelated lore left out
        self.assertIn("Forty-one teeth", prompt)                      # off-screen life
        self.assertIn("Tell Rory the gear came", prompt)              # thing to bring up
        self.assertNotIn("pirate", prompt + self.model.calls[-1][2])  # client's system prompt dropped

    def test_echoed_reply_is_retried(self):
        cid = self.wren()
        greeting = "You've caught me with my hands full of brass. Give me a second. How are you?"
        history = [{"role": "assistant", "content": greeting},
                   {"role": "user", "content": "Hey Wren, how's it going?"}]
        self.script(greeting, "Hey Wren, how's it going?", "Slowly. I'm a gear short and Tam's late.", purpose="chat")
        r = self.engine.chat(cid, history)
        self.assertEqual(r.reply, "Slowly. I'm a gear short and Tam's late.")
        self.assertEqual(len(self.store.get_tick(r.tick_id)["audit"][0]["responses"]), 3)
        self.assertIn("Just before this, you said", self.model.calls[-1][1])   # greeting moved out of the turns
        self.assertNotIn('"role": "assistant"', self.model.calls[-1][2])

    def test_retry_folds_earlier_turns_into_a_transcript(self):
        cid = self.wren()
        declined = "I appreciate the offer, but I'm afraid I have to decline. This is a task I need to undertake myself."
        history = [{"role": "user", "content": "Want some help?"}, {"role": "assistant", "content": declined},
                   {"role": "user", "content": "Hey Wren, thought I would check in before bed."}]
        self.script("Wren: " + declined, "Bed? It's barely dark. Go on then.", purpose="chat")
        self.assertEqual(self.engine.chat(cid, history).reply, "Bed? It's barely dark. Go on then.")
        _, system, messages = self.model.calls[-1]
        self.assertIn("## The conversation so far\nRory: Want some help?\nWren: I appreciate the offer", system)
        self.assertEqual([m["role"] for m in json.loads(messages)], ["user"])

    def test_echoed_turns_in_the_client_transcript_are_not_fed_back(self):
        cid = self.wren()
        declined = "I appreciate the offer, but I'm afraid I have to decline. This is a task I need to undertake myself."
        history = [{"role": "user", "content": "Want some help?"}, {"role": "assistant", "content": declined},
                   {"role": "user", "content": "Checking in before bed."},
                   {"role": "assistant", "content": declined[28:] + "\n\n" + declined},   # an old echo
                   {"role": "user", "content": "Just checking in."}]
        self.engine.chat(cid, history)
        sent = json.loads(self.model.calls[-1][2])
        self.assertEqual([m["role"] for m in sent], ["user", "assistant", "user"])
        self.assertEqual(sent[-1]["content"], "Checking in before bed.\nJust checking in.")

    def test_what_she_says_happened_becomes_part_of_her_record(self):
        cid = self.wren()
        self.script("The archive wrote back. They have the inspector's copy; a few weeks for a scan.", purpose="chat")
        self.engine.chat(cid, "Any news on the logbook?")
        first = self.store.feed(cid)[0]["id"]
        self.script(json.dumps({"notes": "Progress at last.", "about_user": "", "cites": [first],
                                "developments": ["The county archive has the inspector's copy and is scanning it."]}),
                    purpose="reflect")
        self.assertTrue(self.engine.reflect(cid))
        self.engine.chat(cid, [{"role": "user", "content": "Any news on the logbook?"},
                               {"role": "assistant", "content": "The archive wrote back."},
                               {"role": "user", "content": "And?"}])
        self.assertIn("archive has the inspector's copy", self.system_prompt())

    def test_recycled_sentences_are_removed_from_a_mostly_new_reply(self):
        cid = self.wren()
        old = ("As for the logbooks, I'm waiting on the archive. I can hardly wait to see if the missing pages "
               "are there, or if there's some other mystery to unravel.")
        history = [{"role": "user", "content": "Any news?"}, {"role": "assistant", "content": old},
                   {"role": "user", "content": "I've been working at the bait shop in town."}]
        self.script("A bait shop. Good, honest smell to that work.\n\nI can hardly wait to see if the missing pages "
                    "are there, or if there's some other mystery to unravel.", purpose="chat")
        self.assertEqual(self.engine.chat(cid, history).reply, "A bait shop. Good, honest smell to that work.")

    def test_long_gap_is_marked_and_greeting_is_not_misdescribed(self):
        cid = self.wren()
        history = [{"role": "assistant", "content": "You've caught me with my hands full of brass."},
                   {"role": "user", "content": "How are the knees?"}]
        self.engine.chat(cid, history)
        self.clock.advance(timedelta(hours=2))
        history += [{"role": "assistant", "content": "Mm."}, {"role": "user", "content": "Checking in before bed."}]
        self.engine.chat(cid, history)
        _, system, messages = self.model.calls[-1]
        self.assertNotIn("is now answering it", system)
        self.assertIn("You opened with", system)
        self.assertIn("[2 hours later] Checking in before bed.", messages)
        self.assertNotIn("Things you remember", system)   # nothing older than the transcript yet

    def test_yesterdays_conversation_is_shown_as_finished_not_as_turns_to_answer(self):
        cid = self.wren()
        history = [{"role": "user", "content": "What cards do you have out there?"}]
        self.script("The old deck with the ships on the backs, same as ever.", purpose="chat")
        history.append({"role": "assistant", "content": self.engine.chat(cid, history).reply})
        history.append({"role": "user", "content": "Seen any seals lately?"})
        self.script("Bishop was on the slip at dawn, scarred muzzle and all.", purpose="chat")
        history.append({"role": "assistant", "content": self.engine.chat(cid, history).reply})
        self.clock.advance(timedelta(hours=16))
        history.append({"role": "user", "content": "Sorry for the silence, I was cleaning all day."})
        self.script("Cleaning. The old deck with the ships on the backs, same as ever. Mind the dust.", purpose="chat")
        reply = self.engine.chat(cid, history).reply
        _, system, messages = self.model.calls[-1]
        self.assertEqual(json.loads(messages), [
            {"role": "user", "content": "[16 hours later] Sorry for the silence, I was cleaning all day."}])
        last = system.split("## Your last conversation with Rory, which ended 16 hours ago")[1].split("## Now")[0]
        self.assertIn("Rory: What cards do you have out there?", last)
        self.assertIn("Wren: Bishop was on the slip at dawn", last)
        self.assertIn("Do not answer any of it again", last)
        self.assertEqual(reply, "Cleaning. Mind the dust.")          # what she said yesterday is not said again
        # The next message is part of today's conversation; yesterday's stays finished.
        history += [{"role": "assistant", "content": reply}, {"role": "user", "content": "Dust everywhere."}]
        self.engine.chat(cid, history)
        _, system, messages = self.model.calls[-1]
        self.assertIn("Sorry for the silence", messages)
        self.assertNotIn("What cards", messages)
        self.assertIn("Rory: What cards do you have out there?", system)

    def test_a_message_she_sent_meanwhile_belongs_to_the_conversation_now(self):
        cid = self.wren()
        history = [{"role": "user", "content": "Night, Wren."}]
        history.append({"role": "assistant", "content": self.engine.chat(cid, history).reply or "Night."})
        self.clock.advance(timedelta(hours=9))
        self.store.add_message(cid, "out", "initiated", "The letter was from Callum.")
        history += [{"role": "assistant", "content": "The letter was from Callum."},
                    {"role": "user", "content": "What did he say?"}]
        self.engine.chat(cid, history)
        system = self.model.calls[-1][1]
        self.assertIn('Just before this, you said to Rory:\n"The letter was from Callum."', system)
        self.assertNotIn("Callum", system.split("## Your last conversation")[1].split("That conversation is over")[0])

    def test_life_notes_do_not_keep_returning_to_one_subject(self):
        cid = self.wren()
        notes = ["I spent the afternoon tending to my tomato plant. I fertilized the soil and adjusted the lamp to "
                 "give it more light. Several new leaves are sprouting and I hope to see fruit soon.",
                 "Tam brought the mail boat in late and the paraffin was the wrong grade again.",
                 "I checked on my tomato plant this afternoon. The leaves were droopy and the soil dry, so I watered "
                 "it and moved the lamp closer to give it more light. Still hoping for fruit soon."]
        for note in notes:
            self.script(act("note_event", text=note))
            self.engine.tick(cid, "timer")
        life = [e["text"] for e in self.store.feed(cid) if e["type"] == "life"]
        self.assertEqual(len(life), 2)
        self.assertIn("paraffin", life[1])

    def test_repeat_then_continue_keeps_only_the_new_part(self):
        cid = self.wren()
        before = "The clockwork was a mistake. I took it apart and now it will not go back together."
        history = [{"role": "user", "content": "How's the clockwork?"}, {"role": "assistant", "content": before},
                   {"role": "user", "content": "And Bishop?"}]
        self.script(before + "\n\nAs for Bishop, he is on the slip again.", purpose="chat")
        self.assertEqual(self.engine.chat(cid, history).reply, "As for Bishop, he is on the slip again.")

    def test_topic_is_retired_after_being_offered_enough_times(self):
        cid = self.wren(topic_offers=2)
        self.store.add_topic(cid, "Ask how the interview went")
        self.store.add_topic(cid, "Tell them the heron is back on the slip")
        history, shown = [], []
        for i in range(9):
            history.append({"role": "user", "content": f"message {i}"})
            self.script(f"Reply number {i}, about nothing much.", purpose="chat")
            self.engine.chat(cid, list(history))
            history.append({"role": "assistant", "content": f"Reply number {i}, about nothing much."})
            late = self.model.calls[-1][1].split("## On your mind")
            shown.append("" if len(late) == 1 else "interview" if "interview" in late[1] else "heron")
        # One at a time, the one waiting longest first, with replies of her own in between.
        self.assertEqual(shown, ["interview", "", "", "", "interview", "", "", "", "heron"])
        self.assertEqual([t["text"] for t in self.store.open_topics(cid)], ["Tell them the heron is back on the slip"])
        # A new conversation does not wait: what is on her mind may come up in its first reply.
        self.clock.advance(timedelta(hours=2))
        self.engine.chat(cid, "Evening.")
        self.assertIn("heron", self.model.calls[-1][1].split("## On your mind")[1])

    def test_what_came_out_over_a_conversation_is_no_longer_waiting_to_be_said(self):
        cid = self.wren(topic_offers=50)
        self.store.add_topic(cid, "I want to tell Rory about my new crush on the boy in my class")
        self.store.add_topic(cid, "I want to tell Rory about the cookies I baked for the fair")
        self.store.add_topic(cid, "I want to ask Rory how the harbour survey went")
        history = [{"role": "user", "content": "You look pleased with yourself."}]
        self.script("There is somebody in my class.", purpose="chat")
        self.engine.chat(cid, list(history))
        self.assertEqual(len(self.store.open_topics(cid)), 3)       # one word of it is not the telling
        history += [{"role": "assistant", "content": "There is somebody in my class."},
                    {"role": "user", "content": "A boy? Do you have a crush on him?"}]
        self.script("Maybe. He sits by the window.", purpose="chat")
        self.engine.chat(cid, list(history))
        # The oldest of three, never one of the two shown to her, and told across two replies.
        self.assertEqual([t["text"][:31] for t in self.store.open_topics(cid)],
                         ["I want to tell Rory about the c", "I want to ask Rory how the harb"])

    def test_the_same_thing_in_other_words_is_not_listed_twice(self):
        cid = self.wren()
        self.script(act("topic_add", text="I want to tell Rory about my new crush on the boy in my class"))
        self.engine.tick(cid, "timer")
        self.script(act("topic_add", text="I want to tell Rory about my new feelings for the boy in my class"))
        self.assertEqual(self.engine.tick(cid, "timer").actions, [])
        self.script(act("topic_add", text="I want to tell Rory about the cookies I baked for the fair"))
        self.assertEqual(self.engine.tick(cid, "timer").actions, ["topic_add"])

    def test_noting_that_she_told_them_takes_it_off_her_list(self):
        cid = self.wren()
        self.store.add_topic(cid, "I want to tell Rory about my new feelings for the boy in my class")
        self.store.add_topic(cid, "I want to tell Rory about the cookies I baked for the fair")
        self.script(act("note_event", text="I can't wait to tell Rory about the cookies I baked for the fair."))
        self.engine.tick(cid, "timer")
        self.assertEqual(len(self.store.open_topics(cid)), 2)       # meaning to is not having done it
        self.script(act("note_event", text="I told Rory about the feelings I have for the boy in my class, "
                                           "and he seemed happy for me."))
        self.engine.tick(cid, "timer")
        self.assertEqual([t["text"][-8:] for t in self.store.open_topics(cid)], ["the fair"])

    def test_regenerate_replaces_the_reply_and_does_not_double_log(self):
        cid = self.wren()
        history = [{"role": "user", "content": "Did you open the letter?"}]
        self.script("No.", "Not yet. Ask me Thursday.", purpose="chat")
        self.engine.chat(cid, history)
        self.engine.chat(cid, history)   # swipe
        chats = [e["text"] for e in self.store.feed(cid) if e["type"] == "chat"]
        self.assertEqual(chats, ["Rory: Did you open the letter?", "Wren: Not yet. Ask me Thursday."])

    def test_chat_schedules_a_think_it_over_tick(self):
        cid = self.wren(heartbeat_minutes=100000)
        self.sched.run_due()
        self.engine.chat(cid, "My sister had her baby last night.")
        self.model.calls.clear()
        self.sched.simulate(self.clock.now() + timedelta(minutes=15))
        purpose, _, user = self.model.calls[0]
        self.assertEqual(purpose, "decide")   # not triaged
        self.assertIn("Trigger: after_chat", user)
        self.assertIn("My sister had her baby", user)

    def test_thinking_a_chat_over_updates_what_is_known_about_the_user(self):
        cid = self.wren(heartbeat_minutes=100000)
        self.sched.run_due()
        self.engine.chat(cid, "My sister had her baby last night.")
        first = self.store.feed(cid)[0]["id"]
        self.script(json.dumps({"notes": "Good news today.", "about_user": "Rory's sister just had a baby.",
                                "cites": [first]}), purpose="reflect")
        self.sched.simulate(self.clock.now() + timedelta(minutes=15))
        self.assertEqual(self.store.get_relationship(cid, "user")["summary"], "Rory's sister just had a baby.")

    def test_dropped_topic_is_not_queued_again(self):
        cid = self.wren()
        text = "What did you name the baby? I'd love to know"
        self.script(act("topic_add", text=text))
        self.engine.tick(cid, "timer")
        self.engine.chat(cid, "Morning")   # it has now come up once
        self.script(act("topic_drop", id="t1"), act("topic_add", text=text))
        self.assertEqual(self.engine.tick(cid, "timer").actions, ["topic_drop"])

    def test_user_can_see_the_last_reflection_and_unknown_commands_never_reach_her(self):
        cid = self.wren()
        self.assertIn("not looked back", self.engine.chat(cid, "!reflection").reply)
        self.engine.chat(cid, "I brought one of my homemade pickles.")
        self.store.add_event(cid, "life", "Polished the lens.")
        answer = json.dumps({"notes": "Quiet day.", "about_user": [], "cites": []})
        self.script(answer, purpose="reflect")
        self.assertTrue(self.engine.reflect(cid))
        before = len(self.model.calls)
        self.assertIn(answer, self.engine.chat(cid, "!reflection").reply)
        self.assertIn("no command !relfection", self.engine.chat(cid, "!relfection").reply)
        self.assertEqual(len(self.model.calls), before)
        self.assertFalse(any("!re" in e["text"] for e in self.store.feed(cid)))

    def test_chat_client_can_collect_what_it_missed(self):
        cid = self.wren()

        def pending():
            reply = self.engine.chat(cid, [{"role": "user", "content": "!pending"}]).reply
            self.assertTrue(reply.startswith("(PACh:pending "))
            return json.loads(reply[len("(PACh:pending "):-1])

        self.assertEqual(pending(), {"character": "Wren", "last": None, "messages": []})
        self.script(act("message_user", text="The gear came. Forty-one teeth, not forty-two."))
        self.engine.tick(cid, "timer")
        self.script("Bishop is on the slip (again).", purpose="chat")
        self.engine.chat(cid, "How is the seal?")
        self.clock.advance(timedelta(seconds=30))
        before = len(self.model.calls)
        got = pending()
        self.assertEqual([m["text"] for m in got["messages"]], ["The gear came. Forty-one teeth, not forty-two."])
        self.assertEqual((got["last"]["user"], got["last"]["reply"], got["last"]["age"]),
                         ("How is the seal?", "Bishop is on the slip (again).", 30))
        ids = ",".join(str(m["id"]) for m in got["messages"])
        self.assertEqual(self.engine.chat(cid, f"!delivered {ids}").reply, "(PACh:ok 1)")
        self.assertEqual(pending()["messages"], [])
        self.assertEqual(len(self.model.calls), before)                    # none of this reaches the model
        self.assertFalse(any("!pending" in e["text"] or "!delivered" in e["text"] for e in self.store.feed(cid)))
        # Asking does not wait for a running wake-up, and does not interrupt it.
        with self.engine._locks[cid]:
            self.assertEqual(pending()["messages"], [])
            self.assertEqual(self.engine._chat_waiting[cid], 0)

    def test_fact_about_the_user_already_known_in_other_words_is_not_added_again(self):
        from pach.engine import _merge_facts
        known = ["Flynn works at a bait shop in town and enjoys fishing.",
                 "They don't make much money, but they seem to enjoy the work.",
                 "Flynn seems to get along well at their new job."]
        out = _merge_facts(known, ["Flynn doesn't make much money.", "Flynn seems to enjoy their new job.",
                                   "Flynn loves the chips from Brandon's shop."], "Flynn")
        self.assertEqual(out, " ".join(known) + " Flynn loves the chips from Brandon's shop.")

    def test_what_the_user_said_is_kept_as_a_fact_about_them_wherever_the_model_files_it(self):
        cid = self.wren()
        self.store.upsert_relationship(cid, "user", summary="Rory works at a bait shop in town.")
        self.script("That sounds like a delicious lunch. I'm envious of your tuna sandwich and those salt and "
                    "pepper chips, and your homemade pickles sound wonderful too.", purpose="chat")
        self.engine.chat(cid, "I brought a tuna sandwich on white bread and some of those amazing chips from "
                              "Brandon's shop, the salt and pepper ones. Oh and one of my homemade pickles.")
        self.script(json.dumps({
            "notes": "I am looking forward to Monday.",
            "about_user": ["Rory works at a bait shop in town", "Rory seems to get along well at their new job"],
            "memories": ["I called out a greeting to the grey seal and he responded with a flipper wave",
                         "I plan to visit the lighthouse on Monday to help Wren with the 1911 logbook mystery",
                         "I brought a tuna sandwich on white bread, some amazing salt and pepper chips from "
                         "Brandon's shop, and one of my homemade pickles for lunch"]}), purpose="reflect")
        self.assertTrue(self.engine.reflect(cid))
        self.assertNotIn("bait shop", self.model.calls[-1][2])     # what she already knows is not shown
        self.assertEqual(self.store.get_relationship(cid, "user")["summary"],
                         "Rory works at a bait shop in town. Rory brought a tuna sandwich on white bread, some "
                         "amazing salt and pepper chips from Brandon's shop, and one of their homemade pickles "
                         "for lunch.")
        self.assertEqual(self.store.memories(cid), [])

    def test_a_lasting_change_in_her_own_life_is_remembered_after_the_note_has_scrolled_away(self):
        cid = self.wren()
        self.store.add_event(cid, "life", "I finally opened the letter from my brother Callum. He writes that he "
                                          "has been unwell and regrets how we left things at the funeral.")
        self.store.add_event(cid, "life", "Walked the island at ebb tide and watched the gulls.")
        self.script(json.dumps({"notes": "I have read it at last.", "changed": [
            "I opened Callum's letter. He is unwell and regrets how we left things at the funeral.",
            "I walked the island."]}), purpose="reflect")
        self.assertTrue(self.engine.reflect(cid))
        self.assertEqual([m["text"] for m in self.store.memories(cid)],
                         ["I opened Callum's letter. He is unwell and regrets how we left things at the funeral."])
        self.assertTrue(any(e["text"].startswith("Will remember: I opened") for e in self.store.feed(cid)))
        for i in range(8):   # a week of other notes pushes the letter out of view
            self.store.add_event(cid, "life", f"Trimmed wick number {i} and logged the barometer.")
        self.engine.chat(cid, "Did you ever hear from Callum?")
        self.assertIn("- (01 Jan) I opened Callum's letter. He is unwell", self.system_prompt())
        # A hope or a plan is not a change, and neither is something her notes do not say happened.
        for claim in ("I hope to finish the clockwork gear restoration before winter storms arrive.",
                      "I found a hidden compartment with gold coins under the lantern room floor."):
            self.store.add_event(cid, "life", "Spent the afternoon on the clockwork gear restoration.")
            self.store.add_event(cid, "life", "Cleaned the lantern room floor and windows.")
            self.script(json.dumps({"notes": "Busy.", "changed": [claim]}), purpose="reflect")
            self.engine.reflect(cid)
        self.assertEqual(len(self.store.memories(cid)), 1)

    def test_topic_she_has_not_had_the_chance_to_raise_cannot_be_dropped(self):
        cid = self.wren()
        self.script(act("topic_add", text="The torn-out pages in the 1911 logbook"))
        self.engine.tick(cid, "timer")
        self.script(act("topic_drop", id="t1"))
        self.assertEqual(self.engine.tick(cid, "timer").actions, [])
        self.assertEqual(len(self.store.open_topics(cid)), 1)

    def test_unprompted_message_is_shown_in_the_next_chat_once(self):
        cid = self.wren()
        self.script(act("message_user", text="The archive wrote back about 1911."))
        self.engine.tick(cid, "timer")
        self.engine.chat(cid, "Morning")
        self.assertIn("The archive wrote back", self.system_prompt())
        self.engine.chat(cid, [{"role": "user", "content": "Morning"}, {"role": "assistant", "content": "Mm."},
                               {"role": "user", "content": "And?"}])
        self.assertNotIn("while they were away", self.system_prompt())

    def test_repeated_life_event_is_refused(self):
        cid = self.wren()
        note = "Climbed the tower this morning; the knee complained all 112 steps."
        for _ in range(2):
            self.script(act("note_event", text=note))
            self.engine.tick(cid, "timer")
        self.assertEqual(sum(e["type"] == "life" for e in self.store.feed(cid)), 1)

    def test_reflection_records_what_it_learned_about_the_user(self):
        cid = self.wren()
        self.engine.chat(cid, "I got the job in Arlow. I start in March.")
        ids = [e["id"] for e in self.store.feed(cid)]
        self.store.add_event(cid, "life", "Polished the lens.")
        self.script(json.dumps({"notes": "Things are moving.", "about_user": "Rory starts a job in Arlow in March.",
                                "cites": [f"e{ids[0]}"]}), purpose="reflect")
        self.assertTrue(self.engine.reflect(cid))
        self.assertEqual(self.store.get_relationship(cid, "user")["summary"], "Rory starts a job in Arlow in March.")
        self.engine.chat(cid, "Morning")
        self.assertIn("Rory starts a job in Arlow", self.system_prompt())


    def test_reflection_survives_a_cut_off_reply_without_citations(self):
        cid = self.wren()
        self.engine.chat(cid, "I work at the bait shop in town now.")
        self.store.add_event(cid, "life", "Polished the lens.")
        self.script('{"notes": "Steady week.", "about_user": "Rory works at the bait shop in town.", '
                    '"developments": ["The gear ca', purpose="reflect")
        self.assertTrue(self.engine.reflect(cid))
        self.assertEqual(self.store.get_relationship(cid, "user")["summary"], "Rory works at the bait shop in town.")
        self.assertEqual(self.store.identity(cid)["notes"], "Steady week.")
        server = make_server(self.store, self.engine, port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/feed") as resp:
                feed = resp.read().decode()
        finally:
            server.shutdown()
            server.server_close()
        self.assertIn("knows about Rory: Rory works at the bait shop in town.", feed)

    def test_dashboard_page_and_its_data(self):
        cid = self.wren()
        self.store.add_event(cid, "life", "Polished the lens.", meta={"audit": "long"})
        self.store.add_memory(cid, "Rory keeps bees", pinned=True, source="user")
        self.store.add_topic(cid, "Ask about the bees")
        server = make_server(self.store, self.engine, port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}"
            with urllib.request.urlopen(base + "/") as resp:
                self.assertIn("text/html", resp.headers["Content-Type"])
                self.assertEqual(resp.headers["Cache-Control"], "no-store")     # a browser keeps no copy
                self.assertIn("api/state", resp.read().decode())
            with urllib.request.urlopen(base + "/api/state") as resp:
                self.assertEqual(resp.headers["Cache-Control"], "no-store")
                state = json.load(resp)
        finally:
            server.shutdown()
            server.server_close()
        wren = state["characters"][0]
        self.assertEqual((wren["name"], wren["user"]), ("Wren", "Rory"))
        self.assertEqual(wren["events"][-1]["text"], "Polished the lens.")
        self.assertNotIn("meta", wren["events"][-1])       # audits are large and stay out of the page
        self.assertEqual([(m["text"], m["pinned"]) for m in wren["memories"]], [("Rory keeps bees", 1)])
        self.assertEqual([t["text"] for t in wren["topics"]], ["Ask about the bees"])

    def test_reflection_reads_a_reply_that_copies_the_question_layout(self):
        cid = self.wren()
        self.engine.chat(cid, "The bait shop was packed today.")
        self.store.add_event(cid, "life", "Polished the lens.")
        self.script("Your current notes: The lens is clean and the knee is no better.\n"
                    "What you know about Rory so far: Rory works at a bait shop and it was busy.", purpose="reflect")
        self.assertTrue(self.engine.reflect(cid))
        self.assertEqual(self.store.identity(cid)["notes"], "The lens is clean and the knee is no better.")
        self.assertIn("bait shop", self.store.get_relationship(cid, "user")["summary"])

    def test_first_reply_after_a_gap_is_told_what_happened_meanwhile(self):
        cid = self.wren()
        self.store.add_event(cid, "life", "Tam brought the wrong paraffin again.")
        self.engine.chat(cid, "Evening, Wren.")
        self.clock.advance(timedelta(hours=5))
        self.store.add_event(cid, "life", "Saw a pod of dolphins from the lantern room.")
        self.clock.advance(timedelta(hours=1))
        self.engine.chat(cid, "Just off work. How was your day?")
        told, lately = self.system_prompt().split("## What has happened since you last spoke with Rory")[1].split(
            "## What has been happening with you lately")
        self.assertIn("dolphins", told)
        self.assertIn("paraffin", lately)
        self.assertIn("tell them one thing from the list", self.system_prompt().splitlines()[-1])
        self.engine.chat(cid, "Dolphins!")
        self.assertNotIn("## What has happened since", self.system_prompt())

    def test_note_that_opens_like_an_earlier_one_is_refused_and_long_notes_are_cut(self):
        cid = self.wren()
        start = ("I climbed the 112 steps to the top of the tower. The light was spinning smoothly, and the lens "
                 "was clean. I decided to check the clockwork mechanism while I was up there. ")
        first = start + "I felt a twinge in my left knee. I tightened a few bolts. The view was beautiful. Dolphins."
        again = start + "The mechanism seemed fine, though one small gear looked worn and Bishop was on the slip."
        for note in (first, again):
            self.script(act("note_event", text=note))
            self.engine.tick(cid, "timer")
        life = [e["text"] for e in self.store.feed(cid) if e["type"] == "life"]
        self.assertEqual(len(life), 1)
        self.assertTrue(life[0].endswith("twinge in my left knee."))

    def test_action_written_as_a_call_is_understood(self):
        cid = self.wren()
        self.script('# Wren Halloran\n# note_event({"text": "Walked the causeway at low tide and picked up '
                    'sea glass (green, mostly)."})\n# sleep', act("sleep"))
        before = len(self.model.calls)
        self.assertEqual(self.engine.tick(cid, "timer").actions, ["note_event"])
        self.assertEqual(len(self.model.calls) - before, 2)     # no retry was needed
        self.assertIn("sea glass", self.store.feed(cid)[-1]["text"])

    def test_wake_up_steps_aside_for_a_waiting_chat(self):
        cid = self.wren()
        self.store.add_event(cid, "life", "Polished the lens.")
        self.script(act("note_event", text="Tam was late with the mail boat and blamed the fog."),
                    act("topic_add", text="Ask Rory about the fog"))
        self.engine._chat_waiting[cid] = 1          # as if a chat request were queued on the lock
        before = len(self.model.calls)
        self.engine.tick(cid, "after_chat")
        self.assertEqual(len(self.model.calls) - before, 0)   # no steps, no reflection
        self.engine._chat_waiting[cid] = 0

    def test_lasting_memory_from_a_conversation_comes_back_when_its_subject_does(self):
        cid = self.wren()
        self.script("The ferry leaves Arlow at 8am, 1pm and 6pm. Take the one o'clock.", purpose="chat")
        self.engine.chat(cid, "When does the ferry go?")
        self.store.add_event(cid, "life", "Polished the lens.")
        self.script(json.dumps({"notes": "A visit is coming.", "memories": [
            "The ferry leaves Arlow at 8am, 1pm and 6pm.",          # said in the conversation
            "Rory once sailed to Norway on a trawler."]}), purpose="reflect")   # never said
        self.engine.reflect(cid)
        self.assertEqual([m["text"] for m in self.store.memories(cid)], ["The ferry leaves Arlow at 8am, 1pm and 6pm."])
        self.engine.chat(cid, "How is Bishop today?")
        self.assertNotIn("leaves Arlow", self.system_prompt())
        self.engine.chat(cid, [{"role": "user", "content": "Which ferries could I catch on Monday?"}])
        self.assertIn("- (01 Jan) The ferry leaves Arlow at 8am, 1pm and 6pm.", self.system_prompt())

    def test_a_passing_situation_is_not_kept_and_a_feeling_is_trimmed_from_what_is(self):
        cid = self.wren()
        self.script("Safe travels. The tea will be ready.", purpose="chat")
        self.engine.chat(cid, "I'm on the ferry to Skerry now with new fishing gear to test out. "
                              "Let's fish off the north rocks on Saturday.")
        self.store.add_event(cid, "life", "Fitted the last gear and the old clockwork mechanism turned: the repair is finished.")
        self.script(json.dumps({"notes": "A visit is coming.", "memories": [
            "Rory is on their way to Skerry, bringing new fishing gear to test out, which I'm excited to see",
            "Rory and Wren will fish off the north rocks on Saturday, which I'm looking forward to"],
            "changed": ["I've just finished the repair of the old clockwork mechanism, and I'm feeling satisfied "
                        "with the results"]}), purpose="reflect")
        self.engine.reflect(cid)
        self.assertEqual([m["text"] for m in self.store.memories(cid)],
                         ["Rory and Wren will fish off the north rocks on Saturday.",
                          "I've finished the repair of the old clockwork mechanism."])
        feed = " ".join(e["text"] for e in self.store.feed(cid))
        self.assertNotIn("on their way", feed.split("Will remember", 1)[1])

    def test_settling_a_memory(self):
        from pach.memory import settle
        self.assertIsNone(settle("The ferry is currently an hour late."))
        self.assertIsNone(settle("Rory's coming over in about an hour"))
        # With a day named it is an arrangement, and a lasting state is not a passing one.
        keep = ["Tam Orrin is coming on the Thursday boat with news of Callum.",
                "The lamp is still waiting on a part from the mainland.",
                "I decided to keep the logbook, and I am not sorry."]
        self.assertEqual([settle(k) for k in keep], keep)

    def test_user_can_pin_list_and_forget_memories_without_her_seeing_the_commands(self):
        cid = self.wren()
        before = len(self.model.calls)
        r = self.engine.chat(cid, "!remember Rory's cats are called Biscuit and Mo")
        self.assertIn("will remember", r.reply)
        self.assertIn("* Rory's cats are called Biscuit and Mo.", self.engine.chat(cid, "!memories").reply)
        self.assertEqual(len(self.model.calls), before)                 # no model call, nothing logged as chat
        self.assertFalse([e for e in self.store.feed(cid) if e["type"] == "chat"])
        # A later reflection on the same subject does not overwrite what the user pinned.
        self.engine.chat(cid, "The cats, Biscuit and Mo, knocked a plant over.")
        self.store.add_event(cid, "life", "Polished the lens.")
        self.script(json.dumps({"notes": "n", "memories": ["Rory's cats Biscuit and Mo are called menaces."]}),
                    purpose="reflect")
        self.engine.reflect(cid)
        self.assertEqual(len(self.store.memories(cid)), 1)
        self.engine.chat(cid, [{"role": "user", "content": "!remember Rory's cats are called Biscuit and Mo"},
                               {"role": "assistant", "content": "(PACh: Wren will remember that.)"},
                               {"role": "user", "content": "The cat was sick on the rug."}])
        self.assertIn("called Biscuit and Mo", self.system_prompt())    # recalled on "cat"
        self.assertNotIn("!remember", json.dumps(self.model.calls[-1][2:]))
        # SillyTavern's Auto-Continue asks for more after a short reply; that is not an error.
        before = len(self.model.calls)
        more = self.engine.chat(cid, [{"role": "user", "content": "!memories"},
                                      {"role": "assistant", "content": "(PACh: Wren holds 1 lasting memories)"},
                                      {"role": "system", "content": "[Continue your last message]"}])
        self.assertEqual((more.outcome, more.reply, len(self.model.calls)), ("replied", "", before))
        self.assertIn("forgotten", self.engine.chat(cid, "!forget cats").reply)
        self.assertEqual(self.store.memories(cid), [])

    def test_reworded_note_is_refused(self):
        cid = self.wren()
        first = ("The torn out pages in the 1911 logbook keep nagging at me. I can't stop thinking about what "
                 "might have happened to Edmund Vane's son. Perhaps I should call the archive tomorrow and see "
                 "if they have any information on the district inspector's copy of the logbooks.")
        again = ("I can't stop thinking about the torn out pages in the 1911 logbook. The entry before reads "
                 "'Glass falling. Vane's boy has not come back with the boat.' I wonder what happened to Edmund "
                 "Vane's son. Perhaps I should call the archive tomorrow to see if their copy of the district "
                 "inspector's logbook survives.")
        other = "Bishop hauled out on the slip at low tide and would not move for the supply boat."
        for note in (first, again, other):
            self.script(act("note_event", text=note))
            self.engine.tick(cid, "timer")
        self.assertEqual([e["text"] for e in self.store.feed(cid) if e["type"] == "life"], [first, other])

    def test_note_restating_her_own_chat_reply_is_refused(self):
        cid = self.wren()
        self.script("Everything is in good working order. The clockwork mechanism is still giving me trouble, "
                    "but I'm hoping to have it sorted out soon.", purpose="chat")
        self.engine.chat(cid, "Good morning! How is the lighthouse today?")
        self.script(act("note_event", text="I explain that everything is in good working order and that the "
                                           "clockwork mechanism is still giving me trouble, but I'm hoping to "
                                           "have it sorted out soon"),
                    act("note_event", text="Bishop hauled out on the slip at low tide and would not move."))
        self.engine.tick(cid, "timer")
        life = [e["text"] for e in self.store.feed(cid) if e["type"] == "life"]
        self.assertEqual(life, ["Bishop hauled out on the slip at low tide and would not move."])

    def test_commitment_is_not_made_and_marked_done_in_one_wake_up(self):
        cid = self.wren()
        self.script(act("commitment_add", text="Order the gear from the machinist", to="machinist"),
                    act("commitment_complete", id="c1"))
        self.assertEqual(self.engine.tick(cid, "timer").actions, ["commitment_add"])
        self.assertEqual(len(self.store.open_commitments(cid)), 1)

    def test_wake_up_points_at_an_untouched_part_of_her_life_and_stops_after_two_refusals(self):
        cid = self.wren()
        note = "Spent the morning on the clockwork escapement; the brass gear still will not seat."
        self.script(act("note_event", text=note))
        self.engine.tick(cid, "timer")
        self.script(*[act("note_event", text=note)] * 4)
        before = len(self.model.calls)
        self.engine.tick(cid, "timer")
        self.assertEqual(len(self.model.calls) - before, 2)
        prompt = self.model.calls[-1][2]
        section = prompt.split("A part of your life you have not written about lately: ")[1]
        self.assertNotIn("clockwork", section.splitlines()[0])
        self.assertIn("Write about this instead: " + section.splitlines()[0], prompt)

    def test_what_she_knows_about_the_user_is_added_to_not_rewritten(self):
        cid = self.wren()
        self.engine.chat(cid, "I work at the bait shop in town.")
        self.store.add_event(cid, "life", "Polished the lens.")
        self.script(json.dumps({"notes": "Quiet day.", "about_user": ["Rory works at the bait shop in town"]}),
                    purpose="reflect")
        self.engine.reflect(cid)
        self.engine.chat(cid, "I've got next Monday off, I might come out on the ferry.")
        self.store.add_event(cid, "life", "Bishop was on the slip.")
        self.script(json.dumps({"notes": "A visit to look forward to.", "about_user": [
            "Rory works at a bait shop in town.", "Rory has next Monday off and may come out on the ferry.",
            "I look forward to seeing them."]}), purpose="reflect")
        self.engine.reflect(cid)
        self.assertEqual(self.store.get_relationship(cid, "user")["summary"],
                         "Rory works at the bait shop in town. "
                         "Rory has next Monday off and may come out on the ferry.")
        self.assertNotIn("Quiet day.", self.model.calls[-1][2])     # old notes are not shown to be copied


class VisitTests(Base):
    """Knowing when the user is on the way, there in person, and gone again."""

    wren, system_prompt = ChatTests.wren, ChatTests.system_prompt

    def where(self, cid):
        return self.engine.where(cid)["state"]

    def says(self, cid, text, where=None, minutes=None):
        if where:
            self.script(json.dumps({"where": where, "minutes": minutes}), purpose="presence")
        self.script("Good.", purpose="chat")
        return self.engine.chat(cid, text)

    def feed(self, cid):
        return [e["text"] for e in self.store.feed(cid)]

    def test_setting_off_arriving_and_leaving_are_noticed_from_what_the_user_says(self):
        cid = self.wren()
        self.says(cid, "Hey Wren, I'm on the way out to Skerry now. Just got on board the ferry.", "coming")
        self.assertEqual(self.where(cid), "coming")
        self.assertIn("## Rory is on their way to you", self.system_prompt())
        self.assertIn("did not say when", self.system_prompt())
        self.says(cid, "I think I'll be there in about an hour.", "coming", 55)
        due = parse(self.engine.where(cid)["due_at"])
        self.assertEqual(due, self.clock.now() + timedelta(minutes=60))       # the user's words, not the model's sum
        self.assertIn(f"about {due.astimezone():%H:%M}", self.system_prompt())
        self.assertIn("you are still writing to each other", self.system_prompt())
        self.assertNotIn("is here with you", self.system_prompt())
        self.clock.advance(timedelta(minutes=70))
        self.says(cid, "*comes up the path with a rod case under one arm* Kettle on?", "here")   # no set phrase needed
        self.assertEqual(self.where(cid), "here")
        prompt = self.system_prompt()
        self.assertIn("## Rory is here with you", prompt)
        self.assertIn("talking face to face", prompt)
        self.assertTrue(prompt.rstrip().endswith("not as someone you are writing to."))
        self.assertIn("Rory arrived to visit in person.", self.feed(cid))
        self.clock.advance(timedelta(hours=5))
        self.says(cid, "Right, I have to catch the ferry back. Thank you for the pie.", "away")
        self.assertEqual(self.where(cid), "away")
        self.assertIn("Rory left after a visit of 5 hours.", self.feed(cid))
        self.assertNotIn("is here with you", self.system_prompt())

    def test_the_model_is_only_asked_when_the_message_could_mean_a_move_and_only_believed_with_a_phrase(self):
        cid = self.wren()
        asked = lambda: sum(c[0] == "presence" for c in self.model.calls)
        self.says(cid, "How is the clockwork? I have to go to work soon.")       # leaving, but was never there
        self.assertEqual(asked(), 0)
        self.says(cid, "I wish I was on my way to you.", "same")
        self.assertEqual((asked(), self.where(cid)), (1, "away"))
        self.script(json.dumps({"where": "here", "minutes": None}), purpose="presence")   # an answer nothing backs
        self.says(cid, "I might be heading over next month.")
        self.assertEqual(self.where(cid), "away")
        self.says(cid, "I'm on my way, see you in 2 hours.", "coming")
        self.says(cid, "The sea is rough. Is Bishop on the slip?", "here")        # too early to have walked in
        self.assertEqual(self.where(cid), "coming")

    def test_commands_set_it_directly_and_a_visit_nobody_ended_is_over_after_a_quiet_day(self):
        cid = self.wren()
        before = len(self.model.calls)
        self.assertIn("expected about", self.engine.chat(cid, "!coming 45 minutes").reply)
        self.assertEqual(parse(self.engine.where(cid)["due_at"]), self.clock.now() + timedelta(minutes=45))
        self.assertEqual([w["trigger"] for w in self.store.due_wakeups(self.clock.now() + timedelta(hours=1))
                          if w["trigger"] == "expected"], ["expected"])
        self.assertIn("in person", self.engine.chat(cid, "!here").reply)
        self.assertFalse([w for w in self.store.due_wakeups(self.clock.now() + timedelta(hours=1))
                          if w["trigger"] == "expected"])
        self.assertEqual(len(self.model.calls), before)
        self.clock.advance(timedelta(hours=17))
        self.assertEqual(self.where(cid), "away")
        self.assertIn("is not with Wren", self.engine.chat(cid, "!where").reply)
        self.assertIn("Rory's visit is over; they have gone home.", self.feed(cid))
        self.engine.visits = False
        self.assertIn("turned off", self.engine.chat(cid, "!here").reply)

    def test_she_is_woken_when_the_user_is_due_and_knows_they_are_there_in_her_own_time(self):
        cid = self.wren()
        self.engine.chat(cid, "!coming 30 minutes")
        self.clock.advance(timedelta(minutes=31))
        self.engine.tick(cid, "expected")
        asked = next(c for c in reversed(self.model.calls) if c[0] == "decide")[2]
        self.assertIn("this is about when Rory said they would arrive", asked)
        self.assertIn("they may be about to walk in", asked)
        self.engine.chat(cid, "!here")
        self.assertEqual(self.engine.tick(cid, "expected").outcome, "idle")     # already arrived: nothing to look out for
        self.engine.tick(cid, "timer")
        asked = next(c for c in reversed(self.model.calls) if c[0] == "decide")[2]
        self.assertIn("is staying with you in person", asked)
        self.assertIn("do not write what Rory said or did", asked)


class SpeakingForTheUserTests(Base):
    """Her notes about her own day cannot say what the user did."""

    wren = ChatTests.wren
    CLIMB = ("I lead Rory out of the cottage and up the path towards the lighthouse. Rory is patient and "
             "offers a steadying hand on the winding staircase.")

    def notes(self, cid):
        return [e["text"] for e in self.store.events_of_types(cid, ("life",), 20)]

    def test_a_note_that_has_the_absent_user_there_is_refused(self):
        cid = self.wren()
        self.script(act("note_event", text=self.CLIMB),
                    act("note_event", text="Rory listens intently, asking questions about the old mechanism."))
        self.engine.tick(cid, "timer")
        self.assertEqual(self.notes(cid), [])
        self.assertIn("Rory is not with you", self.model.calls[-1][2])
        # Thinking of them, or writing to them, is her own doing.
        self.script(act("note_event", text="Found the gear catalogue Rory's letter mentioned and marked two pages."))
        self.engine.tick(cid, "timer")
        self.assertEqual(len(self.notes(cid)), 1)

    def test_while_the_user_is_there_her_notes_leave_them_out_altogether(self):
        cid = self.wren()
        self.engine.chat(cid, "!here")
        self.script(act("note_event", text="We sat by the stove with the tea and went through the tackle boxes."),
                    act("topic_add", text="Take Rory up the tower to see the view"))
        self.engine.tick(cid, "timer")
        self.assertEqual(self.notes(cid), ["Rory arrived to visit in person."])
        self.assertIn("happens in your conversation with them", self.model.calls[-1][2])
        self.assertEqual([t["text"] for t in self.store.open_topics(cid)], ["Take Rory up the tower to see the view"])
        self.script(act("note_event", text="Banked the stove and brought in peat before the light went."))
        self.engine.tick(cid, "timer")
        self.assertEqual(len(self.notes(cid)), 2)

    def test_a_quiet_spell_in_a_visit_is_hers_to_break_aloud_once(self):
        cid = self.wren()
        self.engine.chat(cid, "!here")
        self.script("Sit down, the kettle is on.", purpose="chat")
        self.engine.chat(cid, "It's good to be here at last.")
        before = len(self.model.calls)
        self.clock.advance(timedelta(minutes=5))
        self.assertEqual(self.engine.tick(cid, "heartbeat").outcome, "idle")     # still talking
        self.assertEqual(len(self.model.calls), before)

        self.clock.advance(timedelta(minutes=40))
        self.script(act("message_user", text="Come up the tower with me before the light goes."))
        self.assertEqual(self.engine.tick(cid, "heartbeat").actions, ["message_user"])
        purpose, system, asked = self.model.calls[before]
        self.assertEqual(purpose, "decide")                                       # not left to triage
        self.assertIn("it has been quiet between you for 45 minutes", asked)
        self.assertNotIn("- note_event:", system)
        self.assertEqual([m["text"] for m in self.store.undelivered(cid)],
                         ["Come up the tower with me before the light goes."])

        # Not answered, she does not say more; the hour is her own again.
        self.clock.advance(timedelta(hours=1))
        self.script(act("note_event", text="Banked the stove and brought in peat before the light went."))
        self.engine.tick(cid, "timer")
        system, asked = self.model.calls[-1][1:]
        self.assertNotIn("- message_user:", system)
        self.assertNotIn("quiet between you", asked)
        self.assertEqual(len(self.notes(cid)), 2)

    def test_forget_takes_a_wrong_note_off_her_record(self):
        cid = self.wren()
        self.store.add_event(cid, "life", self.CLIMB)
        self.store.add_event(cid, "life", "Trimmed the wick.")
        self.assertIn("(noted) I lead Rory out", self.engine.chat(cid, "!forget steadying hand").reply)
        self.assertEqual(self.notes(cid), ["Trimmed the wick."])


class PauseTests(Base):
    wren = ChatTests.wren

    def test_a_paused_character_has_no_time_of_her_own_until_resumed(self):
        cid = self.wren()
        self.assertIn("is not paused", self.engine.chat(cid, "!resume").reply)
        self.assertIn("is paused", self.engine.chat(cid, "!pause").reply)
        self.assertEqual(self.store.get_character(cid)["status"], "paused")
        before = len(self.model.calls)
        self.script(act("note_event", text="Trimmed the wick and logged the barometer."))
        self.assertEqual(self.engine.tick(cid, "heartbeat").outcome, "paused")
        self.sched.simulate(self.clock.now() + timedelta(hours=5))
        self.assertEqual(len(self.model.calls), before)                      # nothing asked of the model
        self.script("Still here.", purpose="chat")
        self.assertEqual(self.engine.chat(cid, "Are you there?").reply, "Still here.")
        self.assertIn("awake again", self.engine.chat(cid, "!resume").reply)
        self.assertEqual(self.store.get_character(cid)["status"], "active")
        self.sched.simulate(self.clock.now() + timedelta(minutes=5))
        self.assertEqual([e["text"] for e in self.store.events_of_types(cid, ("life",), 5)],
                         ["Trimmed the wick and logged the barometer."])


    def test_the_dashboard_button_pauses_and_resumes(self):
        cid = self.wren()
        server = make_server(self.store, self.engine, port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def press(who, what):
            try:
                with urllib.request.urlopen(urllib.request.Request(
                        f"{base}/api/characters/{who}/{what}", data=b"", method="POST"), timeout=10) as resp:
                    return resp.status, json.load(resp).get("status")
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, None

        try:
            self.assertEqual(press(cid, "pause"), (200, "paused"))
            self.assertEqual(press(cid, "pause"), (200, "paused"))            # pressing twice changes nothing
            self.assertEqual(self.engine.tick(cid, "heartbeat").outcome, "paused")
            self.assertEqual(press(cid, "resume"), (200, "active"))
            self.assertEqual(press(999, "pause")[0], 404)
            self.assertEqual(press("x", "resume")[0], 404)
        finally:
            server.shutdown()
            server.server_close()
        feed = [e["text"] for e in self.store.feed(cid)]
        self.assertEqual((feed.count("Paused."), feed.count("Resumed.")), (1, 1))


class ForgetButtonTests(Base):
    """The dashboard's × on a memory and on a note."""

    wren = ChatTests.wren

    def test_one_memory_or_one_note_is_forgotten_and_nothing_else(self):
        cid = self.wren()
        other = self.store.create_character("Teo", load_card(WREN))
        keep = self.store.add_memory(cid, "Rory's cats are called Biscuit and Mo.", pinned=True)
        wrong = self.store.add_memory(cid, "Rory is on their way to Skerry.")
        theirs = self.store.add_memory(other, "Rory mends clocks.")
        note = self.store.add_event(cid, "life", "I lead Rory up the winding staircase.")
        self.store.add_event(cid, "life", "Trimmed the wick.")
        said = self.store.add_event(cid, "chat", "Wren: Mind the stairs.")
        server = make_server(self.store, self.engine, port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def press(path):
            try:
                with urllib.request.urlopen(urllib.request.Request(
                        f"{base}/api/characters/{path}/forget", data=b"", method="POST"), timeout=10) as resp:
                    return resp.status
            except urllib.error.HTTPError as e:
                with e:
                    return e.code

        try:
            self.assertEqual(press(f"{cid}/memories/{wrong}"), 200)
            self.assertEqual(press(f"{cid}/memories/{wrong}"), 404)       # already gone
            self.assertEqual(press(f"{cid}/memories/{theirs}"), 404)      # another character's
            self.assertEqual(press(f"{cid}/notes/{note}"), 200)
            self.assertEqual(press(f"{cid}/notes/{said}"), 404)           # a line of conversation is not a note
            self.assertEqual(press(f"999/notes/{note}"), 404)
            # Something she said of her own life, taken back by the user; the message itself stays.
            told = self.store.add_told(cid, said, "I have never kept a dog out here.")
            self.assertEqual(press(f"{other}/told/{told}"), 404)          # another character's
            self.assertEqual(press(f"{cid}/told/{told}"), 200)
            self.assertEqual(press(f"{cid}/told/{told}"), 404)
            self.assertEqual(self.store.told(cid), [])
            self.assertTrue(any(e["id"] == said for e in self.store.events_of_types(cid, ("chat",), 5)))
            self.assertEqual(press(f"{cid}/notes/x"), 404)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual([m["id"] for m in self.store.memories(cid)], [keep])
        self.assertEqual([m["id"] for m in self.store.memories(other)], [theirs])
        self.assertEqual([e["text"] for e in self.store.events_of_types(cid, ("life",), 9)], ["Trimmed the wick."])
        self.assertEqual(len(self.store.events_of_types(cid, ("chat",), 9)), 1)


class MarkTests(Base):
    """The dashboard's "More like this" and "Not like this" on what a character wrote."""

    wren = ChatTests.wren
    LIKED = "The oystercatchers came back to the north rocks today, eleven of them, loud as a market."
    DULL = "I checked the generator fuel gauge and wiped down the workbench before lunch again today."

    def test_the_buttons_mark_only_what_is_hers(self):
        cid = self.wren()
        other = self.store.create_character("Teo", load_card(WREN))
        note = self.store.add_event(cid, "life", self.LIKED)
        hers = self.store.add_event(cid, "chat", "Wren: Mind the stairs, they are wet.")
        yours = self.store.add_event(cid, "chat", "Rory: Hello Wren.", provenance="user")
        theirs = self.store.add_event(other, "life", "Swept the hold.")
        server = make_server(self.store, self.engine, port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def press(path):
            try:
                with urllib.request.urlopen(urllib.request.Request(
                        f"{base}/api/characters/{path}", data=b"", method="POST"), timeout=10) as resp:
                    return resp.status
            except urllib.error.HTTPError as e:
                with e:
                    return e.code

        try:
            self.assertEqual(press(f"{cid}/events/{note}/mark/good"), 200)
            self.assertEqual(press(f"{cid}/events/{hers}/mark/bad"), 200)
            self.assertEqual(press(f"{cid}/events/{yours}/mark/good"), 404)     # the user's own line
            self.assertEqual(press(f"{cid}/events/{theirs}/mark/good"), 404)    # another character's note
            self.assertEqual(press(f"{cid}/events/{note}/mark/great"), 404)
            self.assertEqual(press(f"999/events/{note}/mark/good"), 404)
            seen = {e["id"]: e["mark"] for e in self.store.overview(cid)["events"]}
            self.assertEqual((seen[note], seen[hers], seen[yours]), ("good", "bad", None))
            self.assertEqual([e["id"] for e in self.store.overview(cid)["marked"]], [note, hers])
            self.assertEqual(press(f"{cid}/events/{note}/mark/none"), 200)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual([e["id"] for e in self.store.marked(cid)], [hers])
        self.assertEqual(self.store.marked(other), [])

    def test_a_liked_note_is_an_example_and_a_disliked_kind_is_refused(self):
        cid = self.wren()
        self.store.set_mark(cid, self.store.add_event(cid, "life", self.LIKED), "good")
        self.store.set_mark(cid, self.store.add_event(cid, "life", self.DULL), "bad")
        for n in range(14):     # both are long out of her sight
            self.store.add_event(cid, "life", f"Entry {n}: logged barometer reading number {n} in the book.")
        self.clock.advance(timedelta(days=9))
        again = "Before lunch I checked the fuel gauge on the generator, then wiped the workbench down."
        self.script(act("note_event", text=again))
        self.engine.tick(cid, "timer")
        first = self.model.calls[0][2]
        self.assertIn("## Notes of yours that Rory liked best\n- " + self.LIKED, first)
        self.assertIn("## Notes of yours that Rory did not care for\n- " + self.DULL, first)
        self.assertNotIn(again, [e["text"] for e in self.store.events_of_types(cid, ("life",), 30)])
        self.assertIn("Rory did not care for the note like this", self.model.calls[-1][2])

    def test_a_liked_line_is_shown_when_she_answers_and_a_rewritten_one_loses_its_mark(self):
        cid = self.wren()
        liked = self.store.add_event(cid, "chat", "Wren: The lamp and I have an understanding. I polish, it shines.")
        off = self.store.add_event(cid, "chat", "Wren: How can I assist you today?")
        self.store.set_mark(cid, liked, "good")
        self.store.set_mark(cid, off, "bad")
        self.script("Morning, Rory.", purpose="chat")
        self.engine.chat(cid, "Good morning, Wren.")
        system = next(c[1] for c in self.model.calls if "## Who you are" in c[1])
        self.assertIn("## Things you have said that Rory liked best\n- The lamp and I have an understanding.", system)
        self.assertIn("## Things you have said that did not sit well with Rory\n- How can I assist you today?", system)
        self.store.update_event_text(off, "Wren: Kettle is on.")
        self.assertEqual([e["id"] for e in self.store.marked(cid)], [liked])


class PasswordTests(Base):
    """With a password set, nothing is served without it."""

    wren = ChatTests.wren

    def test_every_page_and_button_needs_the_password(self):
        import base64
        cid = self.wren()
        keep = self.store.add_memory(cid, "Rory's cats are called Biscuit and Mo.")
        server = make_server(self.store, self.engine, port=0, password="tide table 9")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def ask(path, auth=None, data=None):
            req = urllib.request.Request(base + path, data=data, headers={"Authorization": auth} if auth else {})
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return resp.status
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, e.headers.get("Content-Type", "")[:9]

        basic = lambda pw: "Basic " + base64.b64encode(f"anyone:{pw}".encode()).decode()
        chat = json.dumps({"model": "Wren", "messages": [{"role": "user", "content": "!memories"}]}).encode()
        try:
            for path in ("/", "/api/state", "/feed", "/memories", "/v1/models"):
                # A page is answered with the sign-in page, anything else with an error; no browser box either way.
                self.assertEqual(ask(path), (401, "applicati" if path.startswith(("/api", "/v1")) else "text/html"), path)
                self.assertEqual(ask(path, "Bearer tide table 9"), 200, path)
                self.assertEqual(ask(path, basic("tide table 9")), 200, path)
            self.assertEqual(ask("/api/state", "Bearer tide table 8")[0], 401)
            self.assertEqual(ask("/api/state", basic(""))[0], 401)
            self.assertEqual(ask(f"/api/characters/{cid}/memories/{keep}/forget", data=b"")[0], 401)
            self.assertEqual(ask(f"/api/characters/{cid}/pause", data=b"")[0], 401)
            self.assertEqual(ask("/v1/chat/completions", data=chat)[0], 401)
            self.assertEqual(ask("/v1/chat/completions", "Bearer tide table 9", chat), 200)   # SillyTavern's API key
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual([m["id"] for m in self.store.memories(cid)], [keep])
        self.assertEqual(self.store.get_character(cid)["status"], "active")


class AloneForDaysTests(Base):
    """What a character left to himself for a week wrote, taken from Teo's feed."""

    SYSTEM = ("Today, I decided to create a more organized system for tracking the maintenance logs and repair "
              "histories of the various systems on the Patient Dray. I started by gathering all the old paper logs "
              "and electronic files into a single digital database.")
    FILLER = ["Patched the seal on the aft locker with the last of the grey tape.",
              "Beat the galley clock at solitaire, twice, and wrote the score on the bulkhead.",
              "Rewound the winch cable in hold two after it kinked on the drum.",
              "Traded three filter cartridges for a sack of onions at the dock market.",
              "Scrubbed the scale out of the kettle with vinegar until it rang.",
              "Found the missing torque wrench inside the spare suit helmet.",
              "Restitched the strap on my duffel where the buckle tore loose.",
              "Logged forty tonnes of ceramic pipe aboard and chalked the tally on the hatch.",
              "Bled the brake line on the cargo sled and topped up the fluid.",
              "Sorted the spare fuses by rating into the old biscuit tin.",
              "Sharpened the galley knives on the stone Hedda gave me.",
              "Swapped the bunk mattress end for end and found a sock.",
              "Oiled the hinges on the wardroom door so it stopped squealing."]

    def setUp(self):
        super().setUp()
        teo = Path(__file__).parent / "samples" / "teo.json"
        self.cid = self.store.create_character("Teo", load_card(teo, user_name="Flynn"),
                                               CharacterConfig(user_name="Flynn"))
        self.at(2, 14)

    def at(self, day, hour):
        from datetime import datetime
        self.clock.set(datetime(2026, 1, day, hour).astimezone())

    def notes(self):
        return [e["text"] for e in self.store.events_of_types(self.cid, ("life",), 200)]

    def note(self, text, trigger="timer"):
        """Have him try to note this. Returns whether it stood, and what he was told if it did not."""
        self.script(act("note_event", text=text))
        self.engine.tick(self.cid, trigger)
        return text in self.notes(), self.model.calls[-1][2]

    def test_a_message_from_the_user_that_never_came_is_refused(self):
        stood, told = self.note("I received a message from Flynn, thanking me for the package delivery and "
                                "expressing their curiosity about the contents.")
        self.assertFalse(stood)
        self.assertIn("no message, reply or call from Flynn", told)
        self.assertFalse(self.note("Spent an hour on the bridge hearing back from Flynn about ship classes.")[0])
        # Once Flynn has actually written, his message is there to think about.
        self.script("Good to hear from you.", purpose="chat")
        self.engine.chat(self.cid, "Hello Teo, how is the run going?")
        self.assertTrue(self.note("Read the message from Flynn again at the galley table and grinned.")[0])

    def test_a_note_from_days_ago_cannot_be_written_again(self):
        self.store.add_event(self.cid, "life", self.SYSTEM)
        for line in self.FILLER:
            self.store.add_event(self.cid, "life", line)
        self.clock.advance(timedelta(days=3))
        stood, told = self.note(self.SYSTEM.replace("Today, I decided", "This afternoon I decided")
                                + " I noticed several recurring issues.")
        self.assertFalse(stood)
        self.assertIn("you already noted this on 02 January", told)

    def test_what_ended_is_kept_in_front_of_him(self):
        self.store.add_event(self.cid, "life", "The tomato plant kept wilting whatever I tried. I carefully "
                                               "removed the dead plant and its pot and cleaned up the galley.")
        for line in self.FILLER:
            self.store.add_event(self.cid, "life", line)
        self.engine.tick(self.cid, "timer")
        self.assertIn("(02 Jan; over, and it stays that way) I carefully removed the dead plant and its pot",
                      self.model.calls[-1][2])
        stood, told = self.note("I check on the tomato plant and find it has grown taller, with new leaves. I "
                                "water it and wipe down the galley counter around the pot.")
        self.assertFalse(stood)
        self.assertIn("that is over. On 02 January you noted", told)
        self.assertTrue(self.note("Sowed another tray of the tomato seed in the galley, a fourth attempt.")[0])

    def test_a_note_has_to_fit_the_clock(self):
        self.at(2, 18)
        stood, told = self.note("I wake up and find a new seedling sprouting in the galley tray.")
        self.assertFalse(stood)
        self.assertIn("you have not just woken up: it is evening", told)
        self.at(2, 20)
        stood, told = self.note("I spend the first part of the morning going through the contract clause by clause.")
        self.assertFalse(stood)
        self.assertIn("it is evening, not morning", told)
        self.at(3, 8)
        self.assertTrue(self.note("I woke to the reclaimer humming and found the galley port fogged over.")[0])

    def test_there_is_no_weather_aboard_a_ship(self):
        from pach.tools import sealed
        text = lambda path: " ".join(str(v) for v in load_card(path, user_name="Flynn").values())
        self.assertTrue(sealed(text(Path(__file__).parent / "samples" / "teo.json")))
        self.assertFalse(sealed(text(WREN)))
        stood, told = self.note("Rain was pelting the hull, so I went up to the bridge to look at the plating.")
        self.assertFalse(stood)
        self.assertIn("there is no 'Rain' where you live", told)

    def test_his_notes_are_in_his_own_voice(self):
        stood, told = self.note("Teo adjusts the lamp settings to give even light. He's hopeful about this batch.")
        self.assertFalse(stood)
        self.assertIn('write it as "I"', told)

    def test_a_thread_is_named_for_what_it_is_and_ends_on_its_own_subject(self):
        from pach.engine import _arc_title
        self.assertEqual(_arc_title(self.SYSTEM), "Decided to create a more organized system")
        self.assertEqual(_arc_title("I began the process of arranging the final details of the package delivery."),
                         "Began the process of arranging the final details")
        self.engine.arc_days = (2, 4)
        self.store.add_arc(self.cid, "Hull survey results",
                           "Corrosion on the port side plating still needs treating.", 1, self.clock.now())
        stood, told = self.note("The parcel for Kesh Landing is sealed, labelled and stowed by the hatch.")
        self.assertFalse(stood)
        self.assertIn("that is about something else", told)
        self.assertEqual(self.store.arcs(self.cid)[0]["status"], "open")


class ServerTests(Base):
    def setUp(self):
        super().setUp()
        self.cid = self.store.create_character("Wren", load_card(WREN))
        self.server = make_server(self.store, self.engine, port=0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def post(self, body):
        req = urllib.request.Request(self.url + "/v1/chat/completions", json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.read().decode()

    def test_models_and_chat(self):
        with urllib.request.urlopen(self.url + "/v1/models", timeout=10) as resp:
            self.assertEqual([m["id"] for m in json.load(resp)["data"]], ["Wren"])
        self.script("Tide's in.", purpose="chat")
        out = json.loads(self.post({"model": "anything", "messages": [{"role": "user", "content": "Hello"}]}))
        self.assertEqual(out["choices"][0]["message"]["content"], "Tide's in.")

    def test_streaming_format(self):
        self.script("Tide's in.", purpose="chat")
        out = self.post({"model": "Wren", "stream": True, "messages": [{"role": "user", "content": "Hello"}]})
        first = json.loads(out.split("\n\n")[0].removeprefix("data: "))
        self.assertEqual(first["choices"][0]["delta"]["content"], "Tide's in.")
        self.assertTrue(out.rstrip().endswith("data: [DONE]"))


class StoryTests(Base):
    """What she has told the user about her own life, and the unfinished things in it moving on."""

    wren, system_prompt = ChatTests.wren, ChatTests.system_prompt

    THREADS = json.dumps({"threads": [
        {"title": "The lens clockwork", "stands": "The brass clockwork is in pieces on the kitchen table, one gear short."},
        {"title": "Callum's letter", "stands": "The letter from Callum is still unopened on the mantel."},
        {"title": "Buying a racehorse", "stands": "She has her eye on a chestnut filly at the Doncaster sales."}]})

    def told(self, cid):
        return [t["text"] for t in self.store.told(cid)]

    def arcs(self, cid):
        return {a["title"]: a for a in self.store.arcs(cid)}

    def test_in_a_group_she_holds_to_what_she_has_said_and_has(self):
        cid = self.wren()
        bo = self.store.create_character("Bo", {"name": "Bo", "description": "A clockmaker."}, CharacterConfig(user_name="Rory"))
        self.script("I've got the old deck with the Corvane ships on the backs, same as ever.", purpose="chat")
        self.engine.chat(cid, "What cards do you have out there?")
        self.store.add_belonging(cid, "a brass spyglass", "from the wreck sale")
        self.clock.advance(timedelta(days=20))
        gid = self.store.add_group("The slip", [cid, bo], "the harbour")
        self.store.add_group_line(gid, "user", "Wren, show Bo your spyglass and your deck of cards.")
        self.script("Here, Bo, have a look.", purpose="chat")
        self.assertEqual(self.engine.group_say(cid, gid).outcome, "replied")
        system = self.model.calls[-1][1]
        self.assertIn("Corvane ships on the backs", system.split("## What you have told people before")[1].split("##")[0])
        self.assertIn("brass spyglass", system)
        self.assertIn("What cards do you have out there?", system.split("## Things you remember from talking with Rory alone")[1].split("##")[0])

    def test_what_she_says_about_her_life_is_kept_and_comes_back_when_it_matters(self):
        cid = self.wren()
        self.script("I've got the old deck with the Corvane ships on the backs, same as ever. "
                    "I might buy a new one someday. Do you still play?", purpose="chat")
        self.engine.chat(cid, "What cards do you have out there?")
        self.assertEqual(self.told(cid), ["I've got the old deck with the Corvane ships on the backs, same as ever."])
        self.assertNotIn("What you have told Rory before", self.system_prompt())
        # A new chat in the client, weeks on: the transcript no longer holds it.
        self.clock.advance(timedelta(days=20))
        self.engine.chat(cid, "Remind me, what deck of cards do you have?")
        section = self.system_prompt().split("## What you have told Rory before")[1].split("##")[0]
        self.assertIn("Corvane ships on the backs", section)
        self.assertIn("Do not contradict them", section)
        self.engine.chat(cid, "How is the weather?")
        self.assertNotIn("What you have told Rory before", self.system_prompt())

    def test_what_the_card_already_says_and_what_is_in_the_transcript_are_not_repeated(self):
        cid = self.wren()
        self.script("I climb the 112 steps of the tower daily and my left knee is bad. "
                    "I keep the spare paraffin in the boathouse loft now.", purpose="chat")
        history = [{"role": "user", "content": "Where do you keep things?"}]
        reply = self.engine.chat(cid, history).reply
        self.assertEqual(self.told(cid), ["I keep the spare paraffin in the boathouse loft now."])
        history += [{"role": "assistant", "content": reply}, {"role": "user", "content": "The paraffin in the loft?"}]
        self.engine.chat(cid, history)
        self.assertNotIn("What you have told Rory before", self.system_prompt())   # still in front of her

    def test_a_regenerated_reply_and_forget_take_what_was_said_with_them(self):
        cid = self.wren()
        history = [{"role": "user", "content": "What cards do you have?"}]
        self.script("I've got a deck with gulls painted on every single card.", purpose="chat")
        self.engine.chat(cid, history)
        self.script("I've got the old deck with the Corvane ships on the backs.", purpose="chat")
        self.engine.chat(cid, history)                    # a swipe
        self.assertEqual(self.told(cid), ["I've got the old deck with the Corvane ships on the backs."])
        self.assertIn("(said) I've got the old deck", self.engine.chat(cid, "!forget corvane").reply)
        self.assertEqual(self.told(cid), [])

    def test_a_note_that_reads_the_card_back_is_not_an_event(self):
        cid = self.wren()
        self.script(act("note_event", text="I have the old brass clockwork in pieces on the kitchen table, missing one gear."),
                    act("note_event", text="I took the clockwork off the kitchen table and found the missing "
                                           "gear had rolled under the stove all along."))
        self.assertEqual(self.engine.tick(cid, "timer").actions, ["note_event"])
        notes = [e["text"] for e in self.store.events_of_types(cid, ("life",), 5)]
        self.assertEqual(len(notes), 1)
        self.assertIn("rolled under the stove", notes[0])
        self.assertIn("how things already were", self.model.calls[-1][2])

    def test_threads_are_taken_from_the_card_once_and_only_what_it_says(self):
        cid = self.wren()
        self.engine.arc_days = (2, 4)
        self.script(self.THREADS, purpose="arcs")
        self.engine.tick(cid, "timer")
        self.assertEqual(sorted(self.arcs(cid)), ["Callum's letter", "The lens clockwork"])   # no racehorse
        self.assertIn("Going on in their life: The lens clockwork; Callum's letter",
                      [e["text"] for e in self.store.feed(cid)])
        self.engine.tick(cid, "timer")
        self.assertEqual([c[0] for c in self.model.calls].count("arcs"), 1)

    def test_a_thread_moves_step_by_step_is_settled_and_something_new_begins(self):
        cid = self.wren()
        self.engine.arc_days = (2, 4)
        self.store.add_arc(cid, "Callum's letter", "The letter from Callum is still unopened on the mantel.",
                           2, self.clock.now())
        self.store.add_event(cid, "life", "I looked at the letter from Callum on the mantel again and left it there.")
        self.script(act("note_event", text="I opened the letter from Callum on the mantel. He is ill and wants to visit."))
        r = self.engine.tick(cid, "heartbeat")
        self.assertEqual(r.actions, ["note_event"])            # not held back as the same subject again
        self.assertEqual([c[0] for c in self.model.calls], ["decide", "decide"])    # a due thread is not triaged away
        self.assertIn("Today something moves forward in one part of your life.\nCallum's letter: The letter from "
                      "Callum is still unopened", self.model.calls[0][2])
        now = self.arcs(cid)["Callum's letter"]
        self.assertEqual((now["beats"], now["status"]), (1, "open"))
        self.assertTrue(now["stands"].startswith("I opened the letter"))
        # It shows in her replies as how things are, whatever the card says.
        self.engine.chat(cid, "Morning.")
        self.assertIn("## Where things stand in your life now", self.system_prompt())
        self.assertIn("- Callum's letter: I opened the letter from Callum", self.system_prompt())
        # Not before its time.
        self.clock.advance(timedelta(days=1))
        self.engine.tick(cid, "timer")
        self.assertNotIn("comes to an end", self.model.calls[-1][2])
        self.clock.advance(timedelta(days=4))
        self.script(act("note_event", text="Callum came on Tam's boat and stayed two nights. We have made our peace."))
        self.engine.tick(cid, "timer")
        self.assertIn("Today one part of your life comes to an end.", self.model.calls[-2][2])
        self.assertEqual(self.arcs(cid)["Callum's letter"]["status"], "resolved")
        self.assertIn("Callum came on Tam's boat and stayed two nights. We have made our peace.",
                      [m["text"] for m in self.store.memories(cid)])
        self.assertTrue(self.store.open_topics(cid)[-1]["text"].startswith("How it ended with Callum's letter"))
        self.assertIn("Settled: Callum's letter", [e["text"] for e in self.store.feed(cid)])
        # Something new begins a few days later, and becomes a thread of its own.
        self.clock.advance(timedelta(days=4))
        self.script(act("note_event", text="A survey boat anchored off the skerry, and its captain asked to see the logbooks."))
        self.engine.tick(cid, "timer")
        self.assertIn("Today something new begins in your life", self.model.calls[-2][2])
        self.assertIn("be about something other than: Callum's letter", self.model.calls[-2][2])
        new = self.arcs(cid)["A survey boat anchored off the skerry"]
        self.assertEqual((new["status"], new["beats"]), ("open", 1))
        # The dashboard gets both.
        view = self.store.overview(cid)
        self.assertEqual([a["status"] for a in view["arcs"]], ["resolved", "open"])

    def test_a_wake_up_that_writes_nothing_leaves_the_thread_for_later(self):
        cid = self.wren()
        self.engine.arc_days = (2, 4)
        self.store.add_arc(cid, "Callum's letter", "Unopened on the mantel.", 3, self.clock.now())
        self.engine.tick(cid, "timer")
        arc = self.store.arcs(cid)[0]
        self.assertEqual(arc["beats"], 0)
        self.assertEqual(arc["next_at"], (self.clock.now() + timedelta(hours=6)).isoformat(timespec="seconds"))


class TalkTests(Base):
    """The chat page: PACh keeps the transcript, so a reply written again or a changed message is
    known for what it is and never guessed at."""

    def setUp(self):
        super().setUp()
        from pach.talk import Talk
        self.cid = self.store.create_character("Ada", {"name": "Ada", "description": "Ada keeps bees."},
                                               CharacterConfig(user_name="Rory"))
        self.talk = Talk(self.store, self.engine)

    def said(self):
        return [e["text"] for e in self.store.events_of_types(self.cid, ("chat",), 20)]

    def shown(self, view=None):
        return [(l["who"], l["text"]) for l in (view or self.talk.view(self.cid))["lines"]]

    def test_a_message_is_answered_and_both_are_kept(self):
        self.assertEqual(self.talk.view(self.cid)["lines"], [])
        self.script("The hives are quiet today.", purpose="chat")
        view = self.talk.send(self.cid, "  How are the bees?  ")
        self.assertEqual(self.shown(view), [("user", "How are the bees?"), ("self", "The hives are quiet today.")])
        self.assertEqual(view["can"], {"voice": False, "again": True, "edit": True})
        self.assertFalse(view["writing"])
        self.assertEqual(self.said(), ["Rory: How are the bees?", "Ada: The hives are quiet today."])
        # Asked again with what it already has, the page is told nothing changed.
        self.assertEqual(self.talk.view(self.cid, view["rev"]), {"rev": view["rev"], "writing": False, "same": True})
        # The same words said twice are two messages, not a reply asked for again.
        self.script("Still quiet.", purpose="chat")
        self.talk.send(self.cid, "How are the bees?")
        self.assertEqual(len(self.said()), 4)
        for bad in ("", "   ", "x" * 8001):
            with self.assertRaises(ValueError):
                self.talk.send(self.cid, bad)

    def test_a_reply_written_again_takes_the_place_of_the_last(self):
        self.script("The hives are quiet today.", "Two swarmed this morning; I have been up a ladder.", purpose="chat")
        first = self.talk.send(self.cid, "How are the bees?")
        again = self.talk.again(self.cid)
        self.assertEqual(self.shown(again), [("user", "How are the bees?"),
                                             ("self", "Two swarmed this morning; I have been up a ladder.")])
        self.assertEqual([l["id"] for l in again["lines"]], [l["id"] for l in first["lines"]])
        self.assertEqual(self.said(), ["Rory: How are the bees?", "Ada: Two swarmed this morning; I have been up a ladder."])

    def test_a_reply_is_written_again_with_a_note(self):
        self.script("I have no son.", "My son is asleep upstairs.\n\n[A reply that follows the direction]", "Asleep still.",
                    purpose="chat")
        first = self.talk.send(self.cid, "Do you have family?")
        again = self.talk.again(self.cid, "  Ada has\n a son ")
        self.assertEqual(self.shown(again), [("user", "Do you have family?"), ("self", "My son is asleep upstairs.")])
        self.assertEqual([l["id"] for l in again["lines"]], [l["id"] for l in first["lines"]])
        self.assertIn("Ada has a son", str(self.model.calls[-1]))
        # Once only, and nowhere on the record.
        self.assertEqual(self.said(), ["Rory: Do you have family?", "Ada: My son is asleep upstairs."])
        self.assertEqual(self.store.memories(self.cid), [])
        self.talk.again(self.cid)
        self.assertNotIn("Ada has a son", str(self.model.calls[-1]))

    def test_a_reply_that_denies_the_note_is_asked_for_again(self):
        self.script("Just me here.", "I have no son.", "My son is asleep upstairs.", purpose="chat")
        self.talk.send(self.cid, "Do you have family?")
        self.assertEqual(self.shown(self.talk.again(self.cid, "Ada has a son"))[-1], ("self", "My son is asleep upstairs."))

    def test_a_note_can_be_remembered(self):
        self.store.add_memory(self.cid, "Her son Kai plays the violin.", True, "user")
        self.script("Just me here.", "My son is upstairs.", "He is asleep.", purpose="chat")
        self.talk.send(self.cid, "Do you have family?")
        self.talk.again(self.cid, "Ada has a son", True)
        self.talk.again(self.cid, "Ada has a son", True)
        # Kept once, and what was already known of him stands.
        self.assertEqual([(m["text"], bool(m["pinned"])) for m in self.store.memories(self.cid)],
                         [("Her son Kai plays the violin.", True), ("Ada has a son.", True)])

    def test_a_note_that_cannot_be_used_changes_nothing(self):
        self.script("Just me here.", "Only me.", purpose="chat")
        self.talk.send(self.cid, "Do you have family?")
        for note, keep in (("x" * 401, False), ("Ada", True)):
            with self.assertRaises(ValueError):
                self.talk.again(self.cid, note, keep)
        self.assertEqual(self.said()[-1], "Ada: Just me here.")
        self.assertEqual(self.store.memories(self.cid), [])
        self.assertEqual(self.shown(self.talk.again(self.cid))[-1], ("self", "Only me."))       # not left waiting

    def test_the_last_message_can_be_changed(self):
        self.script("The hives are quiet today.", "The goats? I keep no goats.", purpose="chat")
        self.talk.send(self.cid, "How are the bees?")
        view = self.talk.edit(self.cid, "How are the goats?")
        self.assertEqual(self.shown(view), [("user", "How are the goats?"), ("self", "The goats? I keep no goats.")])
        self.assertEqual(self.said(), ["Rory: How are the goats?", "Ada: The goats? I keep no goats."])
        self.assertIn("How are the goats?", self.model.calls[-1][2])
        self.assertNotIn("How are the bees?", self.model.calls[-1][2])
        with self.assertRaises(ValueError):
            self.talk.edit(self.cid, "!forget goats")

    def test_one_of_her_lines_can_be_rewritten_by_the_user(self):
        from pach.talk import Busy
        self.script("The hives are quiet today. I lost a queen in March and have not got over it.",
                    "Mostly clover.", purpose="chat")
        self.talk.send(self.cid, "How are the bees?")
        first = self.talk.send(self.cid, "What do they forage on?")
        hers = [l for l in first["lines"] if l["who"] == "self"]
        told = lambda: [t["text"] for t in self.store.told(self.cid)]
        self.assertEqual(told(), ["I lost a queen in March and have not got over it."])
        calls = len(self.model.calls)
        # Not the last line, and not her reply to the last message: any line of hers.
        view = self.talk.reword(self.cid, hers[0]["id"], "  The hives are loud today. I split the big colony in two last week.  ")
        self.assertEqual(len(self.model.calls), calls)                  # nothing is asked of the model
        self.assertEqual(self.shown(view), [("user", "How are the bees?"),
                                            ("self", "The hives are loud today. I split the big colony in two last week."),
                                            ("user", "What do they forage on?"), ("self", "Mostly clover.")])
        self.assertEqual(([l["id"] for l in view["lines"]], view["lines"][1]["ts"]),
                         ([l["id"] for l in first["lines"]], hers[0]["ts"]))
        self.assertNotEqual(view["rev"], first["rev"])                   # an open page takes the change
        # It is what she said, everywhere: the record, what she is held to, and the next prompt.
        self.assertEqual(self.said(), ["Rory: How are the bees?",
                                       "Ada: The hives are loud today. I split the big colony in two last week.",
                                       "Rory: What do they forage on?", "Ada: Mostly clover."])
        self.assertEqual(told(), ["I split the big colony in two last week."])
        self.assertEqual(self.store._one("SELECT COUNT(*) AS n FROM messages WHERE text LIKE '%quiet today%'")["n"], 0)
        self.script("Yes, both halves.", purpose="chat")
        self.talk.send(self.cid, "Are they settling?")
        prompt = " ".join(str(part) for part in self.model.calls[-1])
        self.assertIn("I split the big colony in two", prompt)
        self.assertNotIn("lost a queen", prompt)
        # Saved unchanged, nothing happens. The user's lines, notes and nothing at all are refused.
        same = self.talk.view(self.cid)
        self.assertEqual(self.talk.reword(self.cid, hers[1]["id"], "Mostly clover.")["rev"], same["rev"])
        for line, text in ((first["lines"][0]["id"], "How are the wasps?"), (hers[0]["id"], "   "), (99999, "x"),
                           (hers[0]["id"], "x" * 8001)):
            with self.assertRaises(ValueError):
                self.talk.reword(self.cid, line, text)
        self.talk._writing.add(self.cid)
        with self.assertRaises(Busy):
            self.talk.reword(self.cid, hers[0]["id"], "Not while she is writing.")
        self.talk._writing.discard(self.cid)

    def test_a_message_she_started_can_be_rewritten_too(self):
        self.talk.view(self.cid)
        self.script(act("message_user", text="The first swarm of the year went over the wall at noon."))
        self.engine.tick(self.cid, "timer")
        line = self.talk.view(self.cid)["lines"][-1]
        self.assertTrue(line["started"])
        view = self.talk.reword(self.cid, line["id"], "The first swarm of the year is in the pear tree.")
        self.assertEqual((view["lines"][-1]["text"], view["lines"][-1]["started"]),
                         ("The first swarm of the year is in the pear tree.", True))
        self.assertEqual([m["text"] for m in self.store._all("SELECT text FROM messages WHERE kind='initiated'")],
                         ["The first swarm of the year is in the pear tree."])
        self.assertEqual(len(self.talk.view(self.cid)["lines"]), len(view["lines"]))      # not shown a second time
        self.assertFalse([e for e in self.store.feed(self.cid) if "over the wall at noon" in e["text"]
                          and e["provenance"] == "self" and e["type"] != "action"])

    def test_a_message_she_started_can_be_deleted(self):
        self.script("Quiet today.", purpose="chat")
        self.talk.send(self.cid, "How are the bees?")
        self.clock.advance(timedelta(hours=5))
        text = "The first swarm of the year went over the wall at noon."
        self.script(act("message_user", text=text))
        self.engine.tick(self.cid, "timer")
        line = self.talk.view(self.cid)["lines"][-1]
        self.assertTrue(line["started"])
        with self.assertRaises(ValueError):                    # a reply is not one she started
            self.talk.remove(self.cid, self.talk.view(self.cid)["lines"][1]["id"])
        view = self.talk.remove(self.cid, line["id"])
        self.assertEqual(self.shown(view), [("user", "How are the bees?"), ("self", "Quiet today.")])
        self.assertEqual(len(self.talk.view(self.cid)["lines"]), 2)                       # and it does not come back
        self.assertEqual(self.store.initiated_messages_today(self.cid), 0)
        self.assertFalse([e for e in self.store.feed(self.cid) if "over the wall" in e["text"]])
        self.script("Bring the skep.", purpose="chat")
        self.talk.send(self.cid, "Anything new?")
        self.assertNotIn("over the wall", json.dumps(self.model.calls[-1][1:]))           # she is not shown it
        self.clock.advance(timedelta(hours=5))
        self.script(act("message_user", text=text))
        self.assertNotIn("message_user", self.engine.tick(self.cid, "timer").actions)     # nor sends it again

    def test_habits_on_the_list_are_kept_out(self):
        from pach import habits
        self.assertEqual(habits.strip('"I don\'t know," she says, tugging at the hem of her shirt. "Maybe."',
                                      ["tugs at her shirt"]), '"I don\'t know," she says. "Maybe."')
        self.assertEqual(habits.strip("She gave the rope a tug. The shirt on the line was dry.", ["tugs at her shirt"]),
                         "She gave the rope a tug. The shirt on the line was dry.")
        with self.assertRaises(ValueError):
            habits.check("!!")
        self.script('*She tugs at her shirt.* "Quiet today, the hive is settled."', purpose="chat")
        first = self.talk.send(self.cid, "How are the bees?")
        self.assertIn("tugs at her shirt", self.shown(first)[-1][1])                 # nothing on the list yet
        self.store.change_card(self.cid, {"habits": "tugs at her shirt"}, "test")
        self.script('*Ada tugged her shirt again.* "The swarm went over the wall at noon."', purpose="chat")
        view = self.talk.send(self.cid, "And the swarm?")
        self.assertEqual(self.shown(view)[-1], ("self", '"The swarm went over the wall at noon."'))
        shown_to_her = json.dumps(self.model.calls[-1][2])
        self.assertIn("hive is settled", shown_to_her)                               # her earlier line, without it
        self.assertNotIn("tugs at her shirt", shown_to_her)
        self.assertIn("tugs at her shirt", self.shown(view)[1][1])                   # the page keeps what she wrote

    def test_habits_that_keep_coming_back_are_suggested(self):
        from pach import habits
        lines = ['*She tugs at her shirt.* "Morning."', '"Hello," she says, tugging at her shirt.',
                 '*Ada tugged at her shirt and smiled.* "Rain."', '"Fine." *She pours the tea.*']
        ideas = habits.suggest(lines, names=("Ada", "Rory"))
        self.assertEqual([(i["phrase"], i["count"], i["of"]) for i in ideas], [("tugs at her shirt", 3, 4)])
        self.assertEqual(habits.suggest(lines, ["tugging on her shirt"]), [])        # already on the list
        self.assertEqual(habits.suggest(lines[:2]), [])                              # too few to call a habit

    def test_a_reply_is_her_words_only_with_no_names_in_front(self):
        from pach import habits
        own = lambda raw, **k: habits.own_words(raw, "Ada Lovelace", ["Rory"], **k)
        for raw in ("I: The kettle is on.", "Ada: The kettle is on.", "**Ada Lovelace:** The kettle is on.",
                    "Ada: I: The kettle is on.", '"Ada": The kettle is on.'):
            self.assertEqual(own(raw), "The kettle is on.", raw)
        self.assertEqual(own("The kettle is on.\n\nRory: Lovely, thanks.\n\nAda: Sit down."), "The kettle is on.")
        self.assertEqual(own("*She looks up.*\nAda: Sit down."), "*She looks up.*\nSit down.")
        self.assertEqual(own("Rory: I walk in."), "")                  # all of it theirs: asked again
        self.assertEqual(own("Rory: I walk in.", keep=True), "I walk in.")
        self.assertEqual(own("I said to Rory: sit down. Ada: that was me."), "I said to Rory: sit down. Ada: that was me.")

        self.script("I: The kettle is on, come in out of the rain.\n\nRory: Thanks, I will.\n\nAda: Good.", purpose="chat")
        view = self.talk.send(self.cid, "Hello")
        self.assertEqual(self.shown(view)[-1], ("self", "The kettle is on, come in out of the rain."))
        # A reply written wholly as the user is not sent: she is asked again.
        self.script("Rory: I take off my coat and sit by the fire.", purpose="chat")
        self.script("Take your coat off and sit by the fire.", purpose="chat")
        view = self.talk.send(self.cid, "It is pouring out there")
        self.assertEqual(self.shown(view)[-1], ("self", "Take your coat off and sit by the fire."))
        self.assertIn("## Whose words", self.model.calls[-1][1])

    def test_words_written_as_the_user_are_never_sent_as_hers(self):
        from pach import engine
        for theirs in ("I missed you, Ada.", "Ada, are you still there?", "That was a long day. Ada, can you hear me?"):
            self.assertTrue(engine._spoken_to(theirs, "Ada Lovelace"), theirs)
        for hers in ("I missed you, Rory.", "*Ada, still smiling, sets down the cup.* Sit.", "They call me Ada, mostly.",
                     "Ada is what my mother called me."):
            self.assertFalse(engine._spoken_to(hers, "Ada Lovelace"), hers)
        # With no name in front of it, but said to her: asked again, and told whose turn it is.
        self.script("I have been thinking about you all day, Ada. I walked home in the rain.", purpose="chat")
        self.script("You walked home in that? Come and get warm.", purpose="chat")
        view = self.talk.send(self.cid, "I walked home in the rain")
        self.assertEqual(self.shown(view)[-1], ("self", "You walked home in that? Come and get warm."))
        self.assertIn("You wrote Rory's side of the conversation", self.model.calls[-1][1])
        # Three times under the user's name: nothing is sent as hers. Their message stays to ask again.
        for _ in range(3):
            self.script("Rory: I hang my coat by the door and sit down.", purpose="chat")
        before = len([e for e in self.store.feed(self.cid) if e["type"] == "chat" and e["provenance"] == "self"])
        self.talk.send(self.cid, "Is the fire lit?")
        said = [e["text"] for e in self.store.feed(self.cid) if e["type"] == "chat" and e["provenance"] == "self"]
        self.assertEqual(len(said), before)
        self.assertFalse(any("hang my coat" in t for t in said))
        # And a message she starts herself is not sent if it is written under their name.
        sent = len(self.store.outbox(self.cid))
        self.script(json.dumps({"reason": "thinking of them", "action": "message_user",
                                "args": {"text": "Rory: I was just thinking of you."}}),
                    json.dumps({"reason": "done", "action": "sleep"}), purpose="decide")
        self.engine.tick(self.cid, "timer")
        self.assertEqual(len(self.store.outbox(self.cid)), sent)

    def test_what_was_read_for_the_last_reply_does_not_have_to_be_read_again(self):
        from pach import engine
        from pach.models import ModelError, OpenAICompatBackend
        # One reply to the next, the request begins the same: what changes comes after the conversation.
        self.script("It has been turning since six, and not a tooth out of place.",
                    "Every last one, and stacked in order on the bench.", purpose="chat")
        self.talk.send(self.cid, "Is the engine running today?")
        first_head, first_turns = self.model.heads[-1], json.loads(self.model.calls[-1][2])
        self.clock.advance(timedelta(minutes=7))
        self.store.set_mood(self.cid, "pleased with the morning's work")
        self.talk.send(self.cid, "And the cards, are they punched?")
        head, turns = self.model.heads[-1], json.loads(self.model.calls[-1][2])
        self.assertEqual(head, first_head)
        self.assertEqual(turns[:len(first_turns)], first_turns)
        self.assertIn("## Who you are", head)
        for changing in ("## Now", "## Before you answer"):
            self.assertNotIn(changing, head)
            self.assertIn(changing, self.model.calls[-1][1])
        # A long conversation lets its oldest messages go a stretch at a time, not one with every reply.
        talk = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"{i} " + "word " * 100} for i in range(61)]
        starts = [engine._recent(talk[:n])[0]["content"].split()[0] for n in range(41, 62, 2)]
        self.assertLessEqual(len(set(starts)), 4)
        self.assertTrue(all(engine._recent(talk[:n])[0]["role"] == "user" for n in range(1, 62, 2)))
        self.assertTrue(all(8_000 <= sum(len(m["content"]) for m in engine._recent(talk[:n])) <= 13_000 for n in range(41, 62, 2)))
        self.assertEqual(engine._recent(talk[:9]), talk[:9])
        # To the server it goes just ahead of the newest message; one that refuses that gets it all first.
        sent = []

        def post(messages, *a, **k):
            sent.append([m["role"] for m in messages])
            if refuse[0] and sent[-1].count("system") > 1:
                raise ModelError("HTTPError: HTTP Error 400: Bad Request")
            return ModelReply("Yes.", 5)
        from pach.models import ModelReply
        refuse = [False]
        backend = OpenAICompatBackend("http://model.invalid/v1", "local")
        backend._post = post
        said = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}, {"role": "user", "content": "c"}]
        backend.chat("Who you are.", said, late="The hour.")
        self.assertEqual(sent[-1], ["system", "user", "assistant", "system", "user"])
        refuse[0] = True
        backend.chat("Who you are.", said, late="The hour.")
        self.assertEqual(sent[-1], ["system", "user", "assistant", "user"])
        backend.chat("Who you are.", said, late="The hour.")
        self.assertEqual(len(sent), 4)             # and it is not tried that way again

    def test_she_does_not_deny_someone_the_card_gives_her(self):
        from pach import engine
        self.store.add_memory(self.cid, "Ada has a son named Wesley, four years old, with her ex Dana.", True, "user")
        has = self.engine._has(self.store.get_character(self.cid))
        said = lambda t: [d[1] for d in engine._denied(t, has)]
        self.assertEqual(said("I'm sorry, but that's not true. I don't have a son."), ["son"])
        self.assertEqual(said("I don't have kids, Rory."), ["kid"])
        self.assertEqual(said("I'm not a mother."), ["mother"])
        for fine in ("I don't have time for this today.", "My son hates the engine.", "I never had a brother.",
                     "You don't have a son, do you?"):
            self.assertEqual(said(fine), [], fine)

        self.script("I'm sorry, but that's not true. I don't have a son, and I would remember one.", purpose="chat")
        self.script("Wesley is with Dana this week. I have him again on Wednesday.", purpose="chat")
        view = self.talk.send(self.cid, "How is your son Wesley doing?")
        self.assertEqual(self.shown(view)[-1], ("self", "Wesley is with Dana this week. I have him again on Wednesday."))
        self.assertIn("Get this right", self.model.calls[-1][1])
        self.assertIn("Ada has a son named Wesley", self.model.calls[-1][1])
        # Said three times over, the denial is still not what she is left saying, nor held to afterwards.
        for _ in range(3):
            self.script("He has been asking after the engine all week. I don't have a son, though.", purpose="chat")
        view = self.talk.send(self.cid, "And your boy, is he well?")
        self.assertEqual(self.shown(view)[-1], ("self", "He has been asking after the engine all week."))
        self.assertFalse([t for t in self.store.told(self.cid) if "don't have a son" in t["text"]])

    def test_starting_over_keeps_the_card_and_settings_and_nothing_she_has_lived(self):
        from pach.serve import make_server
        import threading, urllib.request, urllib.error
        self.script("The kettle is on, and I have a brass compass on the shelf these days.", purpose="chat")
        self.talk.send(self.cid, "Hello Ada, I keep bees.")
        pinned = self.store.add_memory(self.cid, "Ada has a son named Wesley.", True, "user")
        self.store.add_memory(self.cid, "Rory keeps bees.")
        self.store.add_told(self.cid, None, "I have a brass compass on the shelf these days.")
        self.store.change_card(self.cid, {"habits": "tugs her sleeve"}, "edited on the dashboard")
        self.store.set_limits(self.cid, {"daily_message_cap": 3})
        other = self.store.create_character("Bo", self.store.get_character(self.cid)["seed_card"])
        self.store.add_event(other, "peer", "Ada: Hello Bo.", meta={"with": self.cid})
        self.store.add_event(other, "life", "Swept the yard.")
        card = self.store.get_character(self.cid)["seed_card"]
        server = make_server(self.store, self.engine, port=0, talk=self.talk)
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def post(body, kind="application/json"):
            request = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/api/characters/{self.cid}/startover",
                                             data=body, method="POST", headers={"Content-Type": kind})
            try:
                with urllib.request.urlopen(request, timeout=10) as resp:
                    return resp.status
            except urllib.error.HTTPError as e:
                with e:
                    return e.code

        try:
            for bad in (b'{}', b'{"name": "ada"}', b'{"name": "Bo"}', b'nonsense', b'{"name": "Ada", "keep_pinned": "no"}'):
                self.assertEqual(post(bad), 400, bad)
            self.assertEqual(post(b'{"name": "Ada"}', "text/plain"), 415)
            self.assertTrue(self.store.told(self.cid))                       # nothing done yet
            self.assertEqual(post(b'{"name": "Ada"}'), 200)
            after = self.store.get_character(self.cid)
            self.assertEqual(after["seed_card"], card)                       # habits and all
            self.assertEqual(after["config"].daily_message_cap, 3)
            self.assertEqual([m["id"] for m in self.store.memories(self.cid)], [pinned])
            self.assertEqual(self.store.told(self.cid), [])
            self.assertEqual(self.store.events_of_types(self.cid, ("chat", "life", "observation"), 50), [])
            self.assertEqual(self.store.identity(self.cid)["notes"], "")
            self.assertEqual([e["text"] for e in self.store.events_of_types(other, ("peer", "life"), 50)], ["Swept the yard."])
            # She can be talked to again at once, and woken.
            self.script("Hello. Have we met?", purpose="chat")
            self.assertEqual(self.shown(self.talk.send(self.cid, "Hello"))[-1], ("self", "Hello. Have we met?"))
            self.assertNotIn("compass", self.model.calls[-1][1])
            self.assertEqual(post(b'{"name": "Ada", "keep_pinned": false}'), 200)
            self.assertEqual(self.store.memories(self.cid), [])
        finally:
            server.shutdown()
            server.server_close()

    def test_a_stock_feeling_is_kept_out_of_post_after_post(self):
        from pach import habits
        posts = ["The kettle boiled over. My heart flutters with excitement as I set out the cups.",
                 "A letter came from the coast. My heart flutters with excitement at the thought of opening it.",
                 "I mended the gate, my heart fluttering with excitement."]
        found = habits.stock(posts)
        self.assertIn("heart flutters", found)
        self.assertEqual([habits.lean(p, found) for p in posts],
                         ["The kettle boiled over. I set out the cups.", "A letter came from the coast.", "I mended the gate."])
        for said, left in (("As I open the crate, my heart flutters with excitement.", "I open the crate."),
                           ("It held. My heart flutters with excitement, knowing I can go.", "It held."),
                           ("My heart flutters with excitement.", ""), ("My heart flutters when Nkechi signs the papers.", "Nkechi signs the papers."),
                           ("Nothing came today.", "Nothing came today.")):
            self.assertEqual(habits.lean(said, found), left)
        # What her life is about comes up again, and may.
        self.assertEqual(habits.stock(["The brass compass is on the shelf by the door.", "I cleaned the brass compass on the shelf."]), [])

        for p in posts[:2]:
            self.store.add_event(self.cid, "life", p, None)
            self.clock.advance(timedelta(hours=5))
        # The model is not shown it, is asked not to write it, and has it cut if it does.
        self.script(act("note_event", text="My heart flutters with excitement."),
                    act("note_event", text="The swarm settled in the old pear tree. My heart flutters with excitement as I fetch the ladder."))
        self.engine.tick(self.cid, "timer")
        asked = next(c for c in self.model.calls if c[0] == "decide")[2]
        self.assertIn("A letter came from the coast.", asked)
        self.assertNotIn("flutters", asked)
        self.assertIn("heart flutters", self.model.left_out)
        self.assertIn("a feeling you have written of in the same words lately", self.model.calls[-1][2])
        last = lambda: self.store.events_of_types(self.cid, ("life",), 1)[0]["text"]
        self.assertEqual(last(), "The swarm settled in the old pear tree. I fetch the ladder.")
        # Nor does it reach the chat, and her habits to drop hold for posts as well.
        self.script("Fine, thank you.", purpose="chat")
        self.talk.send(self.cid, "How was your day?")
        self.assertNotIn("flutters", self.model.calls[-1][1])
        self.store.change_card(self.cid, {"habits": "hums a tune"}, "edited")
        self.script(act("note_event", text="Old Marsh walked by at noon with his dog, humming a tune."))
        self.clock.advance(timedelta(hours=5))
        self.engine.tick(self.cid, "timer")
        self.assertEqual(last(), "Old Marsh walked by at noon with his dog.")

    def test_a_stock_feeling_is_kept_out_of_her_replies_however_it_is_put(self):
        from pach import habits
        said = lambda text, message: (self.script(text, purpose="chat"), self.shown(self.talk.send(self.cid, message))[-1][1])[1]
        first = '*My heart flutters with excitement as I look up.* "The bees are home."'
        self.assertEqual(said(first, "How are the bees?"), first)              # once is no habit
        for n, line in enumerate(("The kettle has gone cold on me.", "Old Marsh brought the post up late.", "I mended two frames.",
                                  "There is honey to jar tomorrow.", "The wind has gone round to the north.")):
            said(line, f"Tell me one more thing, number {n}.")
        # Six replies on and in other words, it is that again.
        self.assertEqual(said('*My heart is fluttering in anticipation.* "The swarm went over the wall at noon."', "And the swarm?"),
                         '"The swarm went over the wall at noon."')
        # Told of once in a post and once in a reply counts as well, and then the model is not shown it.
        self.store.add_event(self.cid, "life", "A parcel came. My heart flutters with excitement when I cut the string.", None)
        self.assertEqual(said("The rain has come on again.", "And the weather?"), "The rain has come on again.")
        self.assertNotIn("flutter", self.model.calls[-1][1] + self.model.calls[-1][2])
        self.assertIn("heart flutters", self.model.banned[-1])
        self.assertIn('*I look up.* \\"The bees are home.\\"', self.model.calls[-1][2])     # the rest of it still is
        # A message she starts is held to it too.
        self.script(act("message_user", text="My heart flutters with excitement. The honey is jarred, all forty pounds of it."))
        self.clock.advance(timedelta(hours=5))
        self.engine.tick(self.cid, "timer")
        self.assertEqual(self.store.outbox(self.cid)[-1]["text"], "The honey is jarred, all forty pounds of it.")
        # People ask after each other, and talk about hearts when that is the subject.
        self.assertEqual(habits.stock([], (), ["I hope you are feeling better today.", "Are you feeling better?"]), [])
        lines = ["The heart surgery went well.", "She is home from her heart surgery."]
        self.assertEqual(habits.stock([], (), lines, "How did the heart surgery go?"), [])

    def test_a_server_that_cannot_leave_phrases_out_is_asked_without(self):
        from pach.models import ModelError, ModelReply, OpenAICompatBackend
        backend, sent = OpenAICompatBackend("http://model.invalid/v1", "local"), []

        def post(messages, max_tokens, schema, temperature=None, extra=None):
            sent.append(extra)
            if extra:
                raise ModelError("HTTPError: HTTP Error 422: Unprocessable")
            return ModelReply("{}", 1)
        backend._post = post
        backend.complete("decide", "s", "u", banned=["heart flutters"])
        self.assertEqual(sent, [{"banned_tokens": ["heart flutters"]}, None])

    def test_a_phrase_she_repeats_rests_for_five_replies(self):
        from pach import habits
        from pach.models import ModelError, ModelReply, OpenAICompatBackend
        earlier = ['*She tugs at her shirt and looks at Rory.* "The hive is settled."']
        self.assertEqual(habits.repeated('*She tugs at her shirt, then looks at Rory.* "About the brass compass on the shelf."',
                                         earlier + ['"The brass compass on the shelf is fine."'], ("Ada", "Rory"),
                                         "How is the brass compass?"),
                         ["tugs at her shirt", "looks at Rory"])           # not what the talk is about
        self.assertEqual(habits.repeated('"I think it is fine." *She nods.*', earlier), [])
        resting = lambda: [(r["phrase"], r["left"]) for r in self.store.resting(self.cid)]
        self.script('*She tugs at her shirt.* "Quiet today, the hive is settled."', purpose="chat")
        self.talk.send(self.cid, "How are the bees?")
        self.assertEqual(resting(), [])
        self.script('*She tugs at her shirt.* "The swarm went over the wall at noon."', purpose="chat")
        self.talk.send(self.cid, "And the swarm?")
        self.assertEqual(self.model.banned[-1], [])
        self.assertEqual(resting(), [("tugs at her shirt", 5)])
        # The model server is asked to leave it out. This one writes it anyway, so it is cut.
        self.script('*She tugs at her shirt.* "Rain is coming in from the west by evening."', purpose="chat")
        view = self.talk.send(self.cid, "What about the weather?")
        self.assertEqual(self.model.banned[-1], ["tugs at her shirt"])
        self.assertEqual(self.shown(view)[-1], ("self", '"Rain is coming in from the west by evening."'))
        self.assertEqual(resting(), [("tugs at her shirt", 4)])
        for n, line in enumerate(("The kettle has gone cold on me.", "Old Marsh brought the post up late.",
                                  "I mended two frames before breakfast.", "There is honey to jar tomorrow.")):
            self.script(line, purpose="chat")
            self.talk.send(self.cid, f"Tell me one more thing, number {n}.")
        self.assertEqual(self.model.banned[-1], ["tugs at her shirt"])     # the fifth reply it is kept out of
        self.assertEqual(resting(), [])
        self.script("Nothing else comes to mind just now.", purpose="chat")
        self.talk.send(self.cid, "Anything else at all?")
        self.assertEqual(self.model.banned[-1], [])                        # and then it is let back
        # A message she starts is held to the same list, and counts as a reply gone by.
        self.store.rest_phrases(self.cid, ["mended two frames"], 5)
        self.script(act("message_user", text="I mended two frames."),
                    act("message_user", text="I mended two frames this morning, and the smoker is cleaned out ready."))
        self.clock.advance(timedelta(hours=5))
        self.engine.tick(self.cid, "timer")
        self.assertIn("said this too often lately: \"mended two frames\"", self.model.calls[-1][2])
        self.assertEqual(self.store.outbox(self.cid)[-1]["text"], "The smoker is cleaned out ready.")
        self.assertEqual(resting(), [("mended two frames", 4)])
        self.store.lift_resting(self.cid, phrase="mended two frames")
        # What goes to the model server: KoboldCpp's field, added to any set by hand; without it if refused.
        backend = OpenAICompatBackend("http://model.invalid/v1", "local", chat_params={"banned_tokens": ["ministrations"]})
        sent = []

        def post(messages, max_tokens, schema, temperature=None, extra=None):
            sent.append(extra)
            if "tugs" in str((extra or {}).get("banned_tokens")) and len(sent) > 1:
                raise ModelError("HTTPError: HTTP Error 400: Bad Request")
            return ModelReply("Fine.", 1)
        backend._post = post
        backend.chat("You are Ada.", [{"role": "user", "content": "Hi"}], banned=["tugs at her shirt"])
        self.assertEqual(sent[-1]["banned_tokens"], ["ministrations", "tugs at her shirt"])
        self.assertEqual(backend.chat("You are Ada.", [{"role": "user", "content": "Hi"}], banned=["tugs"]).text, "Fine.")
        self.assertEqual(sent[-1], {"banned_tokens": ["ministrations"]})

    def test_what_she_is_given_is_kept_and_comes_back(self):
        from pach import things
        self.assertEqual(things.read("got: a brass compass, a present from Rory"),
                         ("got", "brass compass", "a present from Rory"))
        self.assertEqual(things.read("gone: the red umbrella, left on the ferry")[:2], ("gone", "red umbrella"))
        self.assertFalse(things.is_thing("good idea") or things.is_thing("cup of tea"))
        self.script("Oh, a brass compass! Thank you, I will keep it by the hives.", purpose="chat")
        self.talk.send(self.cid, "I brought you a present: a brass compass that was my grandfather's.")
        self.script(json.dumps({"notes": "I was given a compass and I am glad of it.", "about_user": [], "developments": [],
                                "memories": [], "changed": [], "cites": [],
                                "things": ["got: a brass compass, it was Rory's grandfather's", "got: a silver flute",
                                           "got: a warm feeling", "got: the brass compass"]}), purpose="reflect")
        self.assertTrue(self.engine.reflect(self.cid))
        have = self.store.belongings(self.cid)
        self.assertEqual([(h["name"], h["source"]) for h in have], [("brass compass", "user")])   # said, a thing, once
        self.clock.advance(timedelta(hours=6))
        self.script("It is on the shelf.", purpose="chat")
        self.talk.send(self.cid, "Do you still have that compass?")
        system = self.model.calls[-1][1]
        self.assertIn("## Things of yours", system)
        self.assertIn("brass compass (Rory gave it to you", system)
        self.script("Fine, thank you.", purpose="chat")
        self.talk.send(self.cid, "How was the weather today?")
        self.script("Six hives, all busy.", purpose="chat")
        self.talk.send(self.cid, "And how many hives are there now?")
        self.assertNotIn("## Things of yours", self.model.calls[-1][1])                  # nothing touches on it
        self.clock.advance(timedelta(days=4))
        self.engine._ripen(self.store.get_character(self.cid))
        self.assertTrue([t for t in self.store.open_topics(self.cid) if "brass compass" in t["text"]])
        self.script("I am sorry, it went over the side.", purpose="chat")
        self.talk.send(self.cid, "Shall we take the compass out on the boat?")
        self.script(json.dumps({"notes": "I lost the compass and I am sorry for it.", "about_user": [], "developments": [],
                                "memories": [], "changed": [], "cites": [],
                                "things": ["gone: the brass compass, lost over the side"]}), purpose="reflect")
        self.engine.reflect(self.cid)
        self.assertEqual(self.store.belongings(self.cid), [])
        self.assertEqual(self.store.belongings(self.cid, gone=True)[0]["gone_how"], "lost over the side")

    def test_a_reply_that_never_came_can_be_asked_for_again(self):
        from pach.models import ModelError
        working = self.model.chat

        def down(*a, **k):
            raise ModelError("ConnectionRefusedError: [Errno 111] Connection refused")
        self.model.chat = down
        view = self.talk.send(self.cid, "How are the bees?")
        self.assertIn("Errno 111", view["failed"])
        self.assertEqual(self.shown(view), [("user", "How are the bees?")])
        self.assertEqual(view["can"], {"voice": False, "again": True, "edit": True})
        self.assertFalse(view["writing"])
        self.model.chat = working
        self.script("Quiet today.", purpose="chat")
        self.assertEqual(self.shown(self.talk.again(self.cid)), [("user", "How are the bees?"), ("self", "Quiet today.")])
        self.assertEqual(self.said(), ["Rory: How are the bees?", "Ada: Quiet today."])     # on record once

    def test_commands_are_answered_by_pach_and_never_shown_to_her(self):
        view = self.talk.send(self.cid, "!remember Rory is allergic to bee stings")
        self.assertEqual(self.shown(view), [("user", "!remember Rory is allergic to bee stings"),
                                            ("note", "Ada will remember that.")])
        self.assertEqual(view["can"], {"voice": False, "again": False, "edit": False})
        self.assertEqual(self.model.calls, [])
        self.script("Quiet today.", purpose="chat")
        self.talk.send(self.cid, "How are the bees?")
        self.assertNotIn("!remember", self.model.calls[-1][2])
        self.assertNotIn("will remember that", self.model.calls[-1][2])

    def test_a_message_she_started_turns_up_in_the_conversation(self):
        self.script("Quiet today.", purpose="chat")
        self.talk.send(self.cid, "How are the bees?")
        self.clock.advance(timedelta(hours=5))
        self.store.add_message(self.cid, "out", "initiated", "A swarm has settled in your pear tree. Come and look.")
        view = self.talk.view(self.cid)
        self.assertEqual(self.shown(view)[-1], ("self", "A swarm has settled in your pear tree. Come and look."))
        self.assertTrue(view["lines"][-1]["started"])
        self.assertEqual(view["can"], {"voice": False, "again": False, "edit": False})      # nothing of the user's to write again
        self.assertEqual(len(self.talk.view(self.cid)["lines"]), 3)          # shown once
        self.script("Bring the skep.", purpose="chat")
        self.talk.send(self.cid, "On my way.")
        self.assertIn("pear tree", json.dumps(self.model.calls[-1][1:]))     # she knows what is being answered

    def test_a_first_meeting_opens_with_the_cards_greeting(self):
        card = {"name": "Bo", "description": "Bo.", "first_mes": "*Bo looks up from the forge.* You are early."}
        bo = self.store.create_character("Bo", card, CharacterConfig(user_name="Rory"))
        self.assertEqual(self.shown(self.talk.view(bo)), [("self", "*Bo looks up from the forge.* You are early.")])
        self.assertEqual(len(self.talk.view(bo)["lines"]), 1)

    def test_someone_she_already_knows_finds_the_last_of_what_was_said(self):
        # Talked to in SillyTavern before the page existed: no greeting, the end of that conversation,
        # and only what she wrote on her own in the last day.
        card = {"name": "Eve", "description": "Eve.", "first_mes": "*Eve looks up.* You are early."}
        eve = self.store.create_character("Eve", card, CharacterConfig(user_name="Rory"))
        asked = []
        for n in range(1, 6):
            self.clock.advance(timedelta(minutes=5))
            self.script(f"Answer number {n} it is, then.", purpose="chat")
            asked += [{"role": "user", "content": f"Question number {n}, asked at some length?"}]
            self.engine.chat(eve, asked)
            asked += [{"role": "assistant", "content": f"Answer number {n} it is, then."}]
        self.clock.advance(timedelta(hours=1))
        self.store.add_message(eve, "out", "initiated", "Are you coming by this week?")
        self.clock.advance(timedelta(days=3))
        self.store.add_message(eve, "out", "initiated", "The kiln is lit, if you want to see it.")
        view = self.talk.view(eve)
        self.assertEqual(self.shown(view), [
            ("user", "Question number 3, asked at some length?"), ("self", "Answer number 3 it is, then."),
            ("user", "Question number 4, asked at some length?"), ("self", "Answer number 4 it is, then."),
            ("user", "Question number 5, asked at some length?"), ("self", "Answer number 5 it is, then."),
            ("self", "The kiln is lit, if you want to see it.")])
        self.assertLess(view["lines"][0]["ts"], view["lines"][-1]["ts"])        # each keeps the time it was said
        self.assertEqual(len(self.talk.view(eve)["lines"]), 7)                   # brought over once
        self.clock.advance(timedelta(days=2))
        self.assertEqual(len(self.talk.view(eve)["lines"]), 7)                   # and the older message never follows
        before = len(self.store.events_of_types(eve, ("chat",), 50))
        self.script("Then come and see it.", purpose="chat")
        self.talk.send(eve, "On my way.")
        self.assertEqual(len(self.store.events_of_types(eve, ("chat",), 50)), before + 2)
        self.assertIn("Answer number 5", json.dumps(self.model.calls[-1][1:]))

    def test_the_budget_running_out_is_said_plainly(self):
        self.store.charge(self.cid, "chat", 2_000_000, "chat", None)
        view = self.talk.send(self.cid, "Hello?")
        self.assertEqual(view["lines"][-1]["who"], "note")
        self.assertIn("used today's chat budget", view["lines"][-1]["text"])
        self.assertNotIn("failed", view)

    def test_the_page_talks_to_it_over_http(self):
        server = make_server(self.store, self.engine, port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}/api/characters/"

        def call(path, body=None, kind="application/json"):
            request = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                             method="GET" if body is None else "POST",
                                             headers={"Content-Type": kind} if body is not None else {})
            try:
                with urllib.request.urlopen(request, timeout=10) as resp:
                    return resp.status, json.load(resp)
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, json.load(e)
        try:
            self.assertEqual(call(f"{self.cid}/chat")[1]["lines"], [])
            self.script("Quiet today.", "Busy today.", "No goats here.", purpose="chat")
            status, view = call(f"{self.cid}/chat", {"text": "How are the bees?"})
            self.assertEqual((status, self.shown(view)), (200, [("user", "How are the bees?"), ("self", "Quiet today.")]))
            self.assertTrue(call(f"{self.cid}/chat?rev={view['rev']}")[1]["same"])
            self.assertEqual(self.shown(call(f"{self.cid}/chat/again", {})[1])[-1], ("self", "Busy today."))
            for bad in ({"note": 5}, {"note": "Ada has a son", "keep": "yes"}):
                self.assertEqual(call(f"{self.cid}/chat/again", bad)[0], 400)
            self.assertEqual(self.shown(call(f"{self.cid}/chat/edit", {"text": "And the goats?"})[1]),
                             [("user", "And the goats?"), ("self", "No goats here.")])
            self.assertEqual(self.shown(call(f"{self.cid}/chat?rev=stale")[1])[-1], ("self", "No goats here."))
            self.assertEqual(call(f"{self.cid}/chat", {"text": "Hi"}, "text/plain")[0], 415)
            self.assertEqual(call(f"{self.cid}/chat", {"words": "Hi"})[0], 400)
            self.assertEqual(call(f"{self.cid}/chat", {"text": "  "})[0], 400)
            self.assertEqual(call("999/chat", {"text": "Hi"})[0], 404)
            self.assertEqual(call("999/chat")[0], 404)
            self.talk = None
        finally:
            server.shutdown()
            server.server_close()


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40


class Easel:
    """A stand-in image server: remembers what it was asked for and hands back a small file."""

    def __init__(self):
        self.asked, self.fail = [], None

    def make(self, prompt, negative=""):
        self.asked.append((prompt, negative))
        if self.fail:
            from pach.pictures import PictureError
            raise PictureError(self.fail)
        return PNG + bytes([len(self.asked)]), "png"


class PictureTests(Base):
    """Pictures on the chat page: asked for, or her own idea, drawn by an image server PACh is linked to."""

    def setUp(self):
        super().setUp()
        from pach.talk import Talk
        self.cid = self.store.create_character(
            "Ada", {"name": "Ada", "description": "Ada keeps bees. She is 41, with red hair."},
            CharacterConfig(user_name="Rory"))
        self.easel = Easel()
        self.talk = Talk(self.store, self.engine, painter=self.easel, folder=self.root / "pictures",
                         style="oil painting", chance=0)
        self.talk._spawn = lambda work: work()        # drawn before the call returns, not on a thread

    def pictures(self, view=None):
        return [(l["who"], l["picture"]["status"]) for l in (view or self.talk.view(self.cid))["lines"] if "picture" in l]

    def purposes(self):
        return [c[0] for c in self.model.calls]

    def test_a_picture_asked_for_comes_with_her_reply(self):
        self.script("*holds the phone up to the hive* There.", purpose="chat")
        self.script("Prompt: woman, 41, red hair, Ada's bee veil", purpose="looks")
        self.script('{"in_picture": true, "prompt": "Ada beside a hive, holding a frame of honeycomb, sunlight"}',
                    purpose="picture")
        view = self.talk.send(self.cid, "Can you send me a photo of you with the bees?")
        self.assertEqual(self.pictures(view), [("self", "done")])
        # The look of the pictures, how she looks, then the moment. Her name is not a word to draw.
        prompt, negative = self.easel.asked[0]
        self.assertEqual(prompt, "oil painting, woman, 41, red hair, bee veil, beside a hive, holding a frame of honeycomb, sunlight")
        self.assertIn("watermark", negative)
        self.assertEqual(view["lines"][-1]["picture"]["prompt"], prompt)
        # She was told she can send one, and how she looks is kept on the card and not asked for twice.
        chat = next(c for c in self.model.calls if c[0] == "chat")
        self.assertIn("is asking for a picture", chat[1])
        self.assertEqual(self.store.get_character(self.cid)["seed_card"]["looks"], "woman, 41, red hair, bee veil")
        self.script("*sends a photo of the garden*", purpose="chat")
        self.talk.send(self.cid, "And one more picture, please?")
        self.assertEqual(self.purposes().count("looks"), 1)
        # The file is there to be shown.
        raw, kind = self.talk.picture_file(self.cid, view["lines"][-1]["picture"]["id"])
        self.assertEqual((raw[:8], kind), (PNG[:8], "image/png"))
        self.assertIsNone(self.talk.picture_file(self.cid, 999))

    def test_tags_on_her_card_go_into_every_picture_she_sends(self):
        from pach.cards import normalize
        from pach.serve import reimport_card
        self.assertEqual(normalize({"data": {"name": "Ada", "extensions": {"pach": {"picture_tags": " score_9,\n <lora:ada:0.8> "}}}})
                         ["picture_tags"], "score_9, <lora:ada:0.8>")
        self.assertEqual(normalize({"data": {"name": "Ada"}})["picture_tags"], "")
        self.store.change_card(self.cid, {"looks": "red hair", "picture_tags": "score_9, <lora:Ada_v2:0.8>,"}, "test")
        self.assertEqual(self.store.overview(self.cid)["card"]["picture_tags"], "score_9, <lora:Ada_v2:0.8>,")
        # After the look of all pictures and before how she looks; as typed, her name in a file name included.
        self.script("*sends a photo*", purpose="chat")
        self.script('{"in_picture": true, "prompt": "Ada beside a hive"}', purpose="picture")
        self.talk.send(self.cid, "Send me a photo of you?")
        self.assertEqual(self.easel.asked[-1][0], "oil painting, score_9, <lora:Ada_v2:0.8>, red hair, beside a hive")
        # In a picture she is not in, too.
        self.script("Look. *sends a photo of the swarm*", purpose="chat")
        self.script('{"in_picture": false, "prompt": "a swarm of bees"}', purpose="picture")
        self.talk.send(self.cid, "Anything today?")
        self.assertEqual(self.easel.asked[-1][0], "oil painting, score_9, <lora:Ada_v2:0.8>, a swarm of bees")
        # A card file that names none leaves them alone.
        path = self.root / "ada.json"
        path.write_text(json.dumps({"data": {"name": "Ada", "description": "Ada keeps bees."}}))
        reimport_card(self.store, self.cid, str(path))
        self.assertEqual(self.store.get_character(self.cid)["seed_card"]["picture_tags"], "score_9, <lora:Ada_v2:0.8>,")

    def test_nothing_is_drawn_when_nothing_calls_for_it(self):
        self.script("The hives are quiet today.", purpose="chat")
        view = self.talk.send(self.cid, "How are the bees? I saw a picture of a wasp once.")
        self.assertEqual((self.pictures(view), self.easel.asked), ([], []))
        self.assertNotIn("picture", self.purposes())

    def test_she_can_send_one_without_being_asked(self):
        self.script("Look at this. *sends a photo of the swarm in the apple tree*", purpose="chat")
        self.script('{"in_picture": false, "prompt": "a swarm of bees hanging in an apple tree"}', purpose="picture")
        view = self.talk.send(self.cid, "Anything happen today?")
        self.assertEqual(self.pictures(view), [("self", "done")])
        # She is not in it, so how she looks is left out.
        self.assertEqual(self.easel.asked[0][0], "oil painting, a swarm of bees hanging in an apple tree")
        self.assertNotIn("is asking for a picture", next(c for c in self.model.calls if c[0] == "chat")[1])

    def test_a_message_she_started_may_come_with_one(self):
        self.talk.view(self.cid)
        self.store.add_message(self.cid, "out", "initiated", "The first frost came overnight.")
        self.assertEqual(self.pictures(), [])                      # chance is 0 here
        self.store.add_message(self.cid, "out", "initiated", "*sends a picture of the frost on the hives*")
        self.assertEqual(self.pictures(), [("self", "done")])
        self.talk.chance = 1
        self.store.add_message(self.cid, "out", "initiated", "Maud is laying again.")
        view = self.talk.view(self.cid)
        self.assertEqual(self.pictures(view), [("self", "done"), ("self", "done")])
        self.assertTrue(view["lines"][-1]["started"])

    def test_the_daily_limit_and_asking_outright(self):
        self.store.set_limits(self.cid, {"daily_picture_cap": 1})
        self.script("*sends a photo*", "*sends another photo*", purpose="chat")
        self.talk.send(self.cid, "Send me a picture of the hives?")
        view = self.talk.send(self.cid, "Send me another picture?")
        self.assertEqual(len(self.easel.asked), 1)
        self.assertEqual(view["lines"][-1]["who"], "note")
        self.assertIn("today's 1", view["lines"][-1]["text"])
        # Asked outright, one is always drawn, and she is not asked to answer.
        calls = self.purposes().count("chat")
        view = self.talk.send(self.cid, "!picture the hives   at dusk")
        self.assertEqual(self.pictures(view)[-1], ("note", "done"))
        self.assertEqual(view["lines"][-1]["text"], "A picture: the hives at dusk")
        self.assertEqual(self.purposes().count("chat"), calls)
        self.assertIn("has asked for a picture of: the hives at dusk", self.model.calls[-1][2])
        self.assertEqual(self.store.overview(self.cid)["budget"]["pictures"], {"spent": 2, "cap": 1})

    def test_a_picture_that_did_not_come_can_be_tried_again(self):
        self.easel.fail = "URLError: connection refused"
        self.script("*sends a photo*", purpose="chat")
        view = self.talk.send(self.cid, "Send me a picture of the hives?")
        failed = view["lines"][-1]["picture"]
        self.assertEqual((failed["status"], failed["error"]), ("failed", "URLError: connection refused"))
        self.assertEqual(self.store.pictures_today(self.cid), 0)       # one that never came is not counted
        self.easel.fail = None
        asked = self.purposes().count("picture")
        view = self.talk.repaint(self.cid, failed["id"])
        again = view["lines"][-1]["picture"]
        self.assertEqual((again["status"], again["prompt"]), ("done", failed["prompt"]))
        self.assertNotEqual(again["id"], failed["id"])
        self.assertEqual(self.purposes().count("picture"), asked)       # the same words, not written again
        # Drawn again, the old file goes.
        self.talk.repaint(self.cid, again["id"])
        self.assertEqual(len(list((self.root / "pictures" / str(self.cid)).iterdir())), 1)
        with self.assertRaises(ValueError):
            self.talk.repaint(self.cid, again["id"])

    def test_a_pictures_prompt_can_be_rewritten(self):
        self.script("*sends a photo*", purpose="chat")
        first = self.talk.send(self.cid, "Send me a picture of the hives?")["lines"][-1]["picture"]
        asked, drawn = self.purposes().count("picture"), len(self.easel.asked)
        view = self.talk.repaint(self.cid, first["id"], "  a row of hives,\n   heavy snow, night ")
        new = view["lines"][-1]["picture"]
        # Drawn word for word, in the old one's place, and the model is asked nothing.
        self.assertEqual((new["status"], new["prompt"]), ("done", "a row of hives, heavy snow, night"))
        self.assertEqual([p for p, _ in self.easel.asked[drawn:]], ["a row of hives, heavy snow, night"])
        self.assertEqual(self.purposes().count("picture"), asked)
        self.assertEqual(len(list((self.root / "pictures" / str(self.cid)).iterdir())), 1)
        # Drawn again after that, it keeps the rewritten words.
        again = self.talk.repaint(self.cid, new["id"])["lines"][-1]["picture"]
        self.assertEqual(again["prompt"], "a row of hives, heavy snow, night")
        # An empty one, or one far too long, is refused and the picture stays.
        for bad in ("   ", "x" * 2001):
            with self.assertRaises(ValueError):
                self.talk.repaint(self.cid, again["id"], bad)
        self.assertEqual(self.talk.view(self.cid)["lines"][-1]["picture"]["id"], again["id"])

    def test_a_reply_written_again_loses_its_picture(self):
        self.script("*sends a photo of the hives*", "No, the camera is broken.", purpose="chat")
        self.talk.send(self.cid, "What are you up to?")
        self.assertEqual(self.pictures(), [("self", "done")])
        view = self.talk.again(self.cid)
        self.assertEqual(self.pictures(view), [])
        self.assertEqual(list((self.root / "pictures" / str(self.cid)).iterdir()), [])

    def test_without_an_image_server_there_are_no_pictures(self):
        from pach.talk import Talk
        self.engine.pictures = False
        plain = Talk(self.store, self.engine)
        self.script("*sends a photo*", purpose="chat")
        view = plain.send(self.cid, "Send me a picture?")
        self.assertEqual(self.pictures(view), [])
        self.assertFalse(self.engine.pictures)
        self.assertIn("No image server", plain.send(self.cid, "!picture the hives")["lines"][-1]["text"])

    def test_the_words_that_ask_for_a_picture(self):
        from pach.pictures import ASKED, SENT, one_line, read_prompt
        for yes in ("send me a pic", "Can I see a photo of the lamp?", "draw me a sketch of it", "Selfie?",
                    "take a picture for me", "show me a photograph of the harbour"):
            self.assertTrue(ASKED.search(yes), yes)
        for no in ("I saw a picture of my dad today", "that paints a grim picture", "what a day",
                   "The picture on the wall fell down."):
            self.assertFalse(ASKED.search(no), no)
        for yes in ("*sends a photo of the tide*", "Here's a picture of it.", "I took a snapshot for you"):
            self.assertTrue(SENT.search(yes), yes)
        self.assertFalse(SENT.search("I can picture it now."))
        self.assertEqual(read_prompt('Sure! {"in_picture": false, "prompt": "a harbour at dusk,  boats"}'),
                         (False, "a harbour at dusk, boats"))
        self.assertEqual(read_prompt('"a harbour at dusk, boats"\n\nThis shows the harbour.'), (True, "a harbour at dusk, boats"))
        self.assertLessEqual(len(one_line("a, " * 400)), 500)

    def test_the_link_to_the_image_server(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from pach.pictures import A1111, PictureError
        got, answer = [], [{"images": [base64.b64encode(PNG).decode()]}]

        class Fake(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                got.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                body = json.dumps(answer[0]).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        fake = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=fake.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{fake.server_address[1]}"
            for url in (base, base + "/", base + "/sdapi/v1", base + "/sdapi/v1/txt2img"):
                self.assertEqual(A1111(url).url, base + "/sdapi/v1/txt2img")
            raw, ext = A1111(base, {"width": 832, "steps": 30}).make("a hive", "blurry")
            self.assertEqual((raw, ext), (PNG, "png"))
            path, sent = got[-1]
            self.assertEqual(path, "/sdapi/v1/txt2img")
            self.assertEqual((sent["prompt"], sent["negative_prompt"], sent["width"], sent["steps"]),
                             ("a hive", "blurry", 832, 30))
            for bad in ({"images": []}, {"error": "no model loaded"}, {"images": [base64.b64encode(b"<html>").decode()]}):
                answer[0] = bad
                with self.assertRaises(PictureError):
                    A1111(base).make("a hive")
        finally:
            fake.shutdown()
            fake.server_close()
        with self.assertRaises(PictureError):
            A1111("http://127.0.0.1:9", timeout=2).make("a hive")

    def test_the_settings_page_changes_how_pictures_are_made(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from pach.pictures import from_start
        from pach.serve import apply_picture_settings
        from pach.talk import Talk
        got = []
        lists = {"sd-models": [{"title": "dream.safetensors [abc]", "model_name": "dream"}],
                 "samplers": [{"name": "Euler a"}], "options": {"sd_model_checkpoint": "dream.safetensors [abc]"}}

        class Fake(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def answer(self, obj):
                body = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self.answer(lists[self.path.rsplit("/", 1)[-1]])

            def do_POST(self):
                got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.answer({"images": [base64.b64encode(PNG).decode()]})

        fake = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=fake.serve_forever, daemon=True).start()
        sd = f"http://127.0.0.1:{fake.server_address[1]}"
        # What PACh was started with: no image server, and some fields of its own.
        started = from_start(None, {"steps": 30, "width": 832, "clip_skip": 2,
                                    "override_settings": {"sd_model_checkpoint": "old", "x": 1}}, "oil painting", None, 0)
        self.assertEqual((started["steps"], started["width"], started["checkpoint"], started["extra"]),
                         (30, 832, "old", {"clip_skip": 2, "override_settings": {"x": 1}}))
        talk = Talk(self.store, self.engine, folder=self.root / "pictures")
        talk._spawn = lambda work: work()
        apply_picture_settings(self.store, talk, started)
        self.assertEqual((talk.painter, self.engine.pictures), (None, False))
        server = make_server(self.store, self.engine, port=0, talk=talk, pictures_started=started)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}/api/"

        def post(path, body):
            request = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                                             headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(request, timeout=20) as resp:
                    return resp.status, json.load(resp)
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, json.load(e)

        try:
            with urllib.request.urlopen(base + "settings") as resp:
                shown = json.load(resp)["pictures"]
            self.assertEqual((shown["values"]["url"], shown["set_here"], shown["linked"]), ("", [], False))
            # The Test button: nothing to ask, a server that answers, an address nothing answers at.
            self.assertEqual(post("settings/pictures/test", {})[0], 400)
            status, tested = post("settings/pictures/test", {"url": sd + "/"})
            self.assertEqual((status, tested["ok"], tested["checkpoints"], tested["samplers"], tested["current"]),
                             (200, True, ["dream.safetensors [abc]"], ["Euler a"], "dream.safetensors [abc]"))
            self.assertEqual(post("settings/pictures/test", {"url": "http://127.0.0.1:9"})[1]["ok"], False)
            # What will not do is refused, and nothing is kept.
            for bad in ({"url": "ftp://somewhere"}, {"steps": 0}, {"width": "wide"}, {"chance": 2}, {"extra": []},
                        {"password": "x"}):
                self.assertEqual(post("settings/pictures", bad)[0], 400, bad)
            self.assertIsNone(self.store.setting("pictures"))
            # Saved, it is in force at once. What is the same as PACh was started with is not kept.
            status, saved = post("settings/pictures", {"url": sd, "style": " watercolour ", "height": 1216, "steps": 30,
                                                       "checkpoint": "dream.safetensors [abc]"})
            self.assertEqual((status, saved["pictures"]["set_here"], saved["pictures"]["linked"]),
                             (200, ["checkpoint", "height", "style", "url"], True))
            self.assertTrue(self.engine.pictures)
            self.script("*sends a photo of the hives*", purpose="chat")
            view = talk.send(self.cid, "What are you up to?")
            sent = got[-1]
            self.assertTrue(sent["prompt"].startswith("watercolour, "), sent["prompt"])
            self.assertEqual((sent["steps"], sent["width"], sent["height"], sent["clip_skip"], sent["override_settings"]),
                             (30, 832, 1216, 2, {"x": 1, "sd_model_checkpoint": "dream.safetensors [abc]"}))
            # It is in the record, so it is still so after a restart.
            later = Talk(self.store, self.engine, folder=self.root / "pictures")
            apply_picture_settings(self.store, later, started)
            self.assertEqual((later.painter.url, later.style), (sd + "/sdapi/v1/txt2img", "watercolour"))
            # With the address taken away there are no new pictures; the one made stays, and cannot be drawn again.
            status, saved = post("settings/pictures", {"url": ""})
            self.assertEqual((saved["pictures"]["set_here"], saved["pictures"]["linked"], self.engine.pictures),
                             (["checkpoint", "height", "style"], False, False))
            pid = view["lines"][-1]["picture"]["id"]
            self.assertEqual(talk.view(self.cid)["lines"][-1]["picture"]["status"], "done")
            self.assertEqual(post(f"characters/{self.cid}/chat/pictures/{pid}/again", {})[0], 409)
            # And back to what PACh was started with.
            status, saved = post("settings/pictures", {"reset": True})
            self.assertEqual((saved["pictures"]["set_here"], saved["pictures"]["values"]["style"]), ([], "oil painting"))
            self.assertIsNone(self.store.setting("pictures"))
        finally:
            server.shutdown()
            server.server_close()
            fake.shutdown()
            fake.server_close()

    def test_the_page_over_http(self):
        self.script("*sends a photo of the hives*", purpose="chat")
        view = self.talk.send(self.cid, "What are you up to?")
        pid = view["lines"][-1]["picture"]["id"]
        server = make_server(self.store, self.engine, port=0, talk=self.talk)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}/api/"

        def post(path, body=b"", kind=None):
            request = urllib.request.Request(base + path, data=body, method="POST",
                                             headers={"Content-Type": kind} if kind else {})
            try:
                with urllib.request.urlopen(request, timeout=10) as resp:
                    return resp.status, json.load(resp)
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, json.load(e)

        try:
            with urllib.request.urlopen(base + "state") as resp:
                self.assertTrue(json.load(resp)["pictures"])
            with urllib.request.urlopen(f"{base}characters/{self.cid}/pictures/{pid}") as resp:
                self.assertEqual((resp.headers["Content-Type"], resp.read()[:8]), ("image/png", PNG[:8]))
                self.assertIn("immutable", resp.headers["Cache-Control"])
            with self.assertRaises(urllib.error.HTTPError) as missing:
                urllib.request.urlopen(f"{base}characters/{self.cid}/pictures/999")
            self.assertEqual(missing.exception.code, 404)
            missing.exception.close()
            status, answer = post(f"characters/{self.cid}/chat/pictures/{pid}/again")
            self.assertEqual((status, answer["lines"][-1]["picture"]["status"]), (200, "done"))
            self.assertEqual(post(f"characters/{self.cid}/chat/pictures/{pid}/again")[0], 404)
            new = answer["lines"][-1]["picture"]["id"]
            status, answer = post(f"characters/{self.cid}/chat/pictures/{new}/again", b'{"prompt": "hives in snow"}',
                                  "application/json")
            self.assertEqual((status, answer["lines"][-1]["picture"]["prompt"]), (200, "hives in snow"))
            new = answer["lines"][-1]["picture"]["id"]
            for bad in (b'{"prompt": 3}', b'{"prompt": " "}', b'{"words": "x"}', b'nonsense'):
                self.assertEqual(post(f"characters/{self.cid}/chat/pictures/{new}/again", bad, "application/json")[0], 400)
            self.assertEqual(post(f"characters/{self.cid}/limits", b'{"daily_picture_cap": 0}', "application/json"),
                             (200, {"changed": ["daily_picture_cap"]}))
            self.assertEqual(post(f"characters/{self.cid}/card", json.dumps({"looks": "red hair, bee veil"}).encode(),
                                  "application/json"), (200, {"changed": ["looks"]}))
            # Removed, her pictures go with her.
            self.assertEqual(post(f"characters/{self.cid}/remove", b'{"name": "Ada"}', "application/json")[0], 200)
            self.assertFalse((self.root / "pictures" / str(self.cid)).exists())
        finally:
            server.shutdown()
            server.server_close()


class ModelSettingsTests(Base):
    """The chat model, changed on the dashboard's Settings page while PACh runs."""

    def test_the_settings_page_changes_the_model_that_answers(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from pach.models import DemoModel, OpenAICompatBackend, build_models, model_from_start
        from pach.serve import apply_model_settings
        got = []

        class Fake(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def answer(self, obj):
                body = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                got.append((self.path, self.headers.get("Authorization"), None))
                self.answer({"object": "list", "data": [{"id": "pantheon"}, {"id": "small"}]})

            def do_POST(self):
                sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                got.append((self.path, self.headers.get("Authorization"), sent))
                self.answer({"choices": [{"message": {"content": "Hello from the fake."}}], "usage": {"total_tokens": 5}})

        fake = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=fake.serve_forever, daemon=True).start()
        llm = f"http://127.0.0.1:{fake.server_address[1]}/v1"
        # What PACh was started with: no model server, and some sampling of its own.
        started = model_from_start(None, "local", "local", False, {"temperature": 0.8, "rep_pen": 1.1})
        self.assertEqual((started["url"], started["triage_model"], started["temperature"], started["extra"]),
                         ("", "", 0.8, {"rep_pen": 1.1}))
        scripted = self.engine.main
        server = make_server(self.store, self.engine, port=0, model_started=started, api_key="sekret")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}/api/"

        def post(path, body):
            request = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                                             headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(request, timeout=20) as resp:
                    return resp.status, json.load(resp)
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, json.load(e)

        try:
            with urllib.request.urlopen(base + "settings") as resp:
                shown = json.load(resp)["model"]
            self.assertEqual((shown["values"]["url"], shown["set_here"], shown["demo"]), ("", [], True))
            self.assertNotIn("sekret", json.dumps(shown))
            # The Test button: nothing to ask, a server that answers, an address nothing answers at.
            self.assertEqual(post("settings/model/test", {})[0], 400)
            self.assertEqual(post("settings/model/test", {"url": llm + "/"}), (200, {"ok": True, "url": llm + "/", "models": ["pantheon", "small"]}))
            self.assertEqual(got[-1][:2], ("/v1/models", None))       # the key is for another server: not sent
            self.assertEqual(post("settings/model/test", {"url": "http://127.0.0.1:9/v1"})[1]["ok"], False)
            # What will not do is refused, and nothing is kept or changed.
            for bad in ({"url": "ftp://somewhere"}, {"temperature": 9}, {"top_p": "high"}, {"json_mode": "yes"},
                        {"extra": []}, {"api_key": "x"}):
                self.assertEqual(post("settings/model", bad)[0], 400, bad)
            self.assertIsNone(self.store.setting("model"))
            self.assertIs(self.engine.main, scripted)
            # Saved, the next reply comes from it. What is the same as PACh was started with is not kept.
            status, saved = post("settings/model", {"url": llm, "model": "pantheon", "triage_model": "small", "top_p": 0.9,
                                                    "temperature": 0.8, "json_mode": True})
            self.assertEqual((status, saved["model"]["set_here"], saved["model"]["demo"], saved["model"]["key_sent"]),
                             (200, ["json_mode", "model", "top_p", "triage_model", "url"], False, False))
            self.assertIsInstance(self.engine.main, OpenAICompatBackend)
            self.assertEqual((self.engine.triage.model, self.engine.main.json_mode), ("small", True))
            self.assertEqual(self.engine.main.chat("You are Ada.", [{"role": "user", "content": "Hi"}]).text, "Hello from the fake.")
            path, auth, sent = got[-1]
            self.assertEqual((path, auth, sent["model"], sent["temperature"], sent["top_p"], sent["rep_pen"]),
                             ("/v1/chat/completions", None, "pantheon", 0.8, 0.9, 1.1))
            # The key goes to the server PACh was started with, and to no other.
            self.assertEqual(build_models(saved["model"]["values"], "sekret", llm)[0].api_key, "sekret")
            self.assertIsNone(build_models(saved["model"]["values"], "sekret", "http://elsewhere:5001/v1")[0].api_key)
            # It is in the record, so it is still so after a restart.
            self.engine.main = self.engine.triage = None
            apply_model_settings(self.store, self.engine, started, "sekret")
            self.assertEqual(self.engine.main.url, llm + "/chat/completions")
            # An empty address is the one PACh was started with: here none, so the demo model.
            status, saved = post("settings/model", {"url": ""})
            self.assertEqual((saved["model"]["set_here"], saved["model"]["demo"]), (["json_mode", "model", "top_p", "triage_model"], True))
            self.assertIsInstance(self.engine.main, DemoModel)
            # And back to what PACh was started with.
            status, saved = post("settings/model", {"reset": True})
            self.assertEqual((saved["model"]["set_here"], saved["model"]["values"]["model"]), ([], "local"))
            self.assertIsNone(self.store.setting("model"))
            # A server not started with model settings does not offer them.
            plain = make_server(self.store, self.engine, port=0)
            threading.Thread(target=plain.serve_forever, daemon=True).start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{plain.server_address[1]}/api/settings") as resp:
                    self.assertIsNone(json.load(resp)["model"])
            finally:
                plain.shutdown()
                plain.server_close()
        finally:
            server.shutdown()
            server.server_close()
            fake.shutdown()
            fake.server_close()

    def test_the_settings_page_changes_how_characters_behave(self):
        from pach.serve import apply_behaviour, behaviour_from_start
        started = behaviour_from_start("22-6", 0.05, "off", 2, True, False, True, "Rory")
        self.assertEqual((started["sleep_from"], started["sleep_until"], started["arcs"], started["rhythm"]), (22, 6, False, False))
        apply_behaviour(self.store, self.engine, started)
        self.assertEqual((self.engine.sleep_hours, self.engine.arc_days, self.engine.peer_cap, self.engine.rhythm),
                         ((22, 6), None, 2, False))
        server = make_server(self.store, self.engine, port=0, user_name="Rory", behaviour_started=started)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}/api/"

        def post(body):
            request = urllib.request.Request(base + "settings/behaviour", data=json.dumps(body).encode(), method="POST",
                                             headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(request, timeout=20) as resp:
                    return resp.status, json.load(resp)["behaviour"]
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, json.load(e)

        def state():
            with urllib.request.urlopen(base + "state") as resp:
                return json.load(resp)

        try:
            with urllib.request.urlopen(base + "settings") as resp:
                shown = json.load(resp)["behaviour"]
            self.assertEqual((shown["values"], shown["set_here"]), (started, []))
            # What will not do is refused, and nothing is kept or changed.
            for bad in ({"sleep_from": 24}, {"sleep_until": 6.5}, {"night_events": 2}, {"arc_from": 5, "arc_to": 2},
                        {"arc_to": 1}, {"moods": "no"}, {"peer_messages": -1}, {"user_name": 3}, {"port": 1}):
                self.assertEqual(post(bad)[0], 400, bad)
            self.assertIsNone(self.store.setting("behaviour"))
            # Saved, the characters live by it. What is the same as PACh was started with is not kept.
            status, saved = post({"sleep": False, "night_events": 0, "arcs": True, "arc_from": 1, "arc_to": 3,
                                  "peer_messages": 0, "moods": False, "rhythm": False, "user_name": "  Flynn "})
            self.assertEqual((status, saved["set_here"]),
                             (200, ["arc_from", "arc_to", "arcs", "moods", "night_events", "peer_messages", "sleep", "user_name"]))
            e = self.engine
            self.assertEqual((e.sleep_hours, e.night_event_chance, e.arc_days, e.peer_cap, e.moods, e.rhythm, e.visits),
                             (None, 0, (1, 3), 0, False, False, True))
            self.assertEqual(state()["user_name"], "Flynn")
            # It is in the record, so it is still so after a restart.
            e.sleep_hours, e.moods = (0, 7), True
            apply_behaviour(self.store, e, started)
            self.assertEqual((e.sleep_hours, e.moods), (None, False))
            # No name at all is the one PACh was started with; and then back to all of that.
            self.assertNotIn("user_name", post({"user_name": ""})[1]["set_here"])
            self.assertEqual(state()["user_name"], "Rory")
            status, saved = post({"reset": True})
            self.assertEqual((saved["set_here"], saved["values"]), ([], started))
            self.assertEqual((e.sleep_hours, e.arc_days, e.peer_cap, e.moods), ((22, 6), None, 2, True))
            # A server started without them shows how its characters are behaving as it runs.
            plain = make_server(self.store, self.engine, port=0)
            threading.Thread(target=plain.serve_forever, daemon=True).start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{plain.server_address[1]}/api/settings") as resp:
                    self.assertEqual(json.load(resp)["behaviour"]["values"]["sleep_from"], 22)
            finally:
                plain.shutdown()
                plain.server_close()
        finally:
            server.shutdown()
            server.server_close()


class CalendarTests(Base):
    """A character whose card gives a calendar of its own is told that date, and never the real one."""

    def setUp(self):
        super().setUp()
        self.cid = self.store.create_character("Wren", {"name": "Wren", "description": "Wren keeps watch aboard the Heron."},
                                               CharacterConfig(user_name="Rory"))

    def told(self):
        """What her next wake-up and her next reply are told."""
        self.engine.tick(self.cid, "timer")
        woken = next(c for c in reversed(self.model.calls) if c[0] == "decide")[2]
        self.engine.chat(self.cid, "Hello, Wren.")
        return woken, next(c for c in reversed(self.model.calls) if c[0] == "chat")[1]

    def test_the_date_is_the_cards_and_counts_up_with_the_days(self):
        from pach import calendar
        real = lambda: f"{self.clock.now().astimezone():%B %Y}"
        woken, reply = self.told()
        self.assertIn(f"Now: {self.clock.now().astimezone():%A %d %B %Y}, ", woken)     # left alone: the real date
        self.assertIn(real(), reply)

        self.assertEqual(self.store.change_card(self.cid, {"calendar": "Day 41 of the voyage"}, "test"), ["calendar"])
        self.store.add_event(self.cid, "life", "The log line parted in the night and I spliced it by lamplight.")
        self.clock.advance(timedelta(days=2))
        woken, reply = self.told()
        self.assertRegex(woken, r"Now: Day 43 of the voyage, \d\d:\d\d \(")
        self.assertRegex(reply, r"## Now\nDay 43 of the voyage, \d\d:\d\d \(")
        self.assertRegex(woken, r"\] 2 days ago, \d\d:\d\d The log line parted")       # no real date by the back door
        self.assertRegex(reply, r"- \(2 days ago, \d\d:\d\d\) The log line parted")
        for prompt in (woken, reply):
            self.assertNotIn(real(), prompt)
            self.assertNotIn(f"{self.clock.now().astimezone():%A}", prompt)
        char = self.store.get_character(self.cid)
        self.assertEqual(calendar.on(char, self.store.events_of_types(self.cid, ("life",), 1)[-1]["ts"], self.clock.now()),
                         "2 days ago")

        # No date at all: the time of day is still the real one.
        self.store.change_card(self.cid, {"calendar": "None"}, "test")
        woken, reply = self.told()
        self.assertRegex(woken, r"Now: \d\d:\d\d \(")
        self.assertNotIn(real(), reply)
        # And back to the real one.
        self.store.change_card(self.cid, {"calendar": ""}, "test")
        self.assertIn(real(), self.told()[0])

    def test_how_a_date_of_their_own_is_read(self):
        from pach import calendar
        from pach.cards import normalize
        now = self.clock.now()
        at = lambda text, days: calendar.story_date(
            {"seed_card": {"calendar": text, "calendar_set": now.astimezone().date().isoformat()}}, now + timedelta(days=days))
        self.assertEqual(at("the 21st of Harvest, year 212", 1), "the 22nd of Harvest, year 212")    # the first number only
        self.assertEqual([at("the 9th day", d) for d in (0, 2, 3, 4)], ["the 9th day", "the 11th day", "the 12th day", "the 13th day"])
        self.assertEqual(at("the long winter after the flood", 30), "the long winter after the flood")
        self.assertEqual((at("none", 5), at(" no date ", 5), at("", 5)), ("", "", None))
        # With no day of its own it counts from the day they were added.
        self.assertEqual(calendar.story_date({"seed_card": {"calendar": "Day 1"}, "created_at": self.store._now()},
                                             now + timedelta(days=3)), "Day 4")
        self.assertEqual(normalize({"data": {"name": "Wren", "extensions": {"pach": {"calendar": " Day 41\n of the voyage "}}}})
                         ["calendar"], "Day 41 of the voyage")
        self.assertEqual(self.store.overview(self.cid)["card"]["calendar"], "")


class DayPageTests(Base):
    """The dashboard's Edit and "Write it again" on a character's ordinary day."""

    def test_the_day_is_saved_and_thrown_away_over_the_api(self):
        cid = self.store.create_character("Wren", {"name": "Wren", "description": "Wren keeps watch aboard the Heron."},
                                          CharacterConfig(user_name="Rory"))
        server = make_server(self.store, self.engine, port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}/api/"

        def post(path, body, kind="application/json"):
            request = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                                             headers={"Content-Type": kind})
            try:
                with urllib.request.urlopen(request, timeout=10) as resp:
                    return resp.status, json.load(resp)
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, json.load(e)

        try:
            self.assertEqual(post(f"characters/{cid}/day", {"text": "8 the morning watch\n14 splicing line"}),
                             (200, {"day": [{"from_hour": 8, "doing": "the morning watch"},
                                            {"from_hour": 14, "doing": "splicing line"}]}))
            with urllib.request.urlopen(base + "state") as resp:
                shown = next(c for c in json.load(resp)["characters"] if c["id"] == cid)
            self.assertEqual(([p["doing"] for p in shown["rhythm"]], shown["day"]["waking"]),
                             (["the morning watch", "splicing line"], list(self.engine._waking())))
            status, said = post(f"characters/{cid}/day", {"text": "8.30 the morning watch"})
            self.assertEqual((status, said["error"]["message"][:30]), (400, "Each part begins on the hour, "))
            for bad in ({}, {"text": 5}, {"text": "8 watch", "again": True}, {"again": "yes"}, []):
                self.assertEqual(post(f"characters/{cid}/day", bad)[0], 400, bad)
            self.assertEqual(post(f"characters/{cid}/day", {"text": "8 the watch"}, "text/plain")[0], 415)
            self.assertEqual(post("characters/999/day", {"again": True})[0], 404)
            # A day off has a routine of its own, and the days of the week it is for.
            self.assertEqual(post(f"characters/{cid}/day", {"text": "9 a slow breakfast", "kind": "off"}),
                             (200, {"day": [{"from_hour": 9, "doing": "a slow breakfast"}]}))
            self.assertEqual(post(f"characters/{cid}/day", {"days_off": [6, 4]}), (200, {"days_off": [4, 6]}))
            for bad in ({"text": "9 a slow breakfast", "kind": "holiday"}, {"days_off": [9]}, {"days_off": "Sunday"},
                        {"days_off": [6], "text": "9 a slow breakfast"}):
                self.assertEqual(post(f"characters/{cid}/day", bad)[0], 400, bad)
            with urllib.request.urlopen(base + "state") as resp:
                shown = next(c for c in json.load(resp)["characters"] if c["id"] == cid)
            self.assertEqual(([p["doing"] for p in shown["rhythm_off"]], shown["days_off"], shown["day"]["today"] in ("day", "off")),
                             (["a slow breakfast"], [4, 6], True))
            self.assertEqual(len(self.store.rhythm(cid)), 2)
            self.assertEqual(post(f"characters/{cid}/day", {"again": True}), (200, {"day": []}))
            self.assertEqual((self.store.rhythm(cid), self.store.rhythm(cid, "off"), self.store.days_off(cid)), ([], [], None))
        finally:
            server.shutdown()
            server.server_close()


class BackupTests(Base):
    """One zip with the whole record, the pictures and each card as a JSON file; and a card on its own."""

    CARD = {"spec": "chara_card_v2", "data": {
        "name": "Wren", "description": "{{char}} keeps watch aboard the Heron.", "personality": "Dry.",
        "scenario": "{{user}} writes to her.", "first_mes": "Well?", "mes_example": "",
        "extensions": {"pach": {"world": "The Belt", "looks": "grey eyes, oilskin coat"}},
        "character_book": {"entries": [{"keys": ["Heron"], "content": "The Heron is a ketch.", "constant": True},
                                       {"keys": ["Tam"], "content": "Tam is the mate."}]}}}

    def test_everything_kept_is_in_the_backup_and_each_card_is_a_json_file(self):
        import io, sqlite3, tempfile, zipfile
        from pach import backup
        from pach.cards import normalize
        from pach.talk import Talk
        cid = self.store.create_character("Wren", normalize(self.CARD, "Rory"), CharacterConfig(user_name="Rory"))
        other = self.store.create_character("Bo: the 2nd?", {"name": "Bo: the 2nd?", "description": "Bo mends clocks."},
                                            CharacterConfig(user_name="Rory"))
        self.store.change_card(cid, {"calendar": "Day 41 of the voyage", "personality": "Dry, and kind under it."}, "test")
        self.store.add_event(cid, "life", "Spliced the log line by lamplight.")
        folder = Path(tempfile.mkdtemp())
        (folder / "pictures" / str(cid)).mkdir(parents=True)
        (folder / "pictures" / str(cid) / "1.png").write_bytes(b"\x89PNG picture")
        talk = Talk(self.store, self.engine, lambda line: None, folder=folder / "pictures")
        (self.engine.workspace_root / str(cid)).mkdir(parents=True, exist_ok=True)
        (self.engine.workspace_root / str(cid) / "log.txt").write_text("Day 41. Fair.", encoding="utf-8")
        server = make_server(self.store, self.engine, port=0, talk=talk, password="sekret")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}/api/"

        def get(path, key="sekret"):
            request = urllib.request.Request(base + path, headers={"Authorization": f"Bearer {key}"} if key else {})
            with urllib.request.urlopen(request, timeout=20) as resp:
                return resp.headers, resp.read()

        try:
            with self.assertRaises(urllib.error.HTTPError) as shut:
                get("backup", key=None)
            self.assertEqual(shut.exception.code, 401)
            shut.exception.close()
            headers, body = get("backup")
            self.assertEqual(headers["Content-Type"], "application/zip")
            self.assertRegex(headers["Content-Disposition"], r'attachment; filename="pach-backup-\d{4}-\d\d-\d\d\.zip"')
            z = zipfile.ZipFile(io.BytesIO(body))
            self.assertIsNone(z.testzip())
            self.assertEqual(sorted(z.namelist()), ["README.txt", "cards/Bo_ the 2nd_.json", "cards/Wren.json", "pach.db",
                                                    f"pictures/{cid}/1.png", f"workspaces/{cid}/log.txt"])
            self.assertEqual(z.read(f"pictures/{cid}/1.png"), b"\x89PNG picture")
            self.assertNotIn(b"sekret", body)
            self.assertIn("Stop PACh", z.read("README.txt").decode())
            # The record in it opens, and has what was written a moment ago.
            copy = folder / "restored.db"
            copy.write_bytes(z.read("pach.db"))
            db = sqlite3.connect(copy)
            self.assertEqual(db.execute("SELECT text FROM events WHERE type='life'").fetchall(),
                             [("Spliced the log line by lamplight.",)])
            db.close()
            # Her card is a JSON card file: a V2 card that reads back as the card she has now.
            raw = json.loads(z.read("cards/Wren.json").decode("utf-8"))
            self.assertEqual((raw["spec"], raw["spec_version"], raw["data"]["name"]), ("chara_card_v2", "2.0", "Wren"))
            self.assertEqual(raw["data"]["extensions"]["pach"],
                             {"world": "The Belt", "looks": "grey eyes, oilskin coat", "calendar": "Day 41 of the voyage"})
            self.assertEqual([e["keys"] for e in raw["data"]["character_book"]["entries"]], [["heron"], ["tam"]])
            again, mine = normalize(raw, "Rory"), self.store.get_character(cid)["seed_card"]
            self.assertEqual(again["personality"], "Dry, and kind under it.")
            self.assertEqual(again["description"], "Wren keeps watch aboard the Heron.")
            for key in ("name", "description", "personality", "scenario", "first_mes", "mes_example", "world", "looks",
                        "picture_tags", "calendar", "lore"):
                self.assertEqual(again[key], mine[key], key)
            # One with no lorebook and nothing of ours is still a whole card.
            plain = json.loads(z.read("cards/Bo_ the 2nd_.json").decode("utf-8"))["data"]
            self.assertEqual((plain["name"], plain["extensions"], "character_book" in plain), ("Bo: the 2nd?", {"pach": {}}, False))
            # The same card on its own, from the Card tab.
            headers, body = get(f"characters/{cid}/card.json")
            self.assertEqual(json.loads(body), raw)
            self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
            self.assertIn('attachment; filename="Wren.json"', headers["Content-Disposition"])
            self.assertIn('filename="Bo_ the 2nd_.json"', get(f"characters/{other}/card.json")[0]["Content-Disposition"])
            with self.assertRaises(urllib.error.HTTPError) as missing:
                get("characters/999/card.json")
            self.assertEqual(missing.exception.code, 404)
            missing.exception.close()
            self.assertEqual(backup.file_name("  ../..  "), "character")
        finally:
            server.shutdown()
            server.server_close()


class WorldChatTests(InAWorld, Base):
    """The chat each world has, where people come and go."""

    ODRAN = {"id": "f1", "name": "Odran Pike", "about": "Runs the chandlery.", "mini": "Looks: Red beard."}

    def setUp(self):
        super().setUp()
        from pach.group import Groups
        self.assertEqual(self.save(folk=[self.ODRAN])[0], 200)
        self.groups = Groups(self.store, self.engine)
        self.gid = self.groups.open("the arlow coast")["id"]

    def shown(self):
        """What the model was last sent of the conversation."""
        return str(self.model.calls[-1][2])

    def say(self, reply, text):
        self.script(reply, purpose="chat")
        return self.groups.send(self.gid, text)

    def test_there_is_one_for_each_world_and_only_its_people_come(self):
        self.assertEqual(self.groups.open("the arlow coast")["id"], self.gid)
        with self.assertRaises(ValueError):
            self.groups.send(self.gid, "Anyone?")
        for bad in (self.eve, 99, "f9"):
            with self.assertRaises(ValueError):
                self.groups.bring(self.gid, bad)
        with self.assertRaises(ValueError):
            self.groups.open("nowhere")
        plain = self.groups.create([self.ada, self.bo])["id"]
        with self.assertRaises(ValueError):
            self.groups.bring(plain, self.cy)

    def test_who_comes_in_partway_has_not_heard_what_went_before_and_who_leaves_hears_no_more(self):
        self.groups.bring(self.gid, self.ada)
        self.say("The lamp is trimmed.", "The password is heron.")
        self.assertIn("You are in a conversation with Rory.", self.model.calls[-1][1])      # only the two of them
        self.groups.bring(self.gid, "f1")
        self.script("Rope, is it?", purpose="chat")
        self.groups.speak(self.gid, "f1")
        self.assertNotIn("heron", self.shown())
        self.assertIn("come in partway", self.shown())
        self.say("He sells rope.", "Ada, he is new, from the chandlery.")
        self.assertIn("heron", self.shown())
        self.assertIn("[Odran Pike comes in.]", self.shown())
        self.groups.dismiss(self.gid, "f1")
        self.say("Gone, and good riddance.", "The spare key is under the pot.")
        self.assertIn("[Odran Pike leaves.]", self.shown())
        self.groups.bring(self.gid, "f1")
        self.script("Miss me?", purpose="chat")
        self.groups.speak(self.gid, "f1")
        self.assertIn("from the chandlery", self.shown())
        self.assertIn("You have come back in", self.shown())
        self.assertNotIn("under the pot", self.shown())

    def test_somebody_sent_away_before_anything_is_said_was_never_there(self):
        self.groups.bring(self.gid, self.ada)
        self.groups.dismiss(self.gid, self.ada)
        self.groups.move(self.gid, "the Gull")
        self.groups.move(self.gid, "Skerry")
        self.assertEqual([l["text"] for l in self.groups.view(self.gid)["lines"]], ["Now at Skerry."])

    def test_a_new_scene_starts_fresh_and_the_old_one_stays_on_the_page(self):
        self.groups.bring(self.gid, self.ada)
        self.say("The lamp is trimmed.", "The password is heron.")
        view = self.groups.end(self.gid)
        self.assertEqual((view["members"], view["can"]["again"], view["lines"][-1]["who"]), ([], False, "end"))
        self.groups.bring(self.gid, self.ada)
        self.assertFalse(self.groups.view(self.gid)["can"]["again"])
        with self.assertRaises(ValueError):
            self.groups.again(self.gid)
        self.say("Morning.", "Good morning.")
        self.assertNotIn("heron", self.shown())
        self.assertIn("The password is heron.", [l["text"] for l in self.groups.view(self.gid)["lines"]])

    def test_each_keeps_a_note_of_what_they_were_there_for(self):
        self.groups.bring(self.gid, self.ada)
        self.groups.bring(self.gid, self.bo)
        self.groups.move(self.gid, "the Gull")
        self.say("The lamp is trimmed.", "Ada, how is the light?")
        self.say("Wound and running.", "Bo, and the clock?")
        self.groups.dismiss(self.gid, self.bo)
        self.say("He frets over it.", "He looks tired.")
        self.groups.end(self.gid)
        self.groups.bring(self.gid, self.ada)
        self.say("Kettle is on.", "Morning, Ada.")
        self.clock.advance(timedelta(minutes=11))
        note = lambda cid: [e for e in self.store.events_of_types(cid, ("life",), 9) if e["meta"].get("group") == self.gid]
        self.script("**Bo's Note**\n\nI talked with Rory and Ada at the Gull about the clock I keep wound.", purpose="groupnote")
        self.engine._group_note(self.bo)
        sent = self.model.calls[-1]
        asked = json.dumps(sent)
        self.assertIn("Ada and Rory, all together at the Gull", asked)
        self.assertNotIn("tired", asked)
        self.assertEqual([e["text"] for e in note(self.bo)], ["I talked with Rory and Ada at the Gull about the clock I keep wound."])
        self.script("I talked with Rory and Bo at the Gull about the light and the clock.",
                    "I talked with Rory over the kettle early on.", purpose="groupnote")
        self.engine._group_note(self.ada)
        self.assertEqual(len(note(self.ada)), 2)                      # one for each scene
        self.assertIn("talking with Rory.", json.dumps(self.model.calls[-1]))
        self.engine._group_note(self.ada)
        self.assertEqual(len(note(self.ada)), 2)

    def test_a_line_as_somebody_who_has_left_is_refused_too(self):
        self.groups.bring(self.gid, self.ada)
        self.groups.bring(self.gid, self.bo)
        self.say("Ada, evening.", "The lamp is trimmed.")
        self.groups.dismiss(self.gid, self.ada)
        self.script("Ada: I am still here.", "It is, rather.", purpose="chat")
        view = self.groups.send(self.gid, "Quiet, now.")
        self.assertEqual([(l["name"], l["text"]) for l in view["lines"] if l["who"] == "self"][-1], ("Bo", "It is, rather."))

    def test_it_follows_the_world_and_the_people_in_it(self):
        self.groups.bring(self.gid, self.ada)
        self.groups.bring(self.gid, self.cy)
        self.groups.bring(self.gid, "f1")
        self.say("Evening.", "Cy, hello.")
        self.assertEqual(self.save(name="Arlow", folk=[self.ODRAN], leave=[self.cy])[0], 200)
        self.assertEqual([m["name"] for m in self.groups.view(self.gid)["members"]], ["Ada", "Odran Pike"])
        listed = self.groups.listing()[0]
        self.assertEqual((listed["name"], listed["world"], self.groups.worlds()[0]["chat"]), ("Arlow", "arlow", self.gid))
        self.store.delete_character(self.ada)
        self.assertEqual([m["name"] for m in self.groups.view(self.gid)["members"]], ["Odran Pike"])
        self.assertNotIn(self.ada, self.store.seated(self.store.group(self.gid)))

    def test_the_page_can_do_all_of_it(self):
        status, view = self.ask("/api/groups", {"world": "the arlow coast"})
        self.assertEqual((status, view["id"]), (200, self.gid))
        at = f"/api/groups/{self.gid}/"
        self.assertEqual([m["name"] for m in self.ask(at + "bring", {"character": "f1"})[1]["members"]], ["Odran Pike"])
        self.assertEqual(self.ask(at + "place", {"place": "the Gull"})[1]["place"], "the Gull")
        self.assertEqual(self.ask(at + "dismiss", {"character": self.bo})[0], 400)
        self.assertEqual(self.ask(at + "dismiss", {"character": "f1"})[1]["members"], [])
        self.assertEqual(self.ask(at + "end", {})[0], 200)
        self.assertEqual(self.ask(at + "remove", {})[0], 200)
        self.assertIsNone(self.store.world_chat("the arlow coast"))


class GroupTests(Base):
    """The user and several characters of one world, in one conversation."""

    def setUp(self):
        super().setUp()
        from pach.group import Groups
        person = lambda name, about, world: self.store.create_character(
            name, {"name": name, "description": about, "world": world, "secret": f"{name}-private"},
            CharacterConfig(user_name="Rory"))
        self.ada = person("Ada", "Ada keeps the light on Skerry.", "The Arlow coast")
        self.bo = person("Bo", "Bo mends clocks in Arlow harbour.", "the arlow  coast")
        self.eve = person("Eve", "Eve flies cargo between stations.", "The Belt")
        self.groups = Groups(self.store, self.engine)

    def lines(self, view):
        return [(l["name"] or l["who"], l["text"]) for l in view["lines"]]

    def test_only_characters_of_one_world_make_a_group(self):
        self.assertEqual([[m["name"] for m in w["members"]] for w in self.groups.worlds()], [["Ada", "Bo"]])
        for bad in ([self.ada], [self.ada, self.eve], [self.ada, 99], [self.ada, self.ada]):
            with self.assertRaises(ValueError):
                self.groups.create(bad)
        view = self.groups.create([self.ada, self.bo], place=" the harbour  tavern ")
        self.assertEqual((view["name"], view["place"], [m["name"] for m in view["members"]]),
                         ("Ada and Bo", "the harbour tavern", ["Ada", "Bo"]))
        self.assertEqual(self.groups.listing()[0]["last"], None)

    def test_who_is_named_answers_and_otherwise_the_quietest(self):
        gid = self.groups.create([self.ada, self.bo], place="the harbour tavern")["id"]
        self.script("The lamp is trimmed and the glass is clean.", "Ada: Wound and running.\nBo: I heard it chime.",
                    "The tide table says noon.", "Nothing to add from the tower.", "Nor from the bench.", purpose="chat")
        view = self.groups.send(gid, "Bo first, then Ada: how was the day?")
        # Named out of order of membership: Bo is asked first. Ada's reply is queued first, so the
        # speakers are told apart by who the request was made for.
        asked = [c[1].split(".")[0] for c in self.model.calls if c[0] == "chat"]
        self.assertEqual(asked, ["You are Bo", "You are Ada"])
        # A line that goes on to speak for someone else is cut there, and her own name is taken off.
        self.assertEqual(self.lines(view)[1:], [("Bo", "The lamp is trimmed and the glass is clean."),
                                                ("Ada", "Wound and running.")])
        # Nobody named: the one who has been quiet longest, which is Bo.
        view = self.groups.send(gid, "What time is high water?")
        self.assertEqual(self.lines(view)[-1], ("Bo", "The tide table says noon."))
        view = self.groups.send(gid, "Anything else, everyone?")
        self.assertEqual([n for n, _ in self.lines(view)[-2:]], ["Ada", "Bo"])
        with self.assertRaises(ValueError):
            self.groups.send(gid, "!remember the tide")

    def test_a_line_written_as_somebody_else_is_never_put_under_their_name(self):
        gid = self.groups.create([self.ada, self.bo], place="the harbour tavern")["id"]
        self.script("The lamp is trimmed.", purpose="chat")
        self.groups.send(gid, "Ada, how is the light?")
        # Nobody is named, so it is Bo's turn, and the model answers as Ada in one way after another.
        self.script('*Ada smiles.* "It burned all night."', "Bo, you should come up and see it.",
                    "I would like to see it from the gallery.", purpose="chat")
        view = self.groups.send(gid, "And did it burn all night?")
        self.assertEqual(self.lines(view)[-1], ("Bo", "I would like to see it from the gallery."))
        tries = [json.loads(c[2])[-1]["content"] for c in self.model.calls if c[0] == "chat"][-3:]
        self.assertNotIn("You have just written", tries[0])
        self.assertIn("You have just written Ada's line. That is not Bo.", tries[1])
        # Three in a row: no line at all, sooner than one that is not theirs.
        self.script("Ada (softly): Come up, then.", "*Ada nods.*", "[Ada]: At dusk.", purpose="chat")
        view = self.groups.speak(gid, self.bo)
        self.assertEqual(view["failed"], "Bo: the model kept writing as Ada instead")
        self.assertEqual(len(view["lines"]), 4)

    def test_whose_line_it_is(self):
        from pach.habits import own_line
        others = ["Ada Hale", "Rory"]
        for mine in ("Ada looks tired, if you ask me.", "*Ada laughs, and I laugh with her.* Yes.", '*Bo winds the clock.* "Done."',
                     "It is only me, Bo.", "Ada, Bo, and Rory, all three of us.", "Ada, you are right.", "*I nod to Ada.* Aye.",
                     "Bo here. Who is asking?"):
            self.assertEqual(own_line(mine, "Bo", others), (mine, ""))
        self.assertEqual(own_line("Bo (gruffly): Aye.", "Bo", others), ("Aye.", ""))
        self.assertEqual(own_line('"Aye."\n\n*Ada Hale smiles.* "Good."', "Bo", others), ('"Aye."', ""))
        for not_mine in ('Ada smiles. "Good."', "*Ada Hale leans in.* Good.", "Ada: Good.", "Good to see you, Bo!", '*smiles* "Bo, sit down."'):
            text, whose = own_line(not_mine, "Bo", others)
            self.assertEqual(text, "", not_mine)
            self.assertTrue(whose, not_mine)
        # Two of the same first name are told apart only by a label in full.
        self.assertEqual(own_line("*Ada smiles.* Good.", "Ada Marsh", others), ("*Ada smiles.* Good.", ""))

    def test_pronouns_are_worked_out_or_set_and_told(self):
        from pach import pronouns
        for text, plain in (("She keeps the light. Her lamp is new.", "she/her"), ("Ada keeps the light.", ""), ("Pronouns: they/them. He likes her.", "they/them"),
                            ("Gender: Male. Her brother.", "he/him"), ("He met her, and she left him.", ""), ("Pronouns: she/they", ""),
                            ("He fixes boats. His wife says he snores, and his knees hurt. He loves her.", "he/him")):
            self.assertEqual(pronouns.guess(text), plain, text)
        self.assertEqual([pronouns.check(t) for t in (" He / Him ", "she", "", "ze/zir")], ["he/him", "she/her", "", "ze/zir"])
        with self.assertRaises(ValueError):
            pronouns.check("<b>he</b>")
        self.store.change_card(self.bo, {"pronouns": "he/him"}, "test")
        self.store.change_card(self.ada, {"description": "She keeps the light on Skerry."}, "test")
        self.assertEqual([self.store.overview(c)["pronouns"] for c in (self.ada, self.bo, self.eve)], ["she/her", "he/him", ""])
        gid = self.groups.create([self.ada, self.bo])["id"]
        self.script("She smiles and pours you some tea.", '*She looks up from the clock.* "Evening."', "She is right, you know.", purpose="chat")
        view = self.groups.send(gid, "Bo, what do you say?")
        self.assertEqual(self.lines(view)[-1], ("Bo", "She is right, you know."))
        _, system, turns = [c for c in self.model.calls if c[0] == "chat"][-1]
        self.assertIn("Pronouns: Bo (he/him).", system)
        self.assertIn("Pronouns: Ada (she/her).", system)
        self.assertIn("It is Bo's turn (he/him).", turns)

    def test_a_phrase_repeated_in_a_group_rests_there_too(self):
        gid = self.groups.create([self.ada, self.bo], place="the harbour tavern")["id"]
        resting = lambda: [(r["phrase"], r["left"]) for r in self.store.resting(self.ada)]
        self.script('*Ada taps the table twice.* "The lamp is trimmed."', '*Ada taps the table twice.* "Oil came on the boat."',
                    '*Ada taps the table twice.* "The glass wants cleaning before dark."', purpose="chat")
        self.groups.send(gid, "Ada, how is the light?")
        self.groups.send(gid, "Ada, and the stores?")
        self.assertEqual(resting(), [("taps the table twice", 5)])
        view = self.groups.send(gid, "Ada, anything to do tonight?")
        self.assertEqual(self.model.banned[-1], ["taps the table twice"])
        self.assertEqual(self.lines(view)[-1], ("Ada", '"The glass wants cleaning before dark."'))
        self.assertEqual(resting(), [("taps the table twice", 4)])

    def test_each_speaks_from_their_own_card_and_hears_the_others_by_name(self):
        gid = self.groups.create([self.ada, self.bo], place="the harbour tavern")["id"]
        self.script("The lamp is trimmed.", "The mainspring held.", purpose="chat")
        self.groups.send(gid, "Ada, how is the light?")
        self.groups.speak(gid, self.bo)
        _, system, turns = [c for c in self.model.calls if c[0] == "chat"][-1]
        self.assertIn("You are Bo. You are in a conversation with Ada and Rory, all together at the harbour tavern", system)
        self.assertIn("Bo mends clocks", system)
        self.assertIn("What you know of Ada", system)
        self.assertNotIn("Ada-private", system)
        said = json.loads(turns)
        self.assertEqual(said[-1]["role"], "user")
        self.assertIn("Rory: Ada, how is the light?\nAda: The lamp is trimmed.\n\n[It is Bo's turn.", said[-1]["content"])
        # Their own earlier line comes back to them as their own turn.
        self.script("And the escapement is clean.", purpose="chat")
        self.groups.speak(gid, self.bo)
        said = json.loads(self.model.calls[-1][2])
        self.assertEqual([m["role"] for m in said[-2:]], ["assistant", "user"])
        self.assertEqual(said[-2]["content"], "The mainspring held.")

    def test_a_line_can_be_written_again_or_rewritten_and_an_echo_is_refused(self):
        gid = self.groups.create([self.ada, self.bo])["id"]
        self.script("The lamp is trimmed and burning clean tonight.", "The wick was cut fresh at dusk.", purpose="chat")
        first = self.groups.send(gid, "Ada, how is the light?")
        again = self.groups.again(gid)
        self.assertEqual(len(again["lines"]), len(first["lines"]))
        self.assertEqual(self.lines(again)[-1], ("Ada", "The wick was cut fresh at dusk."))
        view = self.groups.reword(gid, again["lines"][-1]["id"], " The wick is new. ")
        self.assertEqual(self.lines(view)[-1], ("Ada", "The wick is new."))
        with self.assertRaises(ValueError):
            self.groups.reword(gid, view["lines"][0]["id"], "Mine cannot be rewritten here.")
        # A model that only hands back what was said gets two more tries, and then no line is kept.
        self.script(*["Ada, how is the light?"] * 3, purpose="chat")
        view = self.groups.speak(gid, self.bo)
        self.assertIn("Bo:", view["failed"])
        self.assertEqual(len(view["lines"]), 2)
        self.assertFalse(view["writing"])

    def test_a_line_is_written_again_with_a_note(self):
        gid = self.groups.create([self.ada, self.bo])["id"]
        self.script("There is only me at the light.", "My son helps me with the lamp.", purpose="chat")
        self.groups.send(gid, "Ada, who is with you?")
        view = self.groups.again(gid, "Ada has a son", True)
        self.assertEqual(self.lines(view)[-1], ("Ada", "My son helps me with the lamp."))
        self.assertIn("Ada has a son", str(self.model.calls[-1]))
        self.assertEqual([m["text"] for m in self.store.memories(self.ada)], ["Ada has a son."])
        self.assertEqual(self.store.memories(self.bo), [])
        with self.assertRaises(ValueError):
            self.groups.again(gid, "Ada", True)
        self.assertFalse(self.groups.view(gid)["writing"])

    def test_the_last_line_written_again_follows_from_an_earlier_one_that_was_edited(self):
        gid = self.groups.create([self.ada, self.bo])["id"]
        self.script("I was born on Skerry island itself.", "Skerry born, then.", "A Carrow girl!", purpose="chat")
        self.groups.send(gid, "Ada, where are you from?")
        first = self.groups.speak(gid, self.bo)["lines"][1]
        self.groups.reword(gid, first["id"], "I was born in Carrow, over the water.")
        view = self.groups.again(gid)
        self.assertEqual([t for _, t in self.lines(view)][1:], ["I was born in Carrow, over the water.", "A Carrow girl!"])
        asked = str(self.model.calls[-1])
        self.assertIn("born in Carrow", asked)
        self.assertNotIn("born on Skerry", asked)

    def test_a_line_edited_after_it_was_noted_leaves_nothing_of_the_old_one(self):
        gid = self.groups.create([self.ada, self.bo])["id"]
        self.script("I was born on Skerry during the winter gales.", "Skerry born, then.", purpose="chat")
        self.groups.send(gid, "Ada, where are you from?")
        first = self.groups.speak(gid, self.bo)["lines"][1]
        self.script("I told Bo and Rory I was born on Skerry.", "I heard from Ada she was born on Skerry.", purpose="groupnote")
        self.clock.advance(timedelta(minutes=11))
        self.sched.run_due()
        self.assertIn("Skerry", self.store.told(self.ada)[0]["text"])
        # A stretch of its own, later: its note is not touched.
        self.script("My lamp wants new oil before Tuesday.", purpose="chat")
        self.groups.send(gid, "Ada, what are you up to?")
        self.script("I told them the lamp wants oil.", "I heard about my friend's lamp.", purpose="groupnote")
        self.clock.advance(timedelta(minutes=11))
        self.sched.run_due()

        self.groups.reword(gid, first["id"], "I was born in Carrow during the summer regatta.")
        told = [t["text"] for t in self.store.told(self.ada)]
        self.assertTrue(any("Carrow" in t for t in told))
        self.assertFalse(any("Skerry" in t for t in told))
        self.script("The lamp can wait.", purpose="chat")
        self.groups.again(gid)
        self.assertNotIn("born on Skerry", str(self.model.calls[-1]))
        self.assertNotIn("My lamp wants new oil", str(self.model.calls[-1]))      # the line being replaced is unsaid
        self.script("I told Bo and Rory I was born in Carrow.", "I told them it can wait.",
                    "I heard from Ada she was born in Carrow.", "I heard the lamp can wait.", purpose="groupnote")
        self.clock.advance(timedelta(minutes=11))
        self.sched.run_due()
        for cid in (self.ada, self.bo):
            notes = [e["text"] for e in self.store.events_of_types(cid, ("life",), 9) if e["meta"].get("group") == gid]
            self.assertEqual(len(notes), 2)
            self.assertIn("Carrow", notes[0])
            self.assertIn("can wait", notes[1])
            self.assertFalse(self.store.setting(f"renote:{cid}"))

    def test_a_line_of_the_conversation_is_never_kept_as_a_note(self):
        gid = self.groups.create([self.ada, self.bo], place="the harbour tavern")["id"]
        self.script("*smiles* I would love to come, and I will bring my oldest lantern.", "I can carry the chairs.", purpose="chat")
        self.groups.send(gid, "Ada and Bo, I am having a cookout on Saturday and I bought a new grill for it!")
        # Ada hands back the user's line and then her own; Bo says a new one, and then writes a note.
        self.script("I am having a cookout on Saturday and I bought a new grill for it!",
                    "I would love to come, and I will bring my oldest lantern.",
                    "I will see you both on Saturday, then!",
                    "Bo: I talked with Ada and Rory about a cookout, and offered to help with the chairs.", purpose="groupnote")
        self.clock.advance(timedelta(minutes=11))
        self.sched.run_due()
        note = lambda c: [e["text"] for e in self.store.events_of_types(c, ("life",), 5) if e["meta"].get("group") == gid]
        self.assertEqual(note(self.ada), ["I spent a while talking with Bo and Rory, all together at the harbour tavern."])
        self.assertEqual(note(self.bo), ["I talked with Ada and Rory about a cookout, and offered to help with the chairs."])
        # Nor can she write one down herself later on.
        from pach.tools import ToolContext, ToolError, note_event
        ctx = ToolContext(self.store, self.clock, self.ada, self.store.get_character(self.ada)["config"], None,
                          self.engine.workspace_root / "x", name="Ada")
        for line in ("I am having a cookout on Saturday and I bought a new grill for it!", "I can carry the chairs."):
            with self.assertRaisesRegex(ToolError, "said in a conversation"):
                note_event(ctx, {"text": line})

    def test_a_note_may_speak_of_what_was_said(self):
        from pach.tools import spoken
        lines = ["I got the job! I start on Monday.", "I knew you would! We have to celebrate."]
        for note in ("I talked with Bo and Rory. Rory got the job and starts on Monday, and I said we have to celebrate.",
                     'I heard Rory got the job. I told them "I knew you would" and meant it.'):
            self.assertFalse(spoken(note, lines), note)
        for line in ("I got the job! I start on Monday.", "We have to celebrate.", "I'm so happy for you, Rory."):
            self.assertTrue(spoken(line, lines), line)

    def test_once_it_is_quiet_each_keeps_their_own_note_of_it(self):
        gid = self.groups.create([self.ada, self.bo], place="the harbour tavern")["id"]
        self.script("I have kept the Skerry light for nine winters now and never missed a night.", "Good.", purpose="chat")
        self.groups.send(gid, "Ada and Bo, tell me something.")
        self.script("I sat with Bo and Rory at the tavern and told them about my nine winters.", purpose="groupnote")
        self.clock.advance(timedelta(minutes=11))
        self.sched.run_due()
        notes = {c: [e for e in self.store.events_of_types(c, ("life",), 5) if e["meta"].get("group") == gid]
                 for c in (self.ada, self.bo)}
        self.assertEqual(notes[self.ada][0]["text"], "I sat with Bo and Rory at the tavern and told them about my nine winters.")
        self.assertEqual(notes[self.bo][0]["text"], "I spent a while talking with Ada and Rory, all together at the harbour tavern.")
        self.assertIn("nine winters", " ".join(t["text"] for t in self.store.told(self.ada)))
        # Nothing new said: no second note.
        self.clock.advance(timedelta(minutes=30))
        self.sched.run_due()
        self.assertEqual(len([e for e in self.store.events_of_types(self.ada, ("life",), 9) if e["meta"].get("group")]), 1)
        # Rory was there, so in a later one-to-one it is not offered as news they have not heard.
        self.clock.advance(timedelta(hours=2))
        self.script("Evening.", purpose="chat")
        self.engine.chat(self.ada, "Hello again")
        system = [c for c in self.model.calls if c[0] == "chat"][-1][1]
        self.assertIn("nine winters", system)
        self.assertNotIn("has not heard any of this yet", system)

    def test_a_paused_one_stays_silent_and_one_removed_leaves_the_group(self):
        gid = self.groups.create([self.ada, self.bo])["id"]
        self.engine.set_paused(self.bo, True)
        self.script("Only me, then.", purpose="chat")
        view = self.groups.send(gid, "Everyone, a word?")
        self.assertEqual(self.lines(view)[1:], [("Ada", "Only me, then.")])
        with self.assertRaises(ValueError):
            self.groups.speak(gid, self.bo)
        self.store.delete_character(self.bo)
        self.assertEqual(self.store.groups(), [])       # one character alone is not a group

    def test_the_page_reaches_it_over_http(self):
        server = make_server(self.store, self.engine, port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}"

        def call(path, body=None):
            req = urllib.request.Request(url + path, None if body is None else json.dumps(body).encode(),
                                         {"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.load(resp)
        try:
            self.assertEqual([w["world"] for w in call("/api/state")["worlds"]], ["The Arlow coast"])
            gid = call("/api/groups", {"members": [self.ada, self.bo], "name": "The harbour lot"})["id"]

            def settled():
                # The request does not wait for the lines: they are written behind it, and the page asks.
                for _ in range(200):
                    view = call(f"/api/groups/{gid}")
                    if not view["writing"]:
                        return view
                    time.sleep(0.02)
                self.fail("the line never came")
            self.script("Here.", "Still here.", purpose="chat")
            call(f"/api/groups/{gid}", {"text": "Ada?"})
            self.assertEqual(self.lines(settled()), [("user", "Ada?"), ("Ada", "Here.")])
            call(f"/api/groups/{gid}/speak", {"character": self.bo})
            said = settled()
            self.assertEqual(self.lines(said)[-1], ("Bo", "Still here."))
            # A line that never comes is on the page for whoever asks, not only in the answer to the request.
            self.script(*["Still here."] * 3, purpose="chat")
            call(f"/api/groups/{gid}/speak", {"character": self.ada})
            said = settled()
            self.assertIn("Ada:", said["failed"])
            self.assertEqual(call(f"/api/groups/{gid}?rev={said['rev']}"), {"rev": said["rev"], "writing": None, "same": True, "failed": said["failed"]})
            self.assertEqual(call("/api/state")["groups"][0]["last"]["text"], "Still here.")
            for path, body in ((f"/api/groups/{gid}/speak", {"character": self.eve}), ("/api/groups", {"members": [self.ada, self.eve]}),
                               ("/api/groups/999", {"text": "Anyone?"})):
                with self.assertRaises(urllib.error.HTTPError) as refused:
                    call(path, body)
                self.assertIn(refused.exception.code, (400, 404))
                refused.exception.close()
            self.assertEqual(call(f"/api/groups/{gid}/remove", {}), {"removed": gid})
            self.assertEqual(call("/api/state")["groups"], [])
        finally:
            server.shutdown()
            server.server_close()


class PaperTests(Base):
    """The morning paper: yesterday in each world, written up once a day for the user to read."""

    def setUp(self):
        super().setUp()
        card = lambda name: {"name": name, "description": f"{name} lives in Arlow.", "world": "Arlow"}
        self.ada = self.store.create_character("Ada", card("Ada"), CharacterConfig(user_name="Flynn"))
        self.bo = self.store.create_character("Bo", card("Bo"), CharacterConfig(user_name="Flynn"))

    def next_morning(self):
        from pach.engine import _local
        self.clock.advance(timedelta(days=1))
        hour = _local(self.clock.now()).hour
        if hour < 8:
            self.clock.advance(timedelta(hours=8 - hour))

    def papers(self):
        return [c for c in self.model.calls if c[0] == "paper"]

    def test_yesterday_is_written_up_once_in_the_morning(self):
        self.store.add_event(self.ada, "life", "I trimmed the lamp wick and climbed the tower twice.")
        self.store.add_event(self.bo, "life", "I sold the last of the rope to a trawler crew.")
        self.assertEqual(self.engine.write_papers(), [])        # the day is not over: nothing to tell yet
        self.next_morning()
        self.store.add_event(self.bo, "life", "I opened the shop early today.")       # today's, for tomorrow's paper
        self.script("HEADLINE: Rope sells out at the chandlery\n## Last coil goes to a trawler\nBo sold the last of the rope "
                    "to a trawler crew yesterday.\n\n**In brief**\nAda trimmed the lamp wick and climbed the tower twice.",
                    purpose="paper")
        made = self.engine.write_papers()
        self.assertEqual([(p["place"], p["headline"]) for p in made], [("Arlow", "Rope sells out at the chandlery")])
        paper = self.store.papers()[0]
        self.assertEqual([s["title"] for s in paper["stories"]], ["Last coil goes to a trawler", "In brief"])
        self.assertEqual((paper["about"], paper["solo"], paper.get("plain")), (["Ada", "Bo"], False, None))
        system, asked = self.papers()[0][1:]
        self.assertIn("the morning paper of Arlow", system)
        self.assertIn("for Flynn to read", system)
        self.assertIn("Bo's own notes of the day:\n- I sold the last of the rope", asked)
        self.assertNotIn("opened the shop early", asked)
        # It is paid for from somebody's own time, and no character has it on their record.
        self.assertGreater(self.store.spent(self.ada, "auto") + self.store.spent(self.bo, "auto"), 0)
        self.assertNotIn("Rope sells out", " ".join(e["text"] for c in (self.ada, self.bo) for e in self.store.feed(c)))
        # One a day: the next pass writes nothing and asks nothing.
        self.assertEqual(self.engine.write_papers(), [])
        self.assertEqual(len(self.papers()), 1)

    def test_a_reply_in_no_shape_leaves_their_own_words(self):
        self.store.add_event(self.ada, "life", "I trimmed the lamp wick and climbed the tower twice.")
        self.next_morning()
        self.script("Sure! Here is a lovely newspaper for you.", purpose="paper")
        self.engine.write_papers()
        paper = self.store.papers()[0]
        self.assertEqual((paper["headline"], paper["plain"]), ("Yesterday in Arlow", True))
        self.assertEqual(paper["stories"], [{"title": "Ada", "text": "I trimmed the lamp wick and climbed the tower twice."}])

    def test_no_paper_when_nothing_happened_or_it_is_switched_off(self):
        self.next_morning()
        self.assertEqual(self.engine.write_papers(), [])
        self.store.add_event(self.ada, "life", "I trimmed the lamp wick and climbed the tower twice.")
        self.next_morning()
        self.engine.paper = False
        self.assertEqual(self.engine.write_papers(), [])
        self.assertEqual((self.papers(), self.store.papers()), ([], []))

    def test_a_character_with_no_world_has_a_paper_of_their_own(self):
        wren = self.store.create_character("Wren", {"name": "Wren", "description": "A keeper."}, CharacterConfig())
        self.store.add_event(wren, "life", "I walked the cliff path and counted the gannets.")
        self.next_morning()
        self.script("HEADLINE: Gannets counted\n## A walk on the cliff\nWren walked the cliff path and counted the gannets.",
                    purpose="paper")
        made = self.engine.write_papers()
        self.assertEqual([(p["place"], p["solo"], p["about"]) for p in made], [("Wren", True, ["Wren"])])

    def test_a_world_with_many_papers_does_not_crowd_out_another(self):
        for day in range(1, 7):
            self.store.add_paper(f"2026-01-0{day}", "Arlow", {"headline": f"Fog {day}", "stories": []})
        self.store.add_paper("2026-01-01", "Tessel", {"headline": "Docks shut", "stories": []})
        self.assertEqual([p["headline"] for p in self.store.papers(2)], ["Fog 6", "Fog 5", "Docks shut"])

    def test_the_page_is_told_of_papers_and_when_it_was_last_looked_at(self):
        self.store.add_paper("2026-01-02", "Arlow", {"headline": "Fog all day", "stories": [], "of": "2026-01-01"})
        server = make_server(self.store, self.engine, port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        def state():
            with urllib.request.urlopen(base + "/api/state") as resp:
                return json.load(resp)
        try:
            first = state()
            self.assertEqual((first["looked"], [p["headline"] for p in first["papers"]]), (None, ["Fog all day"]))
            with urllib.request.urlopen(urllib.request.Request(base + "/api/looked", data=b"", method="POST")) as resp:
                self.assertEqual(resp.status, 200)
            self.assertEqual(state()["looked"], self.store._now())
            # One world looked at on its own leaves the news of the others as news, and looking at all of them settles both.
            before = self.store._now()
            self.clock.advance(timedelta(hours=1))
            def look(**body):
                urllib.request.urlopen(urllib.request.Request(base + "/api/looked", data=json.dumps(body).encode(), method="POST",
                                                              headers={"Content-Type": "application/json"})).close()
                return state()["looked"], state()["looked_in"]
            self.assertEqual(look(world="arlow"), (before, {"arlow": self.store._now()}))
            self.assertEqual(look(world="nowhere at all"), (before, {"arlow": self.store._now()}))
            self.assertEqual(look(), (self.store._now(), {}))
        finally:
            server.shutdown()
            server.server_close()


class SetupTests(Base):
    """A PACh started with no password asks whoever opens it first for a name and a password."""

    def serve(self, **more):
        from pach.serve import Account
        server = make_server(self.store, self.engine, port=0, account=Account(self.root / "account.json"), **more)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def ask(self, path, body=None, auth=None):
        import base64
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = auth if auth.startswith("Bearer ") else \
                "Basic " + base64.b64encode(f"anyone:{auth}".encode()).decode()
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(), headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.load(e)

    def test_the_first_visitor_makes_it_theirs(self):
        self.serve()
        self.assertTrue(self.ask("/api/state")[1]["setup"])
        # What will not do is refused, and it stays open and unclaimed.
        for bad in ({"name": "", "password": "long enough"}, {"name": "Mara", "password": "short"},
                    {"name": "Mara"}, {"name": "Mara", "password": " padded word "}):
            self.assertEqual(self.ask("/api/setup", bad)[0], 400, bad)
        self.assertFalse((self.root / "account.json").exists())
        self.assertEqual(self.ask("/api/setup", {"name": "  Mara ", "password": "kelp and tar 4"}),
                         (200, {"name": "Mara", "password": True}))      # and it signs that browser in: see SignInTests
        # From now on every request needs it: a sign-in, or SillyTavern's API key.
        self.assertEqual(self.ask("/api/state")[0], 401)
        self.assertEqual(self.ask("/api/state", auth="kelp and tar 5")[0], 401)
        status, state = self.ask("/api/state", auth="kelp and tar 4")
        self.assertEqual((status, state["setup"], state["user_name"]), (200, False, "Mara"))
        self.assertEqual(self.ask("/api/state", auth="Bearer kelp and tar 4")[0], 200)
        # It cannot be claimed twice, and the password is written down nowhere.
        self.assertEqual(self.ask("/api/setup", {"name": "Odd", "password": "another word"}, auth="kelp and tar 4")[0], 409)
        kept = (self.root / "account.json").read_text("utf-8")
        self.assertNotIn("kelp", kept)
        self.assertNotIn("kelp", json.dumps(self.store.setting("behaviour")))
        # A restart finds it as it was left.
        self.serve()
        self.assertEqual(self.ask("/api/state")[0], 401)
        self.assertEqual(self.ask("/api/state", auth="kelp and tar 4")[0], 200)

    def test_it_can_be_left_open_and_is_not_asked_again(self):
        self.serve()
        self.assertEqual(self.ask("/api/setup", {"name": "Mara", "skip": True}), (200, {"name": "Mara", "password": False}))
        status, state = self.ask("/api/state")
        self.assertEqual((status, state["setup"], state["user_name"]), (200, False, "Mara"))

    def test_a_password_from_the_start_needs_no_setting_up(self):
        self.serve(password="tide table 9")
        status, state = self.ask("/api/state", auth="tide table 9")
        self.assertEqual((status, state["setup"]), (200, False))
        self.assertEqual(self.ask("/api/setup", {"name": "Mara", "password": "kelp and tar 4"}, auth="tide table 9")[0], 409)
        self.assertFalse((self.root / "account.json").exists())

    def test_the_password_chosen_here_can_be_changed_here(self):
        self.serve()
        self.ask("/api/setup", {"name": "Mara", "password": "kelp and tar 4"})
        old, new = "kelp and tar 4", "salt and rope 7"
        self.assertEqual(self.ask("/api/state", auth=old)[1]["password"], "chosen")
        # Not without the one in force, and not for one that will not do.
        self.assertEqual(self.ask("/api/password", {"current": "a guess at it", "new": new}, auth=old)[0], 403)
        self.assertEqual(self.ask("/api/password", {"new": new}, auth=old)[0], 403)
        self.assertEqual(self.ask("/api/password", {"current": old, "new": "short"}, auth=old)[0], 400)
        self.assertEqual(self.ask("/api/password", {"current": old, "new": new})[0], 401)      # nor by someone not signed in
        self.assertEqual(self.ask("/api/state", auth=old)[0], 200)
        self.assertEqual(self.ask("/api/password", {"current": old, "new": new}, auth=old), (200, {"changed": True}))
        # The old one opens nothing now, the name is kept, and the new one is written down nowhere.
        self.assertEqual(self.ask("/api/state", auth=old)[0], 401)
        status, state = self.ask("/api/state", auth=new)
        self.assertEqual((status, state["user_name"], state["password"]), (200, "Mara", "chosen"))
        kept = json.loads((self.root / "account.json").read_text("utf-8"))
        self.assertEqual(kept["name"], "Mara")
        self.assertNotIn("salt and rope", json.dumps(kept))
        self.serve()        # and a restart finds the new one
        self.assertEqual(self.ask("/api/state", auth=new)[0], 200)

    def test_one_left_open_can_be_given_a_password_later(self):
        self.serve()
        self.ask("/api/setup", {"name": "Mara", "skip": True})
        self.assertEqual(self.ask("/api/state")[1]["password"], "none")
        self.assertEqual(self.ask("/api/password", {"new": "salt and rope 7"})[0], 200)
        self.assertEqual(self.ask("/api/state")[0], 401)
        self.assertEqual(self.ask("/api/state", auth="salt and rope 7")[1]["locked"], True)

    def test_a_password_from_the_start_is_changed_there(self):
        self.serve(password="tide table 9")
        self.assertEqual(self.ask("/api/state", auth="tide table 9")[1]["password"], "start")
        self.assertEqual(self.ask("/api/password", {"current": "tide table 9", "new": "salt and rope 7"},
                                  auth="tide table 9")[0], 409)
        self.assertEqual(self.ask("/api/state", auth="tide table 9")[0], 200)


class SignInTests(Base):
    """The sign-in page: the password once, then a cookie that stands in for it on that browser."""

    def setUp(self):
        super().setUp()
        from pach.serve import Account
        self.server = make_server(self.store, self.engine, port=0, password="tide table 9",
                                  account=Account(self.root / "account.json"))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def ask(self, path, body=None, cookie=None):
        headers = {"Content-Type": "application/json", **({"Cookie": cookie} if cookie else {})}
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(), headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.headers.get("Set-Cookie") or "", resp.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.headers.get("WWW-Authenticate"), e.read()

    def test_the_password_once_then_the_cookie(self):
        # A stranger asking for the page is shown the sign-in page, with nothing for a browser's own box.
        status, box, page = self.ask("/")
        self.assertEqual((status, box), (401, None))
        self.assertIn(b"<h1>Sign in</h1>", page)
        self.assertEqual(self.ask("/api/login", {"password": "tide table 8"})[0], 401)
        self.assertEqual(self.ask("/api/login", {})[0], 401)
        status, cookie, _ = self.ask("/api/login", {"password": "tide table 9"})
        self.assertEqual(status, 200)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertNotIn("tide", cookie)
        mine = cookie.split(";")[0]
        status, _, page = self.ask("/", cookie=mine)
        self.assertEqual(status, 200)
        self.assertNotIn(b"<h1>Sign in</h1>", page)
        status, _, state = self.ask("/api/state", cookie=mine)
        self.assertEqual((status, json.loads(state)["locked"]), (200, True))
        # One made up, or tampered with, opens nothing.
        self.assertEqual(self.ask("/api/state", cookie=mine.split("=")[0] + "=9999999999.abcd.abcd")[0], 401)
        self.assertEqual(self.ask("/api/state", cookie=mine[:-1] + ("0" if mine[-1] != "0" else "1"))[0], 401)
        # Signing out takes the cookie back off the browser.
        status, cookie, _ = self.ask("/api/logout", {}, cookie=mine)
        self.assertEqual(status, 200)
        self.assertRegex(cookie, r"pach_session_[0-9a-f]{8}=;")
        self.assertIn("Max-Age=0", cookie)

    def test_a_sign_in_outlasts_a_restart_but_not_a_new_password(self):
        from pach.serve import Account
        mine = self.ask("/api/login", {"password": "tide table 9"})[1].split(";")[0]
        def again(password):
            server = make_server(self.store, self.engine, port=0, password=password, account=Account(self.root / "account.json"))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(lambda: (server.shutdown(), server.server_close()))
            self.base = f"http://127.0.0.1:{server.server_address[1]}"
        again("tide table 9")
        self.assertEqual(self.ask("/api/state", cookie=mine)[0], 200)
        again("a new password")
        self.assertEqual(self.ask("/api/state", cookie=mine)[0], 401)


class NotifyTests(Base):
    """Notifications by way of an ntfy server: a character's own message, and the morning paper."""

    def setUp(self):
        super().setUp()
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        got = self.got = []

        class Ntfy(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if body["topic"] == "locked" and self.headers.get("Authorization") != "Bearer tk_sample":
                    self.send_response(401)
                    self.send_header("Content-Length", "0")
                    return self.end_headers()
                got.append((body, self.headers.get("Authorization")))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        self.ntfy = ThreadingHTTPServer(("127.0.0.1", 0), Ntfy)
        threading.Thread(target=self.ntfy.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.ntfy.shutdown(), self.ntfy.server_close()))
        self.url = f"http://127.0.0.1:{self.ntfy.server_address[1]}"
        self.ada = self.store.create_character("Ada Vane", {"name": "Ada Vane", "description": "A keeper."},
                                               CharacterConfig(user_name="Flynn"))

    def notifier(self, topic="pach-flynn", token=None, **more):
        from pach.notify import notify_from_start
        from pach.serve import Notifier
        self.logged = []
        return Notifier(self.store, notify_from_start(more.pop("url", self.url), topic, more.pop("link", "http://pach.test:8000")),
                        token, self.logged.append)

    def test_a_message_a_character_starts_reaches_the_phone_once(self):
        n = self.notifier()
        self.store.add_message(self.ada, "out", "initiated", "Written before notifications were on.")
        self.assertEqual((n.sweep(), self.got), (0, []))            # the first pass only marks where things stand
        self.store.add_message(self.ada, "in", "chat", "Morning.", read=True)
        self.store.add_message(self.ada, "out", "chat", "Morning, Flynn.", read=True)
        self.assertEqual(n.sweep(), 0)                              # a reply in a conversation is not news
        self.store.add_message(self.ada, "out", "initiated", "The lamp glass cracked in the night. Come and see?")
        self.assertEqual(n.sweep(), 1)
        body, auth = self.got[0]
        self.assertEqual((body["topic"], body["title"], body["message"], body["click"], auth),
                         ("pach-flynn", "Ada Vane", "The lamp glass cracked in the night. Come and see?",
                          "http://pach.test:8000/#ada-vane/chat", None))
        self.assertEqual((n.sweep(), len(self.got)), (0, 1))

    def test_the_paper_is_announced_and_each_kind_can_be_switched_off(self):
        n = self.notifier()
        n.sweep()
        paper = {"place": "Arlow", "headline": "Rope sells out at the chandlery", "solo": False}
        self.assertEqual(n.sweep([paper]), 1)
        self.assertEqual((self.got[0][0]["title"], self.got[0][0]["message"], self.got[0][0]["click"]),
                         ("The Arlow Morning Paper", "Rope sells out at the chandlery", "http://pach.test:8000/#!everyone/arlow"))
        from pach.serve import paper_title
        self.assertEqual([paper_title({"place": p}) for p in ("The Tessel Reach", "the Reach", "Thessaly")],     # its own "The" is not doubled
                         ["The Tessel Reach Morning Paper", "The Reach Morning Paper", "The Thessaly Morning Paper"])
        self.assertEqual(paper_title({"place": "The Reach", "solo": True}), "News of The Reach")
        self.store.set_setting("notify", {"first": False, "paper": False})
        self.store.add_message(self.ada, "out", "initiated", "Are you there?")
        self.assertEqual((n.sweep([paper]), len(self.got)), (0, 1))
        # Switched on again, what was written meanwhile is not sent late.
        self.store.set_setting("notify", None)
        self.assertEqual((n.sweep(), len(self.got)), (0, 1))

    def test_nothing_is_sent_in_the_quiet_hours_and_what_was_written_is_told_of_after(self):
        from pach.engine import _local
        from pach.notify import check_notify, is_quiet
        on = {"quiet": True, "quiet_from": 22, "quiet_until": 7}
        self.assertEqual([h for h in range(24) if is_quiet(on, h)], [0, 1, 2, 3, 4, 5, 6, 22, 23])
        self.assertEqual([h for h in range(24) if is_quiet({**on, "quiet_from": 13, "quiet_until": 15}, h)], [13, 14])
        self.assertFalse(any(is_quiet({**on, "quiet": False}, h) or is_quiet({**on, "quiet_until": 22}, h) for h in range(24)))
        with self.assertRaises(ValueError):
            check_notify({"quiet_from": 24})
        n = self.notifier()
        n.sweep()
        hour = _local(self.clock.now()).hour
        self.store.set_setting("notify", {"quiet": True, "quiet_from": hour, "quiet_until": (hour + 2) % 24})
        self.store.add_message(self.ada, "out", "initiated", "Are you awake?")
        paper = {"place": "Arlow", "headline": "Fog on the bar", "solo": False}
        self.assertEqual((n.sweep([paper]), n.sweep(), self.got), (0, 0, []))
        self.clock.advance(timedelta(hours=2, minutes=5))                 # the quiet hours are over
        self.assertEqual(n.sweep(), 2)
        self.assertEqual(sorted(b["message"] for b, _ in self.got), ["Are you awake?", "Fog on the bar"])
        self.assertEqual((n.sweep(), len(self.got)), (0, 2))              # once

    def test_a_character_can_be_left_out_of_notifications(self):
        bo = self.store.create_character("Bo", {"name": "Bo", "description": "A clockmaker."}, CharacterConfig(user_name="Flynn"))
        n = self.notifier()
        n.sweep()
        self.store.set_switch(self.ada, "notify", False)
        with self.assertRaises(KeyError):
            self.store.set_switch(self.ada, "daily_tokens_chat", True)   # only the on-or-off ones
        self.store.add_message(self.ada, "out", "initiated", "From Ada.")
        self.store.add_message(bo, "out", "initiated", "From Bo.")
        self.assertEqual((n.sweep(), [b["title"] for b, _ in self.got]), (1, ["Bo"]))
        self.store.set_switch(self.ada, "notify", True)
        self.assertEqual((n.sweep(), len(self.got)), (0, 1))              # what she wrote meanwhile is not sent late

    def test_what_has_not_been_read_is_counted_until_the_chat_is_looked_at(self):
        self.store.add_line(self.ada, "self", "An old line.")
        self.assertEqual(self.store.unread(self.ada), 0)                  # the first time, all of it counts as seen
        self.clock.advance(timedelta(minutes=1))
        self.store.add_line(self.ada, "user", "Morning.")
        first = self.store.add_line(self.ada, "self", "Morning, Flynn.")
        self.store.add_message(self.ada, "out", "initiated", "The lamp glass cracked.")      # not on the chat page yet
        self.assertEqual((self.store.unread(self.ada), self.store.overview(self.ada)["unread"]), (2, 2))
        from pach.talk import Talk
        talk = Talk(self.store, self.engine)
        view = talk.view(self.ada)                                        # the page takes the started message up
        self.assertLess(view["seen"], first)                              # and is told where what is new begins
        self.assertEqual(self.store.unread(self.ada), 2)                  # counted once, not twice
        self.assertEqual(self.store.mark_seen(self.ada)["line"], view["lines"][-1]["id"])
        self.assertEqual(self.store.unread(self.ada), 0)

    def test_the_token_goes_only_to_the_server_from_the_start_and_a_failure_is_let_go(self):
        n = self.notifier(topic="locked", token="tk_sample")
        n.sweep()
        self.store.add_message(self.ada, "out", "initiated", "First.")
        self.assertEqual((n.sweep(), self.got[0][1]), (1, "Bearer tk_sample"))
        # An address typed on the Settings page later is not sent the token.
        other = self.notifier(topic="locked", token="tk_sample", url="http://127.0.0.1:9")
        self.store.set_setting("notify", {"url": self.url})
        self.store.add_message(self.ada, "out", "initiated", "Second.")
        self.assertEqual(other.sweep(), 0)
        self.assertIn("401", self.logged[0])
        self.assertNotIn("tk_sample", self.logged[0])
        self.assertEqual((other.sweep(), len(self.got)), (0, 1))      # not tried again

    def test_the_settings_page_saves_and_tests_without_showing_the_token(self):
        server = make_server(self.store, self.engine, port=0, notifier=self.notifier(topic="", token="tk_sample", link=""))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        base = f"http://127.0.0.1:{server.server_address[1]}/api/settings"

        def post(path, body):
            req = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return resp.status, json.load(resp)
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, json.load(e)

        with urllib.request.urlopen(base) as resp:
            raw = resp.read().decode()
        shown = json.loads(raw)["notify"]
        self.assertEqual((shown["on"], shown["has_token"], shown["values"]["url"]), (False, True, self.url))
        self.assertNotIn("tk_sample", raw)
        for bad in ({"topic": "two words"}, {"url": "ftp://x"}, {"first": "yes"}, {"token": "x"}):
            self.assertEqual(post("/notify", bad)[0], 400, bad)
        # A test goes to what is typed, saved or not.
        self.assertEqual(post("/notify/test", {"url": self.url, "topic": "pach-flynn"})[1]["ok"], True)
        self.assertEqual(self.got[0][0]["title"], "PACh can reach you")
        self.assertIsNone(self.store.setting("notify"))
        answer = post("/notify/test", {"url": "http://127.0.0.1:9", "topic": "pach-flynn"})[1]
        self.assertEqual((answer["ok"], "tk_sample" in json.dumps(answer)), (False, False))
        status, saved = post("/notify", {"topic": "pach-flynn", "paper": False})
        self.assertEqual((status, saved["notify"]["set_here"], saved["notify"]["on"]), (200, ["paper", "topic"], True))


class SharedModelTests(Base):
    """A model server shared with other people answers one request at a time. What characters do in
    their own time gives way to someone talking, and to a server that is busy with anyone's request."""

    def perf(self, answer):
        """A stand-in for KoboldCpp's report of how busy it is. `answer` is a dict to send, or None for a 404."""
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from pach.models import OpenAICompatBackend
        asked = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                asked.append(self.path)
                body = json.dumps(answer[0]).encode() if answer[0] is not None else b"{}"
                self.send_response(200 if answer[0] is not None else 404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), OpenAICompatBackend._deaf.clear()))
        return OpenAICompatBackend(f"http://127.0.0.1:{server.server_address[1]}/v1", "local"), asked

    def test_a_models_thinking_aloud_is_not_part_of_its_reply(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from pach.models import ModelError, OpenAICompatBackend, extract_json, without_thinking
        self.assertEqual(without_thinking("<think>\nShe asked about the lamp.\n</think>\n\nThe lamp is lit."), "The lamp is lit.")
        self.assertEqual(without_thinking("She asked about the lamp. I should answer.</think>The lamp is lit."), "The lamp is lit.")
        self.assertEqual(without_thinking("<THINKING>a</THINKING>One. <think>b</think>Two."), "One. Two.")
        self.assertEqual(without_thinking("The lamp is lit. <think>and now I wonder"), "The lamp is lit.")
        self.assertEqual(without_thinking("I think <3 the lamp is lit."), "I think <3 the lamp is lit.")
        self.assertEqual(extract_json(without_thinking('<think>{"act": false} maybe?</think>{"act": true}')), {"act": True})
        said = ["<think>Rory wants to know about the lamp.</think>\nThe lamp is lit."]

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                body = json.dumps({"choices": [{"message": {"content": said[0]}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        model = OpenAICompatBackend(f"http://127.0.0.1:{server.server_address[1]}/v1", "local")
        self.assertEqual(model.chat("You are Ada.", [{"role": "user", "content": "Is the lamp lit?"}]).text, "The lamp is lit.")
        # Nothing but thinking is no answer, and says what to do about it.
        said[0] = "<think>Rory wants to know about the lamp, and I"
        with self.assertRaises(ModelError) as failed:
            model.complete("mood", "You are Ada.", "How do you feel?")
        self.assertIn("Turn thinking off", str(failed.exception))

    def test_the_server_says_when_it_is_busy(self):
        answer = [{"idle": 1, "queue": 0}]
        model, asked = self.perf(answer)
        self.assertFalse(model.busy())
        self.assertEqual(asked, ["/api/extra/perf"])
        answer[0] = {"idle": 0, "queue": 0}
        self.assertTrue(model.busy())
        answer[0] = {"idle": 1, "queue": 2}
        self.assertTrue(model.busy())

    def test_a_server_that_does_not_say_counts_as_free_and_is_not_pestered(self):
        answer = [None]
        model, asked = self.perf(answer)
        self.assertFalse(model.busy())
        self.assertFalse(model.busy())
        self.assertEqual(len(asked), 1)

    def test_own_time_holds_off_and_then_goes_ahead(self):
        from pach.models import Patience
        talking, busy, now, said = [False], [False], [0.0], []

        class Model:
            def busy(self):
                return busy[0]

        hold = Patience(lambda: talking[0], lambda: Model(), limit=600, say=said.append, clock=lambda: now[0])
        self.assertFalse(hold())
        talking[0] = True
        self.assertTrue(hold())
        talking[0], busy[0] = False, True
        now[0] = 300
        self.assertTrue(hold())
        self.assertEqual(len(said), 1)          # said once, not on every pass
        now[0] = 601
        self.assertFalse(hold())                # it has waited long enough: one goes ahead
        self.assertTrue(hold())                 # and the wait starts over
        busy[0] = False
        self.assertFalse(hold())
        # A model that cannot say how busy it is (the demo model, the tests') never holds anything up.
        self.assertFalse(Patience(lambda: False, lambda: self.model)())

    def test_a_held_wake_up_stays_due(self):
        from pach.scheduler import Scheduler
        cid, held = self.make(), [True]
        sched = Scheduler(self.store, self.engine, self.clock, hold=lambda: held[0])
        self.assertEqual(sched.run_due(), [])
        self.assertEqual(self.model.calls, [])
        held[0] = False
        self.assertEqual(len(sched.run_due()), 1)

    def test_someone_talking_is_known_for_as_long_as_the_reply_takes(self):
        cid, seen = self.make(), []
        chat = self.model.chat
        self.model.chat = lambda *a, **k: (seen.append(self.engine.talking), chat(*a, **k))[1]
        self.assertFalse(self.engine.talking)
        self.engine.chat(cid, "Are you there?")
        self.assertEqual(seen[:1], [True])
        self.assertFalse(self.engine.talking)
        self.engine.chat(cid, "!pending")       # a command asks the model nothing, and holds nothing up
        self.assertEqual(len(seen), 1)

    def test_own_time_waits_twice_as_long_for_its_answer(self):
        from unittest import mock
        from pach.models import ModelError, OpenAICompatBackend, background
        waits = []

        def refuse(request, timeout=None):
            waits.append(timeout)
            raise OSError("nobody home")

        model = OpenAICompatBackend("http://127.0.0.1:9/v1", "local", timeout=40)
        with mock.patch("pach.models.urllib.request.urlopen", refuse):
            with self.assertRaises(ModelError):
                model.chat("You are Wren.", [{"role": "user", "content": "Hello"}])
            with background(), self.assertRaises(ModelError):
                model.complete("triage", "You are Wren.", "Anything to do?")
            with self.assertRaises(ModelError):
                model.chat("You are Wren.", [{"role": "user", "content": "Hello"}])
        self.assertEqual(waits, [40, 80, 40])


MP3 = b"ID3\x03\x00\x00" + b"\x00" * 40


class Mouth:
    """A stand-in voice server: remembers what it was asked to say and hands back a small file."""

    def __init__(self):
        self.asked, self.fail = [], None

    def say(self, text, voice=None):
        self.asked.append((text, voice))
        if self.fail:
            from pach.voice import VoiceError
            raise VoiceError(self.fail)
        return MP3 + bytes([len(self.asked)]), "mp3"


class VoiceTests(Base):
    """Voice notes on the chat page: asked for, or her own idea, spoken by a voice server PACh is linked to."""

    def setUp(self):
        super().setUp()
        from pach.talk import Talk
        self.cid = self.store.create_character(
            "Ada", {"name": "Ada", "description": "Ada keeps bees."}, CharacterConfig(user_name="Rory"))
        self.mouth = Mouth()
        self.talk = Talk(self.store, self.engine, folder=self.root / "pictures")
        self.talk._spawn = lambda work: work()        # spoken before the call returns, not on a thread
        self.talk.configure_voice(self.mouth, chance=0)

    def notes(self, view=None):
        return [(l["who"], l["voice"]["status"]) for l in (view or self.talk.view(self.cid))["lines"] if "voice" in l]

    def test_only_her_words_are_said_aloud(self):
        from pach.voice import spoken
        self.assertEqual(spoken("*wipes her hands* Come and see the hives. *smiles*"), "Come and see the hives.")
        self.assertEqual(spoken('She looks up from the frame. "You are early," she says. "Tea?"'), "You are early, Tea?")
        self.assertEqual(spoken('I would call that "fine" and no better, if you want the truth of it.'),
                         "I would call that fine and no better, if you want the truth of it.")
        self.assertEqual(spoken("*nods and goes back to the smoker*"), "")
        self.assertEqual(spoken("**Well.** See https://example.com/x (quietly) _now_."), "Well. See now .")
        self.assertLessEqual(len(spoken("A sentence of some length. " * 200)), 2000)
        self.assertTrue(spoken("A sentence of some length. " * 200).endswith("length."))

    def test_a_voice_note_asked_for_comes_with_her_reply(self):
        self.script("*laughs* Fine. The bees are loud today, and so am I.", purpose="chat")
        view = self.talk.send(self.cid, "Can you send me a voice note? I miss your voice.")
        self.assertEqual(self.notes(view), [("self", "done")])
        self.assertEqual(self.mouth.asked, [("Fine. The bees are loud today, and so am I.", None)])
        self.assertIn("is asking to hear you", next(c for c in self.model.calls if c[0] == "chat")[1])
        raw, kind = self.talk.voice_file(self.cid, view["lines"][-1]["voice"]["id"])
        self.assertEqual((raw[:3], kind), (b"ID3", "audio/mpeg"))
        self.assertTrue((self.root / "voice" / str(self.cid)).is_dir())
        # Nothing asked and nothing said about one: an ordinary reply is only text.
        self.script("The hives are quiet now.", purpose="chat")
        self.assertEqual(self.notes(self.talk.send(self.cid, "How is the evening?")), [("self", "done")])
        # She says she is sending one, in the voice her card names.
        self.store.change_card(self.cid, {"voice": "bf_emma"}, "test")
        self.script("*records a voice message* Goodnight, Rory.", purpose="chat")
        self.talk.send(self.cid, "Goodnight.")
        self.assertEqual(self.mouth.asked[-1], ("Goodnight, Rory.", "bf_emma"))

    def test_any_line_of_hers_can_be_said_aloud_and_a_changed_line_loses_its_note(self):
        from pach.talk import Unlinked
        self.script("The first swarm of the year came today.", purpose="chat")
        view = self.talk.send(self.cid, "Any news?")
        hers = view["lines"][-1]["id"]
        self.assertEqual((view["can"]["voice"], self.notes(view)), (True, []))
        self.assertEqual(self.notes(self.talk.speak(self.cid, hers)), [("self", "done")])
        with self.assertRaises(ValueError):
            self.talk.speak(self.cid, view["lines"][-2]["id"])       # the user's own line
        # !voice says her last line; a line with only an action in it has nothing to say.
        self.assertEqual(self.notes(self.talk.send(self.cid, "!voice")), [("self", "done")])
        self.assertEqual(len(self.mouth.asked), 2)
        # Rewritten, the line no longer has the note that said the old words, nor its file.
        folder = self.root / "voice" / str(self.cid)
        self.assertEqual(len(list(folder.iterdir())), 1)
        self.talk.reword(self.cid, hers, "The second swarm of the year came today.")
        self.assertEqual((self.notes(), list(folder.iterdir())), ([], []))
        # One that fails says why, and can be tried again.
        self.mouth.fail = "the voice server is off"
        failed = next(l for l in self.talk.speak(self.cid, hers)["lines"] if l["id"] == hers)
        self.assertEqual((failed["voice"]["status"], failed["voice"]["error"]), ("failed", "the voice server is off"))
        self.mouth.fail = None
        self.assertEqual(self.notes(self.talk.speak(self.cid, hers)), [("self", "done")])
        # With no voice server there is nothing to press, and asking says so.
        self.talk.configure_voice(None)
        self.assertFalse(self.engine.voice)
        with self.assertRaises(Unlinked):
            self.talk.speak(self.cid, hers)
        self.assertIn("No voice server is linked", self.talk.send(self.cid, "!voice")["lines"][-1]["text"])

    def test_the_daily_share_holds_back_her_own_voice_notes_but_not_one_asked_for(self):
        self.store.set_limits(self.cid, {"daily_voice_cap": 1})
        self.script("*sends a voice note* Morning.", "*sends a voice note* Still morning.",
                    "Here I am again, then.", purpose="chat")
        self.talk.send(self.cid, "Hello.")
        self.talk.send(self.cid, "Hello again.")
        self.assertEqual(len(self.mouth.asked), 1)
        self.talk.send(self.cid, "Send me a voice message, please.")
        self.assertEqual(len(self.mouth.asked), 2)
        self.assertEqual(self.store.overview(self.cid)["budget"]["voice"], {"spent": 2, "cap": 1})

    def test_the_settings_page_links_a_voice_server(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from pach.serve import apply_voice_settings
        from pach.voice import Kokoro, VoiceError
        got = []

        class Fake(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def answer(self, body, kind):
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                got.append(self.path)
                self.answer(json.dumps({"voices": [{"id": "bf_emma"}, {"id": "af_heart"}]}).encode(), "application/json")

            def do_POST(self):
                got.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.answer(MP3, "audio/mpeg")

        fake = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=fake.serve_forever, daemon=True).start()
        kokoro = f"http://127.0.0.1:{fake.server_address[1]}"
        for url in (kokoro, kokoro + "/", kokoro + "/v1", kokoro + "/v1/audio/speech"):
            self.assertEqual(Kokoro(url).url, kokoro + "/v1/audio/speech")
        with self.assertRaises(VoiceError):
            Kokoro("http://127.0.0.1:9", timeout=2).say("hello")
        self.talk.configure_voice(None)
        server = make_server(self.store, self.engine, port=0, talk=self.talk)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}/api/"

        def post(path, body):
            request = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                                             headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(request, timeout=20) as resp:
                    return resp.status, json.load(resp)
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, json.load(e)

        def get(path):
            with urllib.request.urlopen(base + path) as resp:
                return resp.headers["Content-Type"], resp.read()

        try:
            shown = json.loads(get("settings")[1])["voice"]
            self.assertEqual((shown["values"], shown["set_here"], shown["linked"]),
                             ({"url": "", "voice": "af_heart", "speed": 1.0, "chance": 0.15}, [], False))
            # The Test button lists the voices, and the list is kept for the Card tab.
            self.assertEqual(post("settings/voice/test", {})[0], 400)
            status, tested = post("settings/voice/test", {"url": kokoro})
            self.assertEqual((status, tested["ok"], tested["voices"], got[-1]), (200, True, ["af_heart", "bf_emma"], "/v1/audio/voices"))
            self.assertEqual(json.loads(get("state")[1])["voices"], ["af_heart", "bf_emma"])
            self.assertEqual(post("settings/voice/test", {"url": "http://127.0.0.1:9"})[1]["ok"], False)
            for bad in ({"url": "ftp://somewhere"}, {"speed": 9}, {"chance": 2}, {"voice": 3}, {"password": "x"}):
                self.assertEqual(post("settings/voice", bad)[0], 400, bad)
            self.assertIsNone(self.store.setting("voice"))
            # Saved, it is in force at once.
            status, saved = post("settings/voice", {"url": kokoro, "voice": "bf_emma", "speed": 1.2, "chance": 0.15})
            self.assertEqual((status, saved["voice"]["set_here"], saved["voice"]["linked"], self.engine.voice),
                             (200, ["speed", "url", "voice"], True, True))
            self.assertTrue(json.loads(get("state")[1])["voice"])
            self.script("The bees are in for the night.", purpose="chat")
            view = self.talk.send(self.cid, "Leave me a voice message?")
            self.assertEqual(got[-1], ("/v1/audio/speech", {
                "model": "kokoro", "input": "The bees are in for the night.", "voice": "bf_emma",
                "response_format": "mp3", "speed": 1.2, "stream": False}))
            vid = view["lines"][-1]["voice"]["id"]
            self.assertEqual(get(f"characters/{self.cid}/voice/{vid}"), ("audio/mpeg", MP3))
            # The page's own button, and the voice a card names.
            self.assertEqual(post(f"characters/{self.cid}/card", {"voice": "not a voice!"})[0], 400)
            self.assertEqual(post(f"characters/{self.cid}/card", {"voice": " af_heart(2)+bf_emma(1) "})[1]["changed"], ["voice"])
            status, again = post(f"characters/{self.cid}/chat/voice/{view['lines'][-1]['id']}", {})
            self.assertEqual((status, again["lines"][-1]["voice"]["status"], got[-1][1]["voice"]),
                             (200, "done", "af_heart(2)+bf_emma(1)"))
            self.assertEqual(post(f"characters/{self.cid}/chat/voice/{view['lines'][-2]['id']}", {})[0], 400)
            self.assertEqual(post(f"characters/{self.cid}/limits", {"daily_voice_cap": 3})[1]["changed"], ["daily_voice_cap"])
            # A few words in a mix, to hear before choosing it: sound comes back and nothing is kept.
            request = urllib.request.Request(base + "voice/sample", method="POST", headers={"Content-Type": "application/json"},
                                             data=json.dumps({"voice": "af_heart(3)+bf_emma(7)", "text": "*waves* Hello there."}).encode())
            with urllib.request.urlopen(request, timeout=20) as resp:
                self.assertEqual((resp.headers["Content-Type"], resp.read()), ("audio/mpeg", MP3))
            self.assertEqual((got[-1][1]["input"], got[-1][1]["voice"]), ("Hello there.", "af_heart(3)+bf_emma(7)"))
            self.assertEqual(post("voice/sample", {"voice": "af_heart", "text": "*waves*"})[0], 400)
            # The Settings page hears a voice at an address and speed that are typed and not yet saved.
            request = urllib.request.Request(base + "voice/sample", method="POST", headers={"Content-Type": "application/json"},
                                             data=json.dumps({"voice": "bf_emma", "text": "Hello.", "url": kokoro + "/v1", "speed": 0.8}).encode())
            with urllib.request.urlopen(request, timeout=20) as resp:
                self.assertEqual(resp.read(), MP3)
            self.assertEqual((got[-1][1]["voice"], got[-1][1]["speed"]), ("bf_emma", 0.8))
            self.assertEqual(post("voice/sample", {"voice": "bf_emma", "text": "Hello.", "url": "http://127.0.0.1:9"})[0], 502)
            self.assertEqual(self.talk.speaker.speed, 1.2)
            self.assertEqual(post("voice/sample", {"voice": "not a voice!", "text": "Hello."})[0], 400)
            self.assertEqual(len(self.store.line_voices(self.cid)), 1)
            # It is in the record, so it is still so after a restart; forgotten, there are none.
            from pach.talk import Talk
            later = Talk(self.store, self.engine, folder=self.root / "pictures")
            apply_voice_settings(self.store, later)
            self.assertEqual((later.speaker.url, later.speaker.voice, later.speaker.speed), (kokoro + "/v1/audio/speech", "bf_emma", 1.2))
            self.assertEqual(post("settings/voice", {"reset": True})[1]["voice"]["linked"], False)
            self.assertEqual(post(f"characters/{self.cid}/chat/voice/{view['lines'][-1]['id']}", {})[0], 409)
        finally:
            server.shutdown()
            fake.shutdown()
