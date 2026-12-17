"""Wake-ups are rows in the database. The scheduler fires whatever is due, in order."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Callable

from .clock import Clock, SimClock, parse
from .engine import TickEngine, TickResult
from .store import RecordStore

BROKEN_AFTER = timedelta(hours=24)  # an open commitment this far past due is marked broken
RESCUE_AFTER = timedelta(minutes=30)  # a character found with no heartbeat waiting is woken this long after


class Scheduler:
    def __init__(self, store: RecordStore, engine: TickEngine, clock: Clock,
                 on_tick: Callable[[dict, TickResult], None] | None = None,
                 hold: Callable[[], bool] | None = None):
        self.hold = hold  # asked before each wake-up: True leaves what is due for the next pass
        self.store = store
        self.engine = engine
        self.clock = clock
        self.on_tick = on_tick  # called with (wakeup row, result) after every tick
        store.recover()  # nothing else is mid-tick when a scheduler starts

    def run_due(self) -> list[TickResult]:
        results = []
        self._break_overdue()
        # Not at once: a heartbeat that came while she was talking is used up on purpose, and one due
        # now would only be used up again.
        self.store.rescue(RESCUE_AFTER)
        while True:
            due = self.store.due_wakeups(self.clock.now())
            if not due or (self.hold and self.hold()):
                return results
            w = due[0]  # one at a time: a tick can cancel or replace the wake-ups queued behind it
            self.store.mark_fired(w["id"])
            payload = w["payload"] or {}
            if w["trigger"] == "commitment":
                c = self.store.get_commitment(payload.get("commitment_id", -1))
                if not c or c["status"] != "open":
                    continue  # already handled; not worth a tick
            result = self.engine.tick(w["character_id"], w["trigger"], payload)
            results.append(result)
            if self.on_tick:
                self.on_tick(w, result)

    def _break_overdue(self) -> None:
        for c in self.store.overdue_commitments(self.clock.now() - BROKEN_AFTER):
            if self.store.close_commitment(c["character_id"], c["id"], "broken"):
                self.store.add_event(c["character_id"], "observation",
                                     f"Commitment c{c['id']} was broken: {c['text']}",
                                     importance=0.7, provenance="system")

    def next_due(self) -> datetime | None:
        s = self.store.next_wakeup_at()
        return parse(s) if s else None

    def simulate(self, until: datetime) -> list[TickResult]:
        """Jump a SimClock from wake-up to wake-up until `until`. Days of time in seconds."""
        clock = self.clock
        if not isinstance(clock, SimClock):
            raise TypeError("simulate() needs a SimClock")
        results = []
        while (nxt := self.next_due()) is not None and nxt <= until:
            clock.set(max(nxt, clock.now()))
            results += self.run_due()
        clock.set(until)
        return results
