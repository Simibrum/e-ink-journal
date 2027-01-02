"""Copy the journal to the writer's own Google Drive or OneDrive, and sign in to Twenty Three Zero.

One text file a day, in a folder of its own. The deck asks only for access to files it
made, so it can't see anything else in the account. Copying is one way: nothing is ever
deleted, and a file that was edited in the cloud is left alone and a second one made.

Signing in happens on a phone: the deck shows a web address and a short code, then waits.

The app IDs are not in this repository. They are read from apps.json; see the README.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import deck_sync
from deck_sync import TIMEOUT, Outbox, Stop, write_safely

ACCOUNT_FILE = Path("~/.config/e_ink_journal/cloud.json").expanduser()
APP_FILES = [Path("~/.config/e_ink_journal/apps.json").expanduser(), Path("/etc/e_ink_journal/apps.json")]
FOLDER_NAME = "E-ink journal"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


@dataclass
class SignIn:
    """A sign-in waiting to be finished on a phone."""

    address: str
    code: str  # shown exactly as given: capitals matter
    device_code: str
    interval: float
    expires: float  # on the time.monotonic() clock


def _call(
    method: str, url: str, token: str = "", data: bytes | None = None, kind: str = "", headers: dict[str, str] | None = None
) -> tuple[int, bytes]:
    """Make a web request. Returns the status and body, whatever the status."""
    request = urllib.request.Request(url, data=data, method=method, headers={"User-Agent": "e-ink-journal/1"})
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    if kind:
        request.add_header("Content-Type", kind)
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        try:
            return error.code, error.read()
        except OSError as broken:
            raise Stop("offline") from broken
    except (OSError, ValueError) as error:
        raise Stop("offline") from error


def _json(body: bytes) -> dict[str, Any]:
    """Read a reply, treating anything unexpected (such as a Wi-Fi login page) as a problem."""
    try:
        reply = json.loads(body)
    except ValueError as error:
        raise Stop("odd reply") from error
    if not isinstance(reply, dict):
        raise Stop("odd reply")
    return reply


def _check(status: int, *fine: int) -> None:
    """Turn a bad status into a few words for the screen."""
    if 200 <= status < 300 or status in fine:
        return
    raise Stop({401: "sign in again", 507: "cloud is full"}.get(status, f"error {status}"))


class Provider:
    """What Google and Microsoft have in common."""

    key = name = scope = device_url = token_url = ""

    def __init__(self, app: dict[str, str], account: dict[str, Any] | None = None) -> None:
        self.app = app
        self.account = account or {}
        self.access = ""  # lasts about an hour, so it is never saved

    def _form(self, url: str, **fields: str) -> tuple[int, dict[str, Any]]:
        status, body = _call("POST", url, data=urllib.parse.urlencode(fields).encode(), kind="application/x-www-form-urlencoded")
        return status, _json(body)

    def start(self) -> SignIn:
        """Ask for a code to show on the screen."""
        status, reply = self._form(self.device_url, client_id=self.app["client_id"], scope=self.scope)
        _check(status)
        try:
            return SignIn(
                reply.get("verification_url") or reply["verification_uri"], reply["user_code"], reply["device_code"],
                float(reply.get("interval", 5)), time.monotonic() + float(reply["expires_in"]),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise Stop("odd reply") from error

    def poll(self, waiting: SignIn) -> bool:
        """See whether the sign-in is finished. Raises Stop if it won't be."""
        try:
            status, reply = self._form(self.token_url, **self.app, device_code=waiting.device_code, grant_type=DEVICE_GRANT)
        except Stop:
            return False  # a dropped connection; there is time to try again
        problem = reply.get("error")
        if problem == "authorization_pending":
            return False
        if problem == "slow_down":
            waiting.interval += 5
            return False
        if problem in ("access_denied", "authorization_declined"):
            raise Stop("the request was turned down")
        if problem == "expired_token":
            raise Stop("the code ran out")
        _check(status)
        self._finish(reply)
        return True

    def _finish(self, reply: dict[str, Any]) -> None:
        """Keep what a finished sign-in returned."""
        if not reply.get("refresh_token"):
            raise Stop("odd reply")
        self.account = {"provider": self.key, "refresh_token": reply["refresh_token"]}
        self.access = reply.get("access_token", "")
        save_account(self.account)

    def refresh(self) -> None:
        """Get a new access token. Raises Stop if the account has been disconnected."""
        status, reply = self._form(
            self.token_url, **self.app, refresh_token=self.account["refresh_token"], grant_type="refresh_token"
        )
        if reply.get("error") in ("invalid_grant", "interaction_required"):
            raise Stop("sign in again")
        _check(status)
        self.access = reply.get("access_token", "")
        newer = reply.get("refresh_token")
        if newer and newer != self.account["refresh_token"]:  # Microsoft replaces it each time
            self.account["refresh_token"] = newer
            save_account(self.account)

    def new_id(self, name: str) -> str:
        """An ID for a file about to be made, so a dropped connection can't make it twice."""
        raise NotImplementedError

    def read(self, file_id: str) -> bytes | None:
        """What a file holds now, or None if it has gone."""
        raise NotImplementedError

    def create(self, file_id: str, name: str, data: bytes) -> bool:
        """Make a file. Returns False if the name is taken."""
        raise NotImplementedError

    def replace(self, file_id: str, data: bytes) -> None:
        """Replace what a file holds."""
        raise NotImplementedError

    def disconnect(self) -> None:
        """Forget the account on this deck."""
        ACCOUNT_FILE.unlink(missing_ok=True)


class GoogleDrive(Provider):
    """Google Drive, limited to files this app made."""

    key, name = "google", "Google Drive"
    scope = "https://www.googleapis.com/auth/drive.file"
    device_url = "https://oauth2.googleapis.com/device/code"
    token_url = "https://oauth2.googleapis.com/token"
    revoke_url = "https://oauth2.googleapis.com/revoke"
    api = "https://www.googleapis.com/drive/v3/files"
    upload = "https://www.googleapis.com/upload/drive/v3/files"

    def new_id(self, name: str) -> str:
        status, body = _call("GET", f"{self.api}/generateIds?count=1&space=drive&type=files", self.access)
        _check(status)
        try:
            return str(_json(body)["ids"][0])
        except (KeyError, IndexError) as error:
            raise Stop("odd reply") from error

    def _present(self, file_id: str) -> bool:
        """Whether a file or folder is there and not in the bin."""
        status, body = _call("GET", f"{self.api}/{file_id}?fields=trashed", self.access)
        _check(status, 404)
        return status != 404 and not _json(body).get("trashed")

    def read(self, file_id: str) -> bytes | None:
        if not self._present(file_id):
            return None
        status, body = _call("GET", f"{self.api}/{file_id}?alt=media", self.access)
        _check(status, 404)
        return None if status == 404 else body

    def _folder(self) -> str:
        """The journal's folder, made if need be."""
        folder = self.account.get("folder")
        if folder and self._present(folder):
            return folder
        folder = self.new_id(FOLDER_NAME)
        self.account["folder"] = folder
        save_account(self.account)
        details = {"id": folder, "name": FOLDER_NAME, "mimeType": "application/vnd.google-apps.folder"}
        status, _ = _call("POST", self.api, self.access, json.dumps(details).encode(), "application/json")
        _check(status)
        return folder

    def create(self, file_id: str, name: str, data: bytes) -> bool:
        details = json.dumps({"id": file_id, "name": name, "parents": [self._folder()]}).encode()
        edge = uuid.uuid4().hex.encode()
        body = (
            b"--" + edge + b"\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n" + details
            + b"\r\n--" + edge + b"\r\nContent-Type: text/plain; charset=UTF-8\r\n\r\n" + data
            + b"\r\n--" + edge + b"--\r\n"
        )
        kind = f"multipart/related; boundary={edge.decode()}"
        status, _ = _call("POST", f"{self.upload}?uploadType=multipart&fields=id", self.access, body, kind)
        _check(status)
        return True  # Drive allows two files with one name

    def replace(self, file_id: str, data: bytes) -> None:
        url = f"{self.upload}/{file_id}?uploadType=media&fields=id"
        status, _ = _call("PATCH", url, self.access, data, "text/plain; charset=UTF-8")
        _check(status)

    def disconnect(self) -> None:
        super().disconnect()
        try:  # best effort; it can also be removed in the Google account
            self._form(self.revoke_url, token=self.account.get("refresh_token", ""))
        except Stop:
            pass


class OneDrive(Provider):
    """A personal OneDrive, limited to this app's folder."""

    key, name = "onedrive", "OneDrive"
    scope = "offline_access Files.ReadWrite.AppFolder"
    # "consumers" means personal accounts only: many workplaces block this kind of sign-in
    device_url = "https://login.microsoftonline.com/consumers/oauth2/v2.0/devicecode"
    token_url = "https://login.microsoftonline.com/consumers/oauth2/v2.0/token"
    api = "https://graph.microsoft.com/v1.0/me/drive/special/approot"

    def _url(self, name: str) -> str:
        return f"{self.api}:/{urllib.parse.quote(name)}"

    def new_id(self, name: str) -> str:
        return name  # names are unique within a folder

    def read(self, file_id: str) -> bytes | None:
        status, body = _call("GET", self._url(file_id), self.access)
        _check(status, 404)
        if status == 404:
            return None
        link = _json(body).get("@microsoft.graph.downloadUrl")
        if not link:
            raise Stop("odd reply")
        status, body = _call("GET", link)  # signed already, and refuses a token
        _check(status, 404)
        return None if status == 404 else body

    def create(self, file_id: str, name: str, data: bytes) -> bool:
        url = f"{self._url(file_id)}:/content?@microsoft.graph.conflictBehavior=fail"
        status, _ = _call("PUT", url, self.access, data, "text/plain")
        _check(status, 409)
        return status != 409

    def replace(self, file_id: str, data: bytes) -> None:
        status, _ = _call("PUT", f"{self._url(file_id)}:/content", self.access, data, "text/plain")
        _check(status)


class TwentyThreeZero(Provider):
    """The Twenty Three Zero app. Only signing in is here: deck_sync.py does the sending.

    Its token can add to the writer's journal and nothing else. It can be used as well as
    Google Drive or OneDrive, and needs no app ID.
    """

    key, name = "ttz", "Twenty Three Zero"
    api = deck_sync.URL.partition("/daily/")[0] + "/devices"
    device_url, token_url = f"{api}/code", f"{api}/token"

    def __init__(self) -> None:
        super().__init__({"client_id": "e-ink-journal"})

    def _finish(self, reply: dict[str, Any]) -> None:
        if not reply.get("access_token"):
            raise Stop("odd reply")
        deck_sync.save_token(reply["access_token"])

    def check(self) -> bool:
        """Ask the app whether this deck is still connected. Raises Stop if it can't say."""
        status, _ = _call("GET", f"{self.api}/me", deck_sync.read_token() or "")
        deck_sync.refused = status == 401
        _check(status, 401)
        return status != 401

    def disconnect(self) -> bool:
        """Forget the token here. Returns whether the app has cancelled it too."""
        token = deck_sync.read_token()
        deck_sync.TOKEN_FILE.unlink(missing_ok=True)
        deck_sync.refused = False
        try:
            status, _ = _call("DELETE", f"{self.api}/me", token or "")
        except Stop:
            return False
        return status in (204, 401)  # 401: cancelled already


PROVIDERS: dict[str, type[Provider]] = {p.key: p for p in (GoogleDrive, OneDrive)}


def load_app(key: str) -> dict[str, str] | None:
    """This provider's app ID (and Google's "secret"), or None if the deck hasn't got one."""
    for path in APP_FILES:
        try:
            app = json.loads(path.read_text(encoding="utf-8")).get(key)
        except (OSError, ValueError, AttributeError):
            continue
        if app and app.get("client_id"):
            return {name: app[name] for name in ("client_id", "client_secret") if app.get(name)}
    return None


def save_account(account: dict[str, Any]) -> None:
    """Save the sign-in where only the deck's own user can read it."""
    ACCOUNT_FILE.parent.mkdir(parents=True, exist_ok=True)
    before = os.umask(0o077)
    try:
        write_safely(ACCOUNT_FILE, json.dumps(account))
    finally:
        os.umask(before)


def connected() -> Provider | None:
    """The provider this deck is signed in to, if any."""
    try:
        account = json.loads(ACCOUNT_FILE.read_text(encoding="utf-8"))
        app = load_app(account["provider"])
        return PROVIDERS[account["provider"]](app, account) if app and account["refresh_token"] else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


class CloudCopy:
    """Tracks which days have been copied, and copies the rest."""

    def __init__(self, outbox: Outbox, provider: Provider) -> None:
        self.outbox = outbox
        self.provider = provider
        self.path = outbox.storage / ".cloud" / f"{provider.key}.json"
        try:
            self.records: dict[str, dict[str, Any]] = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.records = {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_safely(self.path, json.dumps(self.records))

    def pending(self) -> bool:
        """Whether any day has words that haven't been copied. Doesn't use the network."""
        for day in self.outbox.days():
            data = (self.outbox.storage / f"{day}.txt").read_bytes().rstrip()
            if data.strip() and self.records.get(day, {}).get("done") != _digest(data):
                return True
        return False

    def send(self, days: list[str] | None = None) -> tuple[int, str]:
        """Copy several days (default: all). Returns how many were copied and a problem, or ""."""
        count = 0
        try:
            for day in self.outbox.days() if days is None else days:
                data = (self.outbox.storage / f"{day}.txt").read_bytes().rstrip()
                if not data.strip() or self.records.get(day, {}).get("done") == _digest(data):
                    continue
                if not self.provider.access:
                    self.provider.refresh()
                self._send_day(day, data)
                count += 1
        except Stop as error:
            return count, str(error)
        except OSError:
            return count, "card error"
        return count, ""

    def _send_day(self, day: str, data: bytes) -> None:
        """Copy one day, without overwriting anything the deck didn't write."""
        new = _digest(data)
        record = self.records.get(day)
        if record:
            there = self.provider.read(record["id"])
            if there is not None and _digest(there) in (*record["ours"], new):
                # Noted first: if the reply is lost, the new text is still known to be ours
                record["ours"] = [_digest(there), new]
                self._save()
                self.provider.replace(record["id"], data)
                record["done"] = new
                self._save()
                return
        first = record["number"] + 1 if record else 1
        for number in range(first, first + 50):
            name = f"{day}.txt" if number == 1 else f"{day} ({number}).txt"
            file_id = self.provider.new_id(name)
            self.records[day] = {"id": file_id, "number": number, "ours": [new]}
            self._save()
            if self.provider.create(file_id, name, data):
                self.records[day]["done"] = new
                self._save()
                return
        raise Stop("too many copies")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
