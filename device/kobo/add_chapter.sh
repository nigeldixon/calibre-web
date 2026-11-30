#!/bin/sh
# Calibre-Web Kobo chapter-mark launcher.
#
# Reads the current book from the Kobo database and the auth token from the
# configured calibre-web api_endpoint, then asks for the chapter name with a
# native NickelDBus dialog and posts it to the calibre-web chapter API.
#
# Pass --browser to use the older modal-browser form instead. The browser flow
# remains available for firmware where the native dialog is unsuitable.
#
# Install to: /mnt/onboard/.adds/calibre-web-chapters/add_chapter.sh

# The overrides exist only for host-side tests; on the device the standard
# Kobo paths are used.
ADDON_DIR="${KOBO_ADDON_DIR:-/mnt/onboard/.adds/calibre-web-chapters}"
CONF="${KOBO_EREADER_CONF:-/mnt/onboard/.kobo/Kobo/Kobo eReader.conf}"
DB="${KOBO_READER_DB:-/mnt/onboard/.kobo/KoboReader.sqlite}"
SYSTEM_SQLITE_PATHS=${KOBO_SQLITE_SYSTEM_PATHS-/usr/bin/sqlite3 /usr/local/bin/sqlite3}
BUNDLED_SQLITE="$ADDON_DIR/sqlite3-armv7"
LOG="$ADDON_DIR/last-error.log"
DEBUG_LOG="$ADDON_DIR/debug.log"
STATE_FILE="$ADDON_DIR/page-state.dat"
LEGACY_DEBUG_LOG="$ADDON_DIR/debug.txt"
LEGACY_STATE_FILE="$ADDON_DIR/page-state.txt"
LEGACY_QUERY_OUT="$ADDON_DIR/current-book.txt"
PIDFILE="$ADDON_DIR/track_page.pid"
SQLITE_BIN=
SQLITE_PYTHON=
PYTHON_SQLITE_CODE='import sqlite3, sys
connection = sqlite3.connect(sys.argv[1])
for row in connection.execute(sys.argv[2]):
    values = [u"" if value is None else value for value in row]
    text = u"\n".join(values) + u"\n"
    if sys.version_info[0] < 3:
        text = text.encode("utf-8")
    sys.stdout.write(text)
'
PYTHON_SQLITE_EXEC_CODE='import sqlite3, sys
connection = sqlite3.connect(sys.argv[1])
connection.executescript(sys.argv[2])
'

mkdir -p "$ADDON_DIR" 2>/dev/null || true

# Nickel indexes .txt files under .adds as books. Rename runtime files to
# non-book extensions and drop legacy names so they stop appearing in the
# library after an upgrade.
migrate_runtime_files() {
    if [ -f "$LEGACY_STATE_FILE" ]; then
        [ -f "$STATE_FILE" ] || mv "$LEGACY_STATE_FILE" "$STATE_FILE" 2>/dev/null || true
        rm -f "$LEGACY_STATE_FILE" 2>/dev/null || true
    fi
    if [ -f "$LEGACY_DEBUG_LOG" ]; then
        [ -f "$DEBUG_LOG" ] || mv "$LEGACY_DEBUG_LOG" "$DEBUG_LOG" 2>/dev/null || true
        rm -f "$LEGACY_DEBUG_LOG" 2>/dev/null || true
    fi
    rm -f "$LEGACY_QUERY_OUT" 2>/dev/null || true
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

# 126/127 mean the shell could not start the binary. Signal deaths (for
# example SIGILL 132 from an ARM binary on an unsupported CPU) surface as
# 128+signal, and must also fall through to the next reader.
reader_cannot_execute() {
    case "$1" in
        126|127) return 0 ;;
        ''|*[!0-9]*) return 1 ;;
    esac
    [ "$1" -ge 128 ] 2>/dev/null
}

find_readers() {
    HAVE_READER=

    # Test override first, then the statically linked ARM binary shipped with
    # the launcher. Stock Kobo firmware does not provide a sqlite3 command.
    if [ -n "${KOBO_SQLITE:-}" ] && command_exists "$KOBO_SQLITE"; then
        HAVE_READER=1
        return
    fi
    if command_exists "$BUNDLED_SQLITE"; then
        HAVE_READER=1
        return
    fi
    for candidate in sqlite3 $SYSTEM_SQLITE_PATHS python2 python python3; do
        if command_exists "$candidate"; then
            HAVE_READER=1
            return
        fi
    done
}

toast() {
    [ -n "$QNDB" ] || return 0
    "$QNDB" -m mwcToast 4000 "$1" >/dev/null 2>&1 || true
}

fail() {
    log "$1"
    toast "$1"
    exit 1
}

# Percent-encode every byte. Over-encoding is valid and avoids locale issues.
urlencode() {
    printf '%s' "$1" | od -An -v -tx1 | tr -d ' \n' | sed 's/../%&/g' | tr 'abcdef' 'ABCDEF'
}

state_value() {
    [ -f "$STATE_FILE" ] || return 0
    sed -n "s/^$1=//p" "$STATE_FILE" 2>/dev/null | tail -n 1
}

# page-state.dat is only rewritten on view/page events. A live tracker keeps
# its ReadingView state valid through idle periods, so use its PID file rather
# than treating "no recent page turn" as stale state.
tracker_pid_alive() {
    pid=$1
    case "$pid" in
        ''|*[!0-9]*) return 1 ;;
    esac
    kill -0 "$pid" 2>/dev/null || return 1
    stat_file="/proc/$pid/stat"
    if [ -r "$stat_file" ]; then
        state=$(sed -n 's/^.*) \([A-Z]\) .*/\1/p' "$stat_file" 2>/dev/null)
        [ "$state" = 'Z' ] && return 1
    fi
    if [ -r "/proc/$pid/cmdline" ]; then
        cmdline=$(tr '\000' ' ' < "/proc/$pid/cmdline" 2>/dev/null) || return 0
        case "$cmdline" in
            *track_page.sh*) ;;
            *) return 1 ;;
        esac
    fi
    return 0
}

tracker_running() {
    [ -f "$PIDFILE" ] || return 1
    pid=$(sed -n '1p' "$PIDFILE" 2>/dev/null)
    tracker_pid_alive "$pid"
}

# The tracker records KEPUB page-number resets. Each reset means Nickel moved
# into the next chapter file, so count forward from the saved bookmark.
resolve_tracked_chapter() {
    bookmark=$(printf '%s' "$2" | sed 's/#.*//')
    chapter_query="SELECT Title || char(10) || COALESCE(CAST(\"___FileOffset\" AS REAL),0) || char(10) || COALESCE(CAST(\"___FileSize\" AS REAL),0) || char(10) || COALESCE(WordCount,0) FROM content WHERE ContentID LIKE '$1%' AND ContentType=9 ORDER BY CAST(\"___FileOffset\" AS REAL), Title;"
    TRACK_BOOKMARK=$bookmark
    TRACK_RESETS=$3
    export TRACK_BOOKMARK TRACK_RESETS
    execute_sql "$chapter_query" 2>/dev/null | awk '
function norm(s) {
    sub(/^OEBPS\//, "", s)
    return s
}
{
    line[NR] = $0
}
END {
    count = 0
    for (i = 1; i <= NR; i += 4) {
        if (line[i] != "") {
            count++
            title[count] = line[i]
        }
    }
    if (count == 0) exit

    target = norm(ENVIRON["TRACK_BOOKMARK"])
    base = 0
    for (i = 1; i <= count; i++) {
        candidate = norm(title[i])
        if (candidate == target || (candidate != "" && index(target, candidate) > 0)) {
            base = i
            break
        }
    }
    if (base == 0) exit

    idx = base + (ENVIRON["TRACK_RESETS"] + 0)
    if (idx < 1) idx = 1
    if (idx > count) idx = count
    print title[idx]
}'
}

# Small HTTP GET helper for the launcher's two server calls.
http_get() {
    url=$1
    if command_exists wget; then
        wget -q -O - "$url" 2>>"$LOG"
    elif command_exists /usr/bin/wget; then
        /usr/bin/wget -q -O - "$url" 2>>"$LOG"
    elif command_exists /bin/wget; then
        /bin/wget -q -O - "$url" 2>>"$LOG"
    elif command_exists busybox; then
        busybox wget -q -O - "$url" 2>>"$LOG"
    else
        return 127
    fi
}

# Small HTTP POST helper for the native flow. BusyBox wget builds vary, so the
# caller checks support before sending and never retries a failed POST as GET.
http_post() {
    url=$1
    data=$2
    if command_exists wget; then
        wget -q -O - --post-data="$data" "$url" 2>>"$LOG"
    elif command_exists /usr/bin/wget; then
        /usr/bin/wget -q -O - --post-data="$data" "$url" 2>>"$LOG"
    elif command_exists /bin/wget; then
        /bin/wget -q -O - --post-data="$data" "$url" 2>>"$LOG"
    elif command_exists busybox; then
        busybox wget -q -O - --post-data="$data" "$url" 2>>"$LOG"
    else
        return 127
    fi
}

# Ask the server whether this book is served from this library. This is the
# device-side allow-list: it avoids asking for a name when the book is not in
# this library. Returns 0 served, 1 not served, 2 unreachable.
book_is_served() {
    check_url="$1"
    case "$check_url" in
        *\?*) check_url="$check_url&check=1" ;;
        *) check_url="$check_url?check=1" ;;
    esac

    response=$(http_get "$check_url")
    status=$?
    if [ "$status" -eq 127 ]; then
        # No usable HTTP client: fall back to opening the form directly.
        return 0
    fi
    [ "$status" -eq 0 ] || return 2
    case "$response" in
        *'"served":true'*|*'"served": true'*) return 0 ;;
        *) return 1 ;;
    esac
}

query_current_book() {
    READER=
    # A valid reader that fails on the query should not be silently replaced
    # by another implementation. Only "cannot execute" failures (126/127 and
    # signal deaths such as SIGILL) fall through to the next reader.
    if [ -n "${KOBO_SQLITE:-}" ] && command_exists "$KOBO_SQLITE"; then
        if "$KOBO_SQLITE" "$DB" "$QUERY"; then
            READER=$KOBO_SQLITE
            SQLITE_BIN=$KOBO_SQLITE
            return 0
        else
            status=$?
            reader_cannot_execute "$status" || return "$status"
        fi
    fi
    if command_exists "$BUNDLED_SQLITE"; then
        if "$BUNDLED_SQLITE" "$DB" "$QUERY"; then
            READER=$BUNDLED_SQLITE
            SQLITE_BIN=$BUNDLED_SQLITE
            return 0
        else
            status=$?
            reader_cannot_execute "$status" || return "$status"
        fi
    fi
    for candidate in sqlite3 $SYSTEM_SQLITE_PATHS; do
        command_exists "$candidate" || continue
        if "$candidate" "$DB" "$QUERY"; then
            READER=$candidate
            SQLITE_BIN=$candidate
            return 0
        else
            status=$?
            reader_cannot_execute "$status" || return "$status"
        fi
    done
    for candidate in python2 python python3; do
        command_exists "$candidate" || continue
        if "$candidate" -c "$PYTHON_SQLITE_CODE" "$DB" "$QUERY"; then
            READER="$candidate (python)"
            SQLITE_PYTHON=$candidate
            return 0
        fi
    done
    return 1
}

# Run a diagnostic query using the reader that successfully read the book.
execute_sql() {
    if [ -n "$SQLITE_PYTHON" ]; then
        "$SQLITE_PYTHON" -c "$PYTHON_SQLITE_CODE" "$DB" "$1"
    else
        "$SQLITE_BIN" "$DB" "$1"
    fi
}

execute_sql_write() {
    if [ -n "$SQLITE_PYTHON" ]; then
        "$SQLITE_PYTHON" -c "$PYTHON_SQLITE_EXEC_CODE" "$DB" "$1"
    else
        "$SQLITE_BIN" "$DB" "$1"
    fi
}

sql_quote() {
    printf '%s' "$1" | sed "s/'/''/g"
}

new_client_id() {
    now=$(date '+%s' 2>/dev/null || printf 0)
    case "$now" in ''|*[!0-9]*) now=0 ;; esac
    random=$(od -An -N4 -tx4 /dev/urandom 2>/dev/null | tr -d ' \n')
    case "$random" in ''|*[!0-9A-Fa-f]*) random=$$ ;; esac
    printf 'cw%s-%s-%s' "$now" "$$" "$random"
}

# Parse the compact line response used by both the native API and the browser
# result marker.
read_chapter_save() {
    response=$1
    saved=$(printf '%s\n' "$response" | sed -n 's/^saved=//p' | tail -n 1)
    [ "$saved" = "1" ] || return 1
    CHAPTER_SAVE_NAME=$(
        printf '%s\n' "$response" | sed -n 's/^name=//p' | tail -n 1)
    CHAPTER_SAVE_LOCATION=$(
        printf '%s\n' "$response" | sed -n 's/^location=//p' | tail -n 1)
    return 0
}

chapter_save_error() {
    printf '%s\n' "$1" | sed -n 's/^error=//p' | tail -n 1
}

# Poll the one-shot result marker written by a successful form POST. The
# launcher stays alive in the background while the modal browser is open.
poll_chapter_result() {
    result_url=$1
    attempts=${KOBO_RESULT_ATTEMPTS-150}
    interval=${KOBO_RESULT_INTERVAL-2}
    case "$attempts" in ''|*[!0-9]*) attempts=150 ;; esac
    case "$interval" in ''|*[!0-9]*) interval=2 ;; esac

    attempt=0
    while [ "$attempt" -lt "$attempts" ]; do
        response=$(http_get "$result_url")
        status=$?
        if [ "$status" -eq 0 ] && read_chapter_save "$response"; then
            return 0
        fi
        attempt=$((attempt + 1))
        if [ "$attempt" -lt "$attempts" ]; then
            sleep "$interval" >/dev/null 2>&1 || true
        fi
    done
    return 1
}

# Ask NickelDBus for a chapter name through the native line-edit dialog. The
# selected text can only be a placeholder: NickelDBus exposes no method for
# setting the initial text of a line-edit dialog.
ask_chapter_name() {
    "$QNDB" -m dlgConfirmCreate true >/dev/null 2>&1 ||
        return 1
    "$QNDB" -m dlgConfirmSetTitle "Add chapter mark" >/dev/null 2>&1 ||
        return 1
    "$QNDB" -m dlgConfirmSetAccept "Save" >/dev/null 2>&1 ||
        return 1
    "$QNDB" -m dlgConfirmSetReject "Cancel" >/dev/null 2>&1 ||
        return 1
    "$QNDB" -m dlgConfirmSetModal true >/dev/null 2>&1 ||
        return 1
    if [ -n "$SELECTED_NAME" ]; then
        "$QNDB" -m dlgConfirmSetLEPlaceholder "$SELECTED_NAME" >/dev/null 2>&1 ||
            return 1
    fi
    dialog_out=$(
        "$QNDB" -s dlgConfirmTextInput -t "${KOBO_DIALOG_TIMEOUT-600000}" \
            -m dlgConfirmShow 2>>"$LOG"
    ) || return 1
    CHAPTER_NAME=$(
        printf '%s\n' "$dialog_out" |
            sed -n 's/^dlgConfirmTextInput //p' | tail -n 1)
    [ -n "$CHAPTER_NAME" ] || return 2
    return 0
}

wget_supports_post_data() {
    if [ -n "${KOBO_WGET_POST_SUPPORTED:-}" ]; then
        case "$KOBO_WGET_POST_SUPPORTED" in
            1|true|yes) return 0 ;;
            *) return 1 ;;
        esac
    fi
    for candidate in wget /usr/bin/wget /bin/wget busybox; do
        if command_exists "$candidate"; then
            if "$candidate" --help 2>&1 | grep -q -- '--post-data'; then
                return 0
            fi
            return 1
        fi
    done
    return 1
}

# Post the chapter to the API. Only wget builds that demonstrably lack
# --post-data use the GET form. A failed POST is never retried as GET because
# the server may already have appended the TOC entry before the response was
# lost, and duplicate appends are intentional.
save_chapter_api() {
    api_url=$1
    api_data=$2
    status=0

    if ! wget_supports_post_data; then
        log "wget lacks --post-data; using GET API fallback"
        response=$(http_get "$api_url?$api_data") || return 1
        API_RESPONSE=$response
        return 0
    fi

    response=$(http_post "$api_url" "$api_data") || status=$?

    # A non-zero wget exit can mean an application-level API failure. If wget
    # returned a parseable body, use it instead of guessing it was connectivity.
    if read_chapter_save "$response" ||
       [ -n "$(chapter_save_error "$response")" ]; then
        API_RESPONSE=$response
        return 0
    fi

    if [ "$status" -ne 0 ]; then
        log "wget POST failed with status $status; not retrying to avoid duplicate chapters"
        return 1
    fi
    API_RESPONSE=$response
    return 0
}

# Add a TOC row to the device database. The row is cloned from the native
# chapter row so Nickel gets the same fields (MimeType, ___UserID,
# IsDownloaded, etc.) it would have imported from the rewritten book. When the
# target already has a TOC row, update that row instead of inventing a new
# ContentID: Nickel keys imported TOC entries by path, and an invented ID is a
# common cause of "document could not be opened". The downloaded book file is
# deliberately untouched; the next sync converges with this local row.
insert_local_chapter() {
    book_uuid=$1
    book_title=$2
    chapter_name=$3
    chapter_location=$4

    uuid_sql=$(sql_quote "$book_uuid")
    title_sql=$(sql_quote "$book_title")
    name_sql=$(sql_quote "$chapter_name")

    # Older launcher versions left rows with an empty ___UserID. Nickel can
    # fail to open documents through those rows, so discard them for this book.
    cleanup_sql="BEGIN;
DELETE FROM content WHERE ContentID LIKE '$uuid_sql!%' AND ContentType = 899 AND COALESCE(___UserID, '') = '';
COMMIT;"
    execute_sql_write "$cleanup_sql" 2>>"$LOG" || return 1

    chapter_query="SELECT COALESCE(ContentID,'') || char(10) || COALESCE(CAST(ContentType AS TEXT),'') || char(10) || COALESCE(MimeType,'') || char(10) || COALESCE(BookID,'') || char(10) || COALESCE(BookTitle,'') || char(10) || COALESCE(CAST(VolumeIndex AS TEXT),'0') || char(10) || COALESCE(CAST(Depth AS TEXT),'0') || char(10) || COALESCE(ChapterIDBookmarked,'') || char(10) || COALESCE(adobe_location,'') || char(10) || COALESCE(___UserID,'') FROM content WHERE ContentID LIKE '$uuid_sql%' ORDER BY CAST(VolumeIndex AS INTEGER), ContentID;"
    rows=$(execute_sql "$chapter_query" 2>>"$LOG") || return 1
    [ -n "$rows" ] || return 1

    LOCAL_TARGET=$chapter_location
    export LOCAL_TARGET
    match=$(printf '%s\n' "$rows" | awk '
function norm(s) {
    sub(/^file:\/\//, "", s)
    sub(/^OEBPS\//, "", s)
    sub(/^.*!/, "", s)
    sub(/^.*\)/, "", s)
    sub(/#.*$/, "", s)
    sub(/-[0-9]+$/, "", s)
    return s
}
function baseid(s) {
    sub(/-[0-9]+$/, "", s)
    return s
}
function prefix_for(id, p1, rest, p2) {
    p1 = index(id, "!")
    if (p1 == 0) return ""
    rest = substr(id, p1 + 1)
    p2 = index(rest, "!")
    if (p2 == 0) return ""
    return substr(id, 1, p1 + p2)
}
function relative_target(s, opf) {
    sub(/#.*$/, "", s)
    sub(/^file:\/\//, "", s)
    gsub(/\\/, "/", s)
    if (opf != "" && index(s, opf "/") == 1)
        s = substr(s, length(opf) + 2)
    return s
}
BEGIN { target = norm(ENVIRON["LOCAL_TARGET"]) }
{
    line[NR] = $0
}
END {
    count = int(NR / 10)
    if (count < 1) exit 1

    maxvol = 0
    have_native = 0
    for (i = 1; i <= count; i++) {
        if (line[(i - 1) * 10 + 2] + 0 == 899) {
            have_native = 1
            vol = line[(i - 1) * 10 + 6] + 0
            if (vol > maxvol) maxvol = vol
        }
    }
    idx = maxvol + 1

    # A TOC row for this target already exists: update it in place. Nickel keys
    # TOC entries by ContentID, so inventing a different ID for the same path
    # makes the new mark unopenable.
    existing = ""
    existingvol = -1
    for (i = 1; i <= count; i++) {
        offset = (i - 1) * 10
        if (line[offset + 2] + 0 != 899) continue
        if (norm(line[offset + 1]) != target) continue
        vol = line[offset + 6] + 0
        if (existing == "" || vol >= existingvol) {
            existing = line[offset + 1]
            existingvol = vol
            existingmime = line[offset + 3]
            existingdepth = line[offset + 7] + 0
            existingbm = line[offset + 8]
            existinguser = line[offset + 10]
        }
    }

    # The content row keeps the canonical path for this chapter.
    base = ""
    for (i = 1; i <= count; i++) {
        offset = (i - 1) * 10
        if (line[offset + 2] + 0 == 9 && norm(line[offset + 1]) == target) {
            base = line[offset + 1]
            break
        }
    }

    # Clone a native TOC row when one exists. The plain content row has the
    # wrong MimeType for a TOC entry, so never use it as the MIME source.
    template = ""
    template_score = -1
    for (i = 1; i <= count; i++) {
        offset = (i - 1) * 10
        id = line[offset + 1]
        type = line[offset + 2] + 0
        score = 0
        if (type == 899) score = 100
        else if (id == base) score = 50
        else score = 1
        if (line[offset + 10] != "") score += 10
        if (line[offset + 3] ~ /kobo-epub/) score += 5
        if (score > template_score) {
            template_score = score
            template = id
            tmime = line[offset + 3]
            tdepth = line[offset + 7] + 0
            tbm = line[offset + 8]
            tuser = line[offset + 10]
        }
    }
    if (template == "") exit 1
    # Never invent a TOC row for a location absent from the book content rows.
    # Nickel cannot open those rows.
    if (base == "" && existing == "") exit 1

    prefix = prefix_for(existing)
    if (prefix == "") prefix = prefix_for(template)
    kepub = (prefix != "") ? 1 : 0
    opf = prefix
    gsub(/^[^!]*!/, "", opf)
    sub(/!$/, "", opf)
    target_path = relative_target(ENVIRON["LOCAL_TARGET"], opf)
    if (target_path == "") target_path = target

    if (existing != "") {
        new = existing
        mime = existingmime
        depth = existingdepth
        bookmark = existingbm
        if (bookmark == "" && base != "") bookmark = base
        if (bookmark == "" && prefix != "") bookmark = prefix target_path
        user = existinguser
    } else {
        mime = tmime
        depth = tdepth
        user = tuser
        if (kepub) {
            # KEPUB ContentIDs keep path separators; only the trailing TOC
            # depth is a separate suffix.
            new = prefix target_path "-" depth
            bookmark = prefix target_path
            mime = "application/x-kobo-epub+zip"
        } else {
            bookmark = tbm
            if (bookmark == "" && base != "") bookmark = base
            if (bookmark == "") bookmark = baseid(template)
            new = baseid(template) "-" depth
        }
    }

    if (depth < 1) depth = 1
    if (mime == "")
        mime = kepub ? "application/x-kobo-epub+zip" : "application/epub+zip"

    print new
    print mime
    print idx
    print depth
    print bookmark
    print kepub
    print template
    print user
    print target_path
}') || return 1

    new_id=$(printf '%s\n' "$match" | sed -n '1p')
    mime=$(printf '%s\n' "$match" | sed -n '2p')
    index_value=$(printf '%s\n' "$match" | sed -n '3p')
    depth=$(printf '%s\n' "$match" | sed -n '4p')
    bookmark=$(printf '%s\n' "$match" | sed -n '5p')
    kepub=$(printf '%s\n' "$match" | sed -n '6p')
    template_id=$(printf '%s\n' "$match" | sed -n '7p')
    user=$(printf '%s\n' "$match" | sed -n '8p')
    target_path=$(printf '%s\n' "$match" | sed -n '9p')
    [ -n "$new_id" ] || return 1
    case "$index_value" in ''|*[!0-9]*) index_value=1 ;; esac
    case "$depth" in ''|*[!0-9]*) depth=1 ;; esac

    if [ -z "$user" ]; then
        user=$(execute_sql "SELECT COALESCE(___UserID,'') FROM content WHERE ContentID = '$uuid_sql' AND ContentType = 6 LIMIT 1;" 2>>"$LOG") || return 1
    fi
    log "chapter target=$chapter_location path=$target_path id=$new_id bookmark=$bookmark mime=$mime volume=$index_value depth=$depth template=$template_id user=$user"
    template_sql=$(sql_quote "$template_id")
    [ -n "$template_id" ] || return 1
    new_id_sql=$(sql_quote "$new_id")
    mime_sql=$(sql_quote "$mime")
    bookmark_sql=$(sql_quote "$bookmark")
    user_sql=$(sql_quote "$user")
    target_sql=$(sql_quote "$target_path")
    if [ "$kepub" = "1" ]; then
        adobe_sql=NULL
    else
        adobe_sql="'$target_sql'"
    fi

    # Nickel reuses the native TOC row when a duplicate mark points at the
    # same chapter. Do the same here instead of creating a second row whose
    # ContentID Nickel cannot resolve. The UPDATE preserves any reading state
    # already on that row; the INSERT only runs when there is no such row.
    insert_sql="BEGIN;
DROP TABLE IF EXISTS temp.cw_chapter_template;
CREATE TEMP TABLE cw_chapter_template AS SELECT * FROM content WHERE ContentID = '$template_sql';
UPDATE cw_chapter_template SET ContentID = '$new_id_sql', ContentType = 899, MimeType = '$mime_sql', BookID = '$uuid_sql', BookTitle = '$title_sql', Title = '$name_sql', adobe_location = $adobe_sql, VolumeIndex = $index_value, Depth = $depth, ChapterIDBookmarked = NULLIF('$bookmark_sql',''), ___UserID = '$user_sql', DateModified = NULL;
UPDATE content SET ContentType = 899, MimeType = '$mime_sql', BookID = '$uuid_sql', BookTitle = '$title_sql', Title = '$name_sql', adobe_location = $adobe_sql, VolumeIndex = $index_value, Depth = $depth, ChapterIDBookmarked = NULLIF('$bookmark_sql',''), ___UserID = '$user_sql', DateModified = NULL WHERE ContentID = '$new_id_sql';
INSERT INTO content SELECT * FROM cw_chapter_template WHERE NOT EXISTS (SELECT 1 FROM content WHERE ContentID = '$new_id_sql');
DROP TABLE cw_chapter_template;
COMMIT;"
    execute_sql_write "$insert_sql" 2>>"$LOG"
}

MODE=
SELECTED_NAME=
case "${1:-}" in
    --debug) MODE=--debug; SELECTED_NAME=${2:-} ;;
    --browser) MODE=--browser; SELECTED_NAME=${2:-} ;;
    *) SELECTED_NAME=${1:-} ;;
esac

find_qndb
find_readers

[ -f "$CONF" ] || fail "Kobo eReader.conf not found at $CONF"
[ -f "$DB" ] || fail "KoboReader.sqlite not found at $DB"
[ -n "$HAVE_READER" ] || fail "No SQLite reader found; copy sqlite3-armv7 into $ADDON_DIR"

endpoint=$(sed -n 's/^api_endpoint=//p' "$CONF" 2>/dev/null | head -n 1 | tr -d '\r')
[ -n "$endpoint" ] || fail "No api_endpoint in Kobo eReader.conf; sync calibre-web first."

# Keep the http(s) origin plus /kobo/<token>; drop any /v1/... suffix.
base=$(printf '%s\n' "$endpoint" | sed -n 's|\(.*/kobo/[^/?]*\).*|\1|p')
[ -n "$base" ] || fail "api_endpoint is not a calibre-web Kobo URL: $endpoint"

# A fresh tracker state records the book UUID when the reader opened. That is
# more reliable than ReadStatus/DateLastRead, which can point at an old book.
tracker_view=$(state_value view)
tracker_page=$(state_value page)
tracker_uuid=$(state_value uuid)
tracker_resets=$(state_value resets)
tracker_updated=$(state_value updated)
case "$tracker_page" in ''|*[!0-9]*) tracker_page= ;; esac
case "$tracker_resets" in ''|*[!0-9]*) tracker_resets=0 ;; esac
case "$tracker_updated" in ''|*[!0-9]*) tracker_updated= ;; esac

TRACKER_FRESH=
if [ "$tracker_view" = "ReadingView" ] && [ -n "$tracker_updated" ]; then
    case "$tracker_uuid" in
        ????????-????-????-????-????????????)
            now=$(date '+%s' 2>/dev/null || printf 0)
            case "$now" in ''|*[!0-9]*) now=0 ;; esac
            age=$((now - tracker_updated))
            if [ "$age" -ge 0 ] && [ "$age" -le 300 ]; then
                TRACKER_FRESH=1
            elif [ "$age" -ge 0 ] && tracker_running; then
                # The reader can sit idle for longer than five minutes; keep
                # its last page state while the tracker is still alive.
                TRACKER_FRESH=1
            fi
            ;;
    esac
fi

# Kobo stores the book title in Title on the ContentType=6 row; BookTitle is
# populated on chapter rows. Query the tracked UUID when it is fresh.
if [ -n "$TRACKER_FRESH" ]; then
    QUERY="SELECT ContentID || char(10) || COALESCE(NULLIF(Title,''),NULLIF(BookTitle,''),'') || char(10) || COALESCE(ChapterIDBookmarked,'') FROM content WHERE ContentType=6 AND ContentID LIKE '$tracker_uuid%' ORDER BY COALESCE(DateLastRead,'') DESC LIMIT 1;"
else
    QUERY="SELECT ContentID || char(10) || COALESCE(NULLIF(Title,''),NULLIF(BookTitle,''),'') || char(10) || COALESCE(ChapterIDBookmarked,'') FROM content WHERE ContentType=6 ORDER BY CASE WHEN ReadStatus=1 THEN 0 ELSE 1 END, COALESCE(DateLastRead,'') DESC LIMIT 1;"
fi

QUERY_OUT="$ADDON_DIR/current-book.tmp"
: > "$QUERY_OUT" 2>/dev/null || fail "Could not write $QUERY_OUT"
query_current_book > "$QUERY_OUT" 2>/dev/null || fail "Could not read KoboReader.sqlite"
info=$(sed -n '1,$p' "$QUERY_OUT")
rm -f "$QUERY_OUT" 2>/dev/null || true

uuid=$(printf '%s\n' "$info" | sed -n '1p' | tr -d '\r')
title=$(printf '%s\n' "$info" | sed -n '2p' | tr -d '\r')
location=$(printf '%s\n' "$info" | sed -n '3p' | tr -d '\r')
[ -n "$uuid" ] || fail "No book found in KoboReader.sqlite."
if [ -n "$TRACKER_FRESH" ]; then
    case "$uuid" in
        "$tracker_uuid"|"$tracker_uuid"*) ;;
        *) fail "Tracked book $tracker_uuid was not found in KoboReader.sqlite." ;;
    esac
fi

# Prefer the tracker's chapter count over Kobo's stale bookmark.
if [ -n "$TRACKER_FRESH" ]; then
    tracked=$(resolve_tracked_chapter "$uuid" "$location" "$tracker_resets")
    [ -n "$tracked" ] && location=$tracked
fi

client=$(new_client_id)
query="location=$(urlencode "$location")&client=$client"
if [ -n "$SELECTED_NAME" ]; then
    query="name=$(urlencode "$SELECTED_NAME")&$query"
fi
url="$base/chapters/$uuid?$query"
result_url="$base/chapters/$uuid/result?client=$client"
api_url="$base/chapters/$uuid/api"

# Debug first, so it also reports books whose ContentID is not a UUID.
if [ "$MODE" = "--debug" ]; then
    {
        printf 'arch:     %s\n' "$(uname -m 2>/dev/null || printf unknown)"
        printf 'reader:   %s\n' "$READER"
        printf 'endpoint: %s\n' "$endpoint"
        printf 'base:     %s\n' "$base"
        printf 'uuid:     %s\n' "$uuid"
        printf 'title:    %s\n' "$title"
        printf 'name:     %s\n' "$SELECTED_NAME"
        printf 'location: %s\n' "$location"
        printf 'client:   %s\n' "$client"
        printf 'url:      %s\n' "$url"
        printf 'api:      %s\n' "$api_url"
        printf 'tracker:  view=%s page=%s uuid=%s resets=%s updated=%s\n' \
            "$tracker_view" "$tracker_page" "$tracker_uuid" "$tracker_resets" "$tracker_updated"
    } > "$DEBUG_LOG" 2>/dev/null || fail "Could not write $DEBUG_LOG"

    DIAG_QUERY=$(cat <<SQL
SELECT ContentID, ContentType, Title, BookTitle, ChapterIDBookmarked,
       "___NumPages" AS NumPages, WordCount,
       "___FileOffset" AS FileOffset, "___FileSize" AS FileSize,
       "___PercentRead" AS PercentRead, CurrentChapterProgress AS ChapterProgress
FROM content
WHERE ContentID LIKE '$uuid%'
ORDER BY ContentType, "___FileOffset";
SQL
)
    {
        if [ -n "$QNDB" ]; then
            printf 'firmware: %s\n' "$("$QNDB" -m ndbFirmwareVersion 2>/dev/null | head -n 1)"
        fi
        printf '\n=== content columns ===\n'
        execute_sql "PRAGMA table_info(content);" 2>/dev/null |
            grep -Ei 'NumPages|WordCount|FileOffset|FileSize|PercentRead|ChapterProgress|ChapterIDBookmarked|ContentID|ContentType' || true
        printf '\n=== book/chapter rows ===\n'
        execute_sql "$DIAG_QUERY" 2>/dev/null || true
    } >> "$DEBUG_LOG" 2>/dev/null || true

    toast "Chapter debug written to debug.log"
    exit 0
fi

case "$uuid" in
    ????????-????-????-????-????????????) ;;
    *) fail "Current book '$title' was not synced from calibre-web (ContentID=$uuid)." ;;
esac

# Ask calibre-web whether this UUID is served by this library before prompting
# for a name or opening the browser. A missing HTTP client falls back to opening
# the browser form directly.
check_status=0
book_is_served "$url" || check_status=$?
case "$check_status" in
    0) ;;
    1) fail "Current book '$title' is not in this calibre-web library; sync it from calibre-web first." ;;
    2) fail "Could not contact calibre-web; check Wi-Fi and the sync token." ;;
esac

[ -n "$QNDB" ] || fail "qndb not found; install NickelDBus."

# Reserved browser flow: the older modal form is kept behind --browser.
if [ "$MODE" = "--browser" ]; then
    "$QNDB" -m bwmOpenBrowser true "$url" >/dev/null 2>&1 || fail "qndb bwmOpenBrowser failed (is NickelDBus running?)."

    # Stay alive long enough for the form to be submitted. A successful save is
    # reported through a one-shot marker and added to the device database here.
    if poll_chapter_result "$result_url"; then
        if ! insert_local_chapter "$uuid" "$title" \
                "$CHAPTER_SAVE_NAME" "$CHAPTER_SAVE_LOCATION"; then
            log "Chapter was saved, but the local KoboReader.sqlite update failed"
            toast "Saved, but reader chapter list could not be updated"
        fi
    fi
    exit 0
fi

if ! command_exists wget && ! command_exists /usr/bin/wget &&
   ! command_exists /bin/wget && ! command_exists busybox; then
    fail "wget not found; it is needed to save the chapter."
fi

ask_chapter_name
dialog_status=$?
case "$dialog_status" in
    0) ;;
    1) fail "qndb dlgConfirm failed (is NickelDBus running?)." ;;
    2) exit 0 ;;
    *) exit 0 ;;
esac

api_data="name=$(urlencode "$CHAPTER_NAME")&location=$(urlencode "$location")&client=$client"
save_chapter_api "$api_url" "$api_data" ||
    fail "Could not contact calibre-web; check Wi-Fi and the sync token."

if read_chapter_save "$API_RESPONSE"; then
    if ! insert_local_chapter "$uuid" "$title" \
            "$CHAPTER_SAVE_NAME" "$CHAPTER_SAVE_LOCATION"; then
        log "Chapter was saved, but the local KoboReader.sqlite update failed"
        toast "Saved, but reader chapter list could not be updated"
    fi
else
    error=$(chapter_save_error "$API_RESPONSE")
    [ -n "$error" ] || error="Chapter could not be saved"
    fail "Chapter could not be saved: $error"
fi
exit 0
