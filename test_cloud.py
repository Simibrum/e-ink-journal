"""Tests for copying to Google Drive and OneDrive, against pretend versions of both."""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import cloud
import deck_sync
from deck_sync import Outbox, Stop


class Pretend:
    """A small Google and Microsoft in one. ``files`` maps an ID to its name and contents."""

    def __init__(self) -> None:
        self.files: dict[str, dict] = {}
        self.polls: list[str] = []  # what to answer to each poll before saying yes
        self.refresh_error = ""
        self.refreshes = 0
        self.ids = 0
        self.lose_reply = False  # do the next upload, then drop the connection
        self.log: list[str] = []
        self.forms: list[dict[str, str]] = []

    def texts(self) -> dict[str, str]:
        return {f["name"]: f["data"].decode() for f in self.files.values() if f["data"] is not None and not f["trashed"]}

    def add(self, file_id: str, name: str, data: bytes | None) -> None:
        self.files[file_id] = {"name": name, "data": data, "trashed": False}

    def answer(self, method: str, url: str, headers, body: bytes) -> tuple[int, object]:
        path, _, query = url.partition("?")
        path = urllib.parse.unquote(path)
        self.log.append(f"{method} {path}")
        if path in ("/code", "/token", "/revoke"):
            form = dict(urllib.parse.parse_qsl(body.decode()))
            self.forms.append(form)
            return self.sign_in(path, form)
        if path.startswith("/signed/"):
            assert "Authorization" not in headers  # the real one refuses it
            return 200, self.files[path.removeprefix("/signed/")]["data"]
        if headers.get("Authorization") != f"Bearer access{self.refreshes}":
            return 401, {}
        return self.google(method, path, query, body) if path.startswith(("/g", "/up")) else self.onedrive(method, path, query, body)

    def sign_in(self, path: str, form: dict[str, str]) -> tuple[int, object]:
        if path == "/code":
            return 200, {"device_code": "dev", "user_code": "AbC-123", "expires_in": 900, "interval": 0,
                         "verification_uri": "https://www.microsoft.com/link"}
        if path == "/revoke":
            return 200, {}
        if form["grant_type"] == cloud.DEVICE_GRANT and self.polls:
            return 400, {"error": self.polls.pop(0)}
        if self.refresh_error:
            return 400, {"error": self.refresh_error}
        self.refreshes += 1
        return 200, {"access_token": f"access{self.refreshes}", "refresh_token": f"refresh{self.refreshes}"}

    def google(self, method: str, path: str, query: str, body: bytes) -> tuple[int, object]:
        if path.endswith("generateIds"):
            self.ids += 1
            return 200, {"ids": [f"id{self.ids}"]}
        file_id = path.rpartition("/")[2]
        if method == "GET":
            if file_id not in self.files:
                return 404, {}
            return 200, self.files[file_id]["data"] if "alt=media" in query else {"trashed": self.files[file_id]["trashed"]}
        if method == "PATCH":
            self.files[file_id]["data"] = body
        elif path == "/g":
            details = json.loads(body)
            self.add(details["id"], details["name"], None)
        else:
            _, details, data, _ = re.split(rb"\r?\n?--[0-9a-f]{32}(?:--)?\r\n", body)
            details = json.loads(details.partition(b"\r\n\r\n")[2])
            assert not self.files[details["parents"][0]]["trashed"]
            self.add(details["id"], details["name"], data.partition(b"\r\n\r\n")[2])
        return 200, {}

    def onedrive(self, method: str, path: str, query: str, body: bytes) -> tuple[int, object]:
        name = path.split(":/")[1].rstrip(":")
        if method == "GET":
            port = self.port
            return (200, {"@microsoft.graph.downloadUrl": f"http://127.0.0.1:{port}/signed/{urllib.parse.quote(name)}"}) if name in self.files else (404, {})
        if "conflictBehavior=fail" in query and name in self.files:
            return 409, {}
        self.add(name, name, body)
        return 201, {}


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """The pretend services, with both providers pointed at them."""
    pretend = Pretend()

    class Handler(BaseHTTPRequestHandler):
        def handle_any(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            status, reply = pretend.answer(self.command, self.path, self.headers, body)
            uploading = self.command in ("PUT", "PATCH") or self.path.startswith("/up")
            if pretend.lose_reply and uploading:
                pretend.lose_reply = False
                self.close_connection = True
                return
            data = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = handle_any

        def log_message(self, *args) -> None:
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    pretend.port = http.server_port
    base = f"http://127.0.0.1:{http.server_port}"
    for provider in cloud.PROVIDERS.values():
        monkeypatch.setattr(provider, "device_url", f"{base}/code")
        monkeypatch.setattr(provider, "token_url", f"{base}/token")
    monkeypatch.setattr(cloud.GoogleDrive, "revoke_url", f"{base}/revoke")
    monkeypatch.setattr(cloud.GoogleDrive, "api", f"{base}/g")
    monkeypatch.setattr(cloud.GoogleDrive, "upload", f"{base}/up")
    monkeypatch.setattr(cloud.OneDrive, "api", f"{base}/one")
    monkeypatch.setattr(cloud, "ACCOUNT_FILE", tmp_path / "config" / "cloud.json")
    apps = tmp_path / "apps.json"
    apps.write_text(json.dumps({"google": {"client_id": "g", "client_secret": "s"}, "onedrive": {"client_id": "m"}}))
    monkeypatch.setattr(cloud, "APP_FILES", [tmp_path / "missing.json", apps])
    yield pretend
    http.shutdown()
    http.server_close()


@pytest.fixture(params=["google", "onedrive"])
def key(request) -> str:
    return request.param


@pytest.fixture
def copy(server: Pretend, key: str, tmp_path: Path):
    """A function that makes a fresh CloudCopy, as each start of the deck does."""
    cloud.save_account({"provider": key, "refresh_token": "refresh0"})
    outbox = Outbox(tmp_path / "entries")
    return lambda: cloud.CloudCopy(outbox, cloud.connected())


def write(copy, day: str, text: str) -> None:
    (copy().outbox.storage / f"{day}.txt").write_text(text, encoding="utf-8")


def test_sign_in(server: Pretend, key: str) -> None:
    server.polls = ["authorization_pending", "slow_down"]
    provider = cloud.PROVIDERS[key](cloud.load_app(key))
    waiting = provider.start()
    assert waiting.code == "AbC-123" and waiting.expires > time.monotonic()
    assert [provider.poll(waiting) for _ in range(3)] == [False, False, True]
    assert waiting.interval == 5
    assert cloud.ACCOUNT_FILE.stat().st_mode & 0o777 == 0o600
    assert cloud.connected().key == key
    assert ("client_secret" in server.forms[-1]) == (key == "google")


@pytest.mark.parametrize("error, words", [("access_denied", "turned down"), ("authorization_declined", "turned down"), ("expired_token", "ran out")])
def test_sign_in_refused(server: Pretend, error: str, words: str) -> None:
    server.polls = [error]
    provider = cloud.OneDrive(cloud.load_app("onedrive"))
    with pytest.raises(Stop, match=words):
        provider.poll(provider.start())
    assert cloud.connected() is None


def test_copies_updates_and_skips(server: Pretend, copy) -> None:
    write(copy, "2026-12-30", "café £5")
    write(copy, "2026-12-31", "one")
    assert copy().pending()
    assert copy().send() == (2, "")
    assert not copy().pending()
    write(copy, "2026-12-31", "one two")
    assert copy().send() == (1, "")
    assert server.texts() == {"2026-12-30.txt": "café £5", "2026-12-31.txt": "one two"}
    before = len(server.log)
    assert copy().send() == (0, "") and len(server.log) == before  # nothing new, so no traffic


def test_an_edited_file_is_left_alone(server: Pretend, copy) -> None:
    write(copy, "2026-12-31", "one")
    copy().send()
    next(f for f in server.files.values() if f["data"] is not None)["data"] = b"my edit"
    write(copy, "2026-12-31", "one two")
    copy().send()
    write(copy, "2026-12-31", "one two three")
    copy().send()
    assert server.texts() == {"2026-12-31.txt": "my edit", "2026-12-31 (2).txt": "one two three"}


def test_a_deleted_file_comes_back_only_with_new_words(server: Pretend, copy, key: str) -> None:
    write(copy, "2026-12-31", "one")
    copy().send()
    if key == "google":
        for file in server.files.values():
            file["trashed"] = True  # the folder too
    else:
        server.files.clear()
    assert copy().send() == (0, "") and server.texts() == {}
    write(copy, "2026-12-31", "one two")
    copy().send()
    assert server.texts() == {"2026-12-31 (2).txt": "one two"}


@pytest.mark.parametrize("first", ["", "one"])
def test_a_lost_reply_makes_no_second_file(server: Pretend, copy, first: str) -> None:
    if first:
        write(copy, "2026-12-31", first)
        copy().send()
    write(copy, "2026-12-31", "one two")
    server.lose_reply = True
    assert copy().send() == (0, "offline")
    write(copy, "2026-12-31", "one two three")  # and more was written before trying again
    assert copy().send() == (1, "")
    assert server.texts() == {"2026-12-31.txt": "one two three"}


def test_a_file_from_another_deck_is_not_overwritten(server: Pretend, copy, key: str) -> None:
    if key == "google":
        pytest.skip("Drive allows two files with one name")
    server.add("2026-12-31.txt", "2026-12-31.txt", b"from my other deck")
    write(copy, "2026-12-31", "one")
    copy().send()
    assert server.texts() == {"2026-12-31.txt": "from my other deck", "2026-12-31 (2).txt": "one"}


def test_disconnected_elsewhere(server: Pretend, copy) -> None:
    server.refresh_error = "invalid_grant"
    write(copy, "2026-12-31", "one")
    assert copy().send() == (0, "sign in again")


def test_new_refresh_tokens_are_kept(server: Pretend, copy) -> None:
    write(copy, "2026-12-31", "one")
    copy().send()
    assert json.loads(cloud.ACCOUNT_FILE.read_text())["refresh_token"] == "refresh1"


def test_disconnect(server: Pretend, copy) -> None:
    cloud.connected().disconnect()
    assert cloud.connected() is None and not cloud.ACCOUNT_FILE.exists()


def test_offline(server: Pretend, copy, monkeypatch) -> None:
    for provider in cloud.PROVIDERS.values():
        monkeypatch.setattr(provider, "token_url", "http://127.0.0.1:1/token")
    write(copy, "2026-12-31", "one")
    assert copy().send() == (0, "offline")


def test_twenty_three_zero(server: Pretend, monkeypatch, tmp_path: Path) -> None:
    """Sign in, check and disconnect. Its token is kept apart from the Google or Microsoft account."""
    base = f"http://127.0.0.1:{server.port}"
    live: set[str] = set()

    def answer(method: str, url: str, headers, body: bytes) -> tuple[int, object]:
        if url == "/me":
            token = headers.get("Authorization", "").removeprefix("Bearer ")
            if token not in live:
                return 401, {}
            if method == "DELETE":
                live.remove(token)
                return 204, b""
            return 200, {"connected": True}
        status, reply = server.sign_in(url, dict(urllib.parse.parse_qsl(body.decode())))
        reply.pop("refresh_token", None)
        live.add(reply.get("access_token", ""))
        return status, reply

    monkeypatch.setattr(server, "answer", answer)
    monkeypatch.setattr(deck_sync, "TOKEN_FILE", tmp_path / "config" / "token")
    for name, value in {"device_url": f"{base}/code", "token_url": f"{base}/token", "api": base}.items():
        monkeypatch.setattr(cloud.TwentyThreeZero, name, value)
    server.polls = ["authorization_pending"]
    app = cloud.TwentyThreeZero()
    waiting = app.start()
    assert [app.poll(waiting), app.poll(waiting)] == [False, True]
    assert deck_sync.read_token() == "access1" and deck_sync.TOKEN_FILE.stat().st_mode & 0o777 == 0o600
    assert cloud.connected() is None and not cloud.ACCOUNT_FILE.exists()
    assert app.check() and not deck_sync.refused
    live.clear()
    assert not app.check() and deck_sync.refused
    assert app.disconnect() and deck_sync.read_token() is None and not deck_sync.refused


def test_twenty_three_zero_address() -> None:
    assert cloud.TwentyThreeZero.device_url == "https://api.twenty-three-zero.com/devices/code"
