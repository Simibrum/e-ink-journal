# E-ink journal

A distraction-free writing deck: a Raspberry Pi, a USB keyboard and an e-ink screen. It boots
straight into today's page, saves as you type, and when you finish it copies
your words to Google Drive, OneDrive or [Twenty Three Zero](https://twenty-three-zero.com).

It is for drafting forwards. You see the last 12 lines, and there are no arrow keys.

| Key | Does |
|---|---|
| Backspace | deletes a letter |
| Ctrl+W | deletes a word |
| Ctrl+D | saves and sends, then you can carry on |
| F1 or Ctrl+O | opens the settings: Wi-Fi, Google Drive, OneDrive, Twenty Three Zero and turning off |

## Hardware

- Raspberry Pi. It runs on an original Model B, where the screen, not the Pi, sets the speed: about
  0.6 seconds an update. That model gives its USB ports little power, so use a plain keyboard.
- Waveshare 4.2inch e-Paper Module **V2**, black and white, 400×300.
- Any wired USB keyboard.

| Screen | Pi pin |
|---|---|
| VCC | 1 (3.3 V) |
| GND | 25 |
| DIN | 19 |
| CLK | 23 |
| CS | 24 |
| DC | 22 |
| RST | 11 |
| BUSY | 18 |

## Setting up a new card

Start with Raspberry Pi OS Lite (Bookworm), with SSH and Wi-Fi set up. Then, on the Pi:

```bash
sudo raspi-config nonint do_spi 0
sudo apt update
sudo apt install -y git python3-venv python3-dev swig fonts-dejavu-core \
    libjpeg-dev zlib1g-dev libfreetype6-dev

git clone --depth 1 https://github.com/waveshareteam/e-Paper ~/e-Paper
python3 -m venv ~/e-Paper/.venv
~/e-Paper/.venv/bin/pip install pillow spidev gpiozero lgpio RPi.GPIO

git clone https://github.com/Simibrum/e-ink-journal ~/e_ink_journal
cp -r ~/e-Paper/RaspberryPi_JetsonNano/python/lib/waveshare_epd ~/e_ink_journal/
```

Check the screen works with Waveshare's own test:

```bash
cd ~/e-Paper
.venv/bin/python RaspberryPi_JetsonNano/python/examples/epd_4in2_V2_test.py
```

Then have the Pi log in to its own console and start the journal there. SSH logins aren't affected:

```bash
sudo raspi-config nonint do_boot_behaviour B2
cat >> ~/.profile <<'END'

# Start the e-ink journal on the Pi's own console only
if [ "$(tty)" = "/dev/tty1" ]; then
    ~/e-Paper/.venv/bin/python ~/e_ink_journal/e_ink_journal.py 2>> ~/journal.log
fi
END
sudo reboot
```

Automatic login means anyone holding the deck can read what is on it.

## Wi-Fi

Press F1, then 1, and choose a network. The deck stores a scrambled form of the password that only works for
that network (a WPA3-only network needs the password itself). Networks that ask for a username, as many
workplaces do, aren't supported.

## Copying to Google Drive or OneDrive

Press F1 and choose one. Scan the code on the screen with a phone, sign in, and type the short code the deck
shows. After that, Ctrl+D copies each day's writing to its own text file.

- **It is one way.** Nothing is ever deleted. If you edit a file in the cloud and then write more that day,
  your edit is left alone and the deck starts a second file, such as `2026-12-31 (2).txt`.
- **The deck can only see files it made,** not the rest of your account.
- **The first copy includes every entry on the deck.**
- **OneDrive is for personal accounts only,** not work or school ones.
- **The sign-in is kept on the SD card,** so anyone with the card could copy it. If you lose the deck, remove
  its access in your Google or Microsoft account. After a long gap (six months for Google, 90 days for
  OneDrive) you may need to connect again.

A small cloud at the top right shows where things stand: dots mean there are words waiting to go, an arrow
means they are being sent, and a solid cloud with a tick means everything has arrived. An exclamation mark means
something went wrong, and the top line says what. The tick means the cloud has your words; a folder synced to your
computer may take a little longer to show them. There is no icon if the deck isn't set up to send anywhere.

### App IDs

Each provider needs to know which app is asking, so the settings say "Not available on this deck yet" until
the deck has an app ID. They are left out of this repository. Put them in `/etc/e_ink_journal/apps.json`, or
`~/.config/e_ink_journal/apps.json`:

```json
{
  "google": {"client_id": "...", "client_secret": "..."},
  "onedrive": {"client_id": "..."}
}
```

- **Google:** in the Google Cloud console, enable the Drive API, set up the consent screen with only the
  `drive.file` scope, and create an OAuth client of type "TVs and Limited Input devices". While the app's status
  is "Testing", sign-ins last only 7 days.
- **OneDrive:** in Microsoft Entra, register an app for personal Microsoft accounts only, allow public client
  flows, and add the delegated permission `Files.ReadWrite.AppFolder`. The app's name becomes the folder's name.

## Sending to Twenty Three Zero

Press F1, then 4. Scan the code on the screen with a phone, sign in, and type the short code the deck shows.
It works alongside Google Drive or OneDrive. The deck can only add to your journal, never read it. The same
settings page checks whether the deck is still connected, and disconnects it. If you lose the deck, revoke it in
the app under Profile → Connected apps.

Without a screen, make a token there under Phone shortcuts, and put it on the Pi without it showing or
staying in the shell's history:

```bash
mkdir -p ~/.config/e_ink_journal
read -rsp "Token: " T; (umask 077; echo "$T" > ~/.config/e_ink_journal/token); unset T; echo
```

Without a token, the journal just saves to the card. Entries are plain text, one file a day, in
`~/750words_entries`.

- Words go when you press Ctrl+D. Anything unsent goes later, and is never sent twice.
- Sent words are locked on the deck, so change them in the app.
- The Pi has no clock battery. Until it gets the time over Wi-Fi, the date shows as a guess ("29 December?"),
  and new words move to the right day once it is known.

The deck's keyboard only works the journal, so use SSH for anything else. To close the journal, run
`pkill -TERM -f e_ink_journal.py`; `sudo systemctl restart getty@tty1` opens it again. With it closed, `python3 deck_sync.py status` shows what is unsent, `python3 deck_sync.py`
sends it, and `python3 deck_sync.py skip` marks everything so far as already sent.

## Sleep and battery life

After five minutes without typing, the deck dozes. The page stays on the screen, marked "asleep, press a
key", while the panel and the Wi-Fi turn off. Any key that types or moves something wakes it, and that
key is kept. Shift, Ctrl, Alt and Caps Lock on their own don't wake it. The page takes about 3 seconds to
redraw, but you can carry on typing.

This is not a full suspend: no Pi that suits this deck can suspend and then wake from a USB keyboard. On a
Model B, the chip that runs the USB ports is one of the biggest drains, and the keyboard needs it.

- **A USB Wi-Fi adapter stays on.** Only built-in Wi-Fi, as on a Zero W or Zero 2 W, is turned off.
- **SSH can't reach a dozing deck with built-in Wi-Fi.** Press a key first. It won't turn the Wi-Fi off while an SSH session is open.
- **If a power bank cuts out while it dozes,** too little is being drawn. Your words are already saved. Put
  `JOURNAL_KEEP_WIFI=1` before the Python command in `~/.profile` to leave the Wi-Fi on.
- **For a long break,** press F1, then 4, to turn it off. It needs its power reconnected to start again.

## Updating

```bash
ssh <pi> e_ink_journal/update.sh
```

Wake the deck first if it is asleep. This saves and stops the journal, fetches the latest version and starts it again.

## Tests

No Pi or screen needed:

```bash
pip install pillow pytest
pytest
```

## When something goes wrong

- **Nothing on the screen:** look in `~/journal.log`.
- **"GPIO busy" or "already running":** another copy is using the screen, probably on the Pi's own console.
- **Keyboard ignored:** check `lsusb`. Keys only reach the journal on the Pi's own console, not over SSH.
- **Slow updates:** set `JOURNAL_TIMING=1` when starting it to log how long drawing and the screen take.
