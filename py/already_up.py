#!/usr/bin/env python3
"""A mannaminne that is already running, for a caller that cannot wait for one to start.

Starting Python and loading what a search needs is half the time of a short search (0.25 of 0.6 s), and more of it on a busy
machine. This program loads it once and waits on a socket. For each question it forks a copy of itself, and the copy is
`mannaminne` with the arguments it was sent, from the first line to the last, so it answers what the command answers.

    ask: a connection to SOCKET, one JSON line with the arguments, ["-n", "12", "--", "the question"]
    get: {"out": ..., "err": ..., "code": 0}, and the end of the connection

A caller that gets no connection, or no answer, runs the command itself. `already_up.py` starts the program; a second one finds
the first and ends. It ends by itself after IDLE seconds without a question, and as soon as its own files have changed, so that
nobody is answered by old code. Only this user can reach the socket.
"""
import contextlib
import io
import json
import os
import signal
import socket
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOCKET = Path(os.environ.get("MANNAMINNE_SOCKET") or Path.home() / ".cache/mannaminne/search.sock")
IDLE = float(os.environ.get("MANNAMINNE_SOCKET_IDLE") or 1800)
PATIENCE = 60           # seconds one question may take before its copy is ended


def code() -> list:
    return [(p.name, p.stat().st_mtime_ns) for p in sorted(HERE.glob("*.py"))]


def be_the_command(there: socket.socket, main) -> None:
    """In the copy: read the arguments, run the command, send what it said."""
    signal.alarm(PATIENCE)
    with there.makefile("rb") as ask:
        sys.argv = ["mannaminne", *json.loads(ask.readline())]
    out, err, status = io.StringIO(), io.StringIO(), 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            main()
        except SystemExit as e:
            status = e.code if isinstance(e.code, int) else 0 if e.code is None else 1
            if status == 1 and not isinstance(e.code, int):
                print(e.code, file=sys.stderr)
        except Exception as e:
            status = 1
            print(f"{type(e).__name__}: {e}", file=sys.stderr)
    there.sendall(json.dumps({"out": out.getvalue(), "err": err.getvalue(), "code": status}).encode())


def serve() -> None:
    SOCKET.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        try:
            probe.connect(str(SOCKET))
            return                                  # one is up
        except OSError:
            SOCKET.unlink(missing_ok=True)
    as_started = code()
    sys.path.insert(0, str(HERE))
    import mannaminne
    import psycopg  # noqa: F401  (loaded by the first search otherwise)
    import word_index  # noqa: F401
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)   # the copies are not waited for
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as door:
        old = os.umask(0o177)
        door.bind(str(SOCKET))
        os.umask(old)
        door.listen(16)
        door.settimeout(IDLE)
        mine = SOCKET.stat().st_ino
        try:
            while True:
                try:
                    there, _ = door.accept()
                except TimeoutError:
                    return
                if code() != as_started:
                    return                          # unanswered: the caller runs the command, and starts a new one of these
                there.settimeout(PATIENCE)
                if os.fork() == 0:
                    with contextlib.suppress(Exception):
                        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
                        door.close()
                        be_the_command(there, mannaminne.main)
                        there.close()
                    os._exit(0)
                there.close()
        finally:
            with contextlib.suppress(OSError):
                if SOCKET.stat().st_ino == mine:    # another may have taken the place
                    SOCKET.unlink()


def ask(arguments: list, within: float) -> dict | None:
    """What the running program answers, or None where there is none or it does not answer in time."""
    until = time.monotonic() + within
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as there:
            there.settimeout(0.3)
            there.connect(str(SOCKET))
            there.sendall(json.dumps(arguments).encode() + b"\n")
            got = b""
            while True:
                there.settimeout(max(0.01, until - time.monotonic()))
                part = there.recv(1 << 16)
                if not part:
                    return json.loads(got)
                got += part
    except (OSError, ValueError):
        return None


if __name__ == "__main__":
    serve()
