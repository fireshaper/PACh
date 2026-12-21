"""A picture of each character, drawn again when what it would show has changed."""

from datetime import date, datetime, timedelta

from pach.avatars import Avatars, occasion, worn
from pach.pictures import PictureError
from pach.talk import Talk
from tests.test_engine import Base

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40


class Painter:
    def __init__(self):
        self.asked, self.broken = [], False

    def make(self, prompt, negative=""):
        if self.broken:
            raise PictureError("the image server is off")
        self.asked.append(prompt)
        return PNG + bytes([len(self.asked)]), "png"


class AvatarTests(Base):
    def setUp(self):
        super().setUp()
        self.engine.holidays = True
        self.painter = Painter()
        self.talk = Talk(self.store, self.engine, painter=self.painter, folder=self.root / "pictures", style="oil painting")
        self.talk._spawn = lambda work: work()          # drawn there and then
        self.avatars = Avatars(self.store, self.talk, self.root / "avatars")
        self.cid = self.store.create_character("Wren", {"description": "A keeper.", "looks": "woman, grey hair"},
                                               self.store.get_character(self.make())["config"])
        self.store.set_setting("avatar:1", {"file": "kept.png", "auto": False})      # the first Wren is left out of it
        (self.root / "avatars").mkdir()
        (self.root / "avatars" / "kept.png").write_bytes(PNG)
        self.day = lambda m, d: datetime(2026, m, d, 12).astimezone()

    def test_the_time_of_year_and_what_shows_on_them(self):
        self.assertEqual(occasion(date(2026, 12, 20))[0], "Christmas")
        self.assertEqual(occasion(date(2026, 12, 10))[0], "winter")                  # not yet
        self.assertEqual(occasion(date(2026, 12, 20), on=False)[0], "winter")
        self.assertEqual(occasion(date(2026, 7, 20), south=True)[0], "winter")
        self.assertEqual(occasion(date(2026, 10, 28))[0], "Halloween")
        self.assertEqual(occasion(date(2026, 6, 12), own=[(6, 12, "Wren's birthday")])[0], "a birthday")
        things = [{"name": n} for n in ("brass compass", "red wool scarf", "pinecone", "reading glasses", "straw hat", "flat cap")]
        self.assertEqual(worn(things), ["flat cap", "straw hat", "reading glasses"])

    def test_it_is_drawn_once_and_again_only_when_it_would_look_different(self):
        sweep = lambda when: self.avatars.sweep(when)
        self.assertEqual(sweep(self.day(7, 20)), self.cid)
        self.assertEqual(self.painter.asked, ["oil painting, portrait, head and shoulders, looking at viewer, face in focus, "
                                              "one person, woman, grey hair, summer, bright sunlight"])
        self.assertEqual(self.avatars.file(self.cid), (PNG + b"\x01", "image/png"))
        first = self.avatars.view(self.cid)
        self.assertEqual((first["source"], first["occasion"], first["wearing"], first["auto"]), ("drawn", "summer", [], True))
        self.assertIsNone(sweep(self.day(7, 21)))                                    # nothing has changed
        self.store.add_belonging(self.cid, "brass compass")
        self.assertIsNone(sweep(self.day(7, 22)))                                    # not something that shows
        scarf = self.store.add_belonging(self.cid, "red wool scarf", source="user")
        self.assertEqual(sweep(self.day(7, 23)), self.cid)
        self.assertIn("woman, grey hair, wearing red wool scarf, summer", self.painter.asked[-1])
        self.assertNotEqual(self.avatars.view(self.cid)["v"], first["v"])            # a new address for the page
        self.store.lose_belonging(self.cid, scarf, "left on the ferry")
        self.assertEqual(sweep(self.day(7, 24)), self.cid)
        self.assertNotIn("scarf", self.painter.asked[-1])
        self.assertEqual(sweep(self.day(12, 10)), self.cid)
        self.assertIn("winter, snow falling", self.painter.asked[-1])
        self.assertEqual(sweep(self.day(12, 20)), self.cid)
        self.assertIn("santa hat", self.painter.asked[-1])
        self.assertEqual(len(self.painter.asked), 5)

    def test_a_card_that_is_a_picture_is_theirs_and_is_left_alone(self):
        card = self.root / "wren.png"
        card.write_bytes(PNG + b"card")
        self.assertFalse(self.avatars.from_card(self.cid, str(self.root / "wren.json")))
        self.assertIsNone(self.avatars.sweep(self.day(7, 20), {self.cid: str(card)}))        # taken from the card, not drawn
        self.assertEqual(self.avatars.file(self.cid)[0], PNG + b"card")
        self.assertIsNone(self.avatars.sweep(self.day(12, 20), {self.cid: str(card)}))
        self.assertEqual(self.painter.asked, [])
        view = self.avatars.view(self.cid, str(card))
        self.assertEqual((view["source"], view["auto"], view["card"]), ("card", False, True))
        self.assertTrue(self.avatars.draw(self.cid, date(2026, 12, 20), forced=True))        # asked for by the user
        self.assertEqual((self.avatars.view(self.cid)["source"], self.avatars.view(self.cid)["auto"]), ("drawn", True))
        self.assertTrue(self.avatars.from_card(self.cid, str(card)))                         # and back again
        self.assertEqual(self.avatars.file(self.cid)[0], PNG + b"card")

    def test_a_drawing_that_failed_is_not_tried_again_at_once_and_a_lost_file_is_made_again(self):
        self.painter.broken = True
        self.assertEqual(self.avatars.sweep(self.clock.now()), self.cid)
        self.assertIn("image server is off", self.avatars.view(self.cid)["error"])
        self.painter.broken = False
        self.clock.advance(timedelta(minutes=30))
        self.assertIsNone(self.avatars.sweep(self.clock.now()))
        self.clock.advance(timedelta(hours=2))
        self.assertEqual(self.avatars.sweep(self.clock.now()), self.cid)
        self.assertIsNone(self.avatars.view(self.cid)["error"])
        (self.root / "avatars" / f"{self.cid}.png").unlink()                                 # the record put back without it
        self.assertIsNone(self.avatars.view(self.cid)["v"])
        self.assertEqual(self.avatars.sweep(self.clock.now()), self.cid)
        self.talk.configure(None)
        self.assertIsNone(self.avatars.sweep(self.day(12, 20)))                              # no image server, no drawing

    def test_drawing_can_be_turned_off_for_everyone_or_for_one_and_a_picture_sent_is_kept(self):
        self.talk.portraits = False                                                          # the Settings page's switch
        self.assertIsNone(self.avatars.sweep(self.day(7, 20)))
        self.assertEqual(self.painter.asked, [])
        self.assertTrue(self.avatars.draw(self.cid, date(2026, 7, 20), forced=True))         # asked for, so drawn
        self.assertIsNone(self.avatars.sweep(self.day(12, 20)))                              # but not again unasked
        self.talk.portraits = True
        # One sent by the user is theirs, and is never drawn over.
        with self.assertRaises(PictureError):
            self.avatars.upload(self.cid, b"not a picture")
        self.avatars.upload(self.cid, b"\xff\xd8\xff" + b"mine")
        self.assertEqual(self.avatars.file(self.cid), (b"\xff\xd8\xff" + b"mine", "image/jpeg"))
        self.assertFalse((self.root / "avatars" / f"{self.cid}.png").exists())               # the drawn one is gone
        view = self.avatars.view(self.cid)
        self.assertEqual((view["source"], view["auto"]), ("upload", False))
        self.assertIsNone(self.avatars.sweep(self.day(12, 20)))
        # None at all: nothing is drawn in its place, and the card's picture does not come back by itself.
        card = self.root / "wren.png"
        card.write_bytes(PNG + b"card")
        self.avatars.forget(self.cid)
        self.avatars._keep(self.cid, auto=False)
        self.assertIsNone(self.avatars.sweep(self.day(12, 20), {self.cid: str(card)}))
        self.assertIsNone(self.avatars.view(self.cid)["v"])
        self.avatars._keep(self.cid, auto=True)                                              # the box ticked again
        self.assertEqual(self.avatars.sweep(self.day(12, 20), {self.cid: str(card)}), self.cid)
        self.assertEqual(len(self.painter.asked), 2)

    def test_a_characters_pictures_can_start_covered_in_the_chat(self):
        self.assertFalse(self.store.overview(self.cid)["hide_pictures"])
        self.store.set_hide_pictures(self.cid, True)
        self.assertTrue(self.store.overview(self.cid)["hide_pictures"])
        self.assertTrue(self.store.get_character(self.cid)["config"].hide_pictures)          # kept with their settings
        self.assertFalse(self.store.overview(1)["hide_pictures"])                            # theirs alone
