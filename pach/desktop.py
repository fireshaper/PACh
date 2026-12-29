"""PACh as a Windows program: no console, an icon by the clock, the dashboard in the browser.

    pythonw -m pach.desktop            start it and open the dashboard; if it is running, only open it
    pythonw -m pach.desktop --quiet    start it and open nothing (how Windows starts it at sign-in)
    pythonw -m pach.desktop --quit     stop the one that is running, and wait until it has

Everything it keeps is in %LOCALAPPDATA%\\PACh, or the folder --home names: the characters' record in
`data`, what it has printed in `pach.log`. It listens to this computer only. Written with the standard
library, like the rest, so what the installer carries is Python and this folder.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import signal
import socket
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import _thread
from pathlib import Path

HOST = "127.0.0.1"
PORTS = range(8000, 8020)       # the first of these nobody else has, and the same one from then on
LOG_KEPT = 2_000_000            # bytes of log before it is set aside and a new one begun


def default_home() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share") / "PACh"


def free(port: int) -> bool:
    """Whether nobody has this port. Asked for exclusively: Windows will otherwise let two programs
    have one port, and requests then go to either."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            s.bind((HOST, port))
        except OSError:
            return False
    # Somebody listening on every address does not always stand in the way of the one above.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex((HOST, port)) != 0


def saved_port(home: Path) -> int | None:
    try:
        port = int((home / "port.txt").read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return port if 1024 <= port <= 65535 else None


def pick_port(home: Path, ports=PORTS) -> int:
    """The port used last time if it can be had, so that bookmarks and SillyTavern still find PACh."""
    last = saved_port(home)
    for port in ([last] if last else []) + [p for p in ports if p != last]:
        if free(port):
            (home / "port.txt").write_text(str(port), "utf-8")
            return port
    raise RuntimeError(f"Every port from {ports[0]} to {ports[-1]} is in use by something else.")


def open_log(home: Path):
    """A program with no console has nowhere to print to; what PACh says goes in a file."""
    path = home / "pach.log"
    try:
        if path.stat().st_size > LOG_KEPT:
            path.replace(home / "pach.old.log")
    except OSError:
        pass
    return open(path, "a", encoding="utf-8", errors="replace", buffering=1)


def answers(url: str, wait: float) -> bool:
    """Whether PACh answers at this address within so many seconds. A sign-in page is an answer."""
    until = time.monotonic() + wait
    while time.monotonic() < until:
        try:
            urllib.request.urlopen(url, timeout=3).close()
            return True
        except urllib.error.HTTPError:
            return True
        except OSError:
            time.sleep(0.2)
    return False


def marker(home: Path) -> str:
    """What the PACh of this folder is known by to another start of it: one for each data folder.
    The path as it is given and not as it resolves: that can change once the folder has been made."""
    return "PACh-" + hashlib.sha256(os.path.normcase(os.path.abspath(home)).encode()).hexdigest()[:16]


def main() -> int:
    ap = argparse.ArgumentParser(prog="pach.desktop")
    ap.add_argument("--home", type=Path, default=None, help="where everything is kept")
    ap.add_argument("--quiet", action="store_true", help="do not open the dashboard")
    ap.add_argument("--quit", action="store_true", help="stop the PACh that is running")
    args = ap.parse_args()
    if sys.platform != "win32":
        raise SystemExit("This is for Windows. Elsewhere: python -m pach.serve")
    from . import tray

    home = Path(os.path.abspath(args.home or default_home()))
    name = marker(home)
    if args.quit:
        return 0 if tray.quit_running(name) else 1
    home.mkdir(parents=True, exist_ok=True)

    lock = tray.Only(name)
    if not lock.mine:                       # running already: this start is a click on its shortcut
        url = f"http://{HOST}:{saved_port(home) or PORTS[0]}/"
        if not args.quiet:
            if answers(url, 20):
                os.startfile(url)
            else:
                tray.complain(f"PACh is running but does not answer. Quit it from its icon by the clock, and start "
                              f"it again.\n\nWhat it last said is in {home / 'pach.log'}")
        return 0

    log = open_log(home)
    sys.stdout = sys.stderr = log
    icon = None
    try:
        print(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
        from . import __version__, serve
        port = pick_port(home)
        url = f"http://{HOST}:{port}/"
        icon = tray.Icon(name, f"PACh {__version__}", Path(__file__).with_name("pach.ico"),
                         opened=lambda: os.startfile(url), folder=lambda: os.startfile(home),
                         # The server is stopped as Ctrl+C would stop it, from its own thread.
                         quit=lambda: _thread.interrupt_main(signal.SIGINT))
        icon.start()
        if not args.quiet:
            threading.Thread(target=lambda: answers(url, 60) and os.startfile(url), daemon=True).start()
        sys.argv = ["pach", "--dir", str(home / "data"), "--host", HOST, "--port", str(port),
                    "--cards-dir", str(Path(__file__).resolve().parent.parent / "cards")]
        serve.main()
        return 0
    except KeyboardInterrupt:               # quit while it was still starting
        return 0
    except BaseException as e:
        traceback.print_exc()
        if icon:
            icon.stop()
            icon = None
        tray.complain(f"PACh could not go on.\n\n{e}\n\nThe whole of it is in {home / 'pach.log'}")
        return 1
    finally:
        if icon:
            icon.stop()
        lock.release()
        log.flush()


if __name__ == "__main__":
    sys.exit(main())
