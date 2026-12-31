"""Join a Wi-Fi network from the deck itself, using NetworkManager.

The password is passed on standard input and hashed before it is stored, so it never
appears in a command line, a log or a file.
"""
from __future__ import annotations

import hashlib
import re
import subprocess
import uuid
from dataclasses import dataclass

FOLDER = "/etc/NetworkManager/system-connections"
JOIN_TIMEOUT = 60


class WifiError(Exception):
    """Something the person at the keyboard should know. Short enough for the screen."""


@dataclass(frozen=True)
class Network:
    """A network in range."""

    name: str
    signal: int
    security: str = ""  # as nmcli describes it, such as "WPA2" or "WPA1 WPA2"; empty if open
    hidden: bool = False

    @property
    def is_open(self) -> bool:
        """Whether it needs no password."""
        return self.security in ("", "--")


def _run(*command: str, stdin: str = "") -> str:
    """Run a command as root and return what it printed."""
    try:
        done = subprocess.run(
            ["sudo", "-n", *command], input=stdin, capture_output=True, text=True, timeout=JOIN_TIMEOUT + 15,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise WifiError("Wi-Fi isn't responding") from error
    if done.returncode:
        raise WifiError((done.stderr or done.stdout).strip() or "Wi-Fi isn't responding")
    return done.stdout


def _fields(line: str) -> list[str]:
    """Split a line of nmcli's terse output, which escapes colons and backslashes."""
    return [re.sub(r"\\(.)", r"\1", field) for field in re.findall(r"((?:\\.|[^:\\])*)(?::|$)", line)][:-1]


def current() -> str:
    """The name of the network in use, or ""."""
    try:
        lines = _run("nmcli", "-t", "-f", "ACTIVE,SSID", "device", "wifi", "list", "--rescan", "no").splitlines()
    except WifiError:
        return ""
    return next((f[1] for f in map(_fields, lines) if len(f) > 1 and f[0] == "yes"), "")


def scan() -> list[Network]:
    """Networks in range, strongest first, each listed once."""
    found: dict[str, Network] = {}
    output = _run("nmcli", "-t", "-f", "SIGNAL,SECURITY,SSID", "device", "wifi", "list", "--rescan", "yes")
    for fields in map(_fields, output.splitlines()):
        if len(fields) < 3 or not fields[2].strip():
            continue  # hidden
        network = Network(fields[2], int(fields[0] or 0), fields[1])
        if network.name not in found or network.signal > found[network.name].signal:
            found[network.name] = network
    return sorted(found.values(), key=lambda n: -n.signal)


def country() -> str:
    """The country whose Wi-Fi rules are in use, or "". A new Pi keeps Wi-Fi off until it is set."""
    try:
        return _run("raspi-config", "nonint", "get_wifi_country").strip()
    except WifiError:
        return ""


def set_country(code: str) -> None:
    """Set the country, from its two-letter code."""
    if not re.fullmatch(r"[A-Z]{2}", code):
        raise WifiError("Use two letters, such as GB")
    _run("raspi-config", "nonint", "do_wifi_country", code)


def profile(network: Network, password: str, identity: str) -> str:
    """The NetworkManager file for a network."""
    name = network.name.encode()
    lines = [
        "[connection]", f"id={_label(network)}", f"uuid={identity}", "type=wifi", "",
        "[wifi]", "mode=infrastructure",
        "ssid=" + "".join(f"{byte};" for byte in name),  # as numbers, so no character needs escaping
    ]
    if network.hidden:
        lines.append("hidden=true")
    if not network.is_open:
        if "802.1X" in network.security:
            raise WifiError("Work and college networks that need a username won't work")
        if not re.search(r"WPA", network.security):
            raise WifiError("That network's security is too old")
        if not (8 <= len(password) <= 63 and password.isascii() and password.isprintable()):
            raise WifiError("Passwords have 8 to 63 characters")
        lines += ["", "[wifi-security]"]
        if re.search(r"WPA1|WPA2", network.security):
            key = hashlib.pbkdf2_hmac("sha1", password.encode(), name, 4096, 32).hex()
            lines += ["key-mgmt=wpa-psk", f"psk={key}"]
        else:  # WPA3 alone needs the password itself
            escaped = re.sub(r"^ | $", r"\\s", password.replace("\\", "\\\\"))
            lines += ["key-mgmt=sae", f"psk={escaped}"]
    return "\n".join([*lines, "", "[ipv4]", "method=auto", "", "[ipv6]", "method=auto", ""])


def _label(network: Network) -> str:
    return "deck-" + hashlib.sha256(network.name.encode()).hexdigest()[:12]


def join(network: Network, password: str = "") -> None:
    """Join a network and remember it. If that fails, whatever worked before is left alone."""
    identity = str(uuid.uuid4())
    path = f"{FOLDER}/{_label(network)}-{identity[:8]}.nmconnection"
    text = profile(network, password, identity)
    try:
        _run("install", "-m", "600", "/dev/stdin", path, stdin=text)
        _run("nmcli", "connection", "load", path)
        _run("nmcli", "--wait", str(JOIN_TIMEOUT), "connection", "up", "uuid", identity)
    except WifiError as error:
        for undo in (("nmcli", "connection", "delete", "uuid", identity), ("rm", "-f", path)):
            try:
                _run(*undo)
            except WifiError:
                pass
        reason = str(error).lower()
        if "secrets were required" in reason or "802-1x" in reason or "supplicant" in reason:
            raise WifiError("Couldn't join. Check the password") from error
        raise WifiError("Couldn't join that network") from error
    _forget_older(network, identity)


def _forget_older(network: Network, keep: str) -> None:
    """Remove this network's earlier files, now that a newer one works."""
    try:
        for fields in map(_fields, _run("nmcli", "-t", "-f", "UUID,NAME", "connection", "show").splitlines()):
            if len(fields) > 1 and fields[1] == _label(network) and fields[0] != keep:
                _run("nmcli", "connection", "delete", "uuid", fields[0])
    except WifiError:
        pass  # untidy, but harmless
