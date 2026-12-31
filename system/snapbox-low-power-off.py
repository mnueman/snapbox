#!/usr/bin/env python3
"""Once per booth: makes "shut down" really cut the power.

A Raspberry Pi 5 that is shut down keeps its main power rails on and draws about 1.4 W, enough to
empty a power bank in about a day (seen on a booth, 2026-12-31). With POWER_OFF_ON_HALT=1 in the
bootloader's settings that drops to about 0.1 W or less. The setting isn't on the SD card but in a
chip on the board (the bootloader EEPROM), next to the code the Pi starts with. A booth given away
can't be repaired from afar, so the one thing that matters here: it must always start again.

The chip holds the start-up code first and, last, the settings, alone in a 4 KB block that can be
erased and written by itself. This reads the chip, changes that one block and leaves every other
byte alone. Not used, on purpose:
  - "rpi-eeprom-config --apply" with flashrom writes a whole new image, with no rescue file on the
    SD card if the power goes.
  - The same with recovery.bin (the Pi writes the chip while it starts) fails on some Pi 5 boards
    with the files of autumn 2026: github.com/raspberrypi/rpi-eeprom/issues/933.

Nothing is written unless all of this is true:
  - it's a Pi 5, its settings can be read, and they aren't signed or frozen;
  - the power is steady (no low voltage since it was switched on);
  - no other bootloader update is waiting, and the chip isn't in A/B use;
  - flashrom knows the chip, two readings of it are the same, and they hold exactly the bootloader
    and the settings the Pi started with;
  - the new contents, made by Raspberry Pi's own tool, differ from the old in that one block only.
Then the block is written, the whole chip is read again and compared, and if it isn't right it's
written again, or put back as it was. A copy of the chip from before is kept in BACKUP. If the power
goes in the instant the block is being written (one erase, one write: well under a second), the
start-up code is still whole, and the next start sees the damaged block and writes it again.

Runs at start-up, before the app (snapbox-low-power-off.service), so nobody is using the booth.
Whatever goes wrong, it says so in the log and the app starts as usual. When it's done, or can't
be done, it leaves DONE, which says why, and never runs again. To try again: delete DONE and TRIES
and restart. Installed as /usr/local/sbin/snapbox-low-power-off by system/install.sh. Log:
journalctl -u snapbox-low-power-off
"""
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

STATE = Path("/var/lib/snapbox")
DONE = STATE / "low-power-off.done"
TRIES = STATE / "low-power-off.tries"
BACKUP = STATE / "bootloader-before.bin"
MAX_TRIES = 6
DT = Path("/sys/firmware/devicetree/base")
CHIP = "linux_spi:dev=/dev/spidev10.0,spispeed=16000"  # as in Raspberry Pi's rpi-eeprom-update
SETTING = "POWER_OFF_ON_HALT"
IMAGE = 2 * 1024 * 1024  # what a Pi 5's bootloader takes up; the chip can be bigger
BLOCK = 4096
FILE, PAD = 0x55aaf11f, 0x55aafeef  # kinds of section, see Raspberry Pi's rpi-eeprom-config


class Stop(Exception):
    """Nothing (more) to do now. final: not at the next start either."""

    def __init__(self, why, final=False):
        super().__init__(why)
        self.final = final


def log(msg):
    print(msg, flush=True)


def keep(path, data):
    """Written whole or not at all, and on the SD card before anything else happens."""
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".new")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    os.sync()


def run(*args, timeout=60):
    return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, errors="replace", timeout=timeout)


# ---- the settings, as text ----

def tidy(text):
    return "\n".join(line.rstrip() for line in text.replace("\0", "").splitlines()).strip()


def looks_right(text):
    """Anything that isn't plainly settings (an error message, half a file) must not be used."""
    lines = [line for line in tidy(text).split("\n") if line]
    return (any(re.match(r"\w+=", line) for line in lines)
            and all(re.match(r"#|\[[^\]]*\]$|\w+=", line) for line in lines))


def is_on(text):
    on, everywhere = False, True  # the last line wins; one under [some other board] only counts against
    for line in tidy(text).split("\n"):
        if line.startswith("["):
            everywhere = line == "[all]"
        elif line.startswith(SETTING + "="):
            one = line.split("=", 1)[1].strip() == "1"
            on = one if everywhere else on and one
    return on


def turned_on(text):
    lines = [line for line in tidy(text).split("\n") if not line.startswith(SETTING + "=")]
    return "\n".join(lines) + f"\n\n[all]\n{SETTING}=1\n"


# ---- the chip ----

def sections(image):
    """[(where, kind, name, contents)] up to the blank end; None if it isn't a sound image."""
    found, at = [], 0
    while at + 8 <= len(image):
        kind, length = struct.unpack_from(">LL", image, at)
        if kind in (0, 0xffffffff):
            break
        if (kind & 0xfffff00f) != 0x55aaf00f or at + 8 + length > len(image):
            return None
        name = image[at + 8:at + 20].rstrip(b"\0").decode("latin-1") if kind == FILE else ""
        found.append((at, kind, name, image[at + 24:at + 8 + length] if kind == FILE else b""))
        at = (at + 8 + length + 7) & ~7
    return found


def settings_block(image):
    """(where the settings' own block starts, the settings). Stops if they aren't alone in it."""
    parts = sections(image)
    if not parts:
        raise Stop("The chip's contents aren't a single bootloader this knows (perhaps A/B); "
                   "left alone.", final=True)
    mine = [p for p in parts if p[2] == "bootconf.txt"]
    if len(mine) != 1 or (any(p[2] == "bootsys" for p in parts)
                          and image[-2 * BLOCK:].strip(b"\xff")):
        raise Stop("The chip holds two bootloaders (A/B); left alone.", final=True)
    at, _, _, text = mine[0]
    others = [p for p in parts if p[1] != PAD and p[0] >= at and p is not mine[0]]
    if at % BLOCK or len(text) + 24 > BLOCK or others:
        raise Stop("The settings aren't alone in their block; left alone.", final=True)
    return at, text.decode("latin-1")


def read_chip(folder, name):
    out = Path(folder) / name
    ran = run("flashrom", "-p", CHIP, "-r", str(out), timeout=120)
    if ran.returncode != 0 or not out.exists():
        raise Stop(f"Couldn't read the chip: {ran.stdout.strip()[-300:]}")
    return out.read_bytes()


def write_block(folder, at, contents):
    """Writes one 4 KB block; flashrom is told of nothing else. No timeout: never cut it short."""
    full, layout = Path(folder) / "write.bin", Path(folder) / "layout"
    full.write_bytes(contents)
    layout.write_text(f"{at:08x}:{at + BLOCK - 1:08x} settings\n")
    ran = run("flashrom", "-p", CHIP, "-l", str(layout), "-i", "settings", "--noverify-all",
              "-w", str(full), timeout=None)
    log(f"flashrom: {(ran.stdout.strip().splitlines() or ['(said nothing)'])[-1]}")


def put(folder, at, contents, times):
    """Writes the block until the whole chip reads as `contents`. Returns the last reading."""
    for _ in range(times):
        write_block(folder, at, contents)
        for _ in range(3):
            try:
                now = read_chip(folder, "after.bin")
                break
            except (Stop, OSError, subprocess.SubprocessError) as e:
                log(f"Couldn't check: {e}")
        else:  # never write again without knowing what is there
            raise Stop("Written, but the chip can't be read now; the next start looks again.")
        if now == contents:
            break
    return now


# ---- the checks, in order ----

def started_with():
    """(the settings the Pi started with, the build time of its bootloader)"""
    ran = subprocess.run(["rpi-eeprom-config"], capture_output=True, text=True, errors="replace",
                         timeout=60)
    if ran.returncode != 0 or not looks_right(ran.stdout):
        raise Stop("Couldn't read the bootloader's settings; nothing changed. "
                   + (ran.stderr or ran.stdout).strip()[:200])
    try:
        built = int.from_bytes((DT / "chosen/bootloader/build-timestamp").read_bytes(), "big")
    except OSError as e:
        raise Stop(f"Couldn't tell which bootloader the Pi has; nothing changed. ({e})")
    return tidy(ran.stdout), built


def check_power():
    ran = run("vcgencmd", "get_throttled")
    m = re.search(r"throttled=0x([0-9a-fA-F]+)", ran.stdout)
    if not m:
        raise Stop("Couldn't tell if the power is steady; nothing changed.")
    if int(m.group(1), 16) & 0x10001:  # low voltage now, or since it was switched on
        raise Stop("The power isn't steady (low voltage); nothing changed.")


def find_chip():
    """(its name, its size)"""
    probe = run("flashrom", "-p", CHIP)
    m = re.search(r'Found (.*) flash chip "(.*?)" \((\d+) kB', probe.stdout)
    if probe.returncode != 0 or not m:
        raise Stop(f"flashrom can't use the chip: {probe.stdout.strip()[-300:]}")
    if "unknown" in m.group(0).lower() or int(m.group(3)) * 1024 < IMAGE:
        raise Stop(f"flashrom doesn't know this chip ({m.group(0)}); left alone.", final=True)
    return f"{m.group(1)} {m.group(2)}", int(m.group(3)) * 1024


def read_twice(folder, size):
    chip = read_chip(folder, "once.bin")
    if chip != read_chip(folder, "again.bin"):
        raise Stop("Two readings of the chip differ; nothing changed.")
    if len(chip) != size:
        raise Stop("The reading has the wrong size; nothing changed.")
    return chip


def make_target(folder, before):
    """(where the settings' block is, the settings in it, the chip's contents with the setting on).
    Raspberry Pi's own tool makes them; then this checks that it changed that one block only."""
    old = before[:IMAGE]
    at, on_chip = settings_block(old)
    wanted = turned_on(on_chip)
    (Path(folder) / "old.img").write_bytes(old)
    (Path(folder) / "new.conf").write_text(wanted)
    made = run("rpi-eeprom-config", "--config", f"{folder}/new.conf", "--out", f"{folder}/new.img",
               f"{folder}/old.img")
    if made.returncode != 0:
        raise Stop(f"Couldn't make the new settings: {made.stdout.strip()[-300:]}")
    new = (Path(folder) / "new.img").read_bytes()
    if (len(new) != IMAGE or new[:at] != old[:at] or new[at + BLOCK:] != old[at + BLOCK:]
            or settings_block(new) != (at, wanted) or not is_on(wanted) or not looks_right(wanted)):
        raise Stop("The new contents aren't right; nothing changed.", final=True)
    return at, on_chip, new + before[IMAGE:]


def write_setting(folder, at, before, target, name):
    log(f"Writing {SETTING}=1: 4 KB at {at:#x} of {name}, nothing else.")
    # From here to the end nothing may stop it halfway, not even a shutdown (flashrom inherits this).
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, signal.SIG_IGN)
    now = put(folder, at, target, times=3)
    if now == target:
        log("Written, and the whole chip checked. Shutting down cuts the power from the next start "
            "at the latest.")
        return
    if now == before:
        raise Stop("The chip didn't take it (write-protected?); it is as it was.", final=True)
    log("That didn't come out right; putting the old settings back.")
    now = put(folder, at, before, times=5)
    raise Stop("The old settings are back; a booth that is shut down still draws power."
               if now == before else
               f"THE CHIP IS NOT AS IT WAS. A copy from before is in {BACKUP}.", final=True)


def repair():
    """A write was begun at an earlier start. If the power went in the middle of it, finish it."""
    before = BACKUP.read_bytes()
    name, size = find_chip()
    with tempfile.TemporaryDirectory() as folder:
        now = read_twice(folder, size)
        if now == before or len(before) != size:
            return
        at, _, target = make_target(folder, before)
        if now == target:
            raise Stop("The setting is on the chip; it counts from the next start.")
        if now[:at] != before[:at] or now[at + BLOCK:] != before[at + BLOCK:]:
            return  # another bootloader since then: not this script's doing
        log("The last write was cut off; finishing it.")
        write_setting(folder, at, before, target, name)
    raise Stop("Repaired.")


def change(settings, built):
    name, size = find_chip()
    with tempfile.TemporaryDirectory() as folder:
        before = read_twice(folder, size)
        at, on_chip, target = make_target(folder, before)
        if f"BUILD_TIMESTAMP={built}".encode() not in before[:IMAGE]:
            raise Stop("The chip's bootloader isn't the one the Pi started with; nothing changed.")
        if tidy(on_chip) != settings:
            raise Stop("The chip's settings aren't the ones the Pi started with; nothing changed.")
        keep(BACKUP, before)
        write_setting(folder, at, before, target, name)


def main():
    if DONE.exists():
        return
    try:
        if b"bcm2712" not in (DT / "compatible").read_bytes():
            raise Stop("Not a Raspberry Pi 5; nothing to do.", final=True)
        for tool in ("rpi-eeprom-config", "flashrom", "vcgencmd"):
            if not shutil.which(tool):
                raise Stop(f"{tool} isn't installed; nothing changed.")
        try:
            settings, built = started_with()
            unreadable = None
        except Stop as e:
            settings, built, unreadable = "", 0, e
        if is_on(settings):
            raise Stop(f"Shutting down cuts the power ({SETTING}=1).", final=True)
        if re.search(r"^(SIGNED_BOOT|FREEZE_VERSION)=0*[1-9]", settings, re.M):
            raise Stop("The bootloader is locked or frozen; left alone.", final=True)
        for boot in ("/boot/firmware", "/boot"):
            if os.path.exists(f"{boot}/recovery.bin") and os.path.exists(f"{boot}/pieeprom.upd"):
                raise Stop("Another bootloader update is waiting for a restart; nothing changed.")
        if os.path.exists("/run/rpi-eeprom-update-pending"):
            raise Stop("The bootloader was just updated; nothing changed.")
        if unreadable and not BACKUP.exists():
            raise unreadable
        check_power()
        try:
            tries = int(TRIES.read_text())
        except (OSError, ValueError):
            tries = 0
        if tries >= MAX_TRIES:
            raise Stop(f"Gave up after {tries} tries; a booth that is shut down still draws power.",
                       final=True)
        keep(TRIES, str(tries + 1).encode())
        if BACKUP.exists():
            repair()
        if unreadable:
            raise unreadable
        change(settings, built)
    except Stop as e:
        log(str(e))
        if e.final:
            keep(DONE, f"{e}\n".encode())


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # never a reason for the booth not to start
        log(f"Stopped: {type(e).__name__}: {e}")
    sys.exit(0)
