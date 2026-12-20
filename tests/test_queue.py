"""Who is asked of the model server next: a person waiting for a reply, ahead of background work."""

import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pach.models import Line, OpenAICompatBackend, background, line_for


class LineTests(unittest.TestCase):
    def test_background_work_waits_while_a_reply_is_wanted(self):
        line, order, release = Line(), [], threading.Event()

        def person():
            with line.turn(False):
                order.append("asked")
                release.wait(5)
                order.append("answered")

        def own_time(n):
            with line.turn(True):
                order.append(f"own time {n}")

        talking = threading.Thread(target=person)
        talking.start()
        while "asked" not in order:
            time.sleep(0.01)
        waiting = [threading.Thread(target=own_time, args=(n,)) for n in (1, 2)]
        for t in waiting:
            t.start()
        time.sleep(0.15)
        self.assertEqual(order, ["asked"])           # neither piece of background work has gone ahead
        release.set()
        for t in [talking, *waiting]:
            t.join(5)
        self.assertEqual(order[:2], ["asked", "answered"])
        self.assertEqual(sorted(order[2:]), ["own time 1", "own time 2"])

    def test_background_work_goes_one_at_a_time_and_a_person_is_never_held(self):
        line, inside, most = Line(), [0], [0]
        hold = threading.Event()

        def own_time():
            with line.turn(True):
                inside[0] += 1
                most[0] = max(most[0], inside[0])
                hold.wait(5)
                inside[0] -= 1

        work = [threading.Thread(target=own_time) for _ in range(3)]
        for t in work:
            t.start()
        time.sleep(0.1)
        began = time.monotonic()
        with line.turn(False):                       # someone talks while background work is being answered
            pass
        self.assertLess(time.monotonic() - began, 1)
        hold.set()
        for t in work:
            t.join(5)
        self.assertEqual(most[0], 1)

    def test_work_that_has_waited_too_long_goes_ahead(self):
        line = Line(limit=0.1)
        with line.turn(False):
            began = time.monotonic()
            with line.turn(True):
                self.assertLess(time.monotonic() - began, 2)

    def test_a_request_made_in_a_characters_own_time_waits_for_the_reply_someone_wants(self):
        arrived, release = [], threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                who = asked["messages"][-1]["content"]
                arrived.append(who)
                if who == "person":
                    release.wait(5)
                body = json.dumps({"choices": [{"message": {"content": "Mm."}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        url = f"http://127.0.0.1:{server.server_address[1]}/v1"
        model, small = OpenAICompatBackend(url, "local"), OpenAICompatBackend(url, "small")
        self.assertIs(line_for(model.url), line_for(small.url))      # one server, one line, whichever model

        def own_time():
            with background():
                small.complete("mood", "You are Ada.", "own time")

        talking = threading.Thread(target=lambda: model.chat("You are Ada.", [{"role": "user", "content": "person"}]))
        talking.start()
        while not arrived:
            time.sleep(0.01)
        working = threading.Thread(target=own_time)
        working.start()
        time.sleep(0.2)
        self.assertEqual(arrived, ["person"])        # the background request has not been handed over yet
        release.set()
        talking.join(5)
        working.join(5)
        self.assertEqual(arrived, ["person", "own time"])


if __name__ == "__main__":
    unittest.main()
