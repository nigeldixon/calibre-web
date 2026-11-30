#!/bin/sh
# Calibre-Web Kobo chapter-mark page tracker.
#
# Nickel only writes ChapterIDBookmarked when a book is closed. NickelDBus
# exposes rvPageChanged, which this script records so the launcher can work
# out the current chapter while the book is still open.
#
# Install to: /mnt/onboard/.adds/calibre-web-chapters/track_page.sh
# It is started at boot by /etc/init.d/calibre-web-chapters.

ADDON_DIR="${KOBO_ADDON_DIR:-/mnt/onboard/.adds/calibre-web-chapters}"
DB="${KOBO_READER_DB:-/mnt/onboard/.kobo/KoboReader.sqlite}"
BUNDLED_SQLITE="$ADDON_DIR/sqlite3-armv7"
SYSTEM_SQLITE_PATHS=${KOBO_SQLITE_SYSTEM_PATHS-/usr/bin/sqlite3 /usr/local/bin/sqlite3}
STATE="$ADDON_DIR/page-state.dat"
LEGACY_STATE="$ADDON_DIR/page-state.txt"
PIDFILE="$ADDON_DIR/track_page.pid"
INIT_PIDFILE=${KOBO_TRACKER_INIT_PIDFILE:-/var/run/calibre-web-chapters.pid}
LOG="$ADDON_DIR/tracker.log"
VIEW_OUTPUT="$ADDON_DIR/tracker-view.tmp"
SLEEP_SECONDS="${KOBO_TRACKER_SLEEP:-2}"
# Bound the blocking qndb subscription so a restart can always reap the old
# tracker; qndb's -t value is in milliseconds.
SUBSCRIBE_TIMEOUT_MS="${KOBO_TRACKER_SUBSCRIBE_TIMEOUT:-5000}"
STOP_TIMEOUT="${KOBO_TRACKER_STOP_TIMEOUT:-8}"
SQLITE_BIN=
SQLITE_PYTHON=
SQLITE_READY=
PYTHON_SQLITE_CODE='import sqlite3, sys
connection = sqlite3.connect(sys.argv[1])
for row in connection.execute(sys.argv[2]):
    values = [u"" if value is None else value for value in row]
    text = u"\n".join(values) + u"\n"
    if sys.version_info[0] < 3:
        text = text.encode("utf-8")
    sys.stdout.write(text)
'
BOOK_QUERY="SELECT ContentID || char(10) || COALESCE(NULLIF(Title,''),NULLIF(BookTitle,''),'') FROM content WHERE ContentType=6 ORDER BY COALESCE(DateLastRead,'') DESC, CASE WHEN ReadStatus=1 THEN 0 ELSE 1 END LIMIT 1;"

mkdir -p "$ADDON_DIR" 2>/dev/null || exit 1

# Nickel indexes .txt files under .adds as books. Move the old state file to a
# non-book extension and remove the legacy name so it disappears from the
# library on the first start after an upgrade.
migrate_runtime_files() {
    if [ -f "$LEGACY_STATE" ]; then
        [ -f "$STATE" ] || mv "$LEGACY_STATE" "$STATE" 2>/dev/null || true
        rm -f "$LEGACY_STATE" 2>/dev/null || true
    fi
}
migrate_runtime_files

log() {
    printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" >> "$LOG" 2>/dev/null || true
}

find_qndb() {
    if command -v qndb >/dev/null 2>&1; then
        QNDB=qndb
    elif [ -x /usr/local/bin/qndb ]; then
        QNDB=/usr/local/bin/qndb
    elif [ -x /usr/bin/qndb ]; then
        QNDB=/usr/bin/qndb
    else
        QNDB=
    fi
}

command_exists() {
    case "$1" in
        /*) [ -x "$1" ] ;;
        *) command -v "$1" >/dev/null 2>&1 ;;
    esac
}

find_sqlite() {
    [ -n "$SQLITE_READY" ] && return
    SQLITE_BIN=
    SQLITE_PYTHON=
    # Probe readers instead of trusting the executable bit. The bundled ARM
    # binary can exist but die with SIGILL on an incompatible device.
    for candidate in "${KOBO_SQLITE:-}" "$BUNDLED_SQLITE" sqlite3 $SYSTEM_SQLITE_PATHS; do
        [ -n "$candidate" ] || continue
        command_exists "$candidate" || continue
        if "$candidate" "$DB" 'SELECT 1;' >/dev/null 2>>"$LOG"; then
            SQLITE_BIN=$candidate
            SQLITE_READY=1
            return
        fi
        status=$?
        log "SQLite reader $candidate failed probe with status $status"
    done
    for candidate in python2 python python3; do
        command_exists "$candidate" || continue
        if "$candidate" -c "$PYTHON_SQLITE_CODE" "$DB" 'SELECT 1;' \
                >/dev/null 2>>"$LOG"; then
            SQLITE_PYTHON=$candidate
            SQLITE_READY=1
            return
        fi
    done
    log "no working SQLite reader found"
    SQLITE_READY=1
}

execute_sql() {
    if [ -n "$SQLITE_PYTHON" ]; then
        "$SQLITE_PYTHON" -c "$PYTHON_SQLITE_CODE" "$DB" "$1"
    elif [ -n "$SQLITE_BIN" ]; then
        "$SQLITE_BIN" "$DB" "$1"
    else
        return 1
    fi
}

# Capture the book that Nickel opened, before its reading position is written
# back to KoboReader.sqlite. DateLastRead is refreshed on open, so it is a
# better current-book signal here than ReadStatus alone.
capture_current_book() {
    [ -f "$DB" ] || return 0
    find_sqlite
    output=$(execute_sql "$BOOK_QUERY" 2>/dev/null) || return 0
    new_uuid=$(printf '%s\n' "$output" | sed -n '1p' | tr -d '\r')
    new_title=$(printf '%s\n' "$output" | sed -n '2p' | tr -d '\r')
    case "$new_uuid" in
        ????????-????-????-????-????????????)
            uuid=$new_uuid
            title=$new_title
            ;;
        *)
            uuid=
            title=
            ;;
    esac
}

state_value() {
    [ -f "$STATE" ] || return 0
    sed -n "s/^$1=//p" "$STATE" 2>/dev/null | tail -n 1
}

write_state() {
    tmp="$STATE.tmp"
    {
        printf 'view=%s\n' "$view"
        printf 'page=%s\n' "$page"
        printf 'uuid=%s\n' "$uuid"
        printf 'title=%s\n' "$title"
        printf 'last_page=%s\n' "$last_page"
        printf 'max_page=%s\n' "$max_page"
        printf 'resets=%s\n' "$resets"
        printf 'updated=%s\n' "$(date '+%s' 2>/dev/null || printf 0)"
    } > "$tmp" 2>/dev/null || return 1
    mv "$tmp" "$STATE" 2>/dev/null || return 1
}

handle_view() {
    new_view=$1
    [ -n "$new_view" ] || return 0
    # The first ndbCurrentView call after startup must be treated like a view
    # change: Nickel can open another book while the tracker is stopped, so a
    # persisted ReadingView state may no longer describe the open book.
    if [ -n "$startup" ] || [ "$new_view" != "$view" ]; then
        if [ "$new_view" = "ReadingView" ]; then
            previous_uuid=$uuid
            capture_current_book || log "could not read $DB"
            [ -n "$uuid" ] || log "could not capture current book UUID"
            # Keep the count when a restart found the same book; otherwise a
            # fresh ReadingView means a newly opened book and its chapter
            # count starts from the bookmark current when the book opened.
            if [ -z "$startup" ] || [ "$previous_uuid" != "$uuid" ]; then
                page=
                last_page=
                max_page=
                resets=0
            fi
        fi
        startup=
        view=$new_view
        write_state || log "could not write $STATE"
    fi
}

handle_page() {
    new_page=$1
    case "$new_page" in
        ''|*[!0-9]*) return 0 ;;
    esac
    [ "$new_page" -gt 0 ] || return 0

    # If the view-change hook ran before Nickel refreshed the database, retry
    # the UUID capture on the first page turn in this reading session.
    if [ "$view" = "ReadingView" ] && [ -z "$uuid" ]; then
        capture_current_book || log "could not read $DB"
    fi

    # KEPUB page numbering restarts at 1 for each chapter. Only count a reset
    # when a sequence that reached at least page 5 returns to page 1 from its
    # latest high page. Ordinary backward turns (3 -> 2) do not qualify.
    if [ -n "$last_page" ] && [ "$new_page" -eq 1 ] && [ "$last_page" -ge 5 ]; then
        if [ -z "$max_page" ] || [ "$last_page" -ge "$max_page" ]; then
            resets=$((resets + 1))
            # max_page tracks the current chapter, so start over after a reset.
            max_page=$new_page
        fi
    fi

    page=$new_page
    last_page=$new_page
    if [ -z "$max_page" ] || [ "$new_page" -gt "$max_page" ]; then
        max_page=$new_page
    fi
    write_state || log "could not write $STATE"
}

pid_from_file() {
    [ -f "$1" ] || return 1
    sed -n '1p' "$1" 2>/dev/null
}

remove_pidfiles() {
    rm -f "$PIDFILE" "$INIT_PIDFILE" 2>/dev/null || true
}

pid_is_alive() {
    old_pid=$1
    kill -0 "$old_pid" 2>/dev/null || return 1
    # A child that has already exited but has not been reaped by its parent is
    # still visible to kill -0. Treat zombies as stopped so a reload cannot be
    # blocked waiting for init to reap the old tracker.
    stat_file="/proc/$old_pid/stat"
    if [ -r "$stat_file" ]; then
        state=$(sed -n 's/^.*) \([A-Z]\) .*/\1/p' "$stat_file" 2>/dev/null)
        [ "$state" = 'Z' ] && return 1
    fi
    return 0
}

pid_is_tracker() {
    old_pid=$1
    case "$old_pid" in
        ''|*[!0-9]*) return 1 ;;
    esac
    # init.d writes $! to its PID file just after launching this script. Do
    # not mistake that self-reference for a second running tracker.
    [ "$old_pid" = "$$" ] && return 1
    pid_is_alive "$old_pid" || return 1

    # Never signal a recycled PID. If /proc is unavailable, fall back to the
    # PID file alone, which is the best information the device can provide.
    if [ -r "/proc/$old_pid/cmdline" ]; then
        cmdline=$(tr '\000' ' ' < "/proc/$old_pid/cmdline" 2>/dev/null) || return 0
        case "$cmdline" in
            *track_page.sh*) ;;
            *) return 1 ;;
        esac
    fi
    return 0
}

kill_children() {
    children_file="/proc/$1/task/$1/children"
    [ -r "$children_file" ] || return 0
    # Legacy trackers defer SIGTERM until a foreground sleep/qndb exits;
    # nudging their children lets the pending trap run.
    for child_pid in $(cat "$children_file" 2>/dev/null); do
        kill "$child_pid" 2>/dev/null || true
    done
}

stop_pidfile() {
    pid_file=$1
    old_pid=$(pid_from_file "$pid_file") || return 0
    [ -n "$old_pid" ] || return 0
    [ "$old_pid" = "$$" ] && return 0
    pid_is_tracker "$old_pid" || return 0

    kill "$old_pid" 2>/dev/null || true
    remaining=$STOP_TIMEOUT
    while [ "$remaining" -gt 0 ] && pid_is_alive "$old_pid"; do
        kill_children "$old_pid"
        sleep 1
        remaining=$((remaining - 1))
    done
    if pid_is_alive "$old_pid"; then
        log "force-stopping tracker $old_pid"
        kill -KILL "$old_pid" 2>/dev/null || true
        sleep 1
        if pid_is_alive "$old_pid"; then
            log "tracker $old_pid did not stop"
            return 1
        fi
    fi
    return 0
}

stop_existing_tracker() {
    result=0
    for pid_file in "$PIDFILE" "$INIT_PIDFILE"; do
        stop_pidfile "$pid_file" || result=1
    done
    [ "$result" -eq 0 ] || return 1
    remove_pidfiles
    return 0
}

tracker_is_running() {
    for pid_file in "$PIDFILE" "$INIT_PIDFILE"; do
        old_pid=$(pid_from_file "$pid_file") || continue
        if pid_is_tracker "$old_pid"; then
            return 0
        fi
    done
    return 1
}

write_pidfiles() {
    printf '%s\n' "$$" > "$PIDFILE" 2>/dev/null || true
    # Keep the init script's PID file in sync when the menu reload entry is
    # used instead of /etc/init.d/calibre-web-chapters restart.
    printf '%s\n' "$$" > "$INIT_PIDFILE" 2>/dev/null || true
}

MODE=${1:-}

case "$MODE" in
    --running)
        if tracker_is_running; then
            exit 0
        fi
        exit 1
        ;;
    --stop)
        stop_existing_tracker
        exit $?
        ;;
esac

# The menu reload entry makes script iterations quick: copy the new file over
# USB, then tap Reload page tracker instead of rebooting.
if [ "$MODE" = "--restart" ]; then
    # Do not start the replacement until the old shell has actually exited;
    # its EXIT trap must not delete the new tracker's PID files.
    stop_existing_tracker || exit 1
fi

# A second copy (for example from the manual menu entry) must not create two
# qndb subscriptions with the same state file.
if tracker_is_running; then
    exit 0
fi
write_pidfiles
# Run blocking children in the background and wait for them so INT/TERM traps
# run immediately. A foreground sleep/qndb would defer the trap until it exits.
current_child=
cleanup() {
    if [ -n "$current_child" ]; then
        kill "$current_child" 2>/dev/null || true
    fi
    remove_pidfiles
}
# This is a daemon started from a short-lived init/menu shell; ignore the
# SIGHUP that shell sends when it exits.
trap '' HUP
trap cleanup EXIT
trap 'cleanup; exit 0' INT TERM

view=$(state_value view)
page=$(state_value page)
uuid=$(state_value uuid)
title=$(state_value title)
last_page=$(state_value last_page)
max_page=$(state_value max_page)
resets=$(state_value resets)
[ -n "$resets" ] || resets=0
case "$last_page" in ''|*[!0-9]*) last_page= ;; esac
case "$max_page" in ''|*[!0-9]*) max_page= ;; esac

find_qndb
if [ -z "$QNDB" ]; then
    log "qndb not found; page tracker stopped"
    exit 1
fi

log "page tracker started"
startup=1

# NickelDBus only emits the reader signals after ndbCurrentView has been
# called. Call it before every subscription so a NickelDBus restart cannot
# leave the tracker permanently deaf.
while :; do
    "$QNDB" -m ndbCurrentView > "$VIEW_OUTPUT" 2>>"$LOG" &
    current_child=$!
    wait "$current_child" 2>/dev/null || true
    current_child=
    current_view=$(sed -n '1p' "$VIEW_OUTPUT" 2>/dev/null)
    handle_view "$current_view"

    # Do not pipe into the read loop: POSIX shells run pipeline elements in
    # subshells, which would discard the reset counter after each event.
    events="$ADDON_DIR/tracker-events.tmp"
    had_event=0
    "$QNDB" -s rvPageChanged -s ndbViewChanged -t "$SUBSCRIBE_TIMEOUT_MS" \
        > "$events" 2>>"$LOG" &
    current_child=$!
    if wait "$current_child"; then
        while IFS= read -r event; do
            case "$event" in
                'rvPageChanged '*)
                    had_event=1
                    handle_page "${event#rvPageChanged }"
                    ;;
                'ndbViewChanged '*)
                    had_event=1
                    handle_view "${event#ndbViewChanged }"
                    ;;
            esac
        done < "$events"
    fi
    current_child=
    rm -f "$events" 2>/dev/null || true

    # qndb exits as soon as it sees a signal. Resubscribe immediately so a
    # page turn or view change during the old fixed sleep is not lost. Sleep
    # only when nothing was delivered, which also backoffs failed subscriptions.
    if [ "$had_event" -eq 0 ]; then
        sleep "$SLEEP_SECONDS" &
        current_child=$!
        wait "$current_child" 2>/dev/null || true
        current_child=
    fi
done
