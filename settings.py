"""The deck's settings pages: Wi-Fi, and where to copy the journal.

Opened from the journal with F1 or Ctrl+O. Everything is done with number keys, because
the screen is too slow for moving a highlight about.
"""
from __future__ import annotations

import time
from typing import Callable

from PIL import Image, ImageDraw

import cloud
import deck_sync
import wifi_setup
from deck_sync import Stop

IDLE_CLOSE = 180.0  # go back to the page after this long without a key
WIDTH, HEIGHT, MARGIN, LINE = 400, 300, 10, 22
COLUMNS = 34

# Drawn in advance, so the deck needs no QR library. Each number is a row of dots, in hexadecimal.
_QR = {
    "https://www.google.com/device": (
        "1fcf9f7f 104ce541 174c995d 1745e45d 1740d45d 1056c641 1fd5557f 00b4b00 12da22a0 132b69c9 "
        "342128e b3b6576 16eb19cb f042fa0 1bde308f 1d1fd94a a55f9a2 a9929e9 11f284a3 5aebd03 "
        "14d551f4 015bb17 1fcfed52 105c951c 174079f2 175e785d 1741db1d 10452f12 1fd005f2"
    ),
    "https://www.microsoft.com/link": (
        "1fcf467f 10538241 1743225d 1740945d 175f9f5d 104a7641 1fd5557f 0002f00 154d1812 19beb1c9 "
        "e767187 1915dd12 de86dcb 91261e9 5fd882b 93c2d0a 1fc81beb 2afb1cd 17ea7063 906d84a "
        "16d579f0 0146117 1fc5975b 10482d1b 175519f2 174f2114 17554ab9 10474b92 1fd8fb3b"
    ),
    "https://twenty-three-zero.com/deck": (
        "1fc8467f 10528e41 1747235d 1745855d 175f925d 10446341 1fd5557f f2b00 15451b12 132a049 "
        "dcd48c7 173fcf92 4c97dcb 17335149 168883b 1a880b0a 5f0194b d3a99cd 114a4da3 b12fc0a "
        "12de59f0 1f5117 1fc69b5b 104e3d1b 175519f1 17469217 175640b9 10405f22 1fda7f7b"
    ),
}


class Close(Exception):
    """Leave the settings and go back to the page."""


def qr_image(address: str, dot: int = 5) -> Image.Image | None:
    """The QR code for a sign-in page, or None if it isn't one we know."""
    rows = [int(row, 16) for row in _QR.get(address, "").split()]
    if not rows:
        return None
    size = len(rows)
    small = Image.new("1", (size, size), 1)
    for y, row in enumerate(rows):
        for x in range(size):
            if row >> (size - 1 - x) & 1:
                small.putpixel((x, y), 0)
    return small.resize((size * dot, size * dot), Image.Resampling.NEAREST)


class Settings:
    """Draws the pages and reads the choices.

    ``show`` puts an image on the screen, first clearing any ghost of the last one if its
    second argument is true. ``read`` waits up to a number of seconds for
    keys and returns them, or "". It raises Close if the keyboard has gone.
    """

    def __init__(self, show: Callable[[Image.Image, bool], None], read: Callable[[float], str], title_font, body_font,
                 turn_off: Callable[[], None]) -> None:
        self.show = show
        self.leaves_ghost = False  # whether the page showing now needs clearing properly
        self.read = read
        self.title_font = title_font
        self.body_font = body_font
        self.turn_off = turn_off

    def page(self, title: str, lines: list[str], picture: Image.Image | None = None) -> None:
        """Show a page. A picture goes at the bottom left, under the text."""
        image = Image.new("1", (WIDTH, HEIGHT), 1)
        draw = ImageDraw.Draw(image)
        draw.text((MARGIN, 4), title, font=self.title_font, fill=0)
        draw.line((MARGIN, 25, WIDTH - MARGIN, 25), fill=0)
        for row, line in enumerate(lines):
            draw.text((MARGIN, 30 + row * LINE), line[: COLUMNS + 1], font=self.body_font, fill=0)
        if picture:
            image.paste(picture, (MARGIN + 10, HEIGHT - picture.height - 12))
        self.show(image, self.leaves_ghost)
        self.leaves_ghost = picture is not None  # solid black shapes, such as a QR code, leave a faint copy

    def keys(self) -> str:
        """Wait for a key. Gives up, and closes the settings, if none comes."""
        until = time.monotonic() + IDLE_CLOSE
        while time.monotonic() < until:
            typed = self.read(min(1.0, IDLE_CLOSE))
            if "\x04" in typed:
                raise Close
            if typed:
                return typed
        raise Close

    def choose(self, title: str, lines: list[str], options: str) -> str:
        """Show a page and wait for one of the option keys. Returns "" for Esc."""
        self.page(title, lines)
        while True:
            typed = self.keys()
            if typed == "\x1b":
                return ""
            if typed[0].lower() in options:
                return typed[0].lower()

    def ask(self, title: str, lines: list[str], limit: int = 63) -> str | None:
        """Ask for some text. Returns None for Esc."""
        text = ""
        while True:
            shown = text + "_"
            wrapped = [shown[i:i + COLUMNS] for i in range(0, len(shown), COLUMNS)]
            self.page(title, [*lines, "", *wrapped, "", "Enter: done   Esc: back"])
            typed = self.keys()
            if typed == "\x1b":
                return None
            if typed.startswith("\x1b"):
                continue  # an arrow or function key
            for char in typed:
                if char in "\r\n":
                    return text
                if char in "\x7f\x08":
                    text = text[:-1]
                elif char.isprintable() and len(text) < limit:
                    text += char

    def tell(self, title: str, *lines: str) -> None:
        """Show a message and wait for any key."""
        self.page(title, [*lines, "", "Press any key"])
        self.keys()

    def run(self) -> None:
        """Show the first page until the person leaves."""
        try:
            while True:
                account = cloud.connected()
                using = account.key if account else ""
                state = {key: "connected" if key == using else "off" for key in cloud.PROVIDERS}
                state["ttz"] = ("reconnect" if deck_sync.refused else "connected") if deck_sync.read_token() else "off"
                self.page("Settings", ["Looking..."])
                choice = self.choose(
                    "Settings",
                    [
                        "1  Wi-Fi: " + (wifi_setup.current() or "not connected"), "",
                        "Copy my writing to:",
                        f"2  Google Drive: {state['google']}",
                        f"3  OneDrive: {state['onedrive']}",
                        f"4  Twenty Three Zero: {state['ttz']}", "",
                        "5  Turn off", "",
                        "Esc: back to writing",
                    ],
                    "12345",
                )
                if not choice:
                    return
                if choice == "1":
                    self.wifi()
                elif choice == "4":
                    self.twenty_three_zero()
                elif choice == "5":
                    self.page("Turn off", ["Turning off...", "", "Wait 30 seconds before you", "unplug it."])
                    self.turn_off()
                    return
                else:
                    self.account({"2": "google", "3": "onedrive"}[choice])
        except Close:
            pass

    # --- Wi-Fi ---

    def wifi(self) -> None:
        """Choose a network and join it."""
        try:
            if not wifi_setup.country():
                code = self.ask("Wi-Fi", ["Which country are you in?", "Two letters, such as GB"], limit=2)
                if code is None:
                    return
                wifi_setup.set_country(code.upper())
            self.page("Wi-Fi", ["Looking for networks..."])
            found = wifi_setup.scan()[:8]
            lines = [f"{i}  {network.name}" for i, network in enumerate(found, 1)] or ["No networks found"]
            choice = self.choose(
                "Wi-Fi", [*lines, "0  Another network", "", "Esc: back"], "0" + "12345678"[: len(found)]
            )
            if not choice:
                return
            if choice == "0":
                name = self.ask("Wi-Fi", ["Name of the network"], limit=32)
                if not name:
                    return
                # Hidden from the list, so its security is a guess
                known = next((n for n in wifi_setup.scan() if n.name == name), None)
                network = known or wifi_setup.Network(name, 0, "WPA2", hidden=True)
            else:
                network = found[int(choice) - 1]
            password = ""
            if not network.is_open:
                typed = self.ask("Wi-Fi", [f"Password for {network.name}"])
                if typed is None:
                    return
                password = typed
            self.page("Wi-Fi", [f"Joining {network.name}...", "", "This can take a minute."])
            wifi_setup.join(network, password)
            self.tell("Wi-Fi", f"Joined {network.name}")
        except wifi_setup.WifiError as error:
            self.tell("Wi-Fi", *_wrap(str(error)))

    # --- Google Drive, OneDrive and Twenty Three Zero ---

    def account(self, key: str) -> None:
        """Connect or disconnect an account."""
        now = cloud.connected()
        name = cloud.PROVIDERS[key].name
        if now and now.key == key:
            if self.choose(name, ["Connected.", "", "1  Disconnect", "", "Esc: back"], "1"):
                self.page(name, ["Disconnecting..."])
                now.disconnect()
                self.tell(name, "Disconnected. Your files are", "still in the cloud.")
            return
        app = cloud.load_app(key)
        if not app:
            self.tell(name, "Not available on this deck yet.")
            return
        if now and not self.choose(
            name, [f"This replaces {now.name}.", "Files already there will stay.", "", "1  Carry on", "", "Esc: back"], "1"
        ):
            return
        self.connect(cloud.PROVIDERS[key](app))

    def twenty_three_zero(self) -> None:
        """Connect or disconnect the Twenty Three Zero app, which works alongside the others."""
        provider = cloud.TwentyThreeZero()
        name = provider.name
        if deck_sync.read_token():
            self.page(name, ["Checking..."])
            try:
                working = provider.check()
                lines = ["Connected and working."] if working else ["The app has disconnected this", "deck."]
            except Stop as problem:
                working = True
                lines = ["Connected, but couldn't check", f"just now: {problem}."]
            options = ["1  Disconnect"] if working else ["1  Connect again"]
            if not self.choose(name, [*lines, "", *options, "", "Esc: back"], "1"):
                return
            if working:
                self.page(name, ["Disconnecting..."])
                if provider.disconnect():
                    self.tell(name, "Disconnected. Your writing is", "still in the app.")
                else:
                    self.tell(name, "Disconnected here. To finish,", "revoke the deck in the app, under", "Profile, Connected apps.")
                return
        self.connect(provider)

    def connect(self, provider: cloud.Provider) -> None:
        """Sign in to an account, and say how it went."""
        name = provider.name
        self.page(name, ["Connecting..."])
        try:
            if self.sign_in(provider):
                self.tell(name, "Connected.", "", "Your writing will be copied", "when you press Ctrl+D.")
        except Stop as problem:
            help_line = "Check the Wi-Fi and try again." if str(problem) == "offline" else "Please try again."
            self.tell(name, *_wrap(f"Not connected: {problem}."), "", help_line)

    def sign_in(self, provider: cloud.Provider) -> bool:
        """Show the code and wait for the phone. Returns False if they press Esc."""
        waiting = provider.start()
        address = waiting.address.removeprefix("https://").removeprefix("www.")
        picture = qr_image(waiting.address)
        self.page(
            f"{provider.name} (Esc: cancel)",
            [
                "On your phone, scan this or visit" if picture else "On your phone, visit",
                address, f"Code: {waiting.code}", "Then come back here.",
            ],
            picture,
        )
        next_poll = time.monotonic() + waiting.interval
        while time.monotonic() < waiting.expires:
            typed = self.read(1.0)
            if "\x04" in typed:
                raise Close
            if typed == "\x1b":
                return False
            if time.monotonic() >= next_poll:
                if provider.poll(waiting):
                    return True
                next_poll = time.monotonic() + waiting.interval
        raise Stop("the code ran out")


def _wrap(text: str) -> list[str]:
    """Break a message at spaces to fit the screen."""
    lines = [""]
    for word in text.split():
        if lines[-1] and len(lines[-1]) + 1 + len(word) > COLUMNS:
            lines.append("")
        lines[-1] = f"{lines[-1]} {word}".strip()
    return lines
