"""already_up: the command answered by a program that is already running. The program here is a stand-in."""
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

PY = Path(__file__).resolve().parents[1] / "py"
COMMAND = '''
import os, sys
LOADED = os.getpid()
def main():
    if "fail" in sys.argv: raise ValueError("no such scope")
    if "leave" in sys.argv: sys.exit(3)
    if "slow" in sys.argv: import time; time.sleep(1)
    print(sys.argv[1:], "på svenska"); print("a word on the side", file=sys.stderr)
    print(LOADED != os.getpid())
'''


@pytest.fixture
def up(tmp_path, monkeypatch):
    shutil.copy(PY / "already_up.py", tmp_path)
    (tmp_path / "mannaminne.py").write_text(COMMAND)
    for name in ("psycopg", "word_index"):
        (tmp_path / f"{name}.py").write_text("")
    at = Path(f"/tmp/mu-{os.getpid()}-{time.monotonic_ns() % 10**6}/s")       # a socket's path has room for 104 characters
    monkeypatch.setenv("MANNAMINNE_SOCKET", str(at))
    monkeypatch.setenv("MANNAMINNE_SOCKET_IDLE", "15")
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in ("already_up", "mannaminne"):
        sys.modules.pop(name, None)
    import already_up
    start = lambda: subprocess.Popen([sys.executable, str(tmp_path / "already_up.py")], cwd="/")  # noqa: E731
    running = start()
    until = time.monotonic() + 5
    while not at.exists() and time.monotonic() < until:
        time.sleep(0.02)
    already_up.process, already_up.start, already_up.folder = running, start, tmp_path
    yield already_up
    running.kill()
    running.wait()
    at.unlink(missing_ok=True)
    at.parent.rmdir()
    sys.modules.pop("already_up", None)


def test_it_answers_as_the_command_does_from_a_copy_of_what_is_loaded(up):
    got = up.ask(["-n", "3", "--", "vad sa vi?"], 5)
    assert got == {"out": "['-n', '3', '--', 'vad sa vi?'] på svenska\nTrue\n", "err": "a word on the side\n", "code": 0}


def test_a_fault_and_an_exit_come_back_with_their_code_and_the_next_question_is_answered(up):
    assert up.ask(["fail"], 5) == {"out": "", "err": "ValueError: no such scope\n", "code": 1}
    assert up.ask(["leave"], 5)["code"] == 3
    assert up.ask(["x"], 5)["code"] == 0


def test_questions_are_answered_beside_each_other_and_no_longer_than_the_asker_waits(up):
    from concurrent.futures import ThreadPoolExecutor
    began = time.monotonic()
    with ThreadPoolExecutor(4) as pool:
        assert all(r["code"] == 0 for r in pool.map(lambda _: up.ask(["slow"], 5), range(4)))
    assert time.monotonic() - began < 2.5
    assert up.ask(["slow"], 0.3) is None


def test_changed_code_is_not_answered_from_and_the_program_ends(up):
    (up.folder / "word_index.py").write_text("# new\n")
    assert up.ask(["x"], 5) is None
    assert up.process.wait(timeout=5) == 0 and not up.SOCKET.exists()


def test_a_second_one_finds_the_first_and_nobody_at_all_is_no_error(up):
    assert up.start().wait(timeout=5) == 0 and up.ask(["x"], 5)["code"] == 0
    assert (up.SOCKET.stat().st_mode & 0o777) == 0o600
    up.process.kill()
    up.process.wait()
    assert up.ask(["x"], 5) is None
    again = up.start()                       # a socket left by one that was killed is in nobody's way
    until = time.monotonic() + 5
    while up.ask(["x"], 5) is None and time.monotonic() < until:
        time.sleep(0.05)
    assert up.ask(["x"], 5)["code"] == 0
    again.kill()
    again.wait()


def test_a_question_that_is_no_question_takes_nothing_down(up):
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(str(up.SOCKET))
        s.sendall(b"{not json\n")
    assert up.ask(["x"], 5)["code"] == 0
    assert json.dumps(up.ask(["x"], 5))
