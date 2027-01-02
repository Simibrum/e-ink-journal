"""Tests for sending entries, against a small stand-in for the Twenty Three Zero endpoint."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Iterator

import pytest

import deck_sync
from deck_sync import Outbox

DAY = "2026-12-29"


class Server:
    """Follows the real endpoint's rules: each ID is added once, to the day it names."""

    def __init__(self) -> None:
        self.days: dict[str, list[str]] = {}
        self.ids: set[str] = set()
        self.fail: list[int] = []  # statuses to answer with first; 0 saves the text, then drops the line
        self.requests = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                outer.requests += 1
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.headers["Authorization"] != "Bearer good-token":
                    return self.reply(401, {})
                status = outer.fail.pop(0) if outer.fail else 200
                if status not in (0, 200):
                    return self.reply(status, {})
                new = body["id"] not in outer.ids
                if new:
                    outer.ids.add(body["id"])
                    outer.days.setdefault(body["date"], []).append(body["text"].strip())
                if status == 200:
                    self.reply(200, {"date": body["date"], "words_added": 1, "duplicate": not new})

            def reply(self, status: int, body: dict) -> None:
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def log_message(self, *args: object) -> None:
                """Keep the test output quiet."""

        self.http = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[Server]:
    fake = Server()
    monkeypatch.setattr(deck_sync, "URL", f"http://127.0.0.1:{fake.http.server_port}/")
    yield fake
    fake.http.shutdown()


@pytest.fixture
def box(tmp_path: Path) -> Outbox:
    return Outbox(tmp_path)


def write(box: Outbox, text: str, day: str = DAY) -> None:
    (box.storage / f"{day}.txt").write_text(text, encoding="utf-8")


def test_sends_only_what_is_new(server: Server, box: Outbox) -> None:
    write(box, "One café.")
    assert box.send("good-token") == (2, "")
    assert box.send("good-token") == (0, "")
    write(box, "One café.\n\nTwo more words.")
    assert box.send("good-token") == (3, "")
    assert server.days == {DAY: ["One café.", "Two more words."]}
    assert server.requests == 2


def test_lost_answer_never_repeats_or_loses_words(server: Server, box: Outbox) -> None:
    """The server saved it but the line dropped; meanwhile more was written."""
    write(box, "First.")
    server.fail = [0]
    assert box.send("good-token") == (0, "offline")
    assert box.locked(DAY) == len("First.")  # it may be there, so it mustn't change
    write(box, "First. Second.")
    assert Outbox(box.storage).send("good-token") == (2, "")
    assert server.days == {DAY: ["First.", "Second."]}


@pytest.mark.parametrize("status, problem", [(500, "error 500"), (429, "error 429")])
def test_server_trouble_is_retried_later(server: Server, box: Outbox, status: int, problem: str) -> None:
    write(box, "Words.")
    server.fail = [status]
    assert box.send("good-token") == (0, problem)
    assert box.send("good-token") == (1, "")
    assert server.days == {DAY: ["Words."]}


def test_a_full_day_doesnt_block_the_others(server: Server, box: Outbox) -> None:
    write(box, "Too much.", "2026-12-28")
    write(box, "Fine.")
    server.fail = [413]
    assert box.send("good-token") == (1, "day is full")
    assert box.unsent("2026-12-28") == "Too much." and box.locked("2026-12-28") == 0
    assert server.days == {DAY: ["Fine."]}


def test_bad_token_and_no_network(server: Server, box: Outbox, monkeypatch: pytest.MonkeyPatch) -> None:
    write(box, "Words.")
    assert box.send("wrong-token") == (0, "sign in again")
    monkeypatch.setattr(deck_sync, "URL", "http://127.0.0.1:1/")
    assert box.send("good-token") == (0, "offline")
    assert box.unsent(DAY) == "Words."


@pytest.mark.parametrize(
    "sent, now, expected",
    [("One.", "One. Two.", " Two."), ("A.\nOld line.", "A.\nNew line.", "New line."), ("A. B.", "A.", "")],
)
def test_after(sent: str, now: str, expected: str) -> None:
    assert Outbox._after(sent, now) == expected


def test_skip_and_blank_entries_send_nothing(server: Server, box: Outbox) -> None:
    write(box, "Just testing.")
    write(box, " \n", "2026-12-28")
    (box.storage / "notes.txt").write_text("not a day")
    assert box.skip_all() == 2
    assert box.send("good-token") == (0, "") and server.requests == 0


def test_only_one_program_at_a_time(tmp_path: Path) -> None:
    first = deck_sync.only_one(tmp_path)
    assert first is not None and deck_sync.only_one(tmp_path) is None
    first.close()
    assert deck_sync.only_one(tmp_path) is not None


RUNNER = """
import sys
from pathlib import Path
import deck_sync
from test_e_ink_journal import FakeEPD
from e_ink_journal import EInkJournal
base = Path(sys.argv[1])
deck_sync.CLOCK_FLAG, deck_sync.TOKEN_FILE = base / "clock", base / "token"
j = EInkJournal(epd=FakeEPD(), storage_dir=str(base / "j"))
j.run()
print("STATUS", j.status, j.epd.calls[-1], flush=True)
"""


@pytest.mark.parametrize("ending", ["quit", "shutdown"])
def test_whole_journal_sends_on_quit(server: Server, tmp_path: Path, ending: str) -> None:
    """Type in a real terminal: an earlier day catches up; today goes on Ctrl+D but not at shutdown."""
    import datetime
    import os
    import pty
    import signal
    import subprocess
    import sys
    import time

    (tmp_path / "clock").touch()
    (tmp_path / "token").write_text("good-token\n")
    (tmp_path / "j").mkdir()
    (tmp_path / "j" / "2026-01-02.txt").write_text("Left over.")
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-u", "-c", RUNNER, str(tmp_path)], stdin=slave, stdout=subprocess.PIPE, text=True,
        cwd=Path(__file__).parent, env={**os.environ, "JOURNAL_SYNC_URL": deck_sync.URL},
    )
    os.close(slave)
    process.stdout.readline()
    time.sleep(1)
    os.write(master, b"Typed today.")
    time.sleep(1)
    if ending == "quit":
        os.write(master, b"\x04")
    else:
        process.send_signal(signal.SIGTERM)
    out, _ = process.communicate(timeout=30)
    today = datetime.date.today().isoformat()
    assert (tmp_path / "j" / f"{today}.txt").read_text() == "Typed today."
    assert server.days["2026-01-02"] == ["Left over."]
    assert server.days.get(today) == (["Typed today."] if ending == "quit" else None)
    assert out.rstrip().endswith("sleep") and ("STATUS sent 2 words" in out) == (ending == "quit")
