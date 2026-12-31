#!/bin/sh
# Once per booth: makes "shut down" really cut the power.
# A Raspberry Pi 5 that is shut down keeps its main power rails on and draws about 1.4 W, enough to
# empty a power bank in about a day (seen on a booth, 2026-12-31). With POWER_OFF_ON_HALT=1 in the
# bootloader's settings that drops to about 0.1 W or less. The setting lives in a chip on the board
# (the bootloader EEPROM), not on the SD card, so an update can't just install a file: it's written
# with Raspberry Pi's own tool (rpi-eeprom-config), the one behind "rpi-eeprom-config --edit".
#
# Careful, because a booth given away can't be repaired from afar:
#  - Runs at start-up, before the app (snapbox-low-power-off.service), never while the booth is in use.
#  - Keeps every other setting, and the same bootloader version if the board's own is on the SD card.
#    Never installs an older one.
#  - The tool can write the chip two ways. From Linux at once: a power cut halfway can then leave a
#    Pi that doesn't start (it has no rescue file on the SD card; tried 2026-12-31). Or by leaving
#    files on the SD card, with which the Pi writes the chip itself while it starts; they stay until
#    that has worked, so after a power cut it simply starts over. This always uses the second way.
#  - It then restarts the booth straight away. Left waiting, "shut down" could write the chip and
#    start the booth again, in its bag.
#  - It can't keep going round (6 tries, 2 restarts at most), and whatever goes wrong here, it says
#    so in the log and the app starts as usual.
# When it's done (or can't be done) it leaves /var/lib/snapbox/low-power-off.done, which says why,
# and never runs again. To try again: delete the low-power-off.* files there, and restart.
# Installed as /usr/local/sbin/snapbox-low-power-off by system/install.sh. Log:
# journalctl -u snapbox-low-power-off
set -u
STATE=/var/lib/snapbox
DONE=$STATE/low-power-off.done
TRIES=$STATE/low-power-off.tries        # times the tool was run: a power cut can spoil a few
MAX_TRIES=6
RESTARTS=$STATE/low-power-off.restarts  # times the booth was restarted for it
MAX_RESTARTS=2
DT=/sys/firmware/devicetree/base

log() { echo "snapbox-low-power-off: $*"; }

# keep FILE TEXT: written whole or not at all, and on the card before anything else happens.
keep() {
    mkdir -p "$STATE" && echo "$2" > "$1.new" && sync && mv -f "$1.new" "$1" && sync
}

finish() {
    log "$*"
    keep "$DONE" "$*"
    exit 0
}

# Something isn't right this time; look again at the next start.
later() {
    log "$*"
    exit 0
}

[ -e "$DONE" ] && exit 0
grep -qa bcm2712 "$DT/compatible" 2>/dev/null || finish "Not a Raspberry Pi 5; nothing to do."
for tool in rpi-eeprom-config rpi-eeprom-update strings od; do
    command -v "$tool" >/dev/null || later "$tool isn't installed; nothing changed."
done

T=$(mktemp -d) || later "No room for temporary files; nothing changed."
trap 'rm -rf "$T"' EXIT

# The settings the board started with. Anything that doesn't look like settings (an error message,
# half a file) must never be written back.
rpi-eeprom-config 2>"$T/err" | tr -d '\000\r' > "$T/now"
if ! grep -qE '^[A-Za-z0-9_]+=' "$T/now" \
        || grep -qvE '^[[:space:]]*($|#|\[[^]]*\]|[A-Za-z0-9_]+=)' "$T/now"; then
    later "Couldn't read the bootloader's settings; nothing changed. $(head -c 200 "$T/err")"
fi

# In effect? The last line that counts wins; one for some other board ([...]) only counts against.
on=$(awk 'BEGIN { all = 1; v = 0 }
          /^\[/ { all = ($0 ~ /^\[all\]/) }
          /^POWER_OFF_ON_HALT=/ { split($0, a, "="); if (all) v = (a[2] + 0 == 1); else if (a[2] + 0 != 1) v = 0 }
          END { print v }' "$T/now")
[ "$on" = 1 ] && finish "Shutting down cuts the power (POWER_OFF_ON_HALT=1)."
grep -qE '^SIGNED_BOOT=0*[1-9]' "$T/now" && finish "The bootloader is locked (signed boot); left alone."
grep -qE '^FREEZE_VERSION=0*1' "$T/now" && finish "The bootloader is frozen (FREEZE_VERSION); left alone."

count() { n=$(cat "$1" 2>/dev/null); case "$n" in ''|*[!0-9]*) n=0 ;; esac; echo "$n"; }
tries=$(count "$TRIES")
restarts=$(count "$RESTARTS")

# A bootloader update already waiting for a restart?
boot=$(rpi-eeprom-update -b 2>/dev/null)
# (pieeprom.upd alone is only a leftover: the Pi renames recovery.bin once it has used it.)
if [ -n "$boot" ] && [ -e "$boot/recovery.bin" ] && [ -e "$boot/pieeprom.upd" ]; then
    [ "$tries" -gt 0 ] || later "Another bootloader update is waiting for a restart; nothing changed."
    log "The last try wasn't picked up; removing its files."
    rpi-eeprom-update -r >/dev/null 2>&1
fi
if [ "$tries" -ge "$MAX_TRIES" ] || [ "$restarts" -ge "$MAX_RESTARTS" ]; then
    finish "Gave up ($tries tries, $restarts restarts); a booth that is shut down still draws power."
fi

# Which bootloader to write the settings with: the version the board has now, so nothing else about
# it changes; if that isn't on the SD card, the one Raspberry Pi installs by default, if it's newer.
stamp() { strings "$1" | sed -n 's/.*BUILD_TIMESTAMP=\([0-9][0-9]*\).*/\1/p' | head -n 1; }
have=
if [ -r "$DT/chosen/bootloader/build-timestamp" ]; then
    hex=$(od -v -An -t x1 "$DT/chosen/bootloader/build-timestamp" | tr -d ' \n')
    have=$(printf '%d' "0x$hex" 2>/dev/null)
fi
[ -n "$have" ] && [ "$have" -gt 0 ] || later "Couldn't tell which bootloader the board has; nothing changed."
default=$(rpi-eeprom-update -l 2>"$T/err")
[ -f "$default" ] || later "Can't use the bootloader files on the SD card; nothing changed. $(head -c 200 "$T/err")"
size=$(stat -L -c %s "$default")
image=
for f in "$default" "$(dirname "$default")"/pieeprom-*.bin "$(dirname "$default")"/../latest/pieeprom-*.bin; do
    [ -f "$f" ] && [ "$(stat -L -c %s "$f")" = "$size" ] && [ "$(stamp "$f")" = "$have" ] || continue
    image=$f
    break
done
if [ -z "$image" ]; then
    new=$(stamp "$default")
    [ -n "$new" ] && [ "$new" -gt "$have" ] \
        || finish "The board's bootloader ($have) is newer than the SD card's ($new); left alone."
    image=$default
fi

{ grep -v '^POWER_OFF_ON_HALT=' "$T/now"; printf '\n[all]\nPOWER_OFF_ON_HALT=1\n'; } > "$T/boot.conf"
[ "$(wc -c < "$T/boot.conf")" -le 4000 ] || finish "The bootloader's settings are too long to add to; left alone."

keep "$TRIES" $((tries + 1)) || later "Can't write to the SD card; nothing changed."
log "Turning on POWER_OFF_ON_HALT (try $((tries + 1))), bootloader $image"
# Never from Linux (see above); the tool's name for that changed in 2025-2026.
if ! RPI_EEPROM_USE_FLASHROM=0 RPI_EEPROM_IMMEDIATE_UPDATE=0 \
        rpi-eeprom-config --apply "$T/boot.conf" "$image" </dev/null >"$T/out" 2>&1; then
    tail -n 15 "$T/out"
    later "That didn't work; looking again at the next start."
fi
sync
if [ -n "$boot" ] && [ -e "$boot/recovery.bin" ] && [ -e "$boot/pieeprom.upd" ] \
        && keep "$RESTARTS" $((restarts + 1)); then
    log "Restarting the booth to finish."
    systemctl --no-block reboot
else
    log "The next start checks it."
fi
exit 0
