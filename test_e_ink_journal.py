"""Tests for the e-ink journal. No Pi or screen needed: pytest test_e_ink_journal.py"""
from __future__ import annotations

import os
import pty
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import cloud
import deck_sync
import e_ink_journal
from e_ink_journal import MARGIN, EInkJournal, Wifi, apply_keys, last_lines


@pytest.fixture(autouse=True)
def quiet_sync(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """No token and a set clock, unless a test says otherwise. Returns the clock flag's path."""
    flag = tmp_path / "clock"
    flag.touch()
    monkeypatch.setattr(deck_sync, "CLOCK_FLAG", flag)
    monkeypatch.setattr(deck_sync, "TOKEN_FILE", tmp_path / "token")
    monkeypatch.setattr(cloud, "ACCOUNT_FILE", tmp_path / "cloud.json")
    return flag


class FakeEPD:
    """Stands in for epd4in2_V2.EPD and records what was asked of it."""

    width, height = 400, 300

    def __init__(self) -> None:
        self.calls: list[str] = []

    def _show(self, name: str, buffer: bytes) -> None:
        assert len(buffer) == self.width * self.height // 8
        self.calls.append(name)

    def init(self) -> int:
        self.calls.append("init")
        return 0

    def Clear(self) -> None:
        self.calls.append("clear")

    def display(self, buffer: bytes) -> None:
        self._show("full", buffer)

    def display_Partial(self, buffer: bytes) -> None:
        self._show("partial", buffer)

    def sleep(self) -> None:
        self.calls.append("sleep")


@pytest.fixture
def journal(tmp_path: Path) -> EInkJournal:
    """A journal with a fake screen and a throwaway folder."""
    return EInkJournal(epd=FakeEPD(), storage_dir=str(tmp_path))


@pytest.mark.parametrize(
    "start, keys, expected",
    [
        ("", "héllo £5", "héllo £5"),
        ("cat", "\x7f", "ca"),
        ("", "\x7f", ""),
        ("one two  ", "\x17", "one "),
        ("a", "\rb", "a\nb"),
        ("a", "\x1b[A\x1b[3~\x1bOPb", "ab"),
        ("a", "\x13b", "ab"),
        ("a", "\x1b[[Bb", "ab"),  # F2 on the Pi's own console
    ],
)
def test_apply_keys(start: str, keys: str, expected: str) -> None:
    assert apply_keys(start, keys) == (expected, False)


def test_sent_text_is_locked() -> None:
    assert apply_keys("sent new", "\x7f" * 20, locked=5) == ("sent ", False)
    assert apply_keys("sent new", "\x17\x17", locked=5) == ("sent ", False)


def test_ctrl_d_quits() -> None:
    assert apply_keys("a", "b\x04c") == ("ab", True)


def test_last_lines_keeps_the_end_within_width() -> None:
    lines = last_lines("start\n\n" + "word " * 200 + "END", 35, 12)
    assert len(lines) == 12
    assert lines[-1].endswith("END")
    assert max(map(len, lines)) <= 35
    assert last_lines("a\n\nb", 35, 12) == ["a", "", "b"]


def test_wrapped_lines_have_no_stray_leading_space() -> None:
    assert last_lines("abcd efgh ij", 4, 5) == ["abcd", "efgh", "ij"]
    assert last_lines("abcdefghij k", 4, 5) == ["abcd", "efgh", "ij k"]
    assert last_lines("ab ", 4, 5) == ["ab "]


def test_save_and_load(journal: EInkJournal) -> None:
    journal.save_entry("café\nline two")
    assert journal.load_current_entry() == "café\nline two"
    assert not list(Path(journal.storage_dir).glob("*.tmp"))


def test_buffer_matches_waveshare_packing(journal: EInkJournal) -> None:
    """Our fast buffer must equal the driver's own pixel-by-pixel one."""
    image = journal.render("Some words to pack")
    pixels, expected = image.load(), bytearray(b"\xff" * 15000)
    for y in range(300):
        for x in range(400):
            if pixels[x, y] == 0:
                expected[(x + y * 400) // 8] &= ~(0x80 >> (x % 8)) & 0xFF
    assert image.tobytes() == bytes(expected)


def test_reused_lines_match_fresh_ones(journal: EInkJournal, tmp_path: Path) -> None:
    text = "Wrapping gypsy quays, jumping (yes) " * 9
    for end in range(0, len(text), 7):
        journal.render(text[:end])
    fresh = EInkJournal(epd=FakeEPD(), storage_dir=str(tmp_path))
    assert journal.render(text).tobytes() == fresh.render(text).tobytes()


def test_starts_with_a_single_full_refresh(journal: EInkJournal) -> None:
    journal.display_text("", full=True)
    assert journal.epd.calls == ["init", "full"]


def test_wakes_panel_after_sleep(journal: EInkJournal) -> None:
    journal.asleep = True
    journal.display_text("hi")
    assert journal.epd.calls[-2:] == ["init", "full"]
    journal.display_text("hi there")
    assert journal.epd.calls[-1] == "partial"


# --- dozing ---


@pytest.fixture
def radio(journal: EInkJournal, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Lets the journal control a pretend Wi-Fi. Returns what it was told to do."""
    calls: list[str] = []
    monkeypatch.setattr(Wifi, "_rfkill", staticmethod(lambda action: calls.append(action) or True))
    monkeypatch.setattr(Wifi, "in_use", staticmethod(lambda: False))
    journal.wifi.allowed = True
    return calls


def _wait_for(condition) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_dozes_when_idle_and_wakes_on_a_key(journal, radio, monkeypatch) -> None:
    monkeypatch.setattr(e_ink_journal, "IDLE_SLEEP", 0.3)
    thread = threading.Thread(target=journal._screen_loop, daemon=True)
    thread.start()
    _wait_for(lambda: journal.wifi.off)
    assert journal.epd.calls == ["init", "full", "sleep"] and journal.asleep and radio == ["block"]

    monkeypatch.setattr(e_ink_journal, "IDLE_SLEEP", 300.0)
    journal.last_key, journal.text = time.monotonic(), "x"  # as run() does for a key
    journal._changed.set()
    _wait_for(lambda: len(journal.epd.calls) == 5)
    assert journal.epd.calls[3:] == ["init", "full"] and radio == ["block", "unblock"]
    _wait_for(lambda: not journal.asleep)
    journal._stop.set()
    journal._changed.set()
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_stopping_does_not_wait_for_a_doze_to_end(journal, radio) -> None:
    journal.asleep = True
    thread = threading.Thread(target=journal._screen_loop, daemon=True)
    thread.start()
    journal._stop.set()
    journal._changed.set()
    thread.join(timeout=2)
    assert not thread.is_alive() and journal.epd.calls == []


def test_wifi_stays_on_until_the_clock_is_set(journal, radio) -> None:
    journal.clock_set = False
    journal._doze()
    assert journal.asleep and radio == []
    journal.clock_set = True
    journal._rest_wifi()
    assert radio == ["block"]


def test_wifi_stays_on_for_ssh_and_off_the_console(journal, radio, monkeypatch) -> None:
    monkeypatch.setattr(Wifi, "in_use", staticmethod(lambda: True))
    journal._doze()
    monkeypatch.setattr(Wifi, "in_use", staticmethod(lambda: False))
    journal.wifi.allowed = False
    journal._doze()
    assert journal.asleep and radio == []


def test_a_usb_adapter_is_left_on(journal, radio, monkeypatch, tmp_path) -> None:
    real, links = tmp_path / "soc" / "usb1" / "rfkill0", tmp_path / "rfkill"
    real.mkdir(parents=True)
    links.mkdir()
    (real / "type").write_text("wlan\n")
    (links / "rfkill0").symlink_to(real)
    monkeypatch.setattr(Wifi, "switches", links)
    journal._doze()
    assert journal.asleep and radio == []


def test_a_broken_screen_still_dozes(journal, radio, monkeypatch) -> None:
    def broken() -> None:
        raise OSError("no screen")

    monkeypatch.setattr(journal.epd, "init", broken)
    with pytest.raises(OSError):
        journal._doze()
    assert journal.asleep and not journal.dozing and radio == ["block"]


def test_failed_block_is_undone_and_not_repeated(journal, radio, monkeypatch) -> None:
    monkeypatch.setattr(Wifi, "_rfkill", staticmethod(lambda action: radio.append(action) or action == "unblock"))
    journal._doze()
    journal._rest_wifi()
    assert radio == ["block", "unblock"] and not journal.wifi.off


def test_a_block_left_by_a_power_cut_is_cleared_when_the_adapter_appears(radio, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(e_ink_journal, "WIFI_CHECK", 0.0)
    monkeypatch.setattr(Wifi, "switches", tmp_path / "rfkill")
    wifi = Wifi(allowed=False, console=True)  # even with JOURNAL_KEEP_WIFI=1
    wifi.recover()
    assert radio == []  # the USB adapter isn't there yet
    for name, kind in (("rfkill0", "bluetooth"), ("rfkill1", "wlan")):
        (tmp_path / "rfkill" / name).mkdir(parents=True)
        (tmp_path / "rfkill" / name / "type").write_text(kind + "\n")
        (tmp_path / "rfkill" / name / "soft").write_text("1\n")
        wifi.recover()
    assert radio == ["unblock"]
    wifi.off = True  # our own block, while dozing
    wifi.recover()
    Wifi(allowed=False, console=False).recover()
    assert radio == ["unblock"]


def test_ctrl_d_after_waking_waits_for_the_wifi(journal, monkeypatch) -> None:
    deck_sync.TOKEN_FILE.write_text("token")
    replies = [(0, "offline"), (0, "offline"), (7, "")]
    monkeypatch.setattr(journal.outbox, "send", lambda token: replies.pop(0))
    monkeypatch.setattr(e_ink_journal.time, "sleep", lambda seconds: None)
    journal.wifi.back_by = time.monotonic() + 60
    assert journal._send_now() == "sent 7 words"


def test_ctrl_d_offline_does_not_wait_otherwise(journal, monkeypatch) -> None:
    deck_sync.TOKEN_FILE.write_text("token")
    replies = [(0, "offline")]
    monkeypatch.setattr(journal.outbox, "send", lambda token: replies.pop(0))
    assert journal._send_now() == "not sent: offline"


# --- the date, on a Pi with no clock battery ---


def _early_start(tmp_path: Path, flag: Path, monkeypatch, guess: str) -> EInkJournal:
    """A journal started before the clock was set, when the Pi thought it was ``guess``."""
    flag.unlink()
    monkeypatch.setattr(EInkJournal, "today", staticmethod(lambda: guess))
    return EInkJournal(epd=FakeEPD(), storage_dir=str(tmp_path / "j"))


def _clock_arrives(journal: EInkJournal, flag: Path, monkeypatch, day: str) -> None:
    flag.touch()
    monkeypatch.setattr(EInkJournal, "today", staticmethod(lambda: day))
    journal.check_date()


@pytest.mark.parametrize("today_so_far, expected", [(None, "fresh words"), ("earlier", "earlier\n\nfresh words")])
def test_words_move_to_the_right_day(tmp_path, quiet_sync, monkeypatch, today_so_far, expected) -> None:
    folder = tmp_path / "j"
    folder.mkdir()
    (folder / "2026-12-29.txt").write_text("yesterday")
    if today_so_far:
        (folder / "2026-12-30.txt").write_text(today_so_far)
    journal = _early_start(tmp_path, quiet_sync, monkeypatch, "2026-12-29")
    journal.text, _ = apply_keys(journal.text, "\x7f\x7ffresh words", journal.locked)
    assert journal.text == "yesterdayfresh words"  # yesterday's words can't be deleted
    journal.save_entry(journal.text)  # as an autosave would

    _clock_arrives(journal, quiet_sync, monkeypatch, "2026-12-30")
    assert (folder / "2026-12-29.txt").read_text() == "yesterday"
    assert (folder / "2026-12-30.txt").read_text() == journal.text == expected
    assert journal.day == "2026-12-30" and journal.clock_set


def test_wrong_guess_leaves_no_stray_file(tmp_path, quiet_sync, monkeypatch) -> None:
    journal = _early_start(tmp_path, quiet_sync, monkeypatch, "2026-12-20")
    journal.save_entry("words")
    journal.text = "words"
    _clock_arrives(journal, quiet_sync, monkeypatch, "2026-12-30")
    assert [p.name for p in (tmp_path / "j").glob("*.txt")] == ["2026-12-30.txt"]


def test_right_guess_unlocks_unsent_words(tmp_path, quiet_sync, monkeypatch) -> None:
    folder = tmp_path / "j"
    folder.mkdir()
    (folder / "2026-12-29.txt").write_text("this morning")
    journal = _early_start(tmp_path, quiet_sync, monkeypatch, "2026-12-29")
    assert journal.locked == len("this morning")
    _clock_arrives(journal, quiet_sync, monkeypatch, "2026-12-29")
    assert journal.locked == 0 and journal.text == "this morning"


def test_sent_words_stay_locked_after_a_restart(tmp_path) -> None:
    folder = tmp_path / "j"
    first = EInkJournal(epd=FakeEPD(), storage_dir=str(folder))
    first.save_entry("sent words")
    first.outbox.skip_all()
    again = EInkJournal(epd=FakeEPD(), storage_dir=str(folder))
    assert again.text == "sent words\n\n" and again.locked == len("sent words")


@pytest.mark.parametrize("status", ["sent 12345 earlier", "not sent: offline", "not sent: day is full", "not sent: refused", "saved, will send later", "asleep, press a key", "saved to Google Drive", "not sent: sign in again"])
def test_header_fits(journal: EInkJournal, status: str) -> None:
    journal.syncs = True
    journal.status, journal.clock_set = status, False
    journal.render("word " * 9999)
    title = next(image for (line, is_title), image in journal._drawn.items() if is_title and status in line)
    count = min((i for (line, is_title), i in journal._drawn.items() if line in ("9999", "9999/750")), key=lambda i: i.width)
    assert title.width + count.width + 28 + 6 <= journal.width - 2 * MARGIN


def test_icon_follows_what_has_been_sent(journal: EInkJournal) -> None:
    assert journal.sync_state() == ""  # nowhere to send to
    journal.save_entry("words")
    journal.text = "words"
    deck_sync.TOKEN_FILE.write_text("token")
    journal.check_synced()
    assert journal.sync_state() == "waiting"
    journal.outbox.skip_all()
    journal.check_synced()
    assert journal.sync_state() == "done"
    journal.text = "words and more"
    assert journal.sync_state() == "waiting"
    journal.sync = "problem"
    assert journal.sync_state() == "problem"


def test_icons_all_differ() -> None:
    icons = {e_ink_journal.sync_icon(s).tobytes() for s in ("waiting", "sending", "done", "problem")}
    assert len(icons) == 4


def test_a_lapsed_sign_in_shows_at_startup(journal: EInkJournal, monkeypatch) -> None:
    monkeypatch.setattr(cloud, "connected", lambda: object())
    monkeypatch.setattr(journal, "check_synced", lambda: setattr(journal, "syncs", True))
    monkeypatch.setattr(journal, "_copy", lambda days=None: ("Google Drive", "sign in again"))
    journal._catch_up()
    assert journal.sync_state() == "problem" and journal.status == "not sent: sign in again"


def test_ctrl_d_sends_and_leaves_the_page_open(tmp_path: Path) -> None:
    """As on the deck's own console, where Ctrl+C is ignored too."""
    runner = "from pathlib import Path\nimport deck_sync" + RUNNER.replace("j.run()", "deck_sync.CLOCK_FLAG = Path(sys.argv[1])\nj.clock_set = j.stays_open = True\nj._send_now = lambda: j.outbox.skip_all() and 'all sent'\nj.run()")
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-u", "-c", runner, str(tmp_path)], stdin=slave, stdout=subprocess.PIPE,
        cwd=Path(__file__).parent, text=True, env={**os.environ, "HOME": str(tmp_path)},
        preexec_fn=lambda: (os.setsid(), __import__("fcntl").ioctl(0, __import__("termios").TIOCSCTTY, 0)),
    )
    os.close(slave)
    process.stdout.readline()
    time.sleep(0.5)
    for keys in (b"one", b"\x04", b"\x03", b"\x7f\x7f\x7f\x7f\x7ftwo"):  # what was sent can't be deleted
        os.write(master, keys)
        time.sleep(0.7)
    assert process.poll() is None
    process.send_signal(signal.SIGTERM)
    process.communicate(timeout=30)
    os.close(master)
    text = next(tmp_path.glob("*.txt")).read_text(encoding="utf-8")
    assert text == "onetwo"


RUNNER = """
import sys
from test_e_ink_journal import FakeEPD
from e_ink_journal import EInkJournal
j = EInkJournal(epd=FakeEPD(), storage_dir=sys.argv[1])
j.run()
print('CALLS', j.epd.calls, flush=True)
"""


@pytest.mark.parametrize("ending", ["ctrl_d", "ctrl_c", "hangup"])
def test_typing_in_a_real_terminal_is_saved(tmp_path: Path, ending: str) -> None:
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-u", "-c", RUNNER, str(tmp_path)], stdin=slave, stdout=subprocess.PIPE,
        cwd=Path(__file__).parent, text=True,
        preexec_fn=lambda: (os.setsid(), __import__("fcntl").ioctl(0, __import__("termios").TIOCSCTTY, 0)),
    )
    os.close(slave)
    process.stdout.readline()
    time.sleep(0.5)
    for char in "hello wrld\x7f\x7f\x7forld £":
        os.write(master, char.encode())
        time.sleep(0.02)
    time.sleep(0.7)
    if ending == "ctrl_d":
        os.write(master, b"\x04")
    elif ending == "ctrl_c":
        os.write(master, b"\x03")
    else:
        os.close(master)
    out, _ = process.communicate(timeout=30)
    assert next(tmp_path.glob("*.txt")).read_text(encoding="utf-8") == "hello world £"
    assert "partial" in out and out.rstrip().endswith("'sleep']")


DOZER = """
import sys
import e_ink_journal
from test_e_ink_journal import FakeEPD
e_ink_journal.IDLE_SLEEP = 0.6
j = e_ink_journal.EInkJournal(epd=FakeEPD(), storage_dir=sys.argv[1])
j.run()
print('CALLS', j.epd.calls, flush=True)
"""


@pytest.mark.parametrize("key, kept", [("h", "h"), ("\x1b[A", "")])
def test_the_key_that_wakes_it_is_kept(tmp_path: Path, key: str, kept: str) -> None:
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-u", "-c", DOZER, str(tmp_path)], stdin=slave, stdout=subprocess.PIPE,
        cwd=Path(__file__).parent, text=True,
    )
    os.close(slave)
    process.stdout.readline()
    time.sleep(2.5)  # long enough to doze
    os.write(master, key.encode())
    time.sleep(0.2)
    os.write(master, b"ello\x04")
    out, _ = process.communicate(timeout=30)
    os.close(master)
    assert next(tmp_path.glob("*.txt")).read_text(encoding="utf-8") == kept + "ello"
    assert "['init', 'full', 'init', 'full', 'sleep', 'init', 'full'" in out  # start, doze, wake


def test_settings_open_over_the_page_and_close_again(tmp_path: Path) -> None:
    """In a real terminal, as F1 is sent by the Pi's own console."""
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-u", "-c", RUNNER, str(tmp_path)], stdin=slave, stdout=subprocess.PIPE,
        cwd=Path(__file__).parent, text=True, env={**os.environ, "HOME": str(tmp_path)},
    )
    os.close(slave)
    process.stdout.readline()
    time.sleep(0.5)
    for keys in (b"before ", b"\x1b[[A", b"xyz", b"\x1b", b"after", b"\x04"):
        os.write(master, keys)
        time.sleep(0.7)
    process.communicate(timeout=30)
    os.close(master)
    assert next(tmp_path.glob("*.txt")).read_text(encoding="utf-8") == "before after"


def test_a_settings_page_replaces_the_writing(journal: EInkJournal, monkeypatch) -> None:
    shown = []
    monkeypatch.setattr(journal.epd, "display", shown.append)
    page = e_ink_journal.Image.new("1", (400, 300), 0)
    journal.page = page
    journal.display_text("words", full=True)
    journal.page = None
    journal.display_text("words", full=True)
    assert shown == [page.tobytes(), journal.render("words").tobytes()]


def test_cloud_only_deck_says_where_it_went(journal, monkeypatch) -> None:
    monkeypatch.setattr(cloud, "connected", lambda: object())
    results = [("Google Drive", "offline"), ("Google Drive", "")]
    monkeypatch.setattr(journal, "_copy", lambda days=None: results.pop(0))
    assert journal._send_now() == "not sent: offline"
    assert journal._send_now() == "saved to Google Drive"
