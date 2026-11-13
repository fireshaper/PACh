"""Run a character through simulated time and print its feed.

    python -m pach.sim --hours 48
    python -m pach.sim --hours 48 --base-url http://localhost:11434/v1 --model llama3.1
"""

from __future__ import annotations

import argparse
import shutil
import tempfile
from collections import Counter
from datetime import timedelta
from pathlib import Path

from .cards import load_card
from .clock import SimClock, parse
from .engine import TickEngine
from .models import DemoModel, ModelError, OpenAICompatBackend
from .scheduler import Scheduler
from .store import CharacterConfig, RecordStore
from .tools import default_tools

DEMO_CARD = {
    "name": "Wren",
    "description": "Wren is a retired lighthouse keeper who writes short observations about small things.",
    "personality": "Dry, patient, curious. Finishes what she starts.",
}
DEMO_GOALS = ["Keep a journal worth rereading", "Tell the user when something is worth their time"]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hours", type=float, default=48)
    ap.add_argument("--dir", help="keep the database and workspace here (default: a temp dir, deleted)")
    ap.add_argument("--base-url", help="OpenAI-compatible endpoint; omit to use the built-in demo model")
    ap.add_argument("--model", default="local")
    ap.add_argument("--triage-model", help="defaults to --model")
    ap.add_argument("--api-key")
    ap.add_argument("--card", help="character card (JSON or PNG) to use instead of the built-in demo character")
    ap.add_argument("--user-name", default="the user")
    ap.add_argument("--say", action="append", default=[], metavar="HOUR:TEXT",
                    help="have the user say TEXT at simulated HOUR, e.g. --say \"2:My sister had her baby\"")
    ap.add_argument("--json-mode", action="store_true",
                    help="send a JSON schema with each request so the server holds replies to that shape")
    args = ap.parse_args()

    root = Path(args.dir) if args.dir else Path(tempfile.mkdtemp(prefix="pach-sim-"))
    root.mkdir(parents=True, exist_ok=True)
    clock = SimClock()
    store = RecordStore(root / "pach.db", clock)
    if (latest := store.latest_time()):   # resuming a kept run: carry on from where it stopped
        clock.set(max(parse(latest), clock.now()))
        print(f"Resuming {root} at {clock.now().isoformat(timespec='minutes')}")
    if args.base_url:
        main_model = OpenAICompatBackend(args.base_url, args.model, args.api_key, json_mode=args.json_mode)
        triage_model = OpenAICompatBackend(args.base_url, args.triage_model or args.model, args.api_key,
                                           json_mode=args.json_mode)
    else:
        main_model = triage_model = DemoModel()
    # A card character lives its own story; the file tools are for the built-in demo.
    engine = TickEngine(store, clock, main_model, triage_model, root / "workspaces",
                        default_tools(workspace=not args.card))

    failures = 0

    def show(wakeup: dict, r) -> None:
        nonlocal failures
        did = ", ".join(r.actions) or "-"
        line = f"[{clock.now().isoformat(timespec='minutes')[:16]}] {wakeup['trigger']:<10} {r.outcome:<13} {did}  ({r.tokens} tok)"
        if r.outcome == "error":
            line += f"\n    model call failed: {r.error}"
        elif r.error:
            line += f"\n    unparsed reply: {r.error!r}"
        print(line, flush=True)
        failures = failures + 1 if r.outcome == "error" else 0
        if failures >= 3:
            raise ModelError("three model calls in a row failed; stopping the run")

    scheduler = Scheduler(store, engine, clock, on_tick=show)

    existing = store.list_characters()
    if existing:
        cid = existing[0]["id"]
    elif args.card:
        card = load_card(args.card, args.user_name)
        cid = store.create_character(card["name"], card, CharacterConfig(user_name=args.user_name))
    else:
        cid = store.create_character(DEMO_CARD["name"], DEMO_CARD, goals=DEMO_GOALS)
    start = clock.now()
    end = start + timedelta(hours=args.hours)
    says = sorted((float(h), text) for h, _, text in (s.partition(":") for s in args.say))
    results = []
    try:
        for hour, text in says:
            results += scheduler.simulate(min(start + timedelta(hours=hour), end))
            r = engine.chat(cid, text)
            print(f"[{clock.now().isoformat(timespec='minutes')[:16]}] chat       {args.user_name}: {text}\n"
                  f"{'':19}reply: {r.reply or r.error or r.outcome}", flush=True)
        results += scheduler.simulate(end)
    except ModelError as e:
        print(f"\nStopped early: {e}")
    except KeyboardInterrupt:
        print("\nStopped early: interrupted")

    print("\n--- feed ---")
    for e in store.feed(cid):
        print(f"{e['ts'][:16]}  {e['type']:<11} {e['text'][:140]}")
    print()
    print("Ticks:", dict(Counter(r.outcome for r in results)))
    cfg = store.get_character(cid)["config"]
    day = start.date()
    while day <= clock.now().date():
        print(f"{day}  auto tokens {store.spent(cid, 'auto', day.isoformat())}/{cfg.daily_tokens_auto}")
        day += timedelta(days=1)
    print("Messages sent unprompted:", sum(m["kind"] == "initiated" for m in store.outbox(cid)))
    for t in store.open_topics(cid):
        print(f"Wants to bring up: {t['text']}")
    rel = store.get_relationship(cid, "user")
    if rel and rel["summary"]:
        print(f"Knows about {args.user_name}: {rel['summary']}")
    store.close()
    if args.dir:
        print("Kept in", root)
    else:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
