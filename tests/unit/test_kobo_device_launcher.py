"""Host-side tests for the Kobo/NickelMenu chapter launcher.

The real launcher reads Kobo config/database files and calls NickelDBus. These
tests redirect those paths to a temporary directory and put stub ``sqlite3``,
``python`` and ``qndb`` executables on PATH, so the config parsing, URL
construction, database reader selection and error paths can be exercised
without a device.
"""
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import re

REPO_ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = REPO_ROOT / "device" / "kobo" / "add_chapter.sh"
TRACKER = REPO_ROOT / "device" / "kobo" / "track_page.sh"
INIT_SCRIPT = REPO_ROOT / "device" / "kobo" / "init.d-calibre-web-chapters"
ON_ANIMATOR = REPO_ROOT / "device" / "kobo" / "on-animator.sh"
BUILD_PACKAGE = REPO_ROOT / "device" / "kobo" / "build-kobo-root.sh"
NICKELMENU_CONFIG = REPO_ROOT / "device" / "kobo" / "nickelmenu-config"
BUNDLED_SQLITE = REPO_ROOT / "device" / "kobo" / "sqlite3-armv7"

DEFAULT_ENDPOINT = "http://192.168.1.10:8083/kobo/testtoken/v1/library/1"
DEFAULT_BASE = "http://192.168.1.10:8083/kobo/testtoken"
DEFAULT_UUID = "84cb8856-4bc4-480f-9535-0d16295c5d5e"


def encode(value):
    """Match the launcher's byte-wise, uppercase urlencode helper."""
    return "".join(f"%{byte:02X}" for byte in value.encode("utf-8"))


def write_stub(path, body):
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def device(tmp_path):
    root = tmp_path / "device"
    addon = root / ".adds" / "calibre-web-chapters"
    addon.mkdir(parents=True)
    conf = root / ".kobo" / "Kobo" / "Kobo eReader.conf"
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text(f"api_endpoint={DEFAULT_ENDPOINT}\n", encoding="utf-8")
    db = root / ".kobo" / "KoboReader.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_text("stub database\n", encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    qndb_log = tmp_path / "qndb.log"
    wget_log = tmp_path / "wget.log"
    wget_post_log = tmp_path / "wget-post.log"
    sqlite_log = tmp_path / "sqlite.log"
    python_log = tmp_path / "python.log"

    write_stub(
        bin_dir / "sqlite3",
        "\n".join(
            [
                'printf "%s\\n" "$1" >> "$KOBO_SQLITE_LOG"',
                'printf "%s\\n" "$2" >> "$KOBO_SQLITE_LOG"',
                'case "$2" in',
                '    *ContentType=9*) printf "%s\\n" "$KOBO_SQLITE_CHAPTER_ROWS" ;;',
                '    *"FROM content WHERE ContentID LIKE"*) printf "%s\\n" "$KOBO_SQLITE_CHAPTER_ROWS" ;;',
                '    *) printf "%s\\n%s\\n%s\\n" "$FAKE_UUID" "$FAKE_TITLE" "$FAKE_LOCATION" ;;',
                "esac",
                'exit "${SQLITE_EXIT_CODE:-0}"',
            ]
        )
        + "\n",
    )
    write_stub(
        bin_dir / "python",
        "\n".join(
            [
                'printf "%s\\n" "-- python --" >> "$KOBO_PYTHON_LOG"',
                'for arg in "$@"; do',
                '    printf "%s\\n" "$arg" >> "$KOBO_PYTHON_LOG"',
                "done",
                'case "$2" in',
                '    *executescript*) exit 0 ;;',
                '    *) case "$4" in',
                '           *"FROM content WHERE ContentID LIKE"*) printf "%s\\n" "$KOBO_SQLITE_CHAPTER_ROWS" ;;',
                '           *) printf "%s\\n%s\\n%s\\n" "$FAKE_UUID" "$FAKE_TITLE" "$FAKE_LOCATION" ;;',
                '       esac ;;',
                'esac',
            ]
        )
        + "\n",
    )
    write_stub(
        bin_dir / "qndb",
        "\n".join(
            [
                'printf "%s\\n" "-- call --" >> "$KOBO_QNDB_LOG"',
                'for arg in "$@"; do',
                '    printf "%s\\n" "$arg" >> "$KOBO_QNDB_LOG"',
                "done",
                'if [ "$1" = "-s" ]; then',
                '    printf "%s\\n" "$KOBO_DIALOG_RESPONSE"',
                "fi",
                'exit "${QNDB_EXIT_CODE:-0}"',
            ]
        )
        + "\n",
    )
    write_stub(
        bin_dir / "wget",
        "\n".join(
            [
                'if [ "$1" = "--help" ]; then',
                '    [ "${WGET_POST_UNSUPPORTED:-0}" = "1" ] || printf -- "--post-data=STRING\\n"',
                '    exit 0',
                'fi',
                'for last do :; done',
                'printf "%s\\n" "$last" >> "$KOBO_WGET_LOG"',
                'case "$*" in',
                '    *--post-data*)',
                '        printf "%s\\n" "$last" >> "$KOBO_WPOST_LOG"',
                '        [ "${WGET_POST_TRANSPORT_FAIL:-0}" = "1" ] && exit 1',
                '        [ "${WGET_POST_UNSUPPORTED:-0}" = "1" ] && exit 1',
                '        if [ -n "${KOBO_API_RESPONSE:-}" ]; then printf "%s\\n" "$KOBO_API_RESPONSE"; else printf "saved=1\\nname=Native mark\\nlocation=chapter1.xhtml\\n"; fi',
                '        [ "${WGET_POST_FAIL_WITH_BODY:-0}" = "1" ] && exit 1',
                '        ;;',
                'esac',
                'case "$*" in',
                '    */chapters/*/api?*)',
                '        if [ -n "${KOBO_API_RESPONSE:-}" ]; then printf "%s\\n" "$KOBO_API_RESPONSE"; else printf "saved=1\\nname=Native mark\\nlocation=chapter1.xhtml\\n"; fi',
                '        ;;',
                '    */result?*)',
                '        if [ -n "${KOBO_RESULT_RESPONSE:-}" ]; then printf "%s\\n" "$KOBO_RESULT_RESPONSE"; else printf "saved=0\\n"; fi',
                '        ;;',
                '    *)',
                '        if [ -n "${KOBO_WGET_RESPONSE:-}" ]; then printf "%s\\n" "$KOBO_WGET_RESPONSE"; else printf \'{"served":true}\\n\'; fi',
                '        ;;',
                'esac',
                'exit "${WGET_EXIT_CODE:-0}"',
            ]
        )
        + "\n",
    )

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "KOBO_ADDON_DIR": str(addon),
            "KOBO_EREADER_CONF": str(conf),
            "KOBO_READER_DB": str(db),
            "KOBO_QNDB_LOG": str(qndb_log),
            "KOBO_WGET_LOG": str(wget_log),
            "KOBO_WPOST_LOG": str(wget_post_log),
            "KOBO_WGET_RESPONSE": "",
            "KOBO_RESULT_RESPONSE": "",
            "KOBO_API_RESPONSE": (
                "saved=1\nname=Native mark\nlocation=chapter1.xhtml"
            ),
            "KOBO_DIALOG_RESPONSE": "dlgConfirmTextInput Native mark",
            "WGET_EXIT_CODE": "0",
            "WGET_POST_FAIL_WITH_BODY": "0",
            "WGET_POST_TRANSPORT_FAIL": "0",
            "KOBO_RESULT_ATTEMPTS": "0",
            "KOBO_RESULT_INTERVAL": "0",
            "KOBO_SQLITE_LOG": str(sqlite_log),
            "KOBO_PYTHON_LOG": str(python_log),
            "KOBO_SQLITE_SYSTEM_PATHS": "",
            "KOBO_TEST_DB": str(db),
            "KOBO_SQLITE_CHAPTER_ROWS": "",
            "KOBO_TRACKER_EVENT_COUNTER": str(tmp_path / "tracker-event-counter"),
            "KOBO_TRACKER_SLEEP": "0",
            "KOBO_TRACKER_INIT_PIDFILE": str(tmp_path / "init-tracker.pid"),
            "FAKE_UUID": DEFAULT_UUID,
            "FAKE_TITLE": "Dracula",
            "FAKE_LOCATION": "chapter1.xhtml#kobo.1.1",
        }
    )
    return SimpleNamespace(
        env=env,
        addon=addon,
        conf=conf,
        db=db,
        bin_dir=bin_dir,
        qndb_log=qndb_log,
        wget_log=wget_log,
        wget_post_log=wget_post_log,
        sqlite_log=sqlite_log,
        python_log=python_log,
    )


def run_launcher(device, *args):
    return subprocess.run(
        ["sh", str(LAUNCHER), *args],
        env=device.env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def run_tracker(device, *args, timeout=2):
    return subprocess.run(
        ["sh", str(TRACKER), *args],
        env=device.env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def error_log(device):
    path = device.addon / "last-error.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def qndb_calls(device):
    if not device.qndb_log.exists():
        return []
    text = device.qndb_log.read_text(encoding="utf-8")
    return [
        block.strip().splitlines()
        for block in text.split("-- call --")
        if block.strip()
    ]


def wget_urls(device):
    if not device.wget_log.exists():
        return []
    return device.wget_log.read_text(encoding="utf-8").splitlines()


def wget_post_urls(device):
    if not device.wget_post_log.exists():
        return []
    return device.wget_post_log.read_text(encoding="utf-8").splitlines()


def sqlite_calls(device):
    if not device.sqlite_log.exists():
        return []
    calls = []
    for line in device.sqlite_log.read_text(encoding="utf-8").splitlines():
        if line == str(device.db):
            calls.append([line])
        elif calls:
            calls[-1].append(line)
    return calls


def assert_no_browser_call(device):
    assert not any(
        call[:3] == ["-m", "bwmOpenBrowser", "true"] for call in qndb_calls(device)
    )


def assert_browser_url(device, expected_url):
    url = qndb_calls(device)[0][3]
    prefix, separator, client = url.rpartition("&client=")
    assert separator
    assert re.fullmatch(r"[A-Za-z0-9_-]+", client)
    assert prefix == expected_url


def test_launcher_parses_config_and_opens_modal_browser(device):
    # Duplicate endpoint lines and CRLF line endings happen on real devices.
    device.conf.write_bytes(
        b"api_endpoint=" + DEFAULT_ENDPOINT.encode() + b"\r\n"
        b"api_endpoint=http://ignored/kobo/other\r\n"
    )
    device.env["FAKE_TITLE"] = "Dracula & Co / Page 1"
    device.env["FAKE_LOCATION"] = "OEBPS/chapter1.xhtml#kobo.1.1"

    result = run_launcher(device, "--browser")

    assert result.returncode == 0, result.stderr
    expected_url = (
        f"{DEFAULT_BASE}/chapters/{DEFAULT_UUID}"
        f"?location={encode('OEBPS/chapter1.xhtml#kobo.1.1')}"
    )
    calls = qndb_calls(device)
    assert len(calls) == 1
    assert calls[0][:3] == ["-m", "bwmOpenBrowser", "true"]
    assert_browser_url(device, expected_url)


def test_launcher_prefills_selected_text_in_form_url(device):
    selected = 'Page 12 & "the end"'

    result = run_launcher(device, "--browser", selected)

    assert result.returncode == 0, result.stderr
    expected_url = (
        f"{DEFAULT_BASE}/chapters/{DEFAULT_UUID}"
        f"?name={encode(selected)}"
        f"&location={encode('chapter1.xhtml#kobo.1.1')}"
    )
    assert_browser_url(device, expected_url)


def test_launcher_uses_native_dialog_and_api_by_default(device):
    selected = 'Page 12 & "the end"'
    device.env["KOBO_DIALOG_RESPONSE"] = "dlgConfirmTextInput Chapter twelve"

    result = run_launcher(device, selected)

    assert result.returncode == 0, result.stderr
    assert_no_browser_call(device)
    calls = qndb_calls(device)
    assert ["-m", "dlgConfirmCreate", "true"] in calls
    assert ["-m", "dlgConfirmSetTitle", "Add chapter mark"] in calls
    assert ["-m", "dlgConfirmSetAccept", "Save"] in calls
    assert ["-m", "dlgConfirmSetReject", "Cancel"] in calls
    assert ["-m", "dlgConfirmSetModal", "true"] in calls
    assert ["-m", "dlgConfirmSetLEPlaceholder", selected] in calls
    shows = [call for call in calls if call[:2] == ["-s", "dlgConfirmTextInput"]]
    assert len(shows) == 1
    assert shows[0][-2:] == ["-m", "dlgConfirmShow"]
    assert wget_post_urls(device) == [
        f"{DEFAULT_BASE}/chapters/{DEFAULT_UUID}/api"
    ]


def test_native_dialog_cancel_does_not_save(device):
    device.env["KOBO_DIALOG_RESPONSE"] = "dlgConfirmTextInput "

    result = run_launcher(device)

    assert result.returncode == 0, result.stderr
    assert_no_browser_call(device)
    assert not wget_post_urls(device)
    assert not any("INSERT INTO content" in line
                   for call in sqlite_calls(device) for line in call)


def test_native_api_failure_is_reported(device):
    device.env["KOBO_API_RESPONSE"] = "saved=0\nerror=Location is required"

    result = run_launcher(device)

    assert result.returncode == 1
    assert "Chapter could not be saved: Location is required" in error_log(device)
    assert not any("INSERT INTO content" in line
                   for call in sqlite_calls(device) for line in call)


def test_native_api_error_body_survives_nonzero_wget_exit(device):
    device.env["KOBO_API_RESPONSE"] = (
        "saved=0\nerror=That location is not a chapter in this book.")
    device.env["WGET_POST_FAIL_WITH_BODY"] = "1"

    result = run_launcher(device)

    assert result.returncode == 1
    assert ("Chapter could not be saved: That location is not a chapter in "
            "this book.") in error_log(device)
    assert not any(f"/chapters/{DEFAULT_UUID}/api?" in url
                   for url in wget_urls(device))
    assert not any("INSERT INTO content" in line
                   for call in sqlite_calls(device) for line in call)


def test_native_api_does_not_retry_failed_post_as_get(device):
    device.env["WGET_POST_TRANSPORT_FAIL"] = "1"

    result = run_launcher(device)

    assert result.returncode == 1
    assert "Could not contact calibre-web" in error_log(device)
    assert "not retrying to avoid duplicate chapters" in (
        device.addon / "last-error.log").read_text(encoding="utf-8")
    assert not any(f"/chapters/{DEFAULT_UUID}/api?" in url
                   for url in wget_urls(device))
    assert not any("INSERT INTO content" in line
                   for call in sqlite_calls(device) for line in call)


def test_native_api_retries_as_get_without_post_support(device):
    device.env["WGET_POST_UNSUPPORTED"] = "1"

    result = run_launcher(device)

    assert result.returncode == 0, result.stderr
    assert not wget_post_urls(device)
    assert any(f"/chapters/{DEFAULT_UUID}/api?" in url
               for url in wget_urls(device))


def test_native_qndb_failure_is_reported(device):
    device.env["QNDB_EXIT_CODE"] = "1"

    result = run_launcher(device)

    assert result.returncode == 1
    assert "qndb dlgConfirm failed" in error_log(device)
    assert not wget_post_urls(device)


def test_launcher_reads_current_book_from_kobo_database(device):
    result = run_launcher(device, "--browser")

    assert result.returncode == 0, result.stderr
    calls = sqlite_calls(device)
    assert len(calls) == 1
    assert calls[0][0] == str(device.db)
    query = calls[0][1]
    assert "ContentType=6" in query
    assert "COALESCE(NULLIF(Title,''),NULLIF(BookTitle,''),'')" in query
    assert "COALESCE(ChapterIDBookmarked,'')" in query
    assert "CASE WHEN ReadStatus=1 THEN 0 ELSE 1 END" in query
    assert "COALESCE(DateLastRead,'') DESC" in query
    assert "LIMIT 1;" in query


def test_launcher_prefers_bundled_sqlite_binary(device):
    bundled = device.addon / "sqlite3-armv7"
    write_stub(
        bundled,
        "\n".join(
            [
                'printf "bundled\\n" >> "$KOBO_SQLITE_LOG"',
                'printf "%s\\n%s\\n%s\\n" "$FAKE_UUID" "$FAKE_TITLE" "$FAKE_LOCATION"',
            ]
        )
        + "\n",
    )

    result = run_launcher(device)

    assert result.returncode == 0, result.stderr
    assert "bundled" in device.sqlite_log.read_text(encoding="utf-8")


def test_launcher_falls_back_to_python_sqlite3(device):
    (device.bin_dir / "sqlite3").unlink()
    for name in ("sh", "date", "mkdir", "sed", "head", "tr", "od", "rm"):
        source = shutil.which(name, path="/usr/bin:/bin")
        assert source is not None, f"missing host command: {name}"
        (device.bin_dir / name).symlink_to(source)
    device.env["PATH"] = str(device.bin_dir)

    result = run_launcher(device, "--browser")

    assert result.returncode == 0, error_log(device) or result.stderr
    python_log = device.python_log.read_text(encoding="utf-8")
    assert "-- python --" in python_log
    assert str(device.db) in python_log
    assert "ContentType=6" in python_log
    assert qndb_calls(device)[0][:3] == ["-m", "bwmOpenBrowser", "true"]


def test_launcher_skips_unusable_bundled_sqlite(device):
    write_stub(device.addon / "sqlite3-armv7", "exit 126\n")
    (device.bin_dir / "sqlite3").unlink()
    for name in ("sh", "date", "mkdir", "sed", "head", "tr", "od", "rm"):
        source = shutil.which(name, path="/usr/bin:/bin")
        assert source is not None, f"missing host command: {name}"
        (device.bin_dir / name).symlink_to(source)
    device.env["PATH"] = str(device.bin_dir)

    result = run_launcher(device)

    assert result.returncode == 0, error_log(device) or result.stderr
    assert "-- python --" in device.python_log.read_text(encoding="utf-8")


def test_launcher_skips_sigill_bundled_sqlite(device):
    write_stub(
        device.addon / "sqlite3-armv7",
        'printf "bundled-sigill\\n" >> "$KOBO_SQLITE_LOG"\nexit 132\n',
    )

    result = run_launcher(device)

    assert result.returncode == 0, error_log(device) or result.stderr
    assert "bundled-sigill" in device.sqlite_log.read_text(encoding="utf-8")
    assert any("ContentType=6" in call[1] for call in sqlite_calls(device))


def test_query_uses_book_title_and_prefers_currently_read_book(device):
    device.db.unlink()
    with sqlite3.connect(device.db) as connection:
        connection.execute(
            "CREATE TABLE content ("
            "ContentID TEXT, Title TEXT, BookTitle TEXT, "
            "ChapterIDBookmarked TEXT, ContentType INTEGER, "
            "ReadStatus INTEGER, DateLastRead TEXT)"
        )
        connection.executemany(
            "INSERT INTO content VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (DEFAULT_UUID, "Dracula", "", "chapter1.xhtml", 6, 1, "2024-01-01"),
                (
                    "11111111-1111-1111-1111-111111111111",
                    "Finished book",
                    "",
                    "chapter9.xhtml",
                    6,
                    2,
                    "2024-02-01",
                ),
                ("chapter-row", "Chapter title", "Dracula", "chapter2.xhtml", 9, 1, "2024-03-01"),
            ],
        )

    (device.bin_dir / "sqlite3").unlink()
    (device.bin_dir / "python").unlink()
    for name in ("sh", "date", "mkdir", "sed", "head", "tr", "od", "rm"):
        source = shutil.which(name, path="/usr/bin:/bin")
        assert source is not None, f"missing host command: {name}"
        (device.bin_dir / name).symlink_to(source)
    (device.bin_dir / "python").symlink_to(sys.executable)
    device.env["PATH"] = str(device.bin_dir)

    result = run_launcher(device, "--debug")

    assert result.returncode == 0, result.stderr
    debug_text = (device.addon / "debug.log").read_text(encoding="utf-8")
    assert f"uuid:     {DEFAULT_UUID}" in debug_text
    assert "title:    Dracula" in debug_text
    assert "location: chapter1.xhtml" in debug_text


def test_bundled_sqlite_binary_is_32_bit_arm(device):
    data = BUNDLED_SQLITE.read_bytes()

    assert data.startswith(b"\x7fELF\x01\x01\x01")
    assert struct.unpack_from("<H", data, 18)[0] == 40  # EM_ARM
    assert os.access(BUNDLED_SQLITE, os.X_OK)


def test_debug_mode_writes_parsed_values_without_opening_browser(device):
    result = run_launcher(device, "--debug")

    assert result.returncode == 0, result.stderr
    debug_text = (device.addon / "debug.log").read_text(encoding="utf-8")
    debug_lines = debug_text.splitlines()
    assert debug_lines[0].startswith("arch:     ") and debug_lines[0].split(":", 1)[1].strip()
    assert debug_lines[1].startswith("reader:   ") and debug_lines[1].split(":", 1)[1].strip()
    assert f"endpoint: {DEFAULT_ENDPOINT}" in debug_text
    assert f"base:     {DEFAULT_BASE}" in debug_text
    assert f"uuid:     {DEFAULT_UUID}" in debug_text
    assert "title:    Dracula" in debug_text
    assert "location: chapter1.xhtml#kobo.1.1" in debug_text
    assert (
        f"url:      {DEFAULT_BASE}/chapters/{DEFAULT_UUID}"
        f"?location={encode('chapter1.xhtml#kobo.1.1')}"
    ) in debug_text
    assert_no_browser_call(device)


def test_debug_mode_reports_selected_text(device):
    result = run_launcher(device, "--debug", "Selected heading")

    assert result.returncode == 0, result.stderr
    debug_text = (device.addon / "debug.log").read_text(encoding="utf-8")
    assert "name:     Selected heading" in debug_text
    assert (
        f"url:      {DEFAULT_BASE}/chapters/{DEFAULT_UUID}"
        f"?name={encode('Selected heading')}"
        f"&location={encode('chapter1.xhtml#kobo.1.1')}"
    ) in debug_text
    assert_no_browser_call(device)


def test_sideloaded_book_is_rejected_but_debug_still_works(device):
    device.env["FAKE_UUID"] = "/mnt/onboard/ebooks/Dracula.epub"

    result = run_launcher(device)

    assert result.returncode == 1
    assert "was not synced from calibre-web" in error_log(device)
    assert "ContentID=/mnt/onboard/ebooks/Dracula.epub" in error_log(device)
    assert_no_browser_call(device)

    debug_result = run_launcher(device, "--debug")
    assert debug_result.returncode == 0
    assert (device.addon / "debug.log").exists()


@pytest.mark.parametrize(
    ("conf_text", "expected_error"),
    [
        ("# no endpoint configured\n", "No api_endpoint in Kobo eReader.conf"),
        ("api_endpoint=not-a-kobo-url\n", "not a calibre-web Kobo URL"),
    ],
)
def test_missing_or_invalid_endpoint_fails_before_database_read(
    device, conf_text, expected_error
):
    device.conf.write_text(conf_text, encoding="utf-8")

    result = run_launcher(device)

    assert result.returncode == 1
    assert expected_error in error_log(device)
    assert not sqlite_calls(device)
    assert_no_browser_call(device)


def test_missing_config_and_database_are_reported(device):
    missing_conf = device.conf.with_name("missing.conf")
    device.env["KOBO_EREADER_CONF"] = str(missing_conf)
    result = run_launcher(device)
    assert result.returncode == 1
    assert "Kobo eReader.conf not found" in error_log(device)

    (device.addon / "last-error.log").unlink()
    device.env["KOBO_EREADER_CONF"] = str(device.conf)
    device.env["KOBO_READER_DB"] = str(device.db.with_name("missing.sqlite"))
    result = run_launcher(device)
    assert result.returncode == 1
    assert "KoboReader.sqlite not found" in error_log(device)
    assert_no_browser_call(device)


def test_sqlite_failure_is_reported(device):
    device.env["SQLITE_EXIT_CODE"] = "1"

    result = run_launcher(device)

    assert result.returncode == 1
    assert "Could not read KoboReader.sqlite" in error_log(device)
    assert_no_browser_call(device)


def test_missing_qndb_is_reported(device):
    (device.bin_dir / "qndb").unlink()
    if shutil.which("qndb", path=device.env["PATH"]) or any(
        Path(path).exists() for path in ("/usr/bin/qndb", "/usr/local/bin/qndb")
    ):
        pytest.skip("qndb is installed outside the test stub directory")

    result = run_launcher(device)

    assert result.returncode == 1
    assert "qndb not found" in error_log(device)
    assert not device.qndb_log.exists()


def test_qndb_failure_is_reported(device):
    device.env["QNDB_EXIT_CODE"] = "1"

    result = run_launcher(device, "--browser")

    assert result.returncode == 1
    assert "qndb bwmOpenBrowser failed" in error_log(device)


def test_nickelmenu_config_has_minimal_visible_entries():
    config = NICKELMENU_CONFIG.read_text(encoding="utf-8")
    script = "/mnt/onboard/.adds/calibre-web-chapters/add_chapter.sh"
    visible = [
        line.strip()
        for line in config.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]

    assert f"menu_item :reader :Add chapter mark :cmd_spawn :quiet:{script}" in visible
    assert (
        "menu_item :selection :Add chapter mark :cmd_spawn "
        f":quiet:{script} '{{1|S|$}}'" in visible
    )
    assert "menu_item :browser :Quit :nickel_misc :home" not in visible
    assert not any(":main :" in line for line in visible)
    assert "http://" not in config


def test_diagnostic_menu_entries_are_commented_out():
    config = NICKELMENU_CONFIG.read_text(encoding="utf-8")
    script = "/mnt/onboard/.adds/calibre-web-chapters"

    assert (
        f"# menu_item :main :Add chapter mark :cmd_spawn :quiet:{script}/add_chapter.sh"
        in config
    )
    assert (
        f"# menu_item :reader :Add chapter (browser) :cmd_spawn :quiet:"
        f"{script}/add_chapter.sh --browser" in config
    )
    assert (
        f"# menu_item :selection :Add chapter (browser) :cmd_spawn :quiet:"
        f"{script}/add_chapter.sh --browser '{{1|S|$}}'" in config
    )
    assert (
        "# menu_item :browser :Quit :nickel_misc :home" in config
    )
    assert (
        f"# menu_item :reader :Add chapter (debug reader) :cmd_spawn :quiet:"
        f"{script}/add_chapter.sh --debug" in config
    )
    assert (
        f"# menu_item :main :Reload page tracker :cmd_spawn :quiet:"
        f"{script}/track_page.sh --restart" in config
    )


def test_launcher_uses_tracker_chapter_when_state_is_fresh(device):
    (device.addon / "page-state.dat").write_text(
        "\n".join(
            [
                "view=ReadingView",
                "page=14",
                f"uuid={DEFAULT_UUID}",
                "title=Dracula",
                "last_page=14",
                "max_page=14",
                "resets=1",
                f"updated={int(time.time())}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    device.env["KOBO_SQLITE_CHAPTER_ROWS"] = "\n".join(
        [
            "chapter1.xhtml", "0", "10", "100",
            "chapter2.xhtml", "10", "10", "100",
            "chapter3.xhtml", "20", "10", "100",
        ]
    )
    device.env["FAKE_LOCATION"] = "OEBPS/chapter1.xhtml#kobo.1.1"

    result = run_launcher(device, "--browser")

    assert result.returncode == 0, result.stderr
    calls = sqlite_calls(device)
    assert len(calls) == 2
    assert f"ContentID LIKE '{DEFAULT_UUID}%'" in calls[0][1]
    assert "ContentType=9" in calls[1][1]
    expected_url = (
        f"{DEFAULT_BASE}/chapters/{DEFAULT_UUID}"
        f"?location={encode('chapter2.xhtml')}"
    )
    assert_browser_url(device, expected_url)


def test_launcher_removes_legacy_book_visible_runtime_files(device):
    (device.addon / "page-state.txt").write_text(
        "\n".join([
            "view=ReadingView",
            "page=14",
            f"uuid={DEFAULT_UUID}",
            "title=Dracula",
            "last_page=14",
            "max_page=14",
            "resets=1",
            f"updated={int(time.time())}",
        ]) + "\n",
        encoding="utf-8",
    )
    (device.addon / "debug.txt").write_text("old debug\n", encoding="utf-8")
    (device.addon / "current-book.txt").write_text("stale query\n", encoding="utf-8")

    result = run_launcher(device, "--debug")

    assert result.returncode == 0, result.stderr
    assert not (device.addon / "page-state.txt").exists()
    assert not (device.addon / "debug.txt").exists()
    assert not (device.addon / "current-book.txt").exists()
    assert (device.addon / "page-state.dat").exists()
    assert (device.addon / "debug.log").exists()


def test_launcher_ignores_stale_tracker_state(device):
    (device.addon / "page-state.dat").write_text(
        "\n".join(
            [
                "view=ReadingView",
                "page=99",
                f"uuid={DEFAULT_UUID}",
                "title=Dracula",
                "last_page=99",
                "max_page=99",
                "resets=9",
                "updated=0",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = run_launcher(device, "--browser")

    assert result.returncode == 0, result.stderr
    assert len(sqlite_calls(device)) == 1
    expected_url = (
        f"{DEFAULT_BASE}/chapters/{DEFAULT_UUID}"
        f"?location={encode('chapter1.xhtml#kobo.1.1')}"
    )
    assert_browser_url(device, expected_url)


def test_launcher_uses_idle_tracker_state_while_tracker_is_alive(device):
    tracker = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", "track_page.sh"])
    try:
        (device.addon / "track_page.pid").write_text(
            f"{tracker.pid}\n", encoding="utf-8")
        (device.addon / "page-state.dat").write_text(
            "\n".join([
                "view=ReadingView",
                "page=14",
                f"uuid={DEFAULT_UUID}",
                "title=Dracula",
                "last_page=14",
                "max_page=14",
                "resets=1",
                f"updated={int(time.time()) - 400}",
            ]) + "\n",
            encoding="utf-8",
        )
        device.env["KOBO_SQLITE_CHAPTER_ROWS"] = "\n".join(
            ["chapter1.xhtml", "0", "10", "100",
             "chapter2.xhtml", "10", "10", "100"])
        device.env["FAKE_LOCATION"] = "OEBPS/chapter1.xhtml#kobo.1.1"

        result = run_launcher(device, "--browser")

        assert result.returncode == 0, result.stderr
        calls = sqlite_calls(device)
        assert len(calls) == 2
        expected_url = (
            f"{DEFAULT_BASE}/chapters/{DEFAULT_UUID}"
            f"?location={encode('chapter2.xhtml')}"
        )
        assert_browser_url(device, expected_url)
    finally:
        tracker.terminate()
        tracker.wait(timeout=5)


def test_tracker_records_page_events_and_chapter_resets(device):
    write_stub(
        device.bin_dir / "qndb",
        "\n".join(
            [
                'if [ "$1" = "-m" ]; then',
                '    printf "HomePageView\\n"',
                "    exit 0",
                "fi",
                'counter=${KOBO_TRACKER_EVENT_COUNTER}',
                'n=$(cat "$counter" 2>/dev/null || printf 0)',
                'n=$((n + 1))',
                'printf "%s" "$n" > "$counter"',
                'case "$n" in',
                "    1) printf 'rvPageChanged 12\\n' ;;",
                "    2) printf 'rvPageChanged 13\\n' ;;",
                "    3) printf 'rvPageChanged 1\\n' ;;",
                "    4) printf 'ndbViewChanged HomePageView\\n' ;;",
                "esac",
                "exit 0",
            ]
        )
        + "\n",
    )

    with pytest.raises(subprocess.TimeoutExpired):
        run_tracker(device)

    state = {}
    for line in (device.addon / "page-state.dat").read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        state[key] = value
    assert state["view"] == "HomePageView"
    assert state["page"] == "1"
    assert state["last_page"] == "1"
    assert state["max_page"] == "1"
    assert state["resets"] == "1"
    assert state["updated"].isdigit()


def test_tracker_ignores_ordinary_backward_page_turns(device):
    write_stub(
        device.bin_dir / "qndb",
        "\n".join([
            'if [ "$1" = "-m" ]; then',
            '    printf "HomePageView\\n"',
            "    exit 0",
            "fi",
            'counter=${KOBO_TRACKER_EVENT_COUNTER}',
            'n=$(cat "$counter" 2>/dev/null || printf 0)',
            'n=$((n + 1))',
            'printf "%s" "$n" > "$counter"',
            'case "$n" in',
            "    1) printf 'rvPageChanged 1\\n' ;;",
            "    2) printf 'rvPageChanged 2\\n' ;;",
            "    3) printf 'rvPageChanged 3\\n' ;;",
            "    4) printf 'rvPageChanged 2\\n' ;;",
            "    5) printf 'rvPageChanged 1\\n' ;;",
            "esac",
            "exit 0",
        ]) + "\n",
    )

    with pytest.raises(subprocess.TimeoutExpired):
        run_tracker(device)

    state = {}
    for line in (device.addon / "page-state.dat").read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        state[key] = value
    assert state["page"] == "1"
    assert state["last_page"] == "1"
    assert state["max_page"] == "3"
    assert state["resets"] == "0"


def test_tracker_renames_legacy_page_state(device):
    (device.addon / "page-state.txt").write_text(
        "\n".join([
            "view=ReadingView",
            "page=12",
            f"uuid={DEFAULT_UUID}",
            "title=Dracula",
            "last_page=12",
            "max_page=12",
            "resets=3",
            "updated=0",
        ]) + "\n",
        encoding="utf-8",
    )
    write_stub(
        device.bin_dir / "qndb",
        "\n".join([
            'if [ "$1" = "-m" ]; then',
            '    printf "ReadingView\\n"',
            "    exit 0",
            "fi",
            "printf 'rvPageChanged 3\\n'",
        ]) + "\n",
    )

    with pytest.raises(subprocess.TimeoutExpired):
        run_tracker(device)

    assert not (device.addon / "page-state.txt").exists()
    assert not list(device.addon.glob("*.txt"))
    state = {}
    for line in (device.addon / "page-state.dat").read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        state[key] = value
    assert state["view"] == "ReadingView"
    assert state["uuid"] == DEFAULT_UUID
    assert state["page"] == "3"


def test_tracker_captures_current_book_when_reader_opens(device):
    write_stub(
        device.bin_dir / "qndb",
        "\n".join(
            [
                'if [ "$1" = "-m" ]; then',
                '    printf "ReadingView\\n"',
                "    exit 0",
                "fi",
                "printf 'rvPageChanged 3\\n'",
            ]
        )
        + "\n",
    )

    with pytest.raises(subprocess.TimeoutExpired):
        run_tracker(device)

    state = {}
    for line in (device.addon / "page-state.dat").read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        state[key] = value
    assert state["view"] == "ReadingView"
    assert state["uuid"] == DEFAULT_UUID
    assert state["title"] == "Dracula"
    assert state["page"] == "3"
    assert any("ContentType=6" in call[1] for call in sqlite_calls(device))


def test_tracker_recaptures_book_when_restarted_in_reader(device):
    old_uuid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    (device.addon / "page-state.dat").write_text(
        "\n".join([
            "view=ReadingView",
            "page=12",
            f"uuid={old_uuid}",
            "title=Old book",
            "last_page=12",
            "max_page=12",
            "resets=3",
            "updated=0",
        ]) + "\n",
        encoding="utf-8",
    )
    write_stub(
        device.bin_dir / "qndb",
        "\n".join([
            'if [ "$1" = "-m" ]; then',
            '    printf "ReadingView\\n"',
            "    exit 0",
            "fi",
            "printf 'rvPageChanged 3\\n'",
        ]) + "\n",
    )

    with pytest.raises(subprocess.TimeoutExpired):
        run_tracker(device)

    state = {}
    for line in (device.addon / "page-state.dat").read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        state[key] = value
    assert state["view"] == "ReadingView"
    assert state["uuid"] == DEFAULT_UUID
    assert state["title"] == "Dracula"
    assert state["page"] == "3"
    assert state["last_page"] == "3"
    assert state["max_page"] == "3"
    assert state["resets"] == "0"
    assert any("ContentType=6" in call[1] for call in sqlite_calls(device))


def test_tracker_keeps_counters_when_restarted_on_same_book(device):
    (device.addon / "page-state.dat").write_text(
        "\n".join([
            "view=ReadingView",
            "page=12",
            f"uuid={DEFAULT_UUID}",
            "title=Dracula",
            "last_page=12",
            "max_page=12",
            "resets=3",
            "updated=0",
        ]) + "\n",
        encoding="utf-8",
    )
    write_stub(
        device.bin_dir / "qndb",
        "\n".join([
            'if [ "$1" = "-m" ]; then',
            '    printf "ReadingView\\n"',
            "    exit 0",
            "fi",
            "printf 'rvPageChanged 13\\n'",
        ]) + "\n",
    )

    with pytest.raises(subprocess.TimeoutExpired):
        run_tracker(device)

    state = {}
    for line in (device.addon / "page-state.dat").read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        state[key] = value
    assert state["uuid"] == DEFAULT_UUID
    assert state["page"] == "13"
    assert state["last_page"] == "13"
    assert state["max_page"] == "13"
    assert state["resets"] == "3"
    assert state["updated"] != "0"


def test_tracker_falls_back_when_bundled_sqlite_dies_with_sigill(device):
    write_stub(
        device.addon / "sqlite3-armv7",
        'printf "bundled-sigill\\n" >> "$KOBO_SQLITE_LOG"\nexit 132\n',
    )
    write_stub(
        device.bin_dir / "qndb",
        "\n".join(
            [
                'if [ "$1" = "-m" ]; then',
                '    printf "ReadingView\\n"',
                "    exit 0",
                "fi",
                "printf 'rvPageChanged 4\\n'",
            ]
        )
        + "\n",
    )

    with pytest.raises(subprocess.TimeoutExpired):
        run_tracker(device)

    state = {}
    for line in (device.addon / "page-state.dat").read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        state[key] = value
    assert state["uuid"] == DEFAULT_UUID
    assert "bundled-sigill" in device.sqlite_log.read_text(encoding="utf-8")
    assert any("ContentType=6" in call[1] for call in sqlite_calls(device))


def test_tracker_resubscribes_immediately_after_events(device):
    write_stub(
        device.bin_dir / "qndb",
        "\n".join(
            [
                'printf "%s\\n" "-- call --" >> "$KOBO_QNDB_LOG"',
                'for arg in "$@"; do',
                '    printf "%s\\n" "$arg" >> "$KOBO_QNDB_LOG"',
                "done",
                'if [ "$1" = "-m" ]; then',
                '    printf "ReadingView\\n"',
                "    exit 0",
                "fi",
                'counter=${KOBO_TRACKER_EVENT_COUNTER}',
                'n=$(cat "$counter" 2>/dev/null || printf 0)',
                'n=$((n + 1))',
                'printf "%s" "$n" > "$counter"',
                "printf 'rvPageChanged %s\\n' \"$((10 + n))\"",
            ]
        )
        + "\n",
    )
    # A long sleep makes the pre-fix loop miss the second subscription.
    device.env["KOBO_TRACKER_SLEEP"] = "30"

    with pytest.raises(subprocess.TimeoutExpired):
        run_tracker(device, timeout=1)

    subscriptions = [
        call for call in qndb_calls(device) if call[:1] == ["-s"]]
    assert len(subscriptions) >= 2


def test_tracker_reload_keeps_init_pidfile_in_sync(device):
    init_pidfile = Path(device.env["KOBO_TRACKER_INIT_PIDFILE"])
    init_pidfile.write_text("999999\n", encoding="utf-8")
    (device.addon / "track_page.pid").write_text("999998\n", encoding="utf-8")
    device.env["KOBO_TRACKER_SLEEP"] = "30"

    with pytest.raises(subprocess.TimeoutExpired):
        run_tracker(device, "--restart", timeout=1)

    tracker_pid = (device.addon / "track_page.pid").read_text(
        encoding="utf-8").strip()
    assert tracker_pid.isdigit()
    assert tracker_pid not in {"999998", "999999"}
    assert init_pidfile.read_text(encoding="utf-8").strip() == tracker_pid


def test_tracker_reload_stops_existing_tracker_before_starting_replacement(device):
    old_tracker = subprocess.Popen(
        ["sh", str(TRACKER)],
        env=device.env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    addon_pidfile = device.addon / "track_page.pid"
    init_pidfile = Path(device.env["KOBO_TRACKER_INIT_PIDFILE"])

    try:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if addon_pidfile.exists():
                pid_text = addon_pidfile.read_text(encoding="utf-8").strip()
                if pid_text.isdigit():
                    break
            if old_tracker.poll() is not None:
                pytest.fail(f"old tracker exited early: {old_tracker.stderr.read()!r}")
            time.sleep(0.02)
        else:
            pytest.fail("old tracker never wrote its PID file")

        old_pid = int(pid_text)
        assert old_pid == old_tracker.pid
        init_pidfile.write_text(f"{old_pid}\n", encoding="utf-8")
        device.env["KOBO_TRACKER_SLEEP"] = "30"

        with pytest.raises(subprocess.TimeoutExpired):
            run_tracker(device, "--restart", timeout=10)
        assert old_tracker.poll() is not None

        new_pid = addon_pidfile.read_text(encoding="utf-8").strip()
        assert new_pid.isdigit()
        assert int(new_pid) != old_pid
        assert init_pidfile.read_text(encoding="utf-8").strip() == new_pid
    finally:
        if old_tracker.poll() is None:
            old_tracker.kill()
            old_tracker.wait()


def test_tracker_subscription_is_time_bounded(device):
    device.env["KOBO_TRACKER_SLEEP"] = "30"

    with pytest.raises(subprocess.TimeoutExpired):
        run_tracker(device, timeout=1)

    subscriptions = [
        call for call in qndb_calls(device) if call[:1] == ["-s"]]
    assert subscriptions
    for call in subscriptions:
        assert "-t" in call
        assert call[call.index("-t") + 1] == "5000"


def test_tracker_reload_ignores_unrelated_live_pid(device):
    unrelated = subprocess.Popen(["sleep", "30"])
    init_pidfile = Path(device.env["KOBO_TRACKER_INIT_PIDFILE"])
    init_pidfile.write_text(f"{unrelated.pid}\n", encoding="utf-8")
    device.env["KOBO_TRACKER_SLEEP"] = "30"

    try:
        with pytest.raises(subprocess.TimeoutExpired):
            run_tracker(device, "--restart", timeout=10)
        assert unrelated.poll() is None

        tracker_pid = (device.addon / "track_page.pid").read_text(
            encoding="utf-8").strip()
        assert tracker_pid.isdigit()
        assert int(tracker_pid) != unrelated.pid
        assert init_pidfile.read_text(encoding="utf-8").strip() == tracker_pid
    finally:
        if unrelated.poll() is None:
            unrelated.kill()
            unrelated.wait()


def test_init_script_restart_waits_for_old_tracker(device):
    # init.d starts the installed, executable copy rather than the source file.
    installed_tracker = device.addon / "track_page.sh"
    shutil.copy2(TRACKER, installed_tracker)
    installed_tracker.chmod(0o755)
    old_tracker = subprocess.Popen(
        ["sh", str(installed_tracker)],
        env=device.env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    addon_pidfile = device.addon / "track_page.pid"
    init_pidfile = Path(device.env["KOBO_TRACKER_INIT_PIDFILE"])

    try:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if init_pidfile.exists() and init_pidfile.read_text(encoding="utf-8").strip().isdigit():
                break
            time.sleep(0.02)
        else:
            pytest.fail("old tracker never wrote its PID file")
        old_pid = old_tracker.pid

        result = subprocess.run(
            ["sh", str(INIT_SCRIPT), "restart"],
            env=device.env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert old_tracker.poll() is not None

        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if addon_pidfile.exists():
                new_pid = addon_pidfile.read_text(encoding="utf-8").strip()
                if new_pid.isdigit() and int(new_pid) != old_pid:
                    break
            time.sleep(0.02)
        else:
            pytest.fail("replacement tracker never wrote its PID file")
        assert init_pidfile.read_text(encoding="utf-8").strip() == new_pid
    finally:
        if old_tracker.poll() is None:
            old_tracker.kill()
            old_tracker.wait()
        run_tracker(device, "--stop", timeout=5)


def test_launcher_stops_when_server_does_not_serve_book(device):
    device.env["KOBO_WGET_RESPONSE"] = '{"served":false,"error":"missing"}'

    result = run_launcher(device)

    assert result.returncode == 1
    assert "not in this calibre-web library" in error_log(device)
    assert_no_browser_call(device)
    urls = wget_urls(device)
    assert len(urls) == 1
    assert urls[0].endswith("&check=1")


def test_launcher_reports_when_server_is_unreachable(device):
    device.env["WGET_EXIT_CODE"] = "1"

    result = run_launcher(device)

    assert result.returncode == 1
    assert "Could not contact calibre-web" in error_log(device)
    assert_no_browser_call(device)


def kepub_sqlite_rows():
    return "\n".join(
        [
            f"{DEFAULT_UUID}!OEBPS!chapter1.xhtml-1", "899",
            "application/x-kobo-epub+zip", DEFAULT_UUID, "Dracula",
            "0", "1", "", "", "device-user",
            f"{DEFAULT_UUID}!OEBPS!chapter1.xhtml", "9",
            "application/xhtml+xml", DEFAULT_UUID, "Dracula",
            "0", "1", "", "chapter1.xhtml", "device-user",
        ]
    )


def test_launcher_adds_local_toc_row_after_successful_save(device):
    device.db.write_bytes(b"")
    with sqlite3.connect(device.db) as connection:
        connection.execute(
            """
            CREATE TABLE content (
                ContentID TEXT PRIMARY KEY,
                ContentType TEXT,
                MimeType TEXT,
                BookID TEXT,
                BookTitle TEXT,
                Title TEXT,
                Attribution TEXT,
                adobe_location TEXT,
                IsEncrypted BOOL,
                FirstTimeReading BOOL,
                ParagraphBookmarked INTEGER,
                BookmarkWordOffset INTEGER,
                VolumeIndex INTEGER,
                ___NumPages INTEGER,
                ReadStatus INTEGER,
                ___UserID TEXT NOT NULL,
                ___FileOffset INTEGER,
                ___FileSize INTEGER,
                ___PercentRead INTEGER,
                Depth INTEGER,
                ChapterIDBookmarked TEXT,
                NumShortcovers INTEGER,
                DateModified TEXT
            )
            """
        )
        connection.execute(
            "INSERT INTO content (ContentID, ContentType, ___UserID, "
            "NumShortcovers, ChapterIDBookmarked) "
            "VALUES (?, '6', 'device-user', 2, 'OEBPS/chapter1.xhtml#kobo.1.1')",
            (DEFAULT_UUID,))
        connection.execute(
            "INSERT INTO content (ContentID, ContentType, MimeType, ___UserID, "
            "VolumeIndex) VALUES (?, '899', 'application/x-kobo-epub+zip', "
            "'device-user', 0)",
            (f"{DEFAULT_UUID}!OEBPS!chapter1.xhtml-1",))
        connection.execute(
            "INSERT INTO content (ContentID, ContentType, MimeType, ___UserID, "
            "VolumeIndex) VALUES (?, '9', 'application/xhtml+xml', "
            "'device-user', 0)",
            (f"{DEFAULT_UUID}!OEBPS!chapter1.xhtml",))
    device.env["KOBO_SQLITE_CHAPTER_ROWS"] = kepub_sqlite_rows()
    device.env["KOBO_RESULT_ATTEMPTS"] = "2"
    device.env["KOBO_RESULT_INTERVAL"] = "0"
    device.env["KOBO_RESULT_RESPONSE"] = (
        "saved=1\nname=Page 12\nlocation=OEBPS/chapter1.xhtml")

    result = run_launcher(device, "--browser")

    assert result.returncode == 0, result.stderr
    urls = wget_urls(device)
    assert any(url.endswith("&check=1") for url in urls)
    assert any("/result?client=" in url for url in urls)

    toasts = [call[3] for call in qndb_calls(device)
              if call[:3] == ["-m", "mwcToast", "4000"]]
    assert not any("Chapter mark added" in toast for toast in toasts)

    writes = [call for call in sqlite_calls(device)
              if any("INSERT INTO content" in line for line in call)]
    assert len(writes) == 1
    sql = "\n".join(writes[0][1:])
    assert f"'{DEFAULT_UUID}!OEBPS!chapter1.xhtml-1'" in sql
    assert "899" in sql
    assert "'Page 12'" in sql
    assert "NULLIF('" + DEFAULT_UUID + "!OEBPS!chapter1.xhtml','')" in sql
    assert ("CREATE TEMP TABLE cw_chapter_template AS SELECT * FROM content"
            in sql)
    assert ("INSERT INTO content SELECT * FROM cw_chapter_template WHERE NOT EXISTS"
            in sql)
    assert "NumShortcovers" not in sql
    assert "ContentType = 6" not in sql

    with sqlite3.connect(device.db) as connection:
        connection.executescript(sql)
        row = connection.execute(
            "SELECT ContentType, MimeType, BookID, Title, adobe_location, "
            "___UserID, ChapterIDBookmarked FROM content WHERE ContentID = ?",
            (f"{DEFAULT_UUID}!OEBPS!chapter1.xhtml-1",),
        ).fetchone()
        book_row = connection.execute(
            "SELECT NumShortcovers, ChapterIDBookmarked FROM content "
            "WHERE ContentID = ?", (DEFAULT_UUID,),
        ).fetchone()
    assert row == (
        "899", "application/x-kobo-epub+zip", DEFAULT_UUID, "Page 12", None,
        "device-user", f"{DEFAULT_UUID}!OEBPS!chapter1.xhtml",
    )
    assert book_row == (
        2, "OEBPS/chapter1.xhtml#kobo.1.1",
    )


def test_native_flow_uses_server_normalized_values_for_local_row(device):
    device.env["KOBO_SQLITE_CHAPTER_ROWS"] = kepub_sqlite_rows()
    device.env["KOBO_API_RESPONSE"] = (
        "saved=1\nname=Server name\nlocation=OEBPS/chapter1.xhtml")

    result = run_launcher(device)

    assert result.returncode == 0, result.stderr
    assert_no_browser_call(device)
    assert wget_post_urls(device) == [
        f"{DEFAULT_BASE}/chapters/{DEFAULT_UUID}/api"
    ]
    urls = wget_urls(device)
    assert any(url.endswith("&check=1") for url in urls)
    assert not any("/result?client=" in url for url in urls)
    writes = [call for call in sqlite_calls(device)
              if any("INSERT INTO content" in line for line in call)]
    assert len(writes) == 1
    sql = "\n".join(writes[0][1:])
    assert "'Server name'" in sql
    assert f"NULLIF('{DEFAULT_UUID}!OEBPS!chapter1.xhtml','')" in sql


def test_launcher_preserves_nested_kepub_path_in_new_toc_row(device):
    target = "Text/kcc-0016-kcc-x.xhtml"
    native_id = f"{DEFAULT_UUID}!OEBPS!Text/kcc-0001-kcc-x.xhtml-1"
    content_id = f"{DEFAULT_UUID}!OEBPS!{target}"
    expected_id = f"{content_id}-1"
    device.db.write_bytes(b"")
    with sqlite3.connect(device.db) as connection:
        connection.execute(
            """
            CREATE TABLE content (
                ContentID TEXT PRIMARY KEY,
                ContentType TEXT,
                MimeType TEXT,
                BookID TEXT,
                BookTitle TEXT,
                Title TEXT,
                Attribution TEXT,
                adobe_location TEXT,
                IsEncrypted BOOL,
                FirstTimeReading BOOL,
                ParagraphBookmarked INTEGER,
                BookmarkWordOffset INTEGER,
                VolumeIndex INTEGER,
                ___NumPages INTEGER,
                ReadStatus INTEGER,
                ___UserID TEXT NOT NULL,
                ___FileOffset INTEGER,
                ___FileSize INTEGER,
                ___PercentRead INTEGER,
                Depth INTEGER,
                ChapterIDBookmarked TEXT,
                NumShortcovers INTEGER,
                DateModified TEXT
            )
            """
        )
        connection.execute(
            "INSERT INTO content (ContentID, ContentType, MimeType, ___UserID, "
            "Title, VolumeIndex, Depth, ChapterIDBookmarked) "
            "VALUES (?, '899', 'application/x-kobo-epub+zip', 'device-user', "
            "'Existing', 4, 1, ?)",
            (native_id, f"{DEFAULT_UUID}!OEBPS!Text/kcc-0001-kcc-x.xhtml"))
        connection.execute(
            "INSERT INTO content (ContentID, ContentType, MimeType, ___UserID, "
            "VolumeIndex) VALUES (?, '9', 'application/xhtml+xml', "
            "'device-user', 16)", (content_id,))
        connection.execute(
            "INSERT INTO content (ContentID, ContentType, MimeType, ___UserID, "
            "VolumeIndex, DateModified) "
            "VALUES (?, '899', 'application/x-kobo-epub+zip', '', 99, "
            "'0000-00-00T00:00:00.000')", (f"{content_id}-99",))

    device.env["KOBO_SQLITE_CHAPTER_ROWS"] = "\n".join([
        native_id, "899", "application/x-kobo-epub+zip", DEFAULT_UUID,
        "Dracula", "4", "1",
        f"{DEFAULT_UUID}!OEBPS!Text/kcc-0001-kcc-x.xhtml", "", "device-user",
        content_id, "9", "application/xhtml+xml", DEFAULT_UUID, "Dracula",
        "16", "0", "", "", "device-user",
    ])
    device.env["KOBO_RESULT_ATTEMPTS"] = "2"
    device.env["KOBO_RESULT_INTERVAL"] = "0"
    device.env["KOBO_RESULT_RESPONSE"] = (
        f"saved=1\nname=New mark\nlocation={target}#kobo.1.1")

    result = run_launcher(device, "--browser")

    assert result.returncode == 0, result.stderr
    calls = sqlite_calls(device)
    cleanup = [call for call in calls
               if any("DELETE FROM content" in line for line in call)]
    writes = [call for call in calls
              if any("INSERT INTO content" in line for line in call)]
    assert cleanup
    assert len(writes) == 1
    sql = "\n".join(writes[0][1:])
    assert f"'{expected_id}'" in sql
    assert f"NULLIF('{content_id}','')" in sql
    assert "application/x-kobo-epub+zip" in sql
    assert "application/xhtml+xml" not in sql
    assert "Text!kcc-0016" not in sql
    assert "VolumeIndex = 5" in sql

    with sqlite3.connect(device.db) as connection:
        connection.executescript("\n".join(cleanup[0][1:]))
        connection.executescript(sql)
        row = connection.execute(
            "SELECT ContentType, MimeType, Title, VolumeIndex, Depth, "
            "ChapterIDBookmarked, ___UserID FROM content WHERE ContentID = ?",
            (expected_id,)).fetchone()
        stale = connection.execute(
            "SELECT COUNT(*) FROM content WHERE ContentID = ?",
            (f"{content_id}-99",)).fetchone()[0]

    assert row == (
        "899", "application/x-kobo-epub+zip", "New mark", 5, 1, content_id,
        "device-user",
    )
    assert stale == 0


def test_launcher_rejects_unknown_chapter_location(device):
    native_id = f"{DEFAULT_UUID}!OEBPS!Text/kcc-0001-kcc-x.xhtml-1"
    device.db.write_text("stub database\n", encoding="utf-8")
    device.env["KOBO_SQLITE_CHAPTER_ROWS"] = "\n".join([
        native_id, "899", "application/x-kobo-epub+zip", DEFAULT_UUID,
        "Dracula", "4", "1",
        f"{DEFAULT_UUID}!OEBPS!Text/kcc-0001-kcc-x.xhtml", "", "device-user",
    ])
    device.env["KOBO_RESULT_ATTEMPTS"] = "2"
    device.env["KOBO_RESULT_INTERVAL"] = "0"
    device.env["KOBO_RESULT_RESPONSE"] = (
        "saved=1\nname=Bogus\nlocation=Text/not-in-book.xhtml")

    result = run_launcher(device, "--browser")

    assert result.returncode == 0, result.stderr
    assert not any("INSERT INTO content" in line
                   for call in sqlite_calls(device) for line in call)
    toasts = [call[3] for call in qndb_calls(device)
              if call[:3] == ["-m", "mwcToast", "4000"]]
    assert toasts[-1] == "Saved, but reader chapter list could not be updated"


def test_launcher_reuses_toc_row_and_strips_location_fragment(device):
    device.db.write_bytes(b"")
    target_id = f"{DEFAULT_UUID}!OEBPS!chapter1.xhtml-1"
    target_base = f"{DEFAULT_UUID}!OEBPS!chapter1.xhtml"
    with sqlite3.connect(device.db) as connection:
        connection.execute(
            """
            CREATE TABLE content (
                ContentID TEXT PRIMARY KEY,
                ContentType TEXT,
                MimeType TEXT,
                BookID TEXT,
                BookTitle TEXT,
                Title TEXT,
                Attribution TEXT,
                adobe_location TEXT,
                IsEncrypted BOOL,
                FirstTimeReading BOOL,
                ParagraphBookmarked INTEGER,
                BookmarkWordOffset INTEGER,
                VolumeIndex INTEGER,
                ___NumPages INTEGER,
                ReadStatus INTEGER,
                ___UserID TEXT NOT NULL,
                ___FileOffset INTEGER,
                ___FileSize INTEGER,
                ___PercentRead INTEGER,
                Depth INTEGER,
                ChapterIDBookmarked TEXT,
                NumShortcovers INTEGER,
                DateModified TEXT
            )
            """
        )
        connection.execute(
            "INSERT INTO content (ContentID, ContentType, ___UserID, "
            "NumShortcovers, ChapterIDBookmarked) "
            "VALUES (?, '6', 'device-user', 2, ?)",
            (DEFAULT_UUID, "OEBPS/chapter1.xhtml#kobo.1.1"))
        connection.execute(
            "INSERT INTO content (ContentID, ContentType, MimeType, ___UserID, "
            "Title, VolumeIndex, Depth, ChapterIDBookmarked, ___PercentRead) "
            "VALUES (?, '899', 'application/x-kobo-epub+zip', 'device-user', "
            "'Old mark', 0, 1, ?, 42)",
            (target_id, target_base))
        connection.execute(
            "INSERT INTO content (ContentID, ContentType, MimeType, ___UserID, "
            "VolumeIndex) VALUES (?, '9', 'application/xhtml+xml', "
            "'device-user', 0)",
            (target_base,))
        connection.execute(
            "INSERT INTO content (ContentID, ContentType, MimeType, ___UserID, "
            "Title, VolumeIndex, Depth, ChapterIDBookmarked, DateModified) "
            "VALUES (?, '899', 'application/x-kobo-epub+zip', '', 'Stale mark', "
            "99, 1, ?, '0000-00-00T00:00:00.000')",
            (f"{DEFAULT_UUID}!OEBPS!chapter9.xhtml-99",
             f"{DEFAULT_UUID}!OEBPS!chapter9.xhtml"))

    device.env["KOBO_SQLITE_CHAPTER_ROWS"] = "\n".join([
        target_id, "899", "application/x-kobo-epub+zip", DEFAULT_UUID,
        "Dracula", "0", "1", target_base, "", "device-user",
        target_base, "9", "application/xhtml+xml", DEFAULT_UUID,
        "Dracula", "0", "1", "", "chapter1.xhtml", "device-user",
    ])
    device.env["KOBO_RESULT_ATTEMPTS"] = "2"
    device.env["KOBO_RESULT_INTERVAL"] = "0"
    device.env["KOBO_RESULT_RESPONSE"] = (
        "saved=1\nname=Fresh mark\n"
        "location=OEBPS/chapter1.xhtml#kobo.1.1")

    result = run_launcher(device, "--browser")

    assert result.returncode == 0, result.stderr
    calls = sqlite_calls(device)
    cleanup = [call for call in calls
               if any("DELETE FROM content" in line for line in call)]
    writes = [call for call in calls
              if any("UPDATE content SET" in line for line in call)]
    assert cleanup
    assert writes
    sql = "\n".join(writes[-1][1:])
    assert f"WHERE ContentID = '{target_id}'" in sql
    assert "#" not in sql
    assert "chapter9.xhtml-99" not in sql

    with sqlite3.connect(device.db) as connection:
        connection.executescript("\n".join(cleanup[0][1:]))
        connection.executescript(sql)
        row = connection.execute(
            "SELECT Title, VolumeIndex, ChapterIDBookmarked, ___PercentRead, "
            "___UserID, DateModified FROM content WHERE ContentID = ?",
            (target_id,)).fetchone()
        stale = connection.execute(
            "SELECT COUNT(*) FROM content WHERE ContentID LIKE ?",
            (f"{DEFAULT_UUID}!OEBPS!chapter9%",)).fetchone()[0]

    assert row == ("Fresh mark", 1, target_base, 42, "device-user", None)
    assert stale == 0


def test_launcher_does_not_write_database_when_save_incomplete(device):
    device.env["KOBO_RESULT_ATTEMPTS"] = "1"
    device.env["KOBO_RESULT_INTERVAL"] = "0"
    device.env["KOBO_RESULT_RESPONSE"] = "saved=0"

    result = run_launcher(device, "--browser")

    assert result.returncode == 0, result.stderr
    assert not any("INSERT INTO content" in line
                   for call in sqlite_calls(device) for line in call)
    assert not any(call[3] == "Chapter mark added; reopen to refresh header"
                   for call in qndb_calls(device))


def test_launcher_writes_local_row_with_python_sqlite_fallback(device):
    (device.bin_dir / "sqlite3").unlink()
    for name in (
        "sh", "date", "mkdir", "sed", "head", "tail", "tr", "od", "rm", "awk",
    ):
        source = shutil.which(name, path="/usr/bin:/bin")
        assert source is not None, f"missing host command: {name}"
        (device.bin_dir / name).symlink_to(source)
    device.env["PATH"] = str(device.bin_dir)
    device.env["KOBO_SQLITE_CHAPTER_ROWS"] = kepub_sqlite_rows()
    device.env["KOBO_RESULT_ATTEMPTS"] = "1"
    device.env["KOBO_RESULT_INTERVAL"] = "0"
    device.env["KOBO_RESULT_RESPONSE"] = (
        "saved=1\nname=Python mark\nlocation=OEBPS/chapter1.xhtml")

    result = run_launcher(device, "--browser")

    assert result.returncode == 0, error_log(device) or result.stderr
    python_log = device.python_log.read_text(encoding="utf-8")
    assert "executescript" in python_log
    assert "INSERT INTO content" in python_log
    assert "'Python mark'" in python_log


@pytest.mark.parametrize(
    "script",
    [LAUNCHER, TRACKER, INIT_SCRIPT, ON_ANIMATOR, BUILD_PACKAGE],
)
def test_device_shell_scripts_have_valid_syntax(script):
    result = subprocess.run(
        ["sh", "-n", str(script)], capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stderr


def test_build_package_contains_runtime_files_and_init_script(tmp_path):
    output = tmp_path / "KoboRoot.tgz"
    env = os.environ.copy()
    env["KOBO_PACKAGE_OUTPUT"] = str(output)

    result = subprocess.run(
        ["sh", str(BUILD_PACKAGE)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    with tarfile.open(output, "r:gz") as archive:
        members = {member.name: member for member in archive.getmembers()}

    addon = "./mnt/onboard/.adds/calibre-web-chapters"
    expected_modes = {
        ".": 0o755,
        "./etc": 0o755,
        "./etc/init.d": 0o755,
        "./mnt": 0o755,
        "./mnt/onboard": 0o755,
        "./mnt/onboard/.adds": 0o755,
        "./mnt/onboard/.adds/nm": 0o755,
        addon: 0o755,
        "./etc/init.d/calibre-web-chapters": 0o755,
        "./etc/init.d/on-animator.sh": 0o755,
        f"{addon}/add_chapter.sh": 0o755,
        f"{addon}/track_page.sh": 0o755,
        f"{addon}/sqlite3-armv7": 0o755,
        "./mnt/onboard/.adds/nm/calibre-web-chapters": 0o644,
    }
    assert expected_modes.keys() <= members.keys()
    for name, mode in expected_modes.items():
        assert members[name].mode & 0o777 == mode
    assert not any(name.endswith(".txt") for name in members)
    assert not any("page-state" in name or "debug." in name for name in members)


def test_on_animator_hook_starts_tracker_and_shows_stock_animation(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    write_stub(bin_dir / "kobo_config", 'printf "test\\n"')
    write_stub(bin_dir / "pickel", 'printf "%s\\n" "$*" >> "$KOBO_PICKEL_LOG"')
    write_stub(bin_dir / "init-script", 'printf "start\\n" >> "$KOBO_INIT_LOG"')

    images = tmp_path / "images"
    images.mkdir()
    (images / "test-on-0.raw.gz").write_bytes(b"first")
    (images / "test-on-1.raw.gz").write_bytes(b"second")
    init_log = tmp_path / "init.log"
    pickel_log = tmp_path / "pickel.log"

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "KOBO_ON_ANIMATOR_INIT": str(bin_dir / "init-script"),
            "KOBO_ON_ANIMATOR_CONFIG": str(bin_dir / "kobo_config"),
            "KOBO_ON_ANIMATOR_PICKEL": str(bin_dir / "pickel"),
            "KOBO_ON_ANIMATOR_IMAGES": str(images),
            "KOBO_ON_ANIMATOR_KFMON": str(tmp_path / "missing-kfmon"),
            "KOBO_ON_ANIMATOR_FMON": str(tmp_path / "missing-fmon"),
            "KOBO_ON_ANIMATOR_USEC": "0",
            "KOBO_ON_ANIMATOR_IDLE_SLEEP": "0",
            "KOBO_INIT_LOG": str(init_log),
            "KOBO_PICKEL_LOG": str(pickel_log),
        }
    )

    with pytest.raises(subprocess.TimeoutExpired):
        subprocess.run(
            ["sh", str(ON_ANIMATOR)],
            env=env,
            capture_output=True,
            text=True,
            timeout=1,
            check=False,
        )

    assert init_log.read_text(encoding="utf-8") == "start\n"
    frames = pickel_log.read_text(encoding="utf-8").splitlines()
    assert frames and set(frames) == {"showpic 1"}
