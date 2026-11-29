#!/bin/sh
# Kobo boot-animation hook.
#
# Kobo's rcS runs /etc/init.d/on-animator.sh on every boot and Nickel kills it
# once startup finishes. This wrapper starts the chapter page tracker before
# showing the stock boot animation. It replaces the stock script, so it also
# starts KFMon and fmon when those common hooks are installed.

INIT_SCRIPT=${KOBO_ON_ANIMATOR_INIT:-/etc/init.d/calibre-web-chapters}
if [ -x "$INIT_SCRIPT" ]; then
    "$INIT_SCRIPT" start >/dev/null 2>&1 || true
fi

KFMON_BIN=${KOBO_ON_ANIMATOR_KFMON:-/usr/local/kfmon/bin/kfmon}
if [ -x "$KFMON_BIN" ] && ! pkill -0 kfmon 2>/dev/null; then
    LIBC_FATAL_STDERR_=1 "$KFMON_BIN" >/dev/null 2>&1 &
fi
FMON_SCRIPT=${KOBO_ON_ANIMATOR_FMON:-/mnt/onboard/.adds/fmon/fmon.sh}
if [ -x "$FMON_SCRIPT" ] && ! pkill -0 fmon 2>/dev/null; then
    "$FMON_SCRIPT" >/dev/null 2>&1 &
fi

PICKEL=${KOBO_ON_ANIMATOR_PICKEL:-/usr/local/Kobo/pickel}
KOBO_CONFIG=${KOBO_ON_ANIMATOR_CONFIG:-/bin/kobo_config.sh}
IMAGE_DIR=${KOBO_ON_ANIMATOR_IMAGES:-/etc/images}
USEC=${KOBO_ON_ANIMATOR_USEC:-250000}
IDLE_SLEEP=${KOBO_ON_ANIMATOR_IDLE_SLEEP:-0}
PRODUCT=$(/bin/sh "$KOBO_CONFIG" 2>/dev/null || true)
PREFIX=
[ "$PRODUCT" != "trilogy" ] && PREFIX="$PRODUCT-"

# Stock Kobo boot animation. This loop runs until Nickel kills this script.
i=0
while [ -x "$PICKEL" ]; do
    i=$(((i + 1) % 11))
    image="$IMAGE_DIR/${PREFIX}on-${i}.raw.gz"
    if [ -s "$image" ]; then
        zcat "$image" | "$PICKEL" showpic 1 >/dev/null 2>&1 || true
    fi
    if command -v usleep >/dev/null 2>&1; then
        usleep "$USEC" 2>/dev/null || true
    else
        sleep "$IDLE_SLEEP" 2>/dev/null || true
    fi
done
