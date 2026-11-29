#!/bin/sh
# Build a KoboRoot.tgz that installs the complete calibre-web chapter-mark
# add-on: launcher, page tracker, NickelMenu config, SQLite CLI and init script.
set -eu

repo=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
device="$repo/device/kobo"
output="${KOBO_PACKAGE_OUTPUT:-$device/KoboRoot.tgz}"
stage=$(mktemp -d "${TMPDIR:-/tmp}/calibre-web-kobo.XXXXXX")
trap 'rm -rf "$stage"' EXIT INT TERM

install -d "$stage/etc/init.d"
install -d "$stage/mnt/onboard/.adds/nm"
install -d "$stage/mnt/onboard/.adds/calibre-web-chapters"

install -m 0755 "$device/add_chapter.sh" \
    "$stage/mnt/onboard/.adds/calibre-web-chapters/add_chapter.sh"
install -m 0755 "$device/track_page.sh" \
    "$stage/mnt/onboard/.adds/calibre-web-chapters/track_page.sh"
install -m 0755 "$device/sqlite3-armv7" \
    "$stage/mnt/onboard/.adds/calibre-web-chapters/sqlite3-armv7"
install -m 0644 "$device/nickelmenu-config" \
    "$stage/mnt/onboard/.adds/nm/calibre-web-chapters"
install -m 0755 "$device/init.d-calibre-web-chapters" \
    "$stage/etc/init.d/calibre-web-chapters"
# Kobo's rcS calls on-animator.sh on every boot. The wrapper starts the
# tracker and then shows the stock boot animation until Nickel takes over.
install -m 0755 "$device/on-animator.sh" \
    "$stage/etc/init.d/on-animator.sh"

# Kobo extracts KoboRoot.tgz into /. Never archive the staging directory with
# mktemp's 0700 mode: that would chmod / to 0700 and can break system services.
find "$stage" -type d -exec chmod 0755 {} +

# Kobo extracts KoboRoot.tgz into /. A deterministic archive makes rebuilds
# easy to compare.
tar --sort=name --owner=0 --group=0 --numeric-owner \
    --mtime='UTC 1970-01-01' -czf "$output" -C "$stage" .

printf 'Wrote %s\n' "$output" >&2
