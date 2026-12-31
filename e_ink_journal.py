"""E-ink journal: type into a dated text file and see it on a Waveshare 4.2" V2 screen.

Keys come from the terminal the script runs in, so it works over SSH and from a
USB keyboard on the Pi's own console.

Keys: Backspace, Ctrl+W (delete word), Ctrl+D (save, send and quit), F1 or Ctrl+O (settings).

Words are sent when you quit: to Twenty Three Zero (deck_sync.py), and to Google Drive or
OneDrive (cloud.py). Text that has been
sent to Twenty Three Zero is locked here, so change it in the app instead.

After five minutes without typing the deck dozes: screen and Wi-Fi off. Any key that types
or moves something wakes it, and that key is kept.
"""
from __future__ import annotations

import codecs
import datetime
import logging
import os
import re
import select
import signal
import subprocess
import sys
import termios
import threading
import time
import tty
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

import cloud
import deck_sync
import settings

FONT_DIR = "/usr/share/fonts/truetype/dejavu"
MARGIN = 10
HEADER_HEIGHT = 30
LINE_HEIGHT = 22
WORD_GOAL = 750
SAVE_EVERY = 5.0  # seconds between autosaves while typing
IDLE_CLEAN = 2.0  # a pause this long is a good moment for a full refresh
PARTIALS_SOFT = 30  # after this many partial refreshes, clean at the next pause
PARTIALS_HARD = 150  # after this many, clean even mid-sentence
IDLE_SLEEP = 300.0  # doze (panel and Wi-Fi off) after this long without typing
ASLEEP_TICK = 60.0  # how often to look round while dozing; keys are still noticed at once
WIFI_CHECK = 5.0  # how often to look for a leftover Wi-Fi block
WIFI_BACK = 60.0  # after waking, how long Ctrl+D keeps trying while the Wi-Fi reconnects
IDLE_NEW_DAY = 3 * 3600.0  # typing again after this long, on a later date, starts that day's entry
RETRY_EVERY = 30.0  # seconds between tries at sending earlier days

SETTINGS_KEYS = re.compile(r"\x0f|\x1bOP|\x1b\[11~|\x1b\[\[A")  # Ctrl+O, and F1 as different terminals send it
_ESCAPES = re.compile(r"\x1b(?:\[\[.|\[[0-9;?]*[ -/]*[@-~]|O.|.)?")


def load_font(name: str, size: int) -> Any:
    """Load a DejaVu font, or Pillow's built-in one if it isn't installed."""
    try:
        return ImageFont.truetype(os.path.join(FONT_DIR, name), size)
    except OSError:
        logging.warning("%s not found; using Pillow's default font", name)
        return ImageFont.load_default(size)


class Wifi:
    """Turns the Wi-Fi off while the deck dozes, and on again when it wakes."""

    switches = Path("/sys/class/rfkill")

    def __init__(self, allowed: bool, console: bool = False) -> None:
        self.allowed = allowed  # only on the deck's own console; over SSH it would cut us off
        self.console = console
        self.next_check = 0.0
        self.off = False
        self.back_by = 0.0  # until then, being offline may just mean it is still reconnecting

    @staticmethod
    def in_use() -> bool:
        """Whether someone is connected over SSH. Assumes so if it can't tell."""
        try:
            found = subprocess.run(
                ["ss", "-Htn", "state", "established", "sport = :22"],
                capture_output=True, text=True, timeout=10, check=True,
            )
        except (OSError, subprocess.SubprocessError):
            return True
        return bool(found.stdout.strip())

    @staticmethod
    def _rfkill(action: str) -> bool:
        """Block or unblock the Wi-Fi. Returns whether it worked."""
        try:
            subprocess.run(["sudo", "-n", "rfkill", action, "wifi"], capture_output=True, timeout=10, check=True)
        except (OSError, subprocess.SubprocessError):
            logging.warning("Couldn't %s the Wi-Fi", action)
            return False
        return True

    def turn_off(self) -> None:
        """Turn it off, unless it is needed."""
        if self.allowed and not self.off and not self._on_usb() and not self.in_use():
            self.off = True  # first, so a half-finished attempt is still undone on waking
            if not self._rfkill("block"):
                self.allowed = False  # don't keep trying, or fill the log
                self.turn_on()

    def turn_on(self) -> None:
        """Turn it back on, if we turned it off."""
        if self.off and self._rfkill("unblock"):
            self.off = False
            self.back_by = time.monotonic() + WIFI_BACK

    def _on_usb(self) -> bool:
        """Whether a Wi-Fi adapter is a USB one. Those are left on: little is saved, and they may not come back."""
        return any("/usb" in str(switch.resolve()) and self._is_wifi(switch) for switch in self.switches.glob("*"))

    @staticmethod
    def _is_wifi(switch: Path) -> bool:
        try:
            return (switch / "type").read_text().strip() == "wlan"
        except OSError:
            return False  # unplugged as we looked

    def _blocked(self) -> bool:
        """Whether any Wi-Fi adapter is switched off in software."""
        for switch in self.switches.glob("*"):
            try:
                if self._is_wifi(switch) and (switch / "soft").read_text().strip() == "1":
                    return True
            except OSError:
                pass  # unplugged as we looked
        return False

    def recover(self) -> None:
        """Undo a block we didn't ask for. Call this often; it only looks every few seconds.

        If the power is cut while dozing, the Pi remembers the block and brings it back when the
        adapter appears. A USB adapter can appear long after the journal starts, so checking
        once at startup isn't enough.
        """
        if self.console and not self.off and time.monotonic() >= self.next_check:
            self.next_check = time.monotonic() + WIFI_CHECK
            if self._blocked() and not self._rfkill("unblock"):
                self.next_check += 60  # don't fill the log


def on_console() -> bool:
    """Whether the keys come from the Pi's own keyboard."""
    try:
        return re.fullmatch(r"/dev/tty\d+", os.ttyname(sys.stdin.fileno())) is not None
    except (OSError, ValueError):
        return False


def apply_keys(text: str, keys: str, locked: int = 0) -> tuple[str, bool]:
    """Apply typed characters to the text. Returns the new text and whether to quit.

    The first ``locked`` characters can't be deleted.
    """
    for char in _ESCAPES.sub("", keys):  # drop arrow and function keys
        if char == "\x04":  # Ctrl+D
            return text, True
        if char in "\x7f\x08":
            text = text[: max(locked, len(text) - 1)]
        elif char == "\x17":  # Ctrl+W
            text = text[:locked] + re.sub(r"\S*\s*\Z", "", text[locked:])
        elif char in "\r\n":
            text += "\n"
        elif char == "\t":
            text += "    "
        elif char.isprintable():
            text += char
    return text, False


# replaces textwrap, which drops the space you have just typed
def wrap(paragraph: str, columns: int) -> list[str]:
    """Wrap at spaces, letting the space that ends a full line hang off the edge."""
    lines = [""]
    for word, spaces in re.findall(r"(\S*)(\s*)", paragraph):
        if word and lines[-1] and len(lines[-1]) + len(word) > columns:
            lines.append("")
        while len(word) > columns:
            lines[-1], word = word[:columns], word[columns:]
            lines.append("")
        lines[-1] += word + spaces
    return [line[:columns] for line in lines]


def last_lines(text: str, columns: int, rows: int) -> list[str]:
    """Wrap the text and return the last ``rows`` lines, so the cursor stays visible."""
    lines: list[str] = []
    for paragraph in reversed(text.split("\n")):
        lines = wrap(paragraph, columns) + lines
        if len(lines) >= rows:
            break
    return lines[-rows:]


class EInkJournal:
    """A one-file-a-day journal shown on an e-ink screen."""

    def __init__(self, epd: Any = None, storage_dir: str | None = None) -> None:
        # storage first, so a screen fault can never stop the writing being saved
        logging.info("Setting storage")
        self.storage_dir = storage_dir or os.path.expanduser("~/750words_entries")
        os.makedirs(self.storage_dir, exist_ok=True)
        self.outbox = deck_sync.Outbox(Path(self.storage_dir))
        self.status = ""  # shown beside the date
        self.clock_set = deck_sync.clock_is_set()  # until then, today's date is a guess
        self.open_day(self.today())  # fixed here, so midnight can't split an entry

        logging.info("Loading fonts")
        self.font_title = load_font("DejaVuSans-Bold.ttf", 16)  # smaller, to fit more text
        self.font_body = load_font("DejaVuSansMono.ttf", 18)  # fixed width, so wrapping is exact

        logging.info("Initialising E-Paper Screen")
        if epd is None:
            # epd4in2b_V2 is a different driver, for the red/black/white screen
            from waveshare_epd import epd4in2_V2

            epd = epd4in2_V2.EPD()
        self.epd = epd
        # no init() or Clear() here. run() starts with a full refresh, which does both jobs
        self.width: int = self.epd.width
        self.height: int = self.epd.height
        self.columns = int((self.width - 2 * MARGIN) // self.font_body.getlength("M"))
        self.rows = (self.height - HEADER_HEIGHT) // LINE_HEIGHT

        self._drawn: dict[tuple[str, bool], Image.Image] = {}  # lines already drawn, for reuse

        # state shared with the screen thread
        self.last_key = time.monotonic()
        self.partials = 0
        self.asleep = False
        self.page: Image.Image | None = None  # a settings page, shown in place of the writing
        self.dozing = False  # only while drawing the last page before a doze
        # JOURNAL_KEEP_WIFI=1 leaves it on, for a power bank that cuts out when little is drawn
        console = on_console()
        self.wifi = Wifi(console and not os.environ.get("JOURNAL_KEEP_WIFI"), console)
        self._changed = threading.Event()
        self._stop = threading.Event()
        self._sending = threading.Lock()

    @staticmethod
    def today() -> str:
        """Today's date, by the Pi's clock."""
        return datetime.date.today().isoformat()

    def open_day(self, day: str) -> None:
        """Load a day's entry and work out how much of it is locked."""
        self.day = day
        self.filename = os.path.join(self.storage_dir, f"{day}.txt")
        self.saved = self.load_current_entry()
        self.existed = os.path.exists(self.filename)
        sent = self.outbox.locked(day)
        text = self.saved
        if sent and not text.endswith("\n"):
            text += "\n\n"  # new words become a new paragraph in the app
        self.opened = len(text)
        # While the date is a guess, lock everything: new words may turn out to belong elsewhere
        self.locked = min(sent, len(text)) if self.clock_set else len(text)
        self.text = text

    def check_date(self) -> None:
        """Once the clock is right, move this session's words to the right day if need be."""
        if self.clock_set or not deck_sync.clock_is_set():
            return
        with self._sending:  # nothing may be sent while words are between days
            self._settle_date()
        self._changed.set()

    def _settle_date(self) -> None:
        """Do the work of ``check_date``."""
        today = self.today()
        if today == self.day:
            self.locked = min(self.outbox.locked(self.day), len(self.text))
        else:
            typed, original = self.text[self.opened:], self.saved_at_open()
            old_file, existed = Path(self.filename), self.existed
            self.clock_set = True
            self.open_day(today)
            if typed.strip():
                gap = "\n\n" if self.text and not self.text.endswith("\n") else ""
                self.text += gap + typed
                self.save_entry(self.text)  # safe in the new day before it leaves the old one
            if existed:
                deck_sync.write_safely(old_file, original)
            else:
                old_file.unlink(missing_ok=True)
        self.clock_set = True

    def saved_at_open(self) -> str:
        """The entry as it was when this session opened it."""
        return self.text[: self.opened]

    def load_current_entry(self) -> str:
        """Load the entry if it exists."""
        if os.path.exists(self.filename):
            with open(self.filename, encoding="utf-8") as f:
                return f.read()
        return ""

    def save_entry(self, text: str) -> None:
        """Save the entry. Written to one side then swapped in, so a power cut can't truncate it."""
        deck_sync.write_safely(Path(self.filename), text)
        self.saved = text

    # drawing text is slow on an early Pi, and while typing only one line changes
    def _line_image(self, line: str, title: bool = False) -> Image.Image:
        """Return a drawn line of text, reusing it if it was drawn recently."""
        key = (line, title)
        if key not in self._drawn:
            if len(self._drawn) > 200:
                self._drawn.clear()
            font = self.font_title if title else self.font_body
            size = (int(font.getlength(line)) + 2, 20 if title else LINE_HEIGHT)
            self._drawn[key] = Image.new("1", size, 1)
            ImageDraw.Draw(self._drawn[key]).text((0, 0), line, font=font, fill=0)
        return self._drawn[key]

    # split out of display_text so it can be tested without a screen
    def render(self, text: str) -> Image.Image:
        """Draw the header and the end of the text."""
        image = Image.new("1", (self.width, self.height), 1)  # 1-bit, white
        draw = ImageDraw.Draw(image)
        status = "asleep, press a key" if self.dozing else self.status
        title = datetime.date.fromisoformat(self.day).strftime("%d %b" if status else "%d %B")
        title += "" if self.clock_set else "?"  # the entry's date, marked while it is a guess
        title += f" - {status}" if status else ""
        words = f"{len(text.split())}/{WORD_GOAL}"
        image.paste(self._line_image(title, title=True), (MARGIN, 4))
        count = self._line_image(words, title=True)
        image.paste(count, (self.width - MARGIN - count.width, 4))
        draw.line((MARGIN, 25, self.width - MARGIN, 25), fill=0)

        for row, line in enumerate(last_lines(text + "_", self.columns, self.rows)):
            image.paste(self._line_image(line), (MARGIN, HEADER_HEIGHT + row * LINE_HEIGHT))
        return image

    def display_text(self, text: str, full: bool = False) -> None:
        """Show the text, with a quick partial refresh unless ``full`` is set.

        Uses Pillow's own packed bytes. The driver's getbuffer() loops over
        all 120,000 pixels in Python, which is slow on an early Pi.
        """
        started = time.monotonic()
        page = self.page
        buffer = (self.render(text) if page is None else page).tobytes()
        drawn = time.monotonic()
        if full or self.asleep:
            self.epd.init()  # wakes the panel and undoes the partial-refresh settings
            self.epd.display(buffer)
            self.partials = 0
            self.asleep = False
        else:
            self.epd.display_Partial(buffer)
            self.partials += 1
        # run with JOURNAL_TIMING=1 to see where the time goes
        if os.environ.get("JOURNAL_TIMING"):
            shown = time.monotonic()
            logging.warning("drawing %d ms, screen %d ms", (drawn - started) * 1000, (shown - drawn) * 1000)

    def _doze(self) -> None:
        """Leave a clean page on the screen, then turn off the panel and the Wi-Fi."""
        self.dozing = True
        try:
            self.display_text(self.text, full=True)
            self.epd.sleep()
        finally:  # even if the screen fails, or it would try again twice a second
            self.dozing = False
            self.asleep = True
            self._rest_wifi()

    def _rest_wifi(self) -> None:
        """Turn the Wi-Fi off, once it has done its job of setting the clock."""
        if self.clock_set:
            self.wifi.turn_off()

    def _screen_loop(self) -> None:
        """Keep the screen up to date. Runs in its own thread, so slow refreshes never lose keys."""
        while not self._stop.is_set():
            changed = self._changed.wait(ASLEEP_TICK if self.asleep else 0.5)
            self._changed.clear()
            if self._stop.is_set():
                break
            idle = time.monotonic() - self.last_key
            try:
                if changed:
                    if idle < IDLE_SLEEP:  # a key, not a message from another thread
                        self.wifi.turn_on()  # first, as it takes a while to reconnect
                    self.display_text(self.text, full=self.partials >= PARTIALS_HARD)
                elif self.partials >= PARTIALS_SOFT and idle > IDLE_CLEAN:
                    self.display_text(self.text, full=True)
                elif not self.asleep and idle > IDLE_SLEEP:
                    self._doze()
                elif self.asleep:
                    self._rest_wifi()  # it may have been needed earlier
            except Exception:  # keep saving words even if the screen fails
                logging.exception("Screen update failed; your words are still being saved")

    def _catch_up(self) -> None:
        """Send earlier days that never went. Runs in its own thread and keeps trying."""
        token = deck_sync.read_token()
        while (token or cloud.connected()) and not self._stop.is_set():
            if self.clock_set and not self.wifi.off:
                with self._sending:
                    days = [day for day in self.outbox.days() if day != self.day]
                    words, problem = self.outbox.send(token, days) if token else (0, "")
                    _, cloud_problem = self._copy(days)
                if words:
                    self.status = f"sent {words} earlier"
                    self._changed.set()
                if "offline" not in (problem, cloud_problem):
                    return
            self._stop.wait(RETRY_EVERY)

    def _copy(self, days: list[str] | None = None) -> tuple[str, str]:
        """Copy days to Google Drive or OneDrive. Returns its name, or "" if none, and any problem."""
        provider = cloud.connected()
        if provider is None:
            return "", ""
        try:
            return provider.name, cloud.CloudCopy(self.outbox, provider).send(days)[1]
        except Exception:  # never let this stop the deck finishing properly
            logging.exception("Copying to %s failed", provider.name)
            return provider.name, "see the log"

    def _send_now(self) -> str:
        """Send everything unsent. Returns a few words on how it went."""
        token = deck_sync.read_token()
        if not token and cloud.connected() is None:
            return "saved"
        if not self.clock_set:
            return "saved, will send later"
        with self._sending:
            words, problem = self.outbox.send(token) if token else (0, "")
            copied_to, cloud_problem = self._copy()
            while "offline" in (problem, cloud_problem) and time.monotonic() < self.wifi.back_by:
                time.sleep(2)  # Ctrl+D soon after waking: give the Wi-Fi time to reconnect
                if token:
                    more, problem = self.outbox.send(token)
                    words += more
                copied_to, cloud_problem = self._copy()
        if problem or cloud_problem:
            return f"not sent: {problem or cloud_problem}"
        if copied_to and not token:
            return f"saved to {copied_to}"
        return f"sent {words} words" if words else "all sent"

    def _show(self, full: bool = False) -> None:
        """Update the screen, carrying on if it fails."""
        try:
            self.display_text(self.text, full=full)
        except Exception:
            logging.exception("Screen update failed")

    def _read(self, fd: int, timeout: float) -> str | None:
        """Wait for keys and return them, "" if none came, or None if the keyboard has gone."""
        if not select.select([fd], [], [], timeout)[0]:
            return ""
        data = os.read(fd, 1024)
        self.last_key = time.monotonic()
        return self._decoder.decode(data) if data else None

    def _open_settings(self, fd: int) -> None:
        """Show the settings until they are closed, then go back to the writing."""
        def show(image: Image.Image, clean: bool) -> None:
            self.page = image
            if clean:
                self.partials = PARTIALS_HARD  # makes the next refresh a full one
            self.last_key = time.monotonic()  # stay awake while waiting for a phone
            self._changed.set()

        def read(timeout: float) -> str:
            keys = self._read(fd, timeout)
            if keys is None:
                raise settings.Close
            self.last_key = time.monotonic()
            return keys

        try:
            settings.Settings(show, read, self.font_title, self.font_body).run()
        except Exception:
            logging.exception("The settings failed")
        finally:
            self.page = None
            self.partials = PARTIALS_HARD  # a full refresh, so no password lingers on the screen
            self._changed.set()

    # shows words as they are typed, instead of after Ctrl+D
    def run(self) -> None:
        """Read keys until Ctrl+D or Ctrl+C, saving as we go."""
        fd = sys.stdin.fileno()
        if not self.outbox.days():
            self.status = "F1 for settings"  # a new deck; goes once they start typing
        self.display_text(self.text, full=True)
        print("750 Words Journal. Type away; Ctrl+D saves, sends and quits.")

        for name in (signal.SIGTERM, signal.SIGHUP):  # shutdown, or SSH dropping
            signal.signal(name, signal.default_int_handler)
        screen = threading.Thread(target=self._screen_loop, daemon=True)
        screen.start()
        threading.Thread(target=self._catch_up, daemon=True).start()
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="ignore")
        original = termios.tcgetattr(fd)
        last_save = time.monotonic()
        done = False
        try:
            tty.setcbreak(fd)
            mode = termios.tcgetattr(fd)
            mode[0] &= ~termios.IXON  # stop Ctrl+S freezing the terminal
            termios.tcsetattr(fd, termios.TCSANOW, mode)
            while not done:
                self.check_date()
                self.wifi.recover()
                if select.select([fd], [], [], ASLEEP_TICK if self.asleep else 0.5)[0]:
                    data = os.read(fd, 1024)
                    if not data:
                        break
                    idle = time.monotonic() - self.last_key
                    if self.clock_set and idle > IDLE_NEW_DAY and self.today() != self.day:
                        if self.text != self.saved:
                            self.save_entry(self.text)
                        self.open_day(self.today())
                    self.last_key = time.monotonic()
                    keys = self._decoder.decode(data)
                    opening = SETTINGS_KEYS.search(keys)
                    self.text, done = apply_keys(self.text, keys[: opening.start()] if opening else keys, self.locked)
                    if self.status == "F1 for settings" and self.text:
                        self.status = ""
                    self._changed.set()
                    if opening and not done:
                        if self.text != self.saved:
                            self.save_entry(self.text)
                        self._open_settings(fd)
                if self.text != self.saved and time.monotonic() - last_save > SAVE_EVERY:
                    self.save_entry(self.text)
                    last_save = time.monotonic()
        except (KeyboardInterrupt, OSError):
            pass
        finally:
            if self.text != self.saved:
                self.save_entry(self.text)
            self._stop.set()
            self._changed.set()  # so a dozing screen thread notices
            screen.join(timeout=15)
            self.wifi.turn_on()
            try:
                termios.tcsetattr(fd, termios.TCSADRAIN, original)
            except termios.error:
                pass  # the terminal has gone, for example when SSH drops
            if done:  # only on Ctrl+D, so shutting down is never held up by the network
                self.status = "sending..."
                self._show()
                self.status = self._send_now()
                print(self.status.capitalize())
            if done or not self.asleep:
                self._show(full=True)
                self.epd.sleep()  # Put display to sleep to preserve it


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    only_copy = deck_sync.only_one(deck_sync.STORAGE_DIR)  # two copies would fight over the screen
    if only_copy is None:
        sys.exit("The journal is already running, perhaps on the deck's own console.")
    EInkJournal().run()
