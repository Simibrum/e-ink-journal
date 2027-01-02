"""Tests for the settings pages and Wi-Fi setup."""
from __future__ import annotations

import time
from pathlib import Path

import pytest
from PIL import ImageChops

import cloud
import deck_sync
import settings
import wifi_setup
from deck_sync import Stop
from e_ink_journal import load_font
from wifi_setup import Network, WifiError


class Deck:
    """Runs the settings with keys lined up in advance, recording each page's words."""

    def __init__(self, *keys: str) -> None:
        self.waiting = list(keys)
        self.pages: list[list[str]] = []
        self.images = []
        self.turned_off: list[bool] = []
        self.cleaned: list[str] = []  # titles of pages shown with a full refresh
        self.settings = settings.Settings(
            self.show, self.read, load_font("DejaVuSans-Bold.ttf", 16), load_font("DejaVuSansMono.ttf", 18),
            lambda: self.turned_off.append(True),
        )
        draw = self.settings.page

        def page(title, lines, picture=None) -> None:
            self.pages.append([title, *lines])
            draw(title, lines, picture)

        self.settings.page = page

    def show(self, image, clean: bool) -> None:
        self.images.append(image)
        if clean:
            self.cleaned.append(" ".join(self.pages[-1][:2]))

    def read(self, timeout: float) -> str:
        if not self.waiting:
            raise settings.Close
        return self.waiting.pop(0)

    def run(self) -> str:
        self.settings.run()
        return "\n".join(line for page in self.pages for line in page)


@pytest.fixture(autouse=True)
def nothing_real(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list:
    """No real Wi-Fi or accounts. Returns the networks that were joined."""
    joined = []
    monkeypatch.setattr(cloud, "ACCOUNT_FILE", tmp_path / "cloud.json")
    monkeypatch.setattr(deck_sync, "TOKEN_FILE", tmp_path / "token")
    monkeypatch.setattr(deck_sync, "refused", False)
    monkeypatch.setattr(cloud, "load_app", lambda key: {"client_id": "x"})
    monkeypatch.setattr(wifi_setup, "current", lambda: "Home")
    monkeypatch.setattr(wifi_setup, "country", lambda: "GB")
    monkeypatch.setattr(wifi_setup, "scan", lambda: [Network("Home", 80, "WPA2"), Network("Café", 40, "")])
    monkeypatch.setattr(wifi_setup, "join", lambda network, password="": joined.append((network.name, password)))
    return joined


def test_turn_off() -> None:
    deck = Deck("5", "x")
    assert "Turning off" in deck.run() and deck.turned_off == [True] and deck.waiting == ["x"]


def test_join_wifi(nothing_real) -> None:
    text = Deck("1", "1", "pass", "\x1b[A", "wxrd", "\x7f\x7f\x7f", "ord", "\r", "x", "\x1b").run()
    assert nothing_real == [("Home", "password")]
    assert "Joined Home" in text


def test_open_and_hidden_networks(nothing_real) -> None:
    Deck("1", "2", "x", "1", "0", "Secret\r", "letmein99\r", "x", "\x1b").run()
    assert nothing_real == [("Café", ""), ("Secret", "letmein99")]


def test_new_pi_asks_for_the_country(monkeypatch) -> None:
    chosen = []
    monkeypatch.setattr(wifi_setup, "country", lambda: "")
    monkeypatch.setattr(wifi_setup, "set_country", chosen.append)
    Deck("1", "gb\r", "\x1b", "\x1b").run()
    assert chosen == ["GB"]


def test_wrong_password_is_explained(monkeypatch) -> None:
    def fail(network, password="") -> None:
        raise WifiError("Couldn't join. Check the password")

    monkeypatch.setattr(wifi_setup, "join", fail)
    assert "Check the password" in Deck("1", "1", "wrongpass\r", "x", "\x1b").run()


def _pretend_sign_in(monkeypatch, polls: list) -> None:
    monkeypatch.setattr(
        cloud.Provider, "start",
        lambda self: cloud.SignIn("https://www.google.com/device", "GQVQ-JKEC", "d", 0, time.monotonic() + 60),
    )

    def poll(self, waiting) -> bool:
        result = polls.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(cloud.Provider, "poll", poll)


def test_connect(monkeypatch) -> None:
    _pretend_sign_in(monkeypatch, [False, True])
    text = Deck("2", "", "", "x", "\x1b").run()
    assert "google.com/device" in text and "GQVQ-JKEC" in text and "Connected." in text


def test_the_qr_code_is_cleared_once_afterwards(monkeypatch) -> None:
    _pretend_sign_in(monkeypatch, [False, True])
    deck = Deck("2", "", "", "x", "2", "\x1b", "\x1b")
    deck.run()
    assert deck.cleaned == ["Google Drive Connected.", "Settings Looking..."]


def test_connect_cancelled_and_refused(monkeypatch) -> None:
    _pretend_sign_in(monkeypatch, [Stop("the request was turned down")])
    text = Deck("3", "\x1b", "3", "", "x", "\x1b").run()
    assert "turned down" in text and "Connected." not in text


def test_twenty_three_zero_connects_alongside_the_others(monkeypatch) -> None:
    _pretend_sign_in(monkeypatch, [True])
    monkeypatch.setattr(cloud, "connected", lambda: cloud.GoogleDrive({"client_id": "x"}))
    deck = Deck("4", "", "x", "\x1b")
    text = deck.run()
    assert "Twenty Three Zero: off" in text and "Connected." in text and "replaces" not in text


@pytest.mark.parametrize("answer, words, file_stays", [
    (True, "Connected and working.", False),
    (Stop("offline"), "couldn't check", False),
    (False, "has disconnected this", True),
])
def test_twenty_three_zero_says_how_it_stands(monkeypatch, answer, words: str, file_stays: bool) -> None:
    def check(self) -> bool:
        if isinstance(answer, Stop):
            raise answer
        deck_sync.refused = not answer
        return answer

    monkeypatch.setattr(cloud.TwentyThreeZero, "check", check)
    monkeypatch.setattr(cloud, "_call", lambda *args, **kwargs: (204, b""))
    deck_sync.save_token("lprt_x")
    _pretend_sign_in(monkeypatch, [])
    text = Deck("4", "1", "\x1b", "\x1b").run()
    assert "Twenty Three Zero: connected" in text and words in text
    assert deck_sync.TOKEN_FILE.exists() == file_stays
    assert ("Twenty Three Zero: reconnect" in text) == file_stays


def test_disconnecting_offline_says_how_to_finish(monkeypatch) -> None:
    def offline(*args, **kwargs):
        raise Stop("offline")

    monkeypatch.setattr(cloud, "_call", offline)
    deck_sync.save_token("lprt_x")
    assert "revoke the deck in the app" in Deck("4", "1", "x", "\x1b").run()
    assert deck_sync.read_token() is None


def test_every_line_fits(monkeypatch) -> None:
    _pretend_sign_in(monkeypatch, [True, True])

    def offline(*args, **kwargs):
        raise Stop("offline")

    monkeypatch.setattr(cloud, "_call", offline)
    deck_sync.save_token("lprt_x")
    deck_sync.refused = True
    deck = Deck("1", "1", "p" * 63 + "\r", "x", "2", "", "x", "3", "\x1b", "4", "1", "x", "4", "", "x", "\x1b")
    deck.run()
    font = deck.settings.body_font
    assert all(font.getlength(line) <= 380 for page in deck.pages for line in page[1:])
    assert all(len(page) - 1 <= 12 for page in deck.pages)
    assert all(image.size == (400, 300) for image in deck.images)


def test_qr_codes_are_drawn_from_their_dots() -> None:
    first, second, third = (settings.qr_image(address) for address in settings._QR)
    assert first.size == second.size == third.size == (145, 145)
    assert ImageChops.difference(first.convert("L"), second.convert("L")).getbbox()
    assert settings.qr_image("https://example.com") is None


# --- wifi_setup itself ---


@pytest.fixture
def commands(monkeypatch: pytest.MonkeyPatch):
    """Records commands instead of running them. ``replies`` maps the start of one to its output."""
    monkeypatch.undo()
    log, replies = [], {}

    def run(*command: str, stdin: str = "") -> str:
        log.append((" ".join(command), stdin))
        for start, reply in replies.items():
            if " ".join(command).startswith(start):
                if isinstance(reply, Exception):
                    raise reply
                return reply
        return ""

    monkeypatch.setattr(wifi_setup, "_run", run)
    return log, replies


def test_scan_reads_awkward_names(commands) -> None:
    commands[1]["nmcli"] = "40:WPA2:Home\n80:WPA1 WPA2:Home\n60::A\\:b\\\\c\n90:WPA2:\n"
    assert wifi_setup.scan() == [Network("Home", 80, "WPA1 WPA2"), Network("A:b\\c", 60, "")]


def test_password_never_reaches_a_command_or_file(commands) -> None:
    log, _ = commands
    wifi_setup.join(Network("IEEE", 50, "WPA2"), "password")
    assert not any("password" in command for command, _ in log)
    # The published example for this name and password
    assert "psk=f42c6fc52df0ebef9ebb4b90b38a5f902e83fe1b135a70e23aed762e9710a12e" in log[0][1]
    assert "=password" not in log[0][1]


def test_failed_join_removes_only_the_new_file(commands) -> None:
    log, replies = commands
    replies["nmcli --wait"] = WifiError("Error: Secrets were required, but not provided.")
    with pytest.raises(WifiError, match="Check the password"):
        wifi_setup.join(Network("Home", 50, "WPA2"), "wrongpass")
    deleted = [command for command, _ in log if "delete" in command or command.startswith("rm")]
    assert len(deleted) == 2 and not any("show" in command for command, _ in log)


@pytest.mark.parametrize("security, password", [("WPA2", "short"), ("WPA2 802.1X", "password"), ("WEP", "password")])
def test_refuses_what_cannot_work(commands, security: str, password: str) -> None:
    with pytest.raises(WifiError):
        wifi_setup.join(Network("Home", 50, security), password)
    assert commands[0] == []
