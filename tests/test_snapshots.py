"""A copy of the record every night: the last three, and one from the week before."""

import zipfile
from datetime import date, datetime, timedelta, timezone

from pach import backup
from tests.test_engine import Base


class SnapshotTests(Base):
    def test_the_last_three_stay_and_one_from_the_week_before(self):
        start = date(2026, 3, 1)                      # a Sunday
        days = []
        for n in range(24):
            days = sorted(backup.to_keep(days + [start + timedelta(days=n)]))
            self.assertLessEqual(len(days), 4)
            self.assertEqual(days[-3:], [start + timedelta(days=m) for m in range(max(0, n - 2), n + 1)])
            if n >= 3:                                # once there is anything older, one of it is kept
                self.assertEqual(len(days), 4)
                self.assertTrue(3 <= (days[-1] - days[0]).days <= 9, (n, days))
                self.assertEqual(days[0].weekday(), 6)        # and it is a Sunday's

    def test_a_week_with_no_sunday_keeps_the_first_there_is(self):
        days = [date(2026, 3, d) for d in (3, 4, 9, 10, 11)]      # off on Sunday the 1st and the 8th
        self.assertEqual(sorted(backup.to_keep(days)), [date(2026, 3, d) for d in (3, 9, 10, 11)])

    def test_tonights_is_made_once_and_can_be_put_back(self):
        self.make()
        folder = self.root / "snapshots"
        noon = datetime(2026, 3, 4, 12, 0).astimezone()
        self.assertIsNone(backup.nightly(self.store, folder, noon.replace(hour=1)))      # not before three
        made = backup.nightly(self.store, folder, noon)
        self.assertEqual((made["name"], made["characters"], made["removed"]), ("pach-2026-03-04.zip", 1, []))
        self.assertIsNone(backup.nightly(self.store, folder, noon.replace(hour=18)))     # the day has its copy
        with zipfile.ZipFile(folder / made["name"]) as z:
            self.assertEqual(sorted(z.namelist()), ["README.txt", "cards/Wren.json", "pach.db"])
        (folder / "notes.txt").write_text("mine")            # nothing but its own files is ever removed
        for n in range(1, 9):
            made = backup.nightly(self.store, folder, noon + timedelta(days=n))
        self.assertEqual([s["name"] for s in backup.snapshots(folder)],
                         [f"pach-2026-03-{d:02d}.zip" for d in (8, 10, 11, 12)])
        self.assertEqual(made["removed"], ["pach-2026-03-09.zip"])
        self.assertTrue((folder / "notes.txt").exists())
        self.assertEqual(list(folder.glob("*.part")), [])
