import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
import requests
from playwright.sync_api import Page, expect


ROOT = Path(__file__).resolve().parents[2]
FIXTURE_LIBRARY = ROOT / "tests" / "fixtures" / "library"
USERNAME = os.environ.get("CALIBRE_WEB_USERNAME", "admin")
PASSWORD = os.environ.get("CALIBRE_WEB_PASSWORD", "admin123")


def _find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_http(url, timeout=40):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            r = requests.get(url, timeout=2)
            if r.status_code == 200:
                return True
        except Exception as e:
            last = e
        time.sleep(0.5)
    if last:
        raise RuntimeError(f"Server not ready: {last}")
    raise RuntimeError("Server not ready")


@pytest.fixture(scope="session")
def live_server(tmp_path_factory):
    work = tmp_path_factory.mktemp("cw-e2e-kobo-settings")
    library_dir = work / "library"
    shutil.copytree(FIXTURE_LIBRARY, library_dir)

    settings_src = ROOT / "app.db"
    if not settings_src.exists():
        pytest.skip("app.db not found; cannot start Calibre-Web for browser E2E")
    settings_db = work / "app.db"
    shutil.copy2(settings_src, settings_db)

    port = _find_free_port()
    conn = sqlite3.connect(str(settings_db))
    try:
        cur = conn.cursor()
        cols = {row[1] for row in cur.execute("PRAGMA table_info(settings)")}
        # The tracked app.db may predate newer settings columns; add missing Kobo
        # columns to the temp test DB so the form/save path can be exercised.
        if "config_kobo_proxy" not in cols:
            cur.execute("ALTER TABLE settings ADD COLUMN config_kobo_proxy INTEGER DEFAULT 0")
            cols.add("config_kobo_proxy")
        if "config_kobo_store_import" not in cols:
            cur.execute("ALTER TABLE settings ADD COLUMN config_kobo_store_import INTEGER DEFAULT 0")
            cols.add("config_kobo_store_import")
        updates = ["config_calibre_dir=?", "config_port=?"]
        params = [str(library_dir), port]
        if "config_kobo_sync" in cols:
            updates.append("config_kobo_sync=1")
        if "config_kobo_proxy" in cols:
            updates.append("config_kobo_proxy=0")
        if "config_kobo_store_import" in cols:
            updates.append("config_kobo_store_import=0")
        cur.execute(f"UPDATE settings SET {', '.join(updates)} WHERE id=1", params)
        conn.commit()
    finally:
        conn.close()

    env = os.environ.copy()
    cmd = [sys.executable, str(ROOT / "cps.py"), "-p", str(settings_db), "-i", "127.0.0.1"]
    if os.environ.get("CALIBRE_WEB_TEST_COVERAGE", "").lower() in ("1", "true", "yes"):
        cov_data = str(ROOT / ".coverage.server")
        cmd = [
            sys.executable, "-m", "coverage", "run",
            "--parallel-mode",
            "--branch",
            "--data-file", cov_data,
            "--source", "cps",
            "--omit", "*/tests/*",
            str(ROOT / "cps.py"),
            "-p", str(settings_db),
            "-i", "127.0.0.1",
        ]
    log_path = work / "cps.log"
    log_f = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=log_f, stderr=subprocess.STDOUT, env=env)
    base_url = f"http://127.0.0.1:{port}"
    try:
        _wait_http(base_url + "/login", timeout=40)
    except Exception:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        log_f.close()
        try:
            tail = "\n".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-80:])
        except Exception:
            tail = ""
        pytest.skip(f"Could not start Calibre-Web for browser E2E. Log tail:\n{tail}")

    try:
        yield {"base_url": base_url, "proc": proc, "log_path": log_path, "settings_db": settings_db}
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        log_f.close()


def login(page: Page, base_url: str):
    page.goto(base_url + "/login")
    page.locator("#username").fill(USERNAME)
    page.locator("#password").fill(PASSWORD)
    page.get_by_role("button", name=re.compile(r"login", re.I)).first.click()
    page.wait_for_url(lambda url: "/login" not in url, timeout=15000)


def open_feature_config(page: Page, base_url: str):
    page.goto(base_url + "/admin/config")
    # Open Feature Configuration panel where Kobo settings live.
    feature_toggle = page.locator("a.accordion-toggle[href='#collapsefour']")
    expect(feature_toggle).to_be_visible(timeout=10000)
    if "collapsed" in (feature_toggle.get_attribute("class") or "") or not page.locator("#collapsefour").is_visible():
        feature_toggle.click()
    expect(page.locator("#config_kobo_sync")).to_be_visible(timeout=10000)


def test_kobo_proxy_and_store_import_settings_persist(page: Page, live_server):
    login(page, live_server["base_url"])
    open_feature_config(page, live_server["base_url"])

    kobo_sync = page.locator("#config_kobo_sync")
    proxy = page.locator("#config_kobo_proxy")
    store_import = page.locator("#config_kobo_store_import")

    if not kobo_sync.is_checked():
        kobo_sync.check()
    expect(proxy).to_be_visible()
    expect(store_import).to_be_visible()

    # Enable both and save.
    proxy.check()
    store_import.check()
    with page.expect_response(lambda r: "/admin/ajaxconfig" in r.url and r.request.method == "POST"):
        page.locator("#config_submit").click()

    # Save is ajax; reload to confirm persisted state.
    open_feature_config(page, live_server["base_url"])
    expect(page.locator("#config_kobo_proxy")).to_be_checked()
    expect(page.locator("#config_kobo_store_import")).to_be_checked()

    # Disable both and save.
    page.locator("#config_kobo_proxy").uncheck()
    page.locator("#config_kobo_store_import").uncheck()
    with page.expect_response(lambda r: "/admin/ajaxconfig" in r.url and r.request.method == "POST"):
        page.locator("#config_submit").click()

    open_feature_config(page, live_server["base_url"])
    expect(page.locator("#config_kobo_proxy")).not_to_be_checked()
    expect(page.locator("#config_kobo_store_import")).not_to_be_checked()
