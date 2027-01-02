"""Send the e-ink journal's entries to Twenty Three Zero.

The journal calls this when you quit, and at startup for earlier days. By hand, with
the journal closed:

    python deck_sync.py          send anything unsent
    python deck_sync.py status   show what is unsent, without sending
    python deck_sync.py skip     mark everything written so far as already sent

Each piece of text gets an ID, saved to the card before it is sent. If the connection
drops, the same piece goes again with the same ID and the server ignores the repeat.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import IO, Any

URL = os.environ.get("JOURNAL_SYNC_URL", "https://api.twenty-three-zero.com/daily/ramble/append-text")
TOKEN_FILE = Path("~/.config/e_ink_journal/token").expanduser()
STORAGE_DIR = Path("~/750words_entries").expanduser()
CLOCK_FLAG = Path("/run/systemd/timesync/synchronized")  # systemd makes this once the time is right
TIMEOUT = 20.0
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")

refused = False  # whether the server turned the token down the last time it was used


class Stop(Exception):
    """Nothing more can be sent for now. The message is short enough for the screen."""


class Refused(Exception):
    """The server won't take this day's text as it stands. Other days can still go."""


def clock_is_set() -> bool:
    """Whether the Pi has fetched the real time. It has no battery-backed clock."""
    return CLOCK_FLAG.exists()


def write_safely(path: Path, text: str) -> None:
    """Write to one side, then swap in, so a power cut can't leave half a file."""
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporary, path)


def only_one(storage: Path) -> IO[str] | None:
    """Claim the journal folder. Returns None if another program has it. Keep the result open."""
    storage.mkdir(parents=True, exist_ok=True)
    lock = open(storage / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return None
    return lock


class Outbox:
    """Tracks which part of each day's entry has been sent."""

    def __init__(self, storage: Path) -> None:
        self.storage = storage
        self.records = storage / ".sent"
        self.records.mkdir(parents=True, exist_ok=True)

    def days(self) -> list[str]:
        """Every day with an entry, oldest first."""
        return sorted(p.stem for p in self.storage.glob("*.txt") if _DAY.fullmatch(p.stem))

    def _record(self, day: str) -> dict[str, Any]:
        path = self.records / f"{day}.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"sent": "", "pending": None}

    def _save(self, day: str, record: dict[str, Any]) -> None:
        write_safely(self.records / f"{day}.json", json.dumps(record))

    def _entry(self, day: str) -> str:
        return (self.storage / f"{day}.txt").read_text(encoding="utf-8")

    def locked(self, day: str) -> int:
        """How many characters at the start may already be on the server, so must not change here."""
        record = self._record(day)
        return len(record["pending"]["upto"] if record["pending"] else record["sent"])

    def unsent(self, day: str) -> str:
        """The part of the day's entry that has not been confirmed as sent."""
        return self._after(self._record(day)["sent"], self._entry(day))

    @staticmethod
    def _after(sent: str, text: str) -> str:
        """What follows ``sent`` in ``text``.

        If the file was edited outside the journal, starts from the last paragraph break
        before the change: better to repeat a paragraph than to lose words.
        """
        if text.startswith(sent):
            return text[len(sent):]
        same = len(os.path.commonprefix([sent, text]))
        return "" if same == len(text) else text[text.rfind("\n", 0, same) + 1:]

    def skip_all(self) -> int:
        """Mark everything as sent without sending it. Returns the number of days."""
        for day in self.days():
            self._save(day, {"sent": self._entry(day), "pending": None})
        return len(self.days())

    def send_day(self, day: str, token: str) -> int:
        """Send what is unsent for a day. Returns the number of words sent.

        Raises:
            Stop: no connection, or the token was refused.
            Refused: the server won't take this day's text.
        """
        words = 0
        for _ in range(2):  # an interrupted piece first, then anything written since
            record = self._record(day)
            if not record["pending"]:
                entry = self._entry(day)
                text = self._after(record["sent"], entry)
                if not text.strip():
                    break
                record["pending"] = {"id": str(uuid.uuid4()), "text": text, "upto": entry}
                self._save(day, record)
            piece = record["pending"]
            try:
                post({"id": piece["id"], "date": day, "text": piece["text"]}, token)
            except Refused:
                # Nothing was saved there, so forget the ID: the text may be changed and tried again
                self._save(day, {"sent": record["sent"], "pending": None})
                raise
            self._save(day, {"sent": piece["upto"], "pending": None})
            words += len(piece["text"].split())
        return words

    def send(self, token: str, days: list[str] | None = None) -> tuple[int, str]:
        """Send several days (default: all). Returns the words sent and a problem, or ""."""
        words, problem = 0, ""
        for day in self.days() if days is None else days:
            try:
                words += self.send_day(day, token)
            except Refused as error:
                problem = str(error)
            except Stop as error:
                return words, str(error)
        return words, problem


def read_token() -> str | None:
    """The capture token, or None if sync isn't set up."""
    try:
        return TOKEN_FILE.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def save_token(token: str) -> None:
    """Keep a new token where only the deck's own user can read it."""
    global refused
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    before = os.umask(0o077)
    try:
        write_safely(TOKEN_FILE, token + "\n")
    finally:
        os.umask(before)
    refused = False


def post(piece: dict[str, str], token: str) -> None:
    """Send one piece of text."""
    global refused
    request = urllib.request.Request(
        URL,
        data=json.dumps(piece).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "e-ink-journal/1",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            if json.load(response).get("date") != piece["date"]:
                raise Stop("odd reply")  # such as a Wi-Fi login page
        refused = False
    except urllib.error.HTTPError as error:
        if error.code == 401:
            refused = True
            raise Stop("sign in again") from error
        if error.code == 413:
            raise Refused("day is full") from error
        if error.code == 422:
            raise Refused("refused") from error
        raise Stop(f"error {error.code}") from error
    except (OSError, ValueError, AttributeError) as error:
        raise Stop("offline") from error


def main() -> int:
    """Run by hand. Returns the exit status."""
    command = sys.argv[1] if len(sys.argv) > 1 else "send"
    outbox = Outbox(STORAGE_DIR)
    if command == "status":
        for day in outbox.days():
            print(f"{day}: {len(outbox.unsent(day).split())} words unsent")
        print("Token:", "set up" if read_token() else f"missing ({TOKEN_FILE})")
        print("Clock:", "set" if clock_is_set() else "not set yet")
        return 0
    lock = only_one(STORAGE_DIR)
    if lock is None:
        print("The journal is running. Press Ctrl+D on the deck to send, or see the README to close it.")
        return 1
    if command == "skip":
        print(f"Marked {outbox.skip_all()} day(s) as already sent.")
        return 0
    if command != "send":
        print(__doc__)
        return 2
    token = read_token()
    if not token:
        print(f"No token in {TOKEN_FILE}")
        return 1
    if not clock_is_set():
        print("The Pi hasn't got the real time yet. Check the Wi-Fi and try again.")
        return 1
    words, problem = outbox.send(token)
    print(f"Sent {words} words." + (f" Problem: {problem}." if problem else ""))
    return 1 if problem else 0


if __name__ == "__main__":
    sys.exit(main())
