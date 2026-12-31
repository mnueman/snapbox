#!/bin/sh
# Installs the photobooth start-on-boot service, its guard timer and the shutdown permission.
# Run with sudo.
#
#   sudo sh install.sh            install (the updater runs this after switching versions)
#   sudo sh install.sh --check    change nothing: is every file this version installs in place,
#                                 whole and the same as in this folder? (the updater asks this
#                                 before it accepts an update, and goes back if not)
#
# DESTDIR: a folder to install into instead of the real system; only the tests set it
# (system/test_updater.py).
set -e
cd "$(dirname "$0")"
D="${DESTDIR:-}"
MODE=install
[ "${1:-}" = "--check" ] && MODE=check
BAD=0

# put MODE FILE DEST: the file goes in whole or not at all. It's written under another name,
# flushed to the card, then renamed over the old one, so a power cut leaves the old file or the
# new one, never an empty one. (The other name is one that sudo, polkit and systemd all ignore.)
# With --check it only compares.
put() {
    if [ "$MODE" = check ]; then
        if ! cmp -s "$2" "$3"; then
            echo "install.sh --check: $3 is missing or isn't this version's $2" >&2
            BAD=1
        fi
        return 0
    fi
    install -m "$1" "$2" "$3.new"
    sync "$3.new" 2>/dev/null || sync
    mv -f "$3.new" "$3"
}

if [ "$MODE" = install ]; then
    if [ -n "$D" ]; then
        mkdir -p "$D/etc/sudoers.d" "$D/etc/polkit-1/rules.d" "$D/etc/systemd/system" \
            "$D/usr/local/sbin" "$D/etc/NetworkManager/dispatcher.d" "$D/etc/modprobe.d"
    fi
    visudo -cf photobooth-shutdown.sudoers
fi
# First, the updater itself: a copy outside the app's folder, which an update rewrites. The update
# and the recovery after a power cut both run this copy, so they never run a half-written script.
put 0755 photobooth-update.py "$D/usr/local/sbin/snapbox-update"
put 0440 photobooth-shutdown.sudoers "$D/etc/sudoers.d/photobooth-shutdown"
# Lets the app scan for and join WiFi networks from the touchscreen menu.
put 0644 photobooth-wifi.rules "$D/etc/polkit-1/rules.d/50-photobooth-wifi.rules"
# Lets the app start the updater (and nothing else) from the touchscreen.
put 0644 photobooth-update.rules "$D/etc/polkit-1/rules.d/50-photobooth-update.rules"
for unit in photobooth.service photobooth-guard.service photobooth-guard.timer \
        photobooth-update.service photobooth-update-recover.service; do
    put 0644 "$unit" "$D/etc/systemd/system/$unit"
done
# Restarts the WiFi chip if it gets stuck (see snapbox-wifi-watchdog.sh).
put 0755 snapbox-wifi-watchdog.sh "$D/usr/local/sbin/snapbox-wifi-watchdog"
put 0644 snapbox-wifi-watchdog.service "$D/etc/systemd/system/snapbox-wifi-watchdog.service"
put 0644 snapbox-wifi-watchdog.timer "$D/etc/systemd/system/snapbox-wifi-watchdog.timer"
# Makes the booth's WiFi ignore routers' band steering (see snapbox-wifi-nosteer.sh).
put 0755 snapbox-wifi-nosteer.sh "$D/usr/local/sbin/snapbox-wifi-nosteer"
put 0644 snapbox-wifi-nosteer.service "$D/etc/systemd/system/snapbox-wifi-nosteer.service"
put 0755 snapbox-wifi-nosteer.dispatcher "$D/etc/NetworkManager/dispatcher.d/40-snapbox-wifi-nosteer"
# Once, at the next start: a booth that is shut down stops drawing power (see the script).
put 0755 snapbox-low-power-off.sh "$D/usr/local/sbin/snapbox-low-power-off"
put 0644 snapbox-low-power-off.service "$D/etc/systemd/system/snapbox-low-power-off.service"
# BOOTH tab > COMMAND LINE: lets the app hand the screen over to a text login (snapbox-console.sh).
put 0755 snapbox-console.sh "$D/usr/local/sbin/snapbox-console"
put 0644 snapbox-console.service "$D/etc/systemd/system/snapbox-console.service"
put 0644 photobooth-console.rules "$D/etc/polkit-1/rules.d/50-photobooth-console.rules"
# Booths with a printer (set up once with setup-printer.sh): keep the printer network's scripts
# up to date too. They take effect the next time the network starts; it isn't restarted here.
if [ -e "$D/etc/snapbox/printer-wifi" ]; then
    put 0755 snapbox-hotspot.sh "$D/usr/local/sbin/snapbox-hotspot"
    put 0755 snapbox-hotspot.dispatcher "$D/etc/NetworkManager/dispatcher.d/50-snapbox-hotspot"
    put 0644 photobooth-hotspot.service "$D/etc/systemd/system/photobooth-hotspot.service"
fi
if [ "$MODE" = check ]; then
    [ "$BAD" = 0 ] && echo "install.sh --check: every file is in place"
    exit "$BAD"
fi
# Everything above is on the card before anything is switched on or restarted below.
sync
# The WiFi chip must not change access point by itself. Routers that "steer" devices to 5 GHz did
# it anyway (the chip's own firmware roams, whatever wpa_supplicant is told): with the printer
# network on 2.4 GHz the chip then jams, every scan fails, and there's no internet until a restart
# (seen 2026-11-14 and 15). roamoff=1 turns the chip's own roaming off; a booth doesn't move.
# The driver is in the start-up image too, so that is rebuilt when the setting is new.
if [ "$(cat "$D/etc/modprobe.d/snapbox-wifi.conf" 2>/dev/null)" != "options brcmfmac roamoff=1" ]; then
    echo "options brcmfmac roamoff=1" > "$D/etc/modprobe.d/snapbox-wifi.conf"
    update-initramfs -u || true
fi
install -d "$D/etc/systemd/journald.conf.d"
put 0644 photobooth-journald.conf "$D/etc/systemd/journald.conf.d/50-photobooth.conf"
systemctl restart systemd-journald
# Start writing to disk now; otherwise logs stay in memory until the next boot.
journalctl --flush
systemctl daemon-reload
systemctl enable photobooth.service photobooth-guard.timer photobooth-update-recover.service
systemctl enable snapbox-wifi-watchdog.timer
# restart, not just start: a timer that's already running keeps its old intervals otherwise.
systemctl restart snapbox-wifi-watchdog.timer
systemctl enable snapbox-wifi-nosteer.service
systemctl enable snapbox-low-power-off.service
# Right away too (only reconnects WiFi if it isn't set yet).
[ -n "$D" ] || /usr/local/sbin/snapbox-wifi-nosteer up || true
# Automatic package-list updates write to the SD card at random times; not needed on a booth.
systemctl disable --now apt-daily.timer apt-daily-upgrade.timer || true
# Flush to the SD card now: if power is cut before this, the new files can end up empty.
sync
echo "Installed. It will start on next boot, or now with: sudo systemctl start photobooth.service photobooth-guard.timer"
