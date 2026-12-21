"""Regression tests for the Kobo sync changes."""
import json
import os
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import scoped_session, sessionmaker
from sqlalchemy.sql.expression import column

from cps import admin, db, kobo, kobo_auth, kobo_sync_status, ub
from cps.services import SyncToken as SyncTokenService


def _unwrap(func):
    """Call the original function behind the route/auth decorators."""
    seen = set()
    while hasattr(func, "__wrapped__") and func not in seen:
        seen.add(func)
        func = func.__wrapped__
    return func


class RecordingQuery:
    """Query stand-in that records filters and returns a fixed page."""

    def __init__(self, rows=(), count=0, filters=None, orders=None, joins=None):
        self.rows = list(rows)
        self._count = count
        self.filters = filters if filters is not None else []
        self.orders = orders if orders is not None else []
        self.joins = joins if joins is not None else []

    def query(self, *args):
        return self

    def join(self, *args):
        self.joins.extend(args)
        return self

    def outerjoin(self, *args):
        return self

    def filter(self, *args):
        self.filters.extend(args)
        return self

    def order_by(self, *args):
        self.orders.extend(args)
        return self

    def distinct(self):
        return self

    def limit(self, count):
        return self

    def all(self):
        return list(self.rows)

    def count(self):
        return self._count

    def first(self):
        return None

    def one_or_none(self):
        return None

    def scalar(self):
        return None

    def __iter__(self):
        return iter(self.rows)


def test_pending_redownload_state_is_scoped_to_device(monkeypatch):
    engine = create_engine("sqlite://")
    ub.Base.metadata.create_all(
        engine, tables=[ub.KoboPendingRedownload.__table__])
    session = scoped_session(sessionmaker(bind=engine))
    monkeypatch.setattr(ub, "session", session)
    monkeypatch.setattr(
        kobo_sync_status, "current_user", SimpleNamespace(id=7))

    kobo_sync_status.mark_pending_redownload(42, "token-a:device-1")

    assert kobo_sync_status.pending_redownload_ids("token-a:device-1") == {42}
    assert kobo_sync_status.pending_redownload_ids("token-b:device-2") == set()

    kobo_sync_status.consume_pending_redownload(42, "token-b:device-2")
    assert kobo_sync_status.pending_redownload_ids("token-a:device-1") == {42}

    kobo_sync_status.consume_pending_redownload(42, "token-a:device-1")
    assert kobo_sync_status.pending_redownload_ids("token-a:device-1") == set()
    session.remove()


def test_pending_redownload_helpers_ignore_missing_dependencies(monkeypatch):
    monkeypatch.setattr(kobo_sync_status, "current_user", SimpleNamespace(id=7))
    monkeypatch.setattr(ub, "session", None, raising=False)
    monkeypatch.setattr(ub, "KoboPendingRedownload", None, raising=False)

    assert kobo_sync_status.pending_redownload_ids("token-a:device-1") == set()
    kobo_sync_status.mark_pending_redownload(42, "token-a:device-1")
    kobo_sync_status.consume_pending_redownload(42, "token-a:device-1")


def test_continuation_token_is_scoped_to_device_and_request_token(monkeypatch):
    engine = create_engine("sqlite://")
    ub.Base.metadata.create_all(
        engine, tables=[ub.KoboDeviceSyncState.__table__])
    session = scoped_session(sessionmaker(bind=engine))
    monkeypatch.setattr(ub, "session", session)
    monkeypatch.setattr(
        kobo_sync_status, "current_user", SimpleNamespace(id=7))

    assert kobo_sync_status.continuation_token("token-a:device-1", "request") == ""

    kobo_sync_status.save_continuation_token(
        "token-a:device-1", "request", "advanced-a")
    kobo_sync_status.save_continuation_token(
        "token-b:device-2", "request", "advanced-b")

    assert kobo_sync_status.continuation_token(
        "token-a:device-1", "request") == "advanced-a"
    assert kobo_sync_status.continuation_token(
        "token-b:device-2", "request") == "advanced-b"
    assert kobo_sync_status.continuation_token(
        "token-a:device-1", "other") == ""
    assert kobo_sync_status.continuation_token("token-a:device-1", "") == ""

    kobo_sync_status.clear_continuation_tokens("token-a:device-1")
    assert kobo_sync_status.continuation_token(
        "token-a:device-1", "request") == ""
    assert kobo_sync_status.continuation_token(
        "token-b:device-2", "request") == "advanced-b"
    session.remove()


def test_save_continuation_token_updates_existing_row(monkeypatch):
    engine = create_engine("sqlite://")
    ub.Base.metadata.create_all(
        engine, tables=[ub.KoboDeviceSyncState.__table__])
    session = scoped_session(sessionmaker(bind=engine))
    monkeypatch.setattr(ub, "session", session)
    monkeypatch.setattr(
        kobo_sync_status, "current_user", SimpleNamespace(id=7))

    kobo_sync_status.save_continuation_token("device", "request", "first")
    kobo_sync_status.save_continuation_token("device", "request", "second")

    rows = session.query(ub.KoboDeviceSyncState).all()
    assert len(rows) == 1
    assert rows[0].response_token == "second"
    session.remove()


def test_latest_continuation_token_uses_newest_row_for_device(monkeypatch):
    engine = create_engine("sqlite://")
    ub.Base.metadata.create_all(
        engine, tables=[ub.KoboDeviceSyncState.__table__])
    session = scoped_session(sessionmaker(bind=engine))
    monkeypatch.setattr(ub, "session", session)
    monkeypatch.setattr(
        kobo_sync_status, "current_user", SimpleNamespace(id=7))

    assert kobo_sync_status.latest_continuation_token("device") == ""

    kobo_sync_status.save_continuation_token("device", "old", "first")
    kobo_sync_status.save_continuation_token("device", "new", "second")
    kobo_sync_status.save_continuation_token("other", "new", "other-token")

    assert kobo_sync_status.latest_continuation_token("device") == "second"
    assert kobo_sync_status.latest_continuation_token("other") == "other-token"
    session.remove()


@pytest.mark.parametrize(
    "saved_sync_id,user_sync_id", [("", ""), ("other", "mine")])
def test_sync_uses_latest_cursor_on_continue_with_changed_token(
        monkeypatch, app, saved_sync_id, user_sync_id):
    """A continue request uses the newest cursor, but only from this install."""
    app.wsgi_app.is_proxied = True
    request_token = "replayed-token"
    advanced_token = SimpleNamespace(
        books_last_modified=datetime(2024, 3, 1),
        books_last_created=datetime.min,
        books_last_id=42,
        reading_state_last_modified=datetime(2024, 3, 1),
        kobo_sync_id=saved_sync_id,
    )
    parsed = []
    monkeypatch.setattr(
        kobo, "SyncToken",
        SimpleNamespace(SyncToken=SimpleNamespace(from_headers=lambda headers: (
            parsed.append(headers), advanced_token)[1])))
    resets = []

    def record_reset(token):
        resets.append(token)
        return False

    monkeypatch.setattr(kobo, "reset_foreign_sync_token", record_reset)
    clears = []
    monkeypatch.setattr(
        kobo.kobo_sync_status, "clear_continuation_tokens",
        lambda device_key: clears.append(device_key))

    def no_exact_match(device_key, token):
        assert token == request_token
        return ""

    monkeypatch.setattr(kobo.kobo_sync_status, "continuation_token", no_exact_match)
    monkeypatch.setattr(
        kobo.kobo_sync_status, "latest_continuation_token",
        lambda device_key: "advanced-token")
    saved = []
    monkeypatch.setattr(
        kobo.kobo_sync_status, "save_continuation_token",
        lambda device_key, token, response_token: saved.append(
            (device_key, token, response_token)))
    monkeypatch.setattr(kobo, "pending_redownload_device_key", lambda: "device")
    monkeypatch.setattr(
        kobo.kobo_sync_status, "pending_redownload_ids", lambda key: set())
    monkeypatch.setattr(
        kobo.kobo_sync_status, "add_synced_books", lambda book_id: None)
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(
        role_download=lambda: True, id=7, name="tester",
        kobo_only_shelves_sync=False, kobo_sync_id=user_sync_id))
    monkeypatch.setattr(kobo.config, "config_kepubifypath", False, raising=False)
    monkeypatch.setattr(
        kobo, "get_download_url_for_book", lambda *args, **kwargs: "download-url")
    monkeypatch.setattr(kobo, "sync_shelves", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        kobo, "generate_sync_response",
        lambda token, results, set_cont=False: SimpleNamespace(headers={
            kobo.SYNC_TOKEN_HEADER: "response-token"}))

    reading_state_model = SimpleNamespace(
        book_id=column("reading.book_id"),
        user_id=column("reading.user_id"),
        last_modified=column("reading.last_modified"),
    )
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        reconnect_db=lambda *args, **kwargs: None,
        session=SimpleNamespace(query=lambda *args, **kwargs: RecordingQuery()),
        common_filters=lambda **kwargs: column("common_filter"),
    ))
    monkeypatch.setattr(kobo, "db", SimpleNamespace(
        Books=SimpleNamespace(
            id=column("books.id"),
            timestamp=column("books.timestamp"),
            last_modified=column("books.last_modified"),
        ),
        Data=SimpleNamespace(format=column("books.format")),
    ))
    monkeypatch.setattr(kobo, "ub", SimpleNamespace(
        app_DB_path="app.db",
        session=SimpleNamespace(query=lambda *args, **kwargs: RecordingQuery()),
        ArchivedBook=SimpleNamespace(
            book_id=column("archived.book_id"),
            user_id=column("archived.user_id"),
            last_modified=column("archived.last_modified"),
            is_archived=column("archived.is_archived"),
        ),
        KoboReadingState=reading_state_model,
    ))

    with app.test_request_context(
            "/kobo/token/v1/library/sync",
            headers={kobo.SYNC_TOKEN_HEADER: request_token,
                     "X-Kobo-sync": "continue"}):
        _unwrap(kobo.HandleSyncRequest)()

    assert parsed[0].get(kobo.SYNC_TOKEN_HEADER) == request_token
    assert saved == [("device", request_token, "response-token")]
    if saved_sync_id == user_sync_id:
        assert clears == []
        assert resets == []
    else:
        assert clears == ["device"]
        assert resets == [advanced_token]


def test_continuation_cursor_must_match_current_installation(monkeypatch):
    monkeypatch.setattr(
        kobo, "current_user", SimpleNamespace(kobo_sync_id="installation-a"))
    header = kobo.SYNC_TOKEN_HEADER

    def token(sync_id):
        value = SyncTokenService.SyncToken(kobo_sync_id=sync_id)
        return value.build_sync_token()

    assert kobo._continuation_for_current_sync("") == ""
    assert kobo._continuation_for_current_sync("e30") == ""
    assert kobo._continuation_for_current_sync(token("installation-b")) == ""
    assert kobo._continuation_for_current_sync(token("installation-a")).startswith(
        "eyJ")


def test_sync_uses_saved_continuation_cursor_for_replayed_token(monkeypatch, app):
    """Nickel replays the original token while x-kobo-sync: continue is set."""
    app.wsgi_app.is_proxied = True
    request_token = "replayed-token"
    advanced_token = SimpleNamespace(
        books_last_modified=datetime(2024, 3, 1),
        books_last_created=datetime.min,
        books_last_id=42,
        reading_state_last_modified=datetime(2024, 3, 1),
    )
    parsed = []
    monkeypatch.setattr(
        kobo, "SyncToken",
        SimpleNamespace(SyncToken=SimpleNamespace(from_headers=lambda headers: (
            parsed.append(headers), advanced_token)[1])))
    def fail_on_reset(token):
        raise AssertionError("saved continuation must not be treated as foreign")

    monkeypatch.setattr(kobo, "reset_foreign_sync_token", fail_on_reset)
    monkeypatch.setattr(
        kobo.kobo_sync_status, "continuation_token",
        lambda device_key, token: advanced_token and "advanced-token")
    saved = []
    monkeypatch.setattr(
        kobo.kobo_sync_status, "save_continuation_token",
        lambda device_key, token, response_token: saved.append(
            (device_key, token, response_token)))
    monkeypatch.setattr(kobo, "pending_redownload_device_key", lambda: "device")
    monkeypatch.setattr(
        kobo.kobo_sync_status, "pending_redownload_ids", lambda key: set())
    monkeypatch.setattr(
        kobo.kobo_sync_status, "add_synced_books", lambda book_id: None)
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(
        role_download=lambda: True, id=7, name="tester",
        kobo_only_shelves_sync=False))
    monkeypatch.setattr(kobo.config, "config_kepubifypath", False, raising=False)
    monkeypatch.setattr(
        kobo, "get_download_url_for_book", lambda *args, **kwargs: "download-url")
    monkeypatch.setattr(kobo, "sync_shelves", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        kobo, "generate_sync_response",
        lambda token, results, set_cont=False: SimpleNamespace(headers={
            kobo.SYNC_TOKEN_HEADER: "response-token"}))

    reading_state_model = SimpleNamespace(
        book_id=column("reading.book_id"),
        user_id=column("reading.user_id"),
        last_modified=column("reading.last_modified"),
    )
    query = RecordingQuery(rows=[], count=0)

    def session_query(*args, **kwargs):
        if args and args[0] is reading_state_model:
            return RecordingQuery()
        return query

    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        reconnect_db=lambda *args, **kwargs: None,
        session=SimpleNamespace(query=session_query),
        common_filters=lambda **kwargs: column("common_filter"),
    ))
    monkeypatch.setattr(kobo, "db", SimpleNamespace(
        Books=SimpleNamespace(
            id=column("books.id"),
            timestamp=column("books.timestamp"),
            last_modified=column("books.last_modified"),
        ),
        Data=SimpleNamespace(format=column("books.format")),
    ))
    monkeypatch.setattr(kobo, "ub", SimpleNamespace(
        app_DB_path="app.db",
        session=SimpleNamespace(query=lambda *args, **kwargs: RecordingQuery()),
        ArchivedBook=SimpleNamespace(
            book_id=column("archived.book_id"),
            user_id=column("archived.user_id"),
            last_modified=column("archived.last_modified"),
            is_archived=column("archived.is_archived"),
        ),
        KoboReadingState=reading_state_model,
    ))

    with app.test_request_context(
            "/kobo/token/v1/library/sync",
            headers={kobo.SYNC_TOKEN_HEADER: request_token}):
        _unwrap(kobo.HandleSyncRequest)()

    assert parsed[0].get(kobo.SYNC_TOKEN_HEADER) == request_token
    assert parsed[-1].get(kobo.SYNC_TOKEN_HEADER) == "advanced-token"
    assert saved == [("device", request_token, "response-token")]


def test_sync_clears_saved_cursor_for_foreign_token(monkeypatch, app):
    app.wsgi_app.is_proxied = True
    token = SimpleNamespace(
        books_last_modified=datetime(2024, 1, 1),
        books_last_created=datetime(2024, 1, 1),
        books_last_id=-1,
        reading_state_last_modified=datetime(2024, 1, 1),
    )
    monkeypatch.setattr(
        kobo, "SyncToken",
        SimpleNamespace(SyncToken=SimpleNamespace(from_headers=lambda headers: token)))
    monkeypatch.setattr(kobo, "reset_foreign_sync_token", lambda token: True)
    cleared = []
    monkeypatch.setattr(
        kobo.kobo_sync_status, "clear_continuation_tokens",
        lambda device_key: cleared.append(device_key))
    continued = []
    monkeypatch.setattr(
        kobo.kobo_sync_status, "continuation_token",
        lambda device_key, token: continued.append(device_key) or "")
    monkeypatch.setattr(kobo, "pending_redownload_device_key", lambda: "device")
    monkeypatch.setattr(
        kobo.kobo_sync_status, "pending_redownload_ids", lambda key: set())
    monkeypatch.setattr(
        kobo.kobo_sync_status, "add_synced_books", lambda book_id: None)
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(
        role_download=lambda: True, id=7, name="tester",
        kobo_only_shelves_sync=False))
    monkeypatch.setattr(kobo.config, "config_kepubifypath", False, raising=False)
    monkeypatch.setattr(
        kobo, "get_download_url_for_book", lambda *args, **kwargs: "download-url")
    monkeypatch.setattr(kobo, "sync_shelves", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        kobo, "generate_sync_response",
        lambda token, results, set_cont=False: SimpleNamespace(headers={}))
    monkeypatch.setattr(
        kobo.kobo_sync_status, "save_continuation_token",
        lambda *args, **kwargs: None)

    reading_state_model = SimpleNamespace(
        book_id=column("reading.book_id"),
        user_id=column("reading.user_id"),
        last_modified=column("reading.last_modified"),
    )
    query = RecordingQuery(rows=[], count=0)

    def session_query(*args, **kwargs):
        if args and args[0] is reading_state_model:
            return RecordingQuery()
        return query

    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        reconnect_db=lambda *args, **kwargs: None,
        session=SimpleNamespace(query=session_query),
        common_filters=lambda **kwargs: column("common_filter"),
    ))
    monkeypatch.setattr(kobo, "db", SimpleNamespace(
        Books=SimpleNamespace(
            id=column("books.id"),
            timestamp=column("books.timestamp"),
            last_modified=column("books.last_modified"),
        ),
        Data=SimpleNamespace(format=column("books.format")),
    ))
    monkeypatch.setattr(kobo, "ub", SimpleNamespace(
        app_DB_path="app.db",
        session=SimpleNamespace(query=lambda *args, **kwargs: RecordingQuery()),
        ArchivedBook=SimpleNamespace(
            book_id=column("archived.book_id"),
            user_id=column("archived.user_id"),
            last_modified=column("archived.last_modified"),
            is_archived=column("archived.is_archived"),
        ),
        KoboReadingState=reading_state_model,
    ))

    with app.test_request_context(
            "/kobo/token/v1/library/sync",
            headers={kobo.SYNC_TOKEN_HEADER: "stale-token"}):
        _unwrap(kobo.HandleSyncRequest)()

    assert cleared == ["device"]
    assert continued == ["device"]


def test_continuation_helpers_ignore_missing_dependencies(monkeypatch):
    monkeypatch.setattr(kobo_sync_status, "current_user", SimpleNamespace(id=7))
    monkeypatch.setattr(ub, "session", None, raising=False)
    monkeypatch.setattr(ub, "KoboDeviceSyncState", None, raising=False)

    assert kobo_sync_status.continuation_token("device", "request") == ""
    assert kobo_sync_status.latest_continuation_token("device") == ""
    kobo_sync_status.save_continuation_token("device", "request", "token")
    kobo_sync_status.clear_continuation_tokens("device")
    kobo_sync_status.clear_all_continuation_tokens(7)


def test_clear_all_continuation_tokens_only_removes_requested_user(monkeypatch):
    engine = create_engine("sqlite://")
    ub.Base.metadata.create_all(
        engine, tables=[ub.KoboDeviceSyncState.__table__])
    session = scoped_session(sessionmaker(bind=engine))
    for user_id in (7, 9):
        session.add(ub.KoboDeviceSyncState(
            user_id=user_id, device_id="device",
            request_token="request", response_token="token"))
    session.commit()

    kobo_sync_status.clear_all_continuation_tokens(7, session=session)

    assert [row.user_id for row in session.query(ub.KoboDeviceSyncState).all()] == [9]
    session.remove()


def test_clear_all_continuation_tokens_commits_with_default_session(monkeypatch):
    engine = create_engine("sqlite://")
    ub.Base.metadata.create_all(
        engine, tables=[ub.KoboDeviceSyncState.__table__])
    session = scoped_session(sessionmaker(bind=engine))
    session.add(ub.KoboDeviceSyncState(
        user_id=7, device_id="device",
        request_token="request", response_token="token"))
    session.commit()
    monkeypatch.setattr(ub, "session", session)
    commits = []
    monkeypatch.setattr(ub, "session_commit", lambda: commits.append(True))

    kobo_sync_status.clear_all_continuation_tokens(7)

    assert session.query(ub.KoboDeviceSyncState).count() == 0
    assert commits == [True]
    session.remove()


def test_filter_device_handles_optional_device_columns():
    query = object()

    assert kobo_sync_status._filter_device(query, None, None) is query
    assert kobo_sync_status._filter_device(
        query, SimpleNamespace(), "token-a:device-1") is query


def test_chapter_duplicate_warning_handles_missing_and_many_matches():
    assert kobo._chapter_duplicate_warning([], None) == ""

    target = kobo.epub_chapters.ChapterTarget("chapter1.xhtml", "")
    entries = [
        {"path": "chapter1.xhtml", "label": "First"},
        {"path": "chapter1.xhtml", "label": "Second"},
        {"path": "chapter1.xhtml", "label": "Third"},
        {"path": "chapter1.xhtml", "label": "Fourth"},
    ]

    warning = kobo._chapter_duplicate_warning(entries, target)

    assert "First" in warning
    assert "Second" in warning
    assert "and 2 more" in warning


def test_chapter_target_for_structure_keeps_fragment_on_filename_match():
    target = kobo.epub_chapters.ChapterTarget("chapter1.xhtml", "page5")
    structure = SimpleNamespace(
        opf_dir="OEBPS",
        candidates=[{
            "href": "Text/chapter1.xhtml",
            "path": "OEBPS/Text/chapter1.xhtml",
        }],
    )

    resolved = kobo._chapter_target_for_structure(target, structure)

    assert resolved.href == "Text/chapter1.xhtml"
    assert resolved.fragment == "page5"


def test_chapter_target_for_structure_rejects_unsafe_manifest_href():
    target = kobo.epub_chapters.ChapterTarget("chapter1.xhtml", "")
    structure = SimpleNamespace(
        opf_dir="OEBPS",
        candidates=[{
            "href": "http://example.test/chapter1.xhtml",
            "path": "OEBPS/remote/chapter1.xhtml",
        }],
    )

    assert kobo._chapter_target_for_structure(target, structure) is None


def test_mark_pending_redownload_ignores_duplicates(monkeypatch):
    engine = create_engine("sqlite://")
    ub.Base.metadata.create_all(
        engine, tables=[ub.KoboPendingRedownload.__table__])
    session = scoped_session(sessionmaker(bind=engine))
    monkeypatch.setattr(ub, "session", session)
    monkeypatch.setattr(
        kobo_sync_status, "current_user", SimpleNamespace(id=7))

    kobo_sync_status.mark_pending_redownload(42, "token-a:device-1")
    kobo_sync_status.mark_pending_redownload(42, "token-a:device-1")

    assert kobo_sync_status.pending_redownload_ids("token-a:device-1") == {42}
    assert session.query(ub.KoboPendingRedownload).count() == 1
    session.remove()


def test_pending_redownload_migration_adds_device_id(tmp_path):
    database = tmp_path / "app.db"
    engine = create_engine(f"sqlite:///{database}")
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE kobo_pending_redownload ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "user_id INTEGER, book_id INTEGER)"))
    session = scoped_session(sessionmaker(bind=engine))

    ub.migrate_kobo_pending_redownload_table(engine, session)

    columns = {column["name"] for column in
               inspect(engine).get_columns("kobo_pending_redownload")}
    assert "device_id" in columns
    session.remove()


def test_get_book_format_binary_version_uses_file_mtime_and_size(monkeypatch, tmp_path):
    library = tmp_path / "library"
    book_file = library / "Author" / "Book" / "book.epub"
    book_file.parent.mkdir(parents=True)
    book_file.write_bytes(b"12345")
    os.utime(book_file, (1700000000.25, 1700000000.25))

    monkeypatch.setattr(kobo.config, "get_book_path", lambda: str(library))
    book = SimpleNamespace(path="Author/Book")
    book_data = SimpleNamespace(name="book", format="EPUB", uncompressed_size=999)

    expected_version = f"{book_file.stat().st_mtime_ns}-5"
    assert kobo.get_book_format_binary_version(book, book_data) == expected_version


def test_get_book_format_binary_version_falls_back_to_declared_size(monkeypatch, tmp_path):
    monkeypatch.setattr(kobo.config, "get_book_path", lambda: str(tmp_path / "missing"))
    book = SimpleNamespace(path="Author/Book")
    book_data = SimpleNamespace(name="book", format="EPUB", uncompressed_size=4321)

    assert kobo.get_book_format_binary_version(book, book_data) == "4321"

    book_data.uncompressed_size = None
    assert kobo.get_book_format_binary_version(book, book_data) == "0"


def test_get_download_url_for_book_adds_utc_timestamp_for_naive_datetime(monkeypatch, app):
    app.wsgi_app.is_proxied = False
    monkeypatch.setattr(kobo, "get_auth_token", lambda: "token")
    monkeypatch.setattr(kobo.config, "config_external_port", "8081", raising=False)

    timestamp = datetime(2024, 5, 6, 7, 8, 9)
    with app.test_request_context("https://example.com:8443/"):
        url = kobo.get_download_url_for_book(12, "EPUB", timestamp)

    version = int(timestamp.replace(tzinfo=timezone.utc).timestamp())
    assert url == f"https://example.com:8081/kobo/token/download/12/epub?v={version}"


def test_pending_redownload_device_key_joins_token_and_header(monkeypatch, app):
    monkeypatch.setattr(kobo, "get_auth_token", lambda: "token")

    with app.test_request_context("/", headers={"X-Kobo-DeviceId": "device"}):
        assert kobo.pending_redownload_device_key() == "token:device"
    with app.test_request_context("/"):
        assert kobo.pending_redownload_device_key() == "token:"


def test_get_download_url_for_book_accepts_aware_datetime_string_and_bad_version(monkeypatch, app):
    app.wsgi_app.is_proxied = False
    monkeypatch.setattr(kobo, "get_auth_token", lambda: "token")
    monkeypatch.setattr(kobo.config, "config_external_port", "8081", raising=False)

    timestamp = datetime(2024, 5, 6, 7, 8, 9, tzinfo=timezone.utc)

    class BrokenVersion:
        @property
        def timestamp(self):
            raise RuntimeError("cannot convert")

    with app.test_request_context("https://example.com/"):
        aware_url = kobo.get_download_url_for_book(12, "KEPUB", timestamp)
        string_url = kobo.get_download_url_for_book(12, "EPUB", "file-v2")
        broken_url = kobo.get_download_url_for_book(12, "EPUB", BrokenVersion())
        plain_url = kobo.get_download_url_for_book(12, "EPUB")

    assert aware_url.endswith(f"?v={int(timestamp.timestamp())}")
    assert string_url.endswith("?v=file-v2")
    assert "?v=" not in broken_url
    assert "?v=" not in plain_url


def test_get_download_url_for_book_passes_version_to_url_for_when_proxied(monkeypatch, app):
    app.wsgi_app.is_proxied = True
    monkeypatch.setattr(kobo, "get_auth_token", lambda: "token")
    captured = {}

    def fake_url_for(endpoint, **params):
        captured.update(endpoint=endpoint, params=params)
        return "proxied-url"

    monkeypatch.setattr(kobo, "url_for", fake_url_for)

    with app.test_request_context("/"):
        result = kobo.get_download_url_for_book(12, "KEPUB", "file-v3")

    assert result == "proxied-url"
    assert captured == {
        "endpoint": "kobo.download_book",
        "params": {
            "auth_token": "token",
            "book_id": 12,
            "book_format": "kepub",
            "_external": True,
            "v": "file-v3",
        },
    }


def test_get_metadata_uses_binary_version_for_download_urls(monkeypatch):
    book = SimpleNamespace(
        id=9,
        uuid="book-uuid",
        title="A Book",
        pubdate=datetime(2020, 1, 1, tzinfo=timezone.utc),
        data=[SimpleNamespace(name="book", format="EPUB", uncompressed_size=100)],
        languages=[],
    )
    url_calls = []

    monkeypatch.setattr(kobo, "get_epub_layout", lambda book, data: "reflowable")
    monkeypatch.setattr(kobo, "get_book_format_binary_version", lambda book, data: "1700000000-100")

    def fake_download_url(book_id, book_format, version=None):
        url_calls.append((book_id, book_format, version))
        return f"download/{book_format}?v={version}"

    monkeypatch.setattr(kobo, "get_download_url_for_book", fake_download_url)
    monkeypatch.setattr(kobo, "get_description", lambda book: "Description")
    monkeypatch.setattr(kobo, "get_publisher", lambda book: {"Name": "Publisher"})
    monkeypatch.setattr(kobo, "get_author", lambda book: {"Authors": []})
    monkeypatch.setattr(kobo, "get_series", lambda book: None)

    metadata = kobo.get_metadata(book)

    assert url_calls == [
        (9, "EPUB", "1700000000-100"),
        (9, "EPUB", "1700000000-100"),
    ]
    assert metadata["DownloadUrls"] == [
        {
            "Format": kobo_format,
            "Size": 100,
            "Url": "download/EPUB?v=1700000000-100",
            "Platform": "Generic",
        }
        for kobo_format in ("EPUB3", "EPUB")
    ]


def test_selected_shelf_sync_includes_books_changed_since_sync_token(monkeypatch, app):
    app.wsgi_app.is_proxied = True
    token = SimpleNamespace(
        books_last_modified=datetime(2024, 1, 1),
        books_last_created=datetime(2024, 1, 1),
        books_last_id=-1,
        reading_state_last_modified=datetime(2024, 1, 1),
    )
    monkeypatch.setattr(
        kobo,
        "SyncToken",
        SimpleNamespace(SyncToken=SimpleNamespace(from_headers=lambda headers: token)),
    )
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(
        role_download=lambda: True,
        id=7,
        kobo_only_shelves_sync=True,
        name="tester",
    ))
    monkeypatch.setattr(kobo, "get_download_url_for_book", lambda *args, **kwargs: "download-url")
    monkeypatch.setattr(kobo, "sync_shelves", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        kobo,
        "generate_sync_response",
        lambda sync_token, results, set_cont=False: "sync-response",
    )

    filters = []
    orders = []
    query = RecordingQuery(filters=filters, orders=orders)
    session = SimpleNamespace(query=lambda *args, **kwargs: query)
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        reconnect_db=lambda *args, **kwargs: None,
        session=session,
        common_filters=lambda **kwargs: column("common_filter"),
    ))
    monkeypatch.setattr(kobo, "db", SimpleNamespace(
        Books=SimpleNamespace(
            id=column("books.id"),
            timestamp=column("books.timestamp"),
            last_modified=column("books.last_modified"),
            data=column("books.data"),
        ),
        Data=SimpleNamespace(format=column("books.format")),
    ))
    monkeypatch.setattr(kobo, "ub", SimpleNamespace(
        app_DB_path="app.db",
        session=session,
        KoboSyncedBooks=SimpleNamespace(
            book_id=column("synced.book_id"),
            user_id=column("synced.user_id"),
        ),
        ArchivedBook=SimpleNamespace(
            book_id=column("archived.book_id"),
            user_id=column("archived.user_id"),
            last_modified=column("archived.last_modified"),
            is_archived=column("archived.is_archived"),
        ),
        BookShelf=SimpleNamespace(
            book_id=column("shelf.book_id"),
            date_added=column("shelf.date_added"),
        ),
        Shelf=SimpleNamespace(
            user_id=column("user_shelf.user_id"),
            kobo_sync=column("user_shelf.kobo_sync"),
        ),
        KoboReadingState=SimpleNamespace(
            book_id=column("reading.book_id"),
            user_id=column("reading.user_id"),
            last_modified=column("reading.last_modified"),
        ),
    ))

    with app.test_request_context("/kobo/token/v1/library/sync"):
        result = _unwrap(kobo.HandleSyncRequest)()

    assert result == "sync-response"
    version_filters = [str(expression) for expression in filters if "books.last_modified" in str(expression)]
    assert version_filters, "expected a date filter covering book modifications"
    assert any("shelf.date_added" in expression for expression in version_filters)
    assert all("synced.book_id" not in str(expression) for expression in filters)
    assert any("books.id" in str(expression) for expression in orders)


def test_book_binary_changed_since_uses_file_mtime(monkeypatch, tmp_path):
    library = tmp_path / "library"
    book_file = library / "Author" / "Book" / "book.epub"
    book_file.parent.mkdir(parents=True)
    book_file.write_bytes(b"12345")
    os.utime(book_file, (1700000000, 1700000000))

    monkeypatch.setattr(kobo.config, "get_book_path", lambda: str(library))
    book = SimpleNamespace(
        path="Author/Book",
        data=[SimpleNamespace(name="book", format="EPUB", uncompressed_size=5)],
    )

    assert not kobo.book_binary_changed_since(book, datetime(2024, 1, 1))
    assert kobo.book_binary_changed_since(book, datetime(2023, 1, 1))


def test_book_binary_changed_since_fails_closed_without_file_evidence(monkeypatch, tmp_path):
    monkeypatch.setattr(kobo.config, "get_book_path", lambda: str(tmp_path / "missing"))
    book = SimpleNamespace(
        path="Author/Book",
        data=[SimpleNamespace(name="book", format="EPUB", uncompressed_size=5)],
    )

    assert kobo.book_binary_changed_since(book, datetime(2030, 1, 1))


def test_book_binary_changed_with_edit_distinguishes_metadata_only_writes(monkeypatch, tmp_path):
    library = tmp_path / "library"
    book_file = library / "Author" / "Book" / "book.epub"
    book_file.parent.mkdir(parents=True)
    book_file.write_bytes(b"12345")

    monkeypatch.setattr(kobo.config, "get_book_path", lambda: str(library))
    book = SimpleNamespace(
        path="Author/Book",
        last_modified=datetime(2024, 1, 2, 12, 0, tzinfo=timezone.utc),
        timestamp=datetime(2020, 1, 1, tzinfo=timezone.utc),
        data=[SimpleNamespace(name="book", format="EPUB", uncompressed_size=5)],
    )

    os.utime(book_file, (datetime(2024, 1, 2, 11, 59, 58, tzinfo=timezone.utc).timestamp(),) * 2)
    assert kobo.book_binary_changed_with_edit(book)

    os.utime(book_file, (datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp(),) * 2)
    assert not kobo.book_binary_changed_with_edit(book)


def test_sync_skips_preview_redownload_when_book_file_missing(monkeypatch, app):
    """Missing local files must not trap sync in a Preview/Full re-download loop."""
    app.wsgi_app.is_proxied = True
    token = SimpleNamespace(
        books_last_modified=datetime(2024, 1, 1),
        books_last_created=datetime(2023, 1, 1),
        books_last_id=-1,
        reading_state_last_modified=datetime(2024, 1, 1),
    )
    monkeypatch.setattr(
        kobo, "SyncToken",
        SimpleNamespace(SyncToken=SimpleNamespace(from_headers=lambda headers: token)),
    )
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(
        role_download=lambda: True,
        id=7,
        kobo_only_shelves_sync=False,
        name="tester",
    ))
    monkeypatch.setattr(kobo.config, "config_kepubifypath", False, raising=False)
    monkeypatch.setattr(kobo, "pending_redownload_device_key", lambda: "device")
    monkeypatch.setattr(kobo.kobo_sync_status, "pending_redownload_ids", lambda key: set())
    consumed = []
    marked = []
    monkeypatch.setattr(kobo.kobo_sync_status, "consume_pending_redownload",
                        lambda book_id, device_key=None: consumed.append((book_id, device_key)))
    monkeypatch.setattr(kobo.kobo_sync_status, "mark_pending_redownload",
                        lambda book_id, device_key=None: marked.append((book_id, device_key)))
    monkeypatch.setattr(kobo.kobo_sync_status, "add_synced_books", lambda book_id: None)
    monkeypatch.setattr(kobo, "get_book_binary_change_time", lambda book: None)
    monkeypatch.setattr(kobo, "get_download_url_for_book",
                        lambda *args, **kwargs: "download-url")
    monkeypatch.setattr(kobo, "get_or_create_reading_state",
                        lambda book_id: SimpleNamespace(last_modified=datetime(2024, 1, 1)))
    monkeypatch.setattr(kobo, "get_kobo_reading_state_response",
                        lambda book, state: {"LastModified": state.last_modified})
    monkeypatch.setattr(kobo, "get_metadata",
                        lambda book: {"Title": book.title, "RevisionId": book.uuid})
    monkeypatch.setattr(kobo, "sync_shelves", lambda *args, **kwargs: None)

    sync_results = []
    cont_flags = []

    def capture_response(sync_token, results, set_cont=False):
        sync_results.extend(results)
        cont_flags.append(set_cont)
        return "sync-response"

    monkeypatch.setattr(kobo, "generate_sync_response", capture_response)

    book = SimpleNamespace(
        id=1662,
        uuid="book-uuid",
        title="Bully Wars Vol. 1",
        timestamp=datetime(2024, 1, 2),
        last_modified=datetime(2024, 1, 3),
        path="Author/Book",
        data=[SimpleNamespace(name="book", format="KEPUB", uncompressed_size=5)],
    )
    row = SimpleNamespace(Books=book, is_archived=False, last_modified=None, date_added=None)
    books_model = SimpleNamespace(
        id=column("books.id"),
        timestamp=column("books.timestamp"),
        last_modified=column("books.last_modified"),
    )
    reading_state_model = SimpleNamespace(
        book_id=column("reading.book_id"),
        user_id=column("reading.user_id"),
        last_modified=column("reading.last_modified"),
    )

    def session_query(*args, **kwargs):
        if args and args[0] is reading_state_model:
            return RecordingQuery()
        if len(args) == 1 and args[0] is books_model:
            return RecordingQuery(rows=[book])
        return RecordingQuery(rows=[row], count=1)

    monkeypatch.setattr(kobo, "db", SimpleNamespace(
        Books=books_model,
        Data=SimpleNamespace(format=column("books.format")),
    ))
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        reconnect_db=lambda *args, **kwargs: None,
        session=SimpleNamespace(query=session_query),
        common_filters=lambda **kwargs: column("common_filter"),
    ))
    monkeypatch.setattr(kobo, "ub", SimpleNamespace(
        app_DB_path="app.db",
        session=SimpleNamespace(query=lambda *args, **kwargs: RecordingQuery()),
        ArchivedBook=SimpleNamespace(
            book_id=column("archived.book_id"),
            user_id=column("archived.user_id"),
            last_modified=column("archived.last_modified"),
            is_archived=column("archived.is_archived"),
        ),
        KoboReadingState=reading_state_model,
    ))

    with app.test_request_context("/kobo/token/v1/library/sync"):
        assert _unwrap(kobo.HandleSyncRequest)() == "sync-response"

    assert marked == []
    assert consumed == []
    assert cont_flags == [False]
    assert token.books_last_id == 1662
    assert token.books_last_modified == datetime(2024, 1, 3)
    # Missing file means we cannot safely do Preview->Full; emit metadata-only update.
    assert "ChangedProductMetadata" in sync_results[0] or "ChangedEntitlement" in sync_results[0]


def test_sync_clears_pending_redownload_when_book_file_missing(monkeypatch, app):
    """A pending Preview->Full exchange can't complete if the file is gone."""
    app.wsgi_app.is_proxied = True
    token = SimpleNamespace(
        books_last_modified=datetime(2024, 1, 1),
        books_last_created=datetime(2023, 1, 1),
        books_last_id=-1,
        reading_state_last_modified=datetime(2024, 1, 1),
    )
    monkeypatch.setattr(
        kobo, "SyncToken",
        SimpleNamespace(SyncToken=SimpleNamespace(from_headers=lambda headers: token)),
    )
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(
        role_download=lambda: True,
        id=7,
        kobo_only_shelves_sync=False,
        name="tester",
    ))
    monkeypatch.setattr(kobo.config, "config_kepubifypath", False, raising=False)
    monkeypatch.setattr(kobo, "pending_redownload_device_key", lambda: "device")
    monkeypatch.setattr(kobo.kobo_sync_status, "pending_redownload_ids", lambda key: {1662})
    consumed = []
    marked = []
    monkeypatch.setattr(kobo.kobo_sync_status, "consume_pending_redownload",
                        lambda book_id, device_key=None: consumed.append((book_id, device_key)))
    monkeypatch.setattr(kobo.kobo_sync_status, "mark_pending_redownload",
                        lambda book_id, device_key=None: marked.append((book_id, device_key)))
    monkeypatch.setattr(kobo.kobo_sync_status, "add_synced_books", lambda book_id: None)
    monkeypatch.setattr(kobo, "get_book_binary_change_time", lambda book: None)
    monkeypatch.setattr(kobo, "get_download_url_for_book",
                        lambda *args, **kwargs: "download-url")
    monkeypatch.setattr(kobo, "get_or_create_reading_state",
                        lambda book_id: SimpleNamespace(last_modified=datetime(2024, 1, 1)))
    monkeypatch.setattr(kobo, "get_kobo_reading_state_response",
                        lambda book, state: {"LastModified": state.last_modified})
    monkeypatch.setattr(kobo, "get_metadata",
                        lambda book: {"Title": book.title, "RevisionId": book.uuid})
    monkeypatch.setattr(kobo, "sync_shelves", lambda *args, **kwargs: None)

    sync_results = []
    cont_flags = []
    monkeypatch.setattr(kobo, "generate_sync_response",
                        lambda sync_token, results, set_cont=False: (sync_results.extend(results), cont_flags.append(set_cont), "sync-response")[-1])

    book = SimpleNamespace(
        id=1662,
        uuid="book-uuid",
        title="Bully Wars Vol. 1",
        timestamp=datetime(2024, 1, 2),
        last_modified=datetime(2024, 1, 3),
        path="Author/Book",
        data=[SimpleNamespace(name="book", format="KEPUB", uncompressed_size=5)],
    )
    row = SimpleNamespace(Books=book, is_archived=False, last_modified=None, date_added=None)
    books_model = SimpleNamespace(
        id=column("books.id"),
        timestamp=column("books.timestamp"),
        last_modified=column("books.last_modified"),
    )
    reading_state_model = SimpleNamespace(
        book_id=column("reading.book_id"),
        user_id=column("reading.user_id"),
        last_modified=column("reading.last_modified"),
    )

    def session_query(*args, **kwargs):
        if args and args[0] is reading_state_model:
            return RecordingQuery()
        if len(args) == 1 and args[0] is books_model:
            return RecordingQuery(rows=[book])
        return RecordingQuery(rows=[row], count=1)

    monkeypatch.setattr(kobo, "db", SimpleNamespace(
        Books=books_model,
        Data=SimpleNamespace(format=column("books.format")),
    ))
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        reconnect_db=lambda *args, **kwargs: None,
        session=SimpleNamespace(query=session_query),
        common_filters=lambda **kwargs: column("common_filter"),
    ))
    monkeypatch.setattr(kobo, "ub", SimpleNamespace(
        app_DB_path="app.db",
        session=SimpleNamespace(query=lambda *args, **kwargs: RecordingQuery()),
        ArchivedBook=SimpleNamespace(
            book_id=column("archived.book_id"),
            user_id=column("archived.user_id"),
            last_modified=column("archived.last_modified"),
            is_archived=column("archived.is_archived"),
        ),
        KoboReadingState=reading_state_model,
    ))

    with app.test_request_context("/kobo/token/v1/library/sync"):
        assert _unwrap(kobo.HandleSyncRequest)() == "sync-response"

    assert (1662, "device") in consumed
    assert marked == []
    assert cont_flags == [False]
    assert not any("NewEntitlement" in item for item in sync_results)


def test_get_cover_image_id_is_versioned_and_normalized(monkeypatch, tmp_path):
    library = tmp_path / "library"
    cover = library / "Author" / "Book" / "cover.jpg"
    cover.parent.mkdir(parents=True)
    cover.write_bytes(b"cover")
    os.utime(cover, (1700000001, 1700000001))

    monkeypatch.setattr(kobo.config, "get_book_path", lambda: str(library))
    monkeypatch.setattr(kobo.config, "config_use_google_drive", False, raising=False)
    book = SimpleNamespace(uuid="cover-uuid", path="Author/Book")

    image_id = kobo.get_cover_image_id(book)
    assert image_id.startswith("cover-uuid__cover")
    assert kobo.normalize_cover_image_id(image_id) == "cover-uuid"
    assert kobo.normalize_cover_image_id("plain-uuid") == "plain-uuid"


def test_get_cover_image_id_is_plain_uuid_for_google_drive(monkeypatch):
    monkeypatch.setattr(kobo.config, "config_use_google_drive", True, raising=False)
    book = SimpleNamespace(uuid="drive-uuid", path="Author/Book")

    assert kobo.get_cover_image_id(book) == "drive-uuid"


def test_handle_cover_image_request_normalizes_versioned_uuid(monkeypatch, app):
    seen = []
    monkeypatch.setattr(
        kobo.helper,
        "get_book_cover_with_uuid",
        lambda book_uuid, resolution: seen.append((book_uuid, resolution)) or b"cover",
    )

    with app.test_request_context("/kobo/cover"):
        result = _unwrap(kobo.HandleCoverImageRequest)(
            "cover-uuid__cover1700000001-5", "100", "600", "", "false"
        )

    assert result == b"cover"
    assert seen == [("cover-uuid", kobo.COVER_THUMBNAIL_MEDIUM)]


def test_metadata_only_edit_sends_changed_product_metadata_without_entitlement(monkeypatch, app, tmp_path):
    library = tmp_path / "library"
    book_file = library / "Author" / "Book" / "book.epub"
    book_file.parent.mkdir(parents=True)
    book_file.write_bytes(b"12345")
    os.utime(book_file, (1700000000, 1700000000))

    app.wsgi_app.is_proxied = True
    token = SimpleNamespace(
        books_last_modified=datetime(2024, 1, 1),
        books_last_created=datetime(2024, 1, 1),
        books_last_id=-1,
        reading_state_last_modified=datetime(2024, 1, 1),
    )
    monkeypatch.setattr(
        kobo,
        "SyncToken",
        SimpleNamespace(SyncToken=SimpleNamespace(from_headers=lambda headers: token)),
    )
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(
        role_download=lambda: True,
        id=7,
        kobo_only_shelves_sync=False,
        name="tester",
    ))
    monkeypatch.setattr(kobo.config, "get_book_path", lambda: str(library))
    monkeypatch.setattr(kobo.config, "config_kepubifypath", False, raising=False)
    monkeypatch.setattr(kobo, "get_download_url_for_book", lambda *args, **kwargs: "download-url")
    monkeypatch.setattr(kobo, "get_or_create_reading_state",
                        lambda book_id: SimpleNamespace(last_modified=datetime.min))
    monkeypatch.setattr(kobo, "get_metadata", lambda book: {
        "Title": "Retitled",
        "RevisionId": book.uuid,
        "ContributorRoles": [{"Name": "New Author"}],
    })
    monkeypatch.setattr(kobo, "sync_shelves", lambda *args, **kwargs: None)
    monkeypatch.setattr(kobo.kobo_sync_status, "add_synced_books", lambda book_id: None)

    sync_results = []
    monkeypatch.setattr(
        kobo,
        "generate_sync_response",
        lambda sync_token, results, set_cont=False: sync_results.extend(results) or "sync-response",
    )

    book = SimpleNamespace(
        id=42,
        uuid="metadata-uuid",
        timestamp=datetime(2020, 1, 1),
        last_modified=datetime(2024, 1, 2, tzinfo=timezone.utc),
        path="Author/Book",
        data=[SimpleNamespace(name="book", format="EPUB", uncompressed_size=5)],
    )
    row = SimpleNamespace(
        Books=book,
        is_archived=False,
        last_modified=None,
        date_added=datetime(2020, 1, 1, tzinfo=timezone.utc),
    )
    query = RecordingQuery(rows=[row], count=0)
    reading_state_model = SimpleNamespace(
        book_id=column("reading.book_id"),
        user_id=column("reading.user_id"),
        last_modified=column("reading.last_modified"),
    )

    def session_query(*args, **kwargs):
        if args and args[0] is reading_state_model:
            return RecordingQuery()
        return query

    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        reconnect_db=lambda *args, **kwargs: None,
        session=SimpleNamespace(query=session_query),
        common_filters=lambda **kwargs: column("common_filter"),
    ))
    monkeypatch.setattr(kobo, "db", SimpleNamespace(
        Books=SimpleNamespace(
            id=column("books.id"),
            timestamp=column("books.timestamp"),
            last_modified=column("books.last_modified"),
        ),
        Data=SimpleNamespace(format=column("books.format")),
    ))
    monkeypatch.setattr(kobo, "ub", SimpleNamespace(
        app_DB_path="app.db",
        session=SimpleNamespace(query=lambda *args, **kwargs: RecordingQuery()),
        ArchivedBook=SimpleNamespace(
            book_id=column("archived.book_id"),
            user_id=column("archived.user_id"),
            last_modified=column("archived.last_modified"),
            is_archived=column("archived.is_archived"),
        ),
        KoboReadingState=reading_state_model,
    ))

    with app.test_request_context("/kobo/token/v1/library/sync"):
        result = _unwrap(kobo.HandleSyncRequest)()

    assert result == "sync-response"
    assert len(sync_results) == 1
    assert "ChangedProductMetadata" in sync_results[0]
    assert not any("Entitlement" in key for key in sync_results[0])
    metadata = sync_results[0]["ChangedProductMetadata"]["BookMetadata"]
    assert metadata["Title"] == "Retitled"
    assert metadata["ContributorRoles"] == [{"Name": "New Author", "Role": "Author"}]
    assert token.books_last_modified == datetime(2024, 1, 2)


def test_sync_cursor_uses_last_changed_row_not_appended_pending_book(
        monkeypatch, app):
    app.wsgi_app.is_proxied = True
    token = SimpleNamespace(
        books_last_modified=datetime(2024, 1, 1),
        books_last_created=datetime(2024, 1, 1),
        books_last_id=-1,
        reading_state_last_modified=datetime(2024, 1, 1),
    )
    monkeypatch.setattr(
        kobo,
        "SyncToken",
        SimpleNamespace(SyncToken=SimpleNamespace(from_headers=lambda headers: token)),
    )
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(
        role_download=lambda: True,
        id=7,
        kobo_only_shelves_sync=False,
        name="tester",
    ))
    monkeypatch.setattr(
        kobo.config, "config_kepubifypath", False, raising=False)
    monkeypatch.setattr(kobo, "pending_redownload_device_key", lambda: "device")
    monkeypatch.setattr(
        kobo.kobo_sync_status, "pending_redownload_ids", lambda key: {500})
    monkeypatch.setattr(
        kobo.kobo_sync_status, "consume_pending_redownload",
        lambda book_id, device_key=None: None)
    monkeypatch.setattr(
        kobo.kobo_sync_status, "mark_pending_redownload",
        lambda book_id, device_key=None: None)
    monkeypatch.setattr(
        kobo.kobo_sync_status, "add_synced_books", lambda book_id: None)
    monkeypatch.setattr(kobo, "book_binary_changed_with_edit", lambda book: False)
    monkeypatch.setattr(
        kobo, "book_binary_changed_since", lambda book, timestamp: False)
    monkeypatch.setattr(
        kobo, "get_download_url_for_book", lambda *args, **kwargs: "download-url")
    monkeypatch.setattr(kobo, "get_or_create_reading_state", lambda book_id: SimpleNamespace(
        last_modified=datetime(2024, 1, 1)))
    monkeypatch.setattr(kobo, "get_metadata", lambda book: {
        "Title": book.uuid,
        "RevisionId": book.uuid,
    })
    monkeypatch.setattr(kobo, "sync_shelves", lambda *args, **kwargs: None)
    monkeypatch.setattr(kobo, "generate_sync_response", lambda *args, **kwargs: "sync")

    def make_book(book_id, modified):
        return SimpleNamespace(
            id=book_id,
            uuid="uuid-{}".format(book_id),
            timestamp=datetime(2024, 1, 1),
            last_modified=modified,
            path="Author/Book",
            data=[SimpleNamespace(name="book", format="EPUB", uncompressed_size=5)],
        )

    rows = [
        SimpleNamespace(
            Books=make_book(book_id, datetime(2024, 1, 2)),
            is_archived=False,
            last_modified=None,
            date_added=None,
        )
        for book_id in (10, 20)
    ]
    pending_book = make_book(500, datetime(2024, 1, 1))
    books_model = SimpleNamespace(
        id=column("books.id"),
        timestamp=column("books.timestamp"),
        last_modified=column("books.last_modified"),
    )
    reading_state_model = SimpleNamespace(
        book_id=column("reading.book_id"),
        user_id=column("reading.user_id"),
        last_modified=column("reading.last_modified"),
    )

    def session_query(*args, **kwargs):
        if args and args[0] is reading_state_model:
            return RecordingQuery()
        if len(args) == 1 and args[0] is books_model:
            return RecordingQuery(rows=[pending_book])
        return RecordingQuery(rows=rows, count=len(rows))

    monkeypatch.setattr(kobo, "db", SimpleNamespace(
        Books=books_model,
        Data=SimpleNamespace(format=column("books.format")),
    ))
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        reconnect_db=lambda *args, **kwargs: None,
        session=SimpleNamespace(query=session_query),
        common_filters=lambda **kwargs: column("common_filter"),
    ))
    monkeypatch.setattr(kobo, "ub", SimpleNamespace(
        app_DB_path="app.db",
        session=SimpleNamespace(query=lambda *args, **kwargs: RecordingQuery()),
        ArchivedBook=SimpleNamespace(
            book_id=column("archived.book_id"),
            user_id=column("archived.user_id"),
            last_modified=column("archived.last_modified"),
            is_archived=column("archived.is_archived"),
        ),
        KoboReadingState=reading_state_model,
    ))

    with app.test_request_context("/kobo/token/v1/library/sync"):
        result = _unwrap(kobo.HandleSyncRequest)()

    assert result == "sync"
    # The device cursor must stay at the last row of the ordered changed page.
    # Using the appended pending book's higher id would skip ids 10 and 20 on
    # the next sync now that the modification cursor has advanced.
    assert token.books_last_id == 20
    assert token.books_last_modified == datetime(2024, 1, 2)


@pytest.mark.parametrize("pending_already_selected", [True, False], ids=["selected", "appended"])
@pytest.mark.parametrize("book_timestamp", [
    datetime(2024, 1, 10), None], ids=["timestamp", "no-timestamp"])
def test_binary_rewrite_sync_reloads_in_place_without_removing_book(
        monkeypatch, app, tmp_path, pending_already_selected, book_timestamp):
    library = tmp_path / "library"
    book_file = library / "Author" / "Book" / "book.epub"
    book_file.parent.mkdir(parents=True)
    book_file.write_bytes(b"12345")
    rewritten_at = int(datetime(2024, 1, 11, tzinfo=timezone.utc).timestamp()) - 1
    os.utime(book_file, (rewritten_at, rewritten_at))

    app.wsgi_app.is_proxied = True
    token = SimpleNamespace(
        books_last_modified=datetime(2024, 1, 1),
        # This device already received the book before the rewrite; only its
        # modification cursor is behind.
        books_last_created=datetime(2024, 1, 10),
        books_last_id=-1,
        reading_state_last_modified=datetime(2024, 1, 1),
    )
    monkeypatch.setattr(
        kobo,
        "SyncToken",
        SimpleNamespace(SyncToken=SimpleNamespace(from_headers=lambda headers: token)),
    )
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(
        role_download=lambda: True,
        id=7,
        kobo_only_shelves_sync=False,
        name="tester",
    ))
    monkeypatch.setattr(kobo.config, "get_book_path", lambda: str(library))
    monkeypatch.setattr(kobo.config, "config_kepubifypath", False, raising=False)
    monkeypatch.setattr(kobo, "get_download_url_for_book", lambda *args, **kwargs: "download-url")
    monkeypatch.setattr(kobo, "get_or_create_reading_state",
                        lambda book_id: SimpleNamespace(last_modified=datetime(2024, 2, 4)))
    monkeypatch.setattr(
        kobo,
        "get_kobo_reading_state_response",
        lambda book, state: {"Location": "42%"},
    )
    monkeypatch.setattr(kobo, "get_metadata", lambda book: {
        "Title": "Rewritten Book",
        "RevisionId": book.uuid,
        "DownloadUrls": [{
            "Url": "download?v={}".format(
                kobo.get_book_format_binary_version(book, book.data[0]))
        }],
    })
    monkeypatch.setattr(kobo, "sync_shelves", lambda *args, **kwargs: None)
    monkeypatch.setattr(kobo.kobo_sync_status, "add_synced_books", lambda book_id: None)
    removed = []
    monkeypatch.setattr(
        kobo.kobo_sync_status,
        "remove_synced_book",
        lambda book_id: removed.append(book_id),
    )
    # When the changed-page query omits the rewritten book, the device's
    # pending marker must still bring it into this sync response.
    pending = set() if pending_already_selected else {42}
    device_keys = []
    monkeypatch.setattr(
        kobo.kobo_sync_status,
        "pending_redownload_ids",
        lambda device_key=None: (device_keys.append(device_key), set(pending))[1],
    )
    monkeypatch.setattr(
        kobo.kobo_sync_status,
        "mark_pending_redownload",
        lambda book_id, device_key=None: (
            device_keys.append(device_key), pending.add(book_id))[1],
    )
    monkeypatch.setattr(
        kobo.kobo_sync_status,
        "consume_pending_redownload",
        lambda book_id, device_key=None: (
            device_keys.append(device_key), pending.discard(book_id))[1],
    )

    sync_results = []
    cont_flags = []

    def capture_response(sync_token, results, set_cont=False):
        sync_results.extend(results)
        cont_flags.append(set_cont)
        return "sync-response"

    monkeypatch.setattr(kobo, "generate_sync_response", capture_response)

    book = SimpleNamespace(
        id=42,
        uuid="binary-uuid",
        timestamp=book_timestamp,
        last_modified=datetime(2024, 1, 11),
        path="Author/Book",
        data=[SimpleNamespace(name="book", format="EPUB", uncompressed_size=5)],
    )
    row = SimpleNamespace(
        Books=book,
        is_archived=False,
        last_modified=None,
        date_added=datetime(2024, 1, 10),
    )
    query = RecordingQuery(rows=[row] if pending_already_selected else [], count=0)
    reading_state_model = SimpleNamespace(
        book_id=column("reading.book_id"),
        user_id=column("reading.user_id"),
        last_modified=column("reading.last_modified"),
    )
    synced_model = SimpleNamespace(
        book_id=column("synced.book_id"),
        user_id=column("synced.user_id"),
    )
    books_model = SimpleNamespace(
        id=column("books.id"),
        timestamp=column("books.timestamp"),
        last_modified=column("books.last_modified"),
    )

    def session_query(*args, **kwargs):
        if args and args[0] is reading_state_model:
            return RecordingQuery()
        if len(args) == 1 and args[0] is books_model:
            return RecordingQuery(rows=[book])
        return query

    def ub_query(*args, **kwargs):
        if args and args[0] is synced_model.book_id:
            return RecordingQuery(rows=[SimpleNamespace(book_id=42)])
        return RecordingQuery()

    monkeypatch.setattr(kobo, "db", SimpleNamespace(
        Books=books_model,
        Data=SimpleNamespace(format=column("books.format")),
    ))
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        reconnect_db=lambda *args, **kwargs: None,
        session=SimpleNamespace(query=session_query),
        common_filters=lambda **kwargs: column("common_filter"),
    ))
    monkeypatch.setattr(kobo, "ub", SimpleNamespace(
        app_DB_path="app.db",
        session=SimpleNamespace(query=ub_query),
        KoboSyncedBooks=synced_model,
        ArchivedBook=SimpleNamespace(
            book_id=column("archived.book_id"),
            user_id=column("archived.user_id"),
            last_modified=column("archived.last_modified"),
            is_archived=column("archived.is_archived"),
        ),
        KoboReadingState=reading_state_model,
    ))

    with app.test_request_context("/kobo/token/v1/library/sync"):
        result = _unwrap(kobo.HandleSyncRequest)()

    assert result == "sync-response"
    assert len(sync_results) == 1
    assert "ChangedEntitlement" in sync_results[0]
    assert "NewEntitlement" not in sync_results[0]
    assert cont_flags == [True]
    assert pending == {42}
    assert set(device_keys) == {":"}

    preview = sync_results[0]["ChangedEntitlement"]
    assert preview["BookEntitlement"]["Accessibility"] == "Preview"
    assert preview["BookEntitlement"]["Id"] == "binary-uuid"
    assert preview["BookEntitlement"]["RevisionId"] == "binary-uuid"
    assert preview["BookEntitlement"]["IsRemoved"] is False
    assert preview["BookEntitlement"]["ActivePeriod"]["From"] == preview["BookEntitlement"]["Created"]
    assert preview["BookMetadata"]["Title"] == "Rewritten Book"
    # The pending reading-state update must ride along with the Preview
    # entitlement; it has already been excluded from ChangedReadingState.
    assert preview["ReadingState"] == {"Location": "42%"}
    assert all("ChangedReadingState" not in result for result in sync_results)
    assert token.reading_state_last_modified == datetime(2024, 2, 4)
    # The device already knew the book before the rewrite, so only its
    # modification cursor is behind and the Preview/Full exchange is used.
    assert token.books_last_created == datetime(2024, 1, 10)
    assert removed == []

    sync_results.clear()
    with app.test_request_context("/kobo/token/v1/library/sync"):
        result = _unwrap(kobo.HandleSyncRequest)()

    assert result == "sync-response"
    assert len(sync_results) == 1
    assert "NewEntitlement" in sync_results[0]
    assert "ChangedEntitlement" not in sync_results[0]
    assert cont_flags == [True, False]
    assert pending == set()

    full = sync_results[0]["NewEntitlement"]
    assert full["BookEntitlement"]["Accessibility"] == "Full"
    assert full["BookEntitlement"]["Id"] == "binary-uuid"
    assert full["BookEntitlement"]["RevisionId"] == "binary-uuid"
    assert full["BookEntitlement"]["IsRemoved"] is False
    assert full["BookEntitlement"]["ActivePeriod"]["From"] == full["BookEntitlement"]["Created"]
    version = "{}-{}".format(book_file.stat().st_mtime_ns, book_file.stat().st_size)
    assert full["BookMetadata"]["DownloadUrls"][0]["Url"] == "download?v={}".format(version)
    assert removed == []
    assert token.books_last_modified == datetime(2024, 1, 11)
    assert token.books_last_created == datetime(2024, 1, 10)


def test_fresh_device_gets_new_entitlement_despite_user_synced_ledger(monkeypatch, app, tmp_path):
    """A second/reset device must download books its token has never seen."""
    library = tmp_path / "library"
    book_file = library / "Author" / "Book" / "book.epub"
    book_file.parent.mkdir(parents=True)
    book_file.write_bytes(b"12345")
    old_mtime = int(datetime(2024, 1, 9, tzinfo=timezone.utc).timestamp())
    os.utime(book_file, (old_mtime, old_mtime))

    app.wsgi_app.is_proxied = True
    token = SimpleNamespace(
        books_last_modified=datetime(2024, 1, 1),
        books_last_created=datetime(1, 1, 1),
        books_last_id=-1,
        reading_state_last_modified=datetime(2024, 1, 1),
    )
    monkeypatch.setattr(
        kobo,
        "SyncToken",
        SimpleNamespace(SyncToken=SimpleNamespace(from_headers=lambda headers: token)),
    )
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(
        role_download=lambda: True,
        id=7,
        kobo_only_shelves_sync=False,
        name="tester",
    ))
    monkeypatch.setattr(kobo.config, "get_book_path", lambda: str(library))
    monkeypatch.setattr(kobo.config, "config_kepubifypath", False, raising=False)
    monkeypatch.setattr(kobo, "get_download_url_for_book", lambda *args, **kwargs: "download-url")
    monkeypatch.setattr(kobo, "get_or_create_reading_state",
                        lambda book_id: SimpleNamespace(last_modified=datetime.min))
    monkeypatch.setattr(kobo, "get_metadata", lambda book: {
        "Title": "Book",
        "RevisionId": book.uuid,
        "DownloadUrls": [],
    })
    monkeypatch.setattr(kobo, "sync_shelves", lambda *args, **kwargs: None)
    monkeypatch.setattr(kobo.kobo_sync_status, "add_synced_books", lambda book_id: None)
    monkeypatch.setattr(kobo.kobo_sync_status, "pending_redownload_ids",
                        lambda device_key=None: set())
    sync_results = []
    monkeypatch.setattr(
        kobo,
        "generate_sync_response",
        lambda sync_token, results, set_cont=False: sync_results.extend(results) or "sync-response",
    )

    book = SimpleNamespace(
        id=42,
        uuid="fresh-device-uuid",
        timestamp=datetime(2024, 1, 10),
        last_modified=datetime(2024, 1, 11),
        path="Author/Book",
        data=[SimpleNamespace(name="book", format="EPUB", uncompressed_size=5)],
    )
    row = SimpleNamespace(
        Books=book,
        is_archived=False,
        last_modified=None,
        date_added=datetime(2024, 1, 10),
    )
    query = RecordingQuery(rows=[row], count=0)
    reading_state_model = SimpleNamespace(
        book_id=column("reading.book_id"),
        user_id=column("reading.user_id"),
        last_modified=column("reading.last_modified"),
    )
    synced_model = SimpleNamespace(
        book_id=column("synced.book_id"),
        user_id=column("synced.user_id"),
    )
    books_model = SimpleNamespace(
        id=column("books.id"),
        timestamp=column("books.timestamp"),
        last_modified=column("books.last_modified"),
    )

    def session_query(*args, **kwargs):
        if len(args) == 1 and args[0] is books_model:
            return RecordingQuery(rows=[book])
        return query

    def ub_query(*args, **kwargs):
        # The account-level ledger says another device already got this book.
        if args and args[0] is synced_model.book_id:
            return RecordingQuery(rows=[SimpleNamespace(book_id=42)])
        return RecordingQuery()

    monkeypatch.setattr(kobo, "db", SimpleNamespace(
        Books=books_model,
        Data=SimpleNamespace(format=column("books.format")),
    ))
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        reconnect_db=lambda *args, **kwargs: None,
        session=SimpleNamespace(query=session_query),
        common_filters=lambda **kwargs: column("common_filter"),
    ))
    monkeypatch.setattr(kobo, "ub", SimpleNamespace(
        app_DB_path="app.db",
        session=SimpleNamespace(query=ub_query),
        KoboSyncedBooks=synced_model,
        ArchivedBook=SimpleNamespace(
            book_id=column("archived.book_id"),
            user_id=column("archived.user_id"),
            last_modified=column("archived.last_modified"),
            is_archived=column("archived.is_archived"),
        ),
        KoboReadingState=reading_state_model,
    ))

    with app.test_request_context("/kobo/token/v1/library/sync"):
        result = _unwrap(kobo.HandleSyncRequest)()

    assert result == "sync-response"
    assert len(sync_results) == 1
    assert "NewEntitlement" in sync_results[0]
    assert "ChangedProductMetadata" not in sync_results[0]
    assert sync_results[0]["NewEntitlement"]["BookEntitlement"]["Id"] == "fresh-device-uuid"
    assert token.books_last_created == datetime(2024, 1, 10)


def test_archive_change_is_selected_from_archive_timestamp(monkeypatch, app):
    app.wsgi_app.is_proxied = True
    token = SimpleNamespace(
        books_last_modified=datetime(2024, 1, 1),
        books_last_created=datetime(2024, 1, 1),
        books_last_id=-1,
        archive_last_modified=datetime(2024, 1, 1),
        reading_state_last_modified=datetime(2024, 1, 1),
    )
    monkeypatch.setattr(
        kobo,
        "SyncToken",
        SimpleNamespace(SyncToken=SimpleNamespace(from_headers=lambda headers: token)),
    )
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(
        role_download=lambda: True,
        id=7,
        kobo_only_shelves_sync=False,
        name="tester",
    ))
    monkeypatch.setattr(kobo.config, "config_kepubifypath", False, raising=False)
    monkeypatch.setattr(kobo, "get_download_url_for_book", lambda *args, **kwargs: "download-url")
    monkeypatch.setattr(kobo, "get_or_create_reading_state", lambda book_id: SimpleNamespace(last_modified=datetime.min))
    entitlement_calls = []
    monkeypatch.setattr(kobo, "create_book_entitlement", lambda book, archived: entitlement_calls.append((book.id, archived)) or {})
    monkeypatch.setattr(kobo, "get_metadata", lambda book: {})
    monkeypatch.setattr(kobo, "sync_shelves", lambda *args, **kwargs: None)
    monkeypatch.setattr(kobo.kobo_sync_status, "add_synced_books", lambda book_id: None)
    monkeypatch.setattr(
        kobo,
        "generate_sync_response",
        lambda sync_token, results, set_cont=False: "sync-response",
    )

    book = SimpleNamespace(
        id=42,
        uuid="archived-uuid",
        timestamp=datetime(2020, 1, 1),
        last_modified=datetime(2024, 1, 2),
        data=[SimpleNamespace(format="EPUB")],
    )
    archived_timestamp = datetime(2024, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
    row = SimpleNamespace(Books=book, is_archived=True, last_modified=archived_timestamp)
    filters = []
    orders = []
    query = RecordingQuery(rows=[row], filters=filters, orders=orders)
    reading_state_model = SimpleNamespace(
        book_id=column("reading.book_id"),
        user_id=column("reading.user_id"),
        last_modified=column("reading.last_modified"),
    )

    def session_query(*args, **kwargs):
        if args and args[0] is reading_state_model:
            return RecordingQuery()
        return query

    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        reconnect_db=lambda *args, **kwargs: None,
        session=SimpleNamespace(query=session_query),
        common_filters=lambda **kwargs: column("common_filter"),
    ))
    monkeypatch.setattr(kobo, "db", SimpleNamespace(
        Books=SimpleNamespace(
            id=column("books.id"),
            timestamp=column("books.timestamp"),
            last_modified=column("books.last_modified"),
            data=column("books.data"),
        ),
        Data=SimpleNamespace(format=column("books.format")),
    ))
    monkeypatch.setattr(kobo, "ub", SimpleNamespace(
        app_DB_path="app.db",
        session=SimpleNamespace(query=lambda *args, **kwargs: RecordingQuery()),
        ArchivedBook=SimpleNamespace(
            book_id=column("archived.book_id"),
            user_id=column("archived.user_id"),
            last_modified=column("archived.last_modified"),
            is_archived=column("archived.is_archived"),
        ),
        KoboReadingState=reading_state_model,
    ))

    with app.test_request_context("/kobo/token/v1/library/sync"):
        result = _unwrap(kobo.HandleSyncRequest)()

    assert result == "sync-response"
    assert entitlement_calls == [(42, True)]
    change_expressions = " ".join(str(expression) for expression in filters + orders)
    assert "archived.last_modified" in change_expressions
    assert "coalesce" in change_expressions.lower()
    expected_timestamp = archived_timestamp.replace(tzinfo=None)
    assert token.books_last_modified == expected_timestamp
    assert token.archive_last_modified == expected_timestamp


def test_changed_entitlement_includes_reading_state_once(monkeypatch, app):
    app.wsgi_app.is_proxied = True
    token = SimpleNamespace(
        books_last_modified=datetime(2024, 1, 1),
        books_last_created=datetime(2024, 1, 1),
        books_last_id=-1,
        archive_last_modified=datetime(2024, 1, 1),
        reading_state_last_modified=datetime(2024, 1, 1),
    )
    monkeypatch.setattr(
        kobo,
        "SyncToken",
        SimpleNamespace(SyncToken=SimpleNamespace(from_headers=lambda headers: token)),
    )
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(
        role_download=lambda: True,
        id=7,
        kobo_only_shelves_sync=False,
        name="tester",
    ))
    monkeypatch.setattr(kobo.config, "config_kepubifypath", False, raising=False)
    monkeypatch.setattr(kobo, "get_download_url_for_book", lambda *args, **kwargs: "download-url")
    monkeypatch.setattr(kobo, "get_or_create_reading_state", lambda book_id: SimpleNamespace(
        last_modified=datetime(2024, 2, 4)
    ))
    monkeypatch.setattr(
        kobo,
        "get_kobo_reading_state_response",
        lambda book, state: {"Location": "42%"},
    )
    monkeypatch.setattr(kobo, "create_book_entitlement", lambda book, archived: {})
    monkeypatch.setattr(kobo, "get_metadata", lambda book: {})
    monkeypatch.setattr(kobo, "book_binary_changed_with_edit", lambda book: False)
    monkeypatch.setattr(kobo, "sync_shelves", lambda *args, **kwargs: None)
    monkeypatch.setattr(kobo.kobo_sync_status, "add_synced_books", lambda book_id: None)

    sync_results = []
    monkeypatch.setattr(
        kobo,
        "generate_sync_response",
        lambda sync_token, results, set_cont=False: sync_results.extend(results) or "sync-response",
    )

    book = SimpleNamespace(
        id=42,
        uuid="reading-uuid",
        timestamp=datetime(2020, 1, 1),
        last_modified=datetime(2024, 1, 2),
        data=[SimpleNamespace(format="EPUB")],
    )
    row = SimpleNamespace(
        Books=book,
        is_archived=False,
        last_modified=datetime(2024, 1, 3, tzinfo=timezone.utc),
        date_added=datetime(2020, 1, 1),
    )
    query = RecordingQuery(rows=[row], count=0)
    reading_state_model = SimpleNamespace(
        book_id=column("reading.book_id"),
        user_id=column("reading.user_id"),
        last_modified=column("reading.last_modified"),
    )
    reading_query = RecordingQuery()

    def session_query(*args, **kwargs):
        if args and args[0] is reading_state_model:
            return reading_query
        return query

    session = SimpleNamespace(query=session_query)
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        reconnect_db=lambda *args, **kwargs: None,
        session=session,
        common_filters=lambda **kwargs: column("common_filter"),
    ))
    monkeypatch.setattr(kobo, "db", SimpleNamespace(
        Books=SimpleNamespace(
            id=column("books.id"),
            timestamp=column("books.timestamp"),
            last_modified=column("books.last_modified"),
        ),
        Data=SimpleNamespace(format=column("books.format")),
    ))
    monkeypatch.setattr(kobo, "ub", SimpleNamespace(
        app_DB_path="app.db",
        session=session,
        ArchivedBook=SimpleNamespace(
            book_id=column("archived.book_id"),
            user_id=column("archived.user_id"),
            last_modified=column("archived.last_modified"),
            is_archived=column("archived.is_archived"),
        ),
        KoboReadingState=reading_state_model,
    ))

    with app.test_request_context("/kobo/token/v1/library/sync"):
        result = _unwrap(kobo.HandleSyncRequest)()

    assert result == "sync-response"
    assert len(sync_results) == 1
    assert "ChangedEntitlement" in sync_results[0]
    assert sync_results[0]["ChangedEntitlement"]["ReadingState"] == {"Location": "42%"}
    assert all("ChangedReadingState" not in result for result in sync_results)
    assert token.reading_state_last_modified == datetime(2024, 2, 4)
    def excludes_book_id(expression):
        clauses = getattr(expression, "clauses", (expression,))
        return any(
            "NOT IN" in str(clause).upper()
            and getattr(getattr(clause, "right", None), "value", None) == [42]
            for clause in clauses
        )

    assert any(excludes_book_id(expression) for expression in reading_query.filters)


def test_null_book_last_modified_is_selected_and_advances_sync_token(monkeypatch, app):
    app.wsgi_app.is_proxied = True
    book_timestamp = datetime(2024, 1, 3, 4, 5, 6, tzinfo=timezone.utc)
    token = SimpleNamespace(
        books_last_modified=datetime(2024, 1, 1),
        books_last_created=datetime(2024, 1, 1),
        books_last_id=-1,
        archive_last_modified=datetime(2024, 1, 1),
        reading_state_last_modified=datetime(2024, 1, 1),
    )
    monkeypatch.setattr(
        kobo,
        "SyncToken",
        SimpleNamespace(SyncToken=SimpleNamespace(from_headers=lambda headers: token)),
    )
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(
        role_download=lambda: True,
        id=7,
        kobo_only_shelves_sync=False,
        name="tester",
    ))
    monkeypatch.setattr(kobo.config, "config_kepubifypath", False, raising=False)
    monkeypatch.setattr(kobo, "get_download_url_for_book", lambda *args, **kwargs: "download-url")
    monkeypatch.setattr(kobo, "get_or_create_reading_state",
                        lambda book_id: SimpleNamespace(last_modified=datetime.min))
    monkeypatch.setattr(kobo, "create_book_entitlement", lambda book, archived: {})
    monkeypatch.setattr(kobo, "get_metadata", lambda book: {})
    monkeypatch.setattr(kobo, "sync_shelves", lambda *args, **kwargs: None)
    monkeypatch.setattr(kobo.kobo_sync_status, "add_synced_books", lambda book_id: None)
    monkeypatch.setattr(
        kobo,
        "generate_sync_response",
        lambda sync_token, results, set_cont=False: "sync-response",
    )

    book = SimpleNamespace(
        id=42,
        uuid="legacy-uuid",
        timestamp=book_timestamp,
        last_modified=None,
        data=[SimpleNamespace(format="EPUB")],
    )
    row = SimpleNamespace(Books=book, is_archived=False, last_modified=None)
    filters = []
    orders = []
    query = RecordingQuery(rows=[row], filters=filters, orders=orders)
    reading_state_model = SimpleNamespace(
        book_id=column("reading.book_id"),
        user_id=column("reading.user_id"),
        last_modified=column("reading.last_modified"),
    )

    def session_query(*args, **kwargs):
        if args and args[0] is reading_state_model:
            return RecordingQuery()
        return query

    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        reconnect_db=lambda *args, **kwargs: None,
        session=SimpleNamespace(query=session_query),
        common_filters=lambda **kwargs: column("common_filter"),
    ))
    monkeypatch.setattr(kobo, "db", SimpleNamespace(
        Books=SimpleNamespace(
            id=column("books.id"),
            timestamp=column("books.timestamp"),
            last_modified=column("books.last_modified"),
            data=column("books.data"),
        ),
        Data=SimpleNamespace(format=column("books.format")),
    ))
    monkeypatch.setattr(kobo, "ub", SimpleNamespace(
        app_DB_path="app.db",
        session=SimpleNamespace(query=lambda *args, **kwargs: RecordingQuery()),
        ArchivedBook=SimpleNamespace(
            book_id=column("archived.book_id"),
            user_id=column("archived.user_id"),
            last_modified=column("archived.last_modified"),
            is_archived=column("archived.is_archived"),
        ),
        KoboReadingState=reading_state_model,
    ))

    with app.test_request_context("/kobo/token/v1/library/sync"):
        result = _unwrap(kobo.HandleSyncRequest)()

    assert result == "sync-response"
    change_expressions = " ".join(str(expression) for expression in filters + orders)
    assert "coalesce" in change_expressions.lower()
    assert "books.timestamp" in change_expressions
    assert token.books_last_modified == book_timestamp.replace(tzinfo=None)
    assert token.books_last_id == 42


def test_create_book_entitlement_uses_timestamp_when_last_modified_missing():
    timestamp = datetime(2020, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    book = SimpleNamespace(uuid="legacy-uuid", timestamp=timestamp, last_modified=None)

    entitlement = kobo.create_book_entitlement(book, archived=False)

    assert entitlement["LastModified"] == "2020-01-02T03:04:05Z"
    assert entitlement["Created"] == "2020-01-02T03:04:05Z"
    assert entitlement["ActivePeriod"]["From"] == "2020-01-02T03:04:05Z"


def test_book_change_filter_uses_id_only_during_capped_full_sync(monkeypatch):
    from sqlalchemy import Column, DateTime, Integer, MetaData, Table, create_engine, select

    metadata = MetaData()
    books = Table(
        "books", metadata,
        Column("id", Integer, primary_key=True),
        Column("last_modified", DateTime),
    )
    engine = create_engine("sqlite:///:memory:")
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(books.insert(), [
            {"id": 1, "last_modified": datetime(2025, 1, 1)},
            {"id": 8, "last_modified": datetime(2020, 1, 1)},
        ])

    monkeypatch.setattr(kobo, "db", SimpleNamespace(Books=SimpleNamespace(id=books.c.id)))
    token = SimpleNamespace(
        books_last_created=datetime.min,
        books_last_modified=datetime(2020, 1, 1),
        books_last_id=7,
    )

    with engine.connect() as connection:
        ids = connection.execute(
            select(books.c.id).where(
                kobo.book_change_filter(token, books.c.last_modified))
        ).scalars().all()
    engine.dispose()

    assert ids == [8]
    assert kobo._full_sync_in_progress(token) is True
    token.books_last_created = datetime(2024, 1, 1)
    assert kobo._full_sync_in_progress(token) is False


def test_dedupe_can_emit_in_book_id_order():
    rows = [
        SimpleNamespace(
            Books=SimpleNamespace(id=30),
            last_modified=datetime(2024, 1, 1),
            date_added=None),
        SimpleNamespace(
            Books=SimpleNamespace(id=2),
            last_modified=datetime(2024, 2, 1),
            date_added=None),
        SimpleNamespace(
            Books=SimpleNamespace(id=2),
            last_modified=datetime(2024, 3, 1),
            date_added=None),
    ]

    assert [row.Books.id for row in kobo._dedupe_changed_books(
        rows, order_by_id=True)] == [2, 30]
    by_timestamp = kobo._dedupe_changed_books(rows)
    assert [row.Books.id for row in by_timestamp] == [30, 2]
    assert [row.last_modified for row in by_timestamp
            if row.Books.id == 2] == [datetime(2024, 3, 1)]


def test_max_created_through_applies_shelf_filters(monkeypatch, app):
    query = RecordingQuery()
    query.scalar = lambda: datetime(2024, 2, 1)
    with app.app_context():
        monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
            session=SimpleNamespace(query=lambda *args, **kwargs: query),
            common_filters=lambda **kwargs: column("common_filter")))
        monkeypatch.setattr(kobo, "db", SimpleNamespace(
            Books=SimpleNamespace(
                id=column("books.id"), timestamp=column("books.timestamp")),
            Data=SimpleNamespace(format=column("books.format")),
        ))
        monkeypatch.setattr(kobo, "ub", SimpleNamespace(
            BookShelf=SimpleNamespace(book_id=column("shelf.book_id")),
            Shelf=SimpleNamespace(
                user_id=column("shelf.user_id"), kobo_sync=column("shelf.kobo_sync")),
        ))
        monkeypatch.setattr(kobo, "current_user", SimpleNamespace(id=7))

        assert kobo._max_created_through(-1, True) == datetime.min
        assert kobo._max_created_through(42, True) == datetime(2024, 2, 1)
        assert len(query.joins) == 4
        assert len(query.filters) == 5


def test_book_change_filter_uses_id_as_timestamp_tie_breaker():
    token = SimpleNamespace(
        books_last_modified=datetime(2024, 1, 1),
        books_last_id=7,
    )

    paged = str(kobo.book_change_filter(token, column("books.last_modified")))
    assert " OR " in paged.upper()
    assert ">" in paged
    assert "=" in paged
    assert "books.id" in paged

    token.books_last_id = -1
    initial = str(kobo.book_change_filter(token, column("books.last_modified")))
    assert "books.id" not in initial
    assert " OR " not in initial.upper()
    assert "> :" in initial


def test_book_change_filter_keeps_newer_timestamp_with_lower_id(monkeypatch):
    from sqlalchemy import Column, DateTime, Integer, MetaData, Table, create_engine, select

    metadata = MetaData()
    books = Table(
        "books", metadata,
        Column("id", Integer, primary_key=True),
        Column("last_modified", DateTime),
    )
    engine = create_engine("sqlite:///:memory:")
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(books.insert(), [
            {"id": 100, "last_modified": datetime(2024, 1, 1)},
            {"id": 1, "last_modified": datetime(2024, 1, 10)},
        ])

    monkeypatch.setattr(kobo, "db", SimpleNamespace(Books=SimpleNamespace(id=books.c.id)))
    token = SimpleNamespace(
        books_last_modified=datetime(2024, 1, 1),
        books_last_id=100,
    )

    with engine.connect() as connection:
        ids = connection.execute(
            select(books.c.id).where(kobo.book_change_filter(token, books.c.last_modified))
        ).scalars().all()
    engine.dispose()

    assert ids == [1]


def test_sync_token_round_trips_book_cursor():
    token = SyncTokenService.SyncToken(
        raw_kobo_store_token="raw-store-token",
        books_last_created=datetime(2024, 1, 1),
        books_last_modified=datetime(2024, 1, 2, 3, 4, 5),
        books_last_id=17,
    )
    header = SyncTokenService.SyncToken.SYNC_TOKEN_HEADER

    restored = SyncTokenService.SyncToken.from_headers({header: token.build_sync_token()})
    assert restored.books_last_id == 17
    assert restored.books_last_modified == token.books_last_modified
    assert "17" in str(token)

    token.books_last_id = "not-an-id"
    malformed = SyncTokenService.SyncToken.from_headers({header: token.build_sync_token()})
    assert malformed.books_last_id == -1


def test_sync_token_round_trips_sync_id_and_accepts_legacy_tokens():
    token = SyncTokenService.SyncToken(
        raw_kobo_store_token="raw-store-token",
        books_last_created=datetime(2024, 1, 1),
        books_last_id=17,
        kobo_sync_id="installation-user-id",
    )
    header = SyncTokenService.SyncToken.SYNC_TOKEN_HEADER

    restored = SyncTokenService.SyncToken.from_headers({header: token.build_sync_token()})
    assert restored.kobo_sync_id == "installation-user-id"

    legacy_header = SyncTokenService.b64encode_json({
        "version": "1-1-0",
        "data": {
            "raw_kobo_store_token": "",
            "books_last_modified": 1700000000.0,
            "books_last_id": 4,
        },
    })
    legacy = SyncTokenService.SyncToken.from_headers({header: legacy_header})
    assert legacy.kobo_sync_id == ""
    assert legacy.books_last_id == 4


def test_reset_foreign_sync_token_resets_cursors_only_once(monkeypatch):
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(kobo_sync_id="current-id"))
    token = SyncTokenService.SyncToken(
        raw_kobo_store_token="raw-store-token",
        books_last_created=datetime(2024, 1, 1),
        books_last_modified=datetime(2024, 1, 2),
        archive_last_modified=datetime(2024, 1, 3),
        reading_state_last_modified=datetime(2024, 1, 4),
        tags_last_modified=datetime(2024, 1, 5),
        books_last_id=17,
        kobo_sync_id="old-id",
    )

    assert kobo.reset_foreign_sync_token(token) is True
    assert token.books_last_created == datetime.min
    assert token.books_last_modified == datetime.min
    assert token.archive_last_modified == datetime.min
    assert token.reading_state_last_modified == datetime.min
    assert token.tags_last_modified == datetime.min
    assert token.books_last_id == -1
    assert token.raw_kobo_store_token == "raw-store-token"
    assert token.kobo_sync_id == "current-id"

    assert kobo.reset_foreign_sync_token(token) is False
    assert token.books_last_modified == datetime.min

    current = SyncTokenService.SyncToken(
        books_last_modified=datetime(2024, 2, 1),
        kobo_sync_id="current-id",
    )
    assert kobo.reset_foreign_sync_token(current) is False
    assert current.books_last_modified == datetime(2024, 2, 1)


def test_user_kobo_sync_id_migration_adds_and_populates_column(tmp_path):
    database = tmp_path / "app.db"
    engine = create_engine(f"sqlite:///{database}")
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE user (id INTEGER PRIMARY KEY, name VARCHAR(64))"))
        connection.execute(text(
            "INSERT INTO user (id, name) VALUES (1, 'one'), (2, 'two')"))
    session = scoped_session(sessionmaker(bind=engine))

    ub.migrate_user_kobo_sync_id_table(engine, session)

    columns = {column["name"] for column in inspect(engine).get_columns("user")}
    assert "kobo_sync_id" in columns
    with engine.connect() as connection:
        sync_ids = connection.execute(text(
            "SELECT kobo_sync_id FROM user ORDER BY id")).scalars().all()
    assert len(sync_ids) == 2
    assert all(sync_ids)
    assert len(set(sync_ids)) == 2
    session.remove()


def test_rotate_kobo_sync_id_changes_existing_user():
    engine = create_engine("sqlite://")
    ub.Base.metadata.create_all(engine, tables=[ub.User.__table__])
    session = scoped_session(sessionmaker(bind=engine))
    user = ub.User(name="tester", password="secret", kobo_sync_id="old-id")
    session.add(user)
    session.commit()

    new_id = ub.rotate_kobo_sync_id(user.id, session)
    session.commit()

    assert new_id and new_id != "old-id"
    assert session.query(ub.User).filter(ub.User.id == user.id).one().kobo_sync_id == new_id
    assert ub.rotate_kobo_sync_id(999, session) == ""
    session.remove()


def test_full_kobo_sync_rotates_sync_id(monkeypatch, app):
    class DeleteQuery:
        def filter(self, *args):
            return self

        def delete(self):
            return 2

    monkeypatch.setattr(ub, "session", SimpleNamespace(query=lambda *args: DeleteQuery()))
    rotated = []
    monkeypatch.setattr(
        ub, "rotate_kobo_sync_id",
        lambda user_id: rotated.append(user_id) or "new-id")
    commits = []
    monkeypatch.setattr(ub, "session_commit", lambda message=None: commits.append(message))
    cleared = []
    monkeypatch.setattr(
        kobo_sync_status, "clear_all_continuation_tokens",
        lambda user_id: cleared.append(user_id))

    with app.app_context():
        response = admin.do_full_kobo_sync(7)

    assert rotated == [7]
    assert cleared == [7]
    assert commits == ["2 sync entries deleted"]
    assert response.status_code == 200


def test_generate_auth_token_sets_no_store_header(monkeypatch, app):
    class TokenQuery:
        def filter(self, *args):
            return self

        def first(self):
            return SimpleNamespace(auth_token="token")

    class BookQuery:
        def join(self, *args):
            return self

        def all(self):
            return []

    fake_ub = SimpleNamespace(
        session=SimpleNamespace(query=lambda *args: TokenQuery()),
        session_commit=lambda: None,
        RemoteAuthToken=ub.RemoteAuthToken,
        User=ub.User,
    )
    fake_response = SimpleNamespace(headers={})
    monkeypatch.setattr(kobo_auth, "ub", fake_ub)
    monkeypatch.setattr(
        kobo_auth, "current_user",
        SimpleNamespace(id=7, name="tester", role_admin=lambda: True))
    monkeypatch.setattr(
        kobo_auth, "calibre_db",
        SimpleNamespace(session=SimpleNamespace(query=lambda *args: BookQuery())))
    monkeypatch.setattr(
        kobo_auth, "render_title_template", lambda *args, **kwargs: fake_response)

    with app.test_request_context("/kobo_auth/generate_auth_token/7"):
        response = _unwrap(kobo_auth.generate_auth_token)(7)

    assert response is fake_response
    assert response.headers["Cache-Control"] == "no-store"


def test_user_kobo_sync_id_migration_keeps_existing_column(tmp_path):
    database = tmp_path / "app.db"
    engine = create_engine(f"sqlite:///{database}")
    ub.Base.metadata.create_all(engine, tables=[ub.User.__table__])
    session = scoped_session(sessionmaker(bind=engine))
    user = ub.User(name="tester", password="secret")
    session.add(user)
    session.commit()
    original_id = user.kobo_sync_id

    ub.migrate_user_kobo_sync_id_table(engine, session)

    restored = session.query(ub.User).filter(ub.User.id == user.id).one()
    assert restored.kobo_sync_id == original_id
    session.remove()


def test_migrate_database_runs_user_kobo_sync_id_migration(monkeypatch):
    migrations = (
        "add_missing_tables",
        "migrate_registration_table",
        "migrate_user_session_table",
        "migrate_remote_auth_token_table",
        "migrate_kobo_pending_redownload_table",
        "migrate_user_kobo_sync_id_table",
    )
    called = []
    for name in migrations:
        monkeypatch.setattr(ub, name, lambda *args, _name=name: called.append(_name))

    ub.migrate_Database(SimpleNamespace(bind=object()))

    assert called == list(migrations)


def test_whole_library_sync_uses_token_cursor_not_synced_ledger(monkeypatch, app):
    app.wsgi_app.is_proxied = True
    token = SimpleNamespace(
        books_last_modified=datetime(2024, 1, 1),
        books_last_created=datetime(2024, 1, 1),
        books_last_id=4,
        reading_state_last_modified=datetime(2024, 1, 1),
    )
    monkeypatch.setattr(
        kobo,
        "SyncToken",
        SimpleNamespace(SyncToken=SimpleNamespace(from_headers=lambda headers: token)),
    )
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(
        role_download=lambda: True,
        id=7,
        kobo_only_shelves_sync=False,
        name="tester",
    ))
    monkeypatch.setattr(kobo.config, "config_kepubifypath", False, raising=False)
    monkeypatch.setattr(kobo, "get_download_url_for_book", lambda *args, **kwargs: "download-url")
    monkeypatch.setattr(kobo, "get_or_create_reading_state", lambda book_id: SimpleNamespace(last_modified=datetime.min))
    monkeypatch.setattr(kobo, "create_book_entitlement", lambda book, archived: {})
    monkeypatch.setattr(kobo, "get_metadata", lambda book: {})
    monkeypatch.setattr(kobo, "sync_shelves", lambda *args, **kwargs: None)
    monkeypatch.setattr(kobo.kobo_sync_status, "add_synced_books", lambda book_id: None)
    monkeypatch.setattr(
        kobo,
        "generate_sync_response",
        lambda sync_token, results, set_cont=False: "sync-response",
    )

    book = SimpleNamespace(
        id=12,
        uuid="book-uuid",
        timestamp=datetime(2024, 1, 2),
        last_modified=datetime(2024, 1, 3),
        data=[SimpleNamespace(format="EPUB")],
    )
    row = SimpleNamespace(Books=book, is_archived=False)
    filters = []
    orders = []
    query = RecordingQuery(rows=[row], filters=filters, orders=orders)
    reading_state_model = SimpleNamespace(
        book_id=column("reading.book_id"),
        user_id=column("reading.user_id"),
        last_modified=column("reading.last_modified"),
    )
    reading_query = RecordingQuery()
    synced_model = SimpleNamespace(
        book_id=column("synced.book_id"),
        user_id=column("synced.user_id"),
    )

    def session_query(*args, **kwargs):
        if args and args[0] is reading_state_model:
            return reading_query
        if args and args[0] is synced_model.book_id:
            return RecordingQuery()
        return query

    session = SimpleNamespace(query=session_query)
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        reconnect_db=lambda *args, **kwargs: None,
        session=session,
        common_filters=lambda **kwargs: column("common_filter"),
    ))
    monkeypatch.setattr(kobo, "db", SimpleNamespace(
        Books=SimpleNamespace(
            id=column("books.id"),
            timestamp=column("books.timestamp"),
            last_modified=column("books.last_modified"),
            data=column("books.data"),
        ),
        Data=SimpleNamespace(format=column("books.format")),
    ))
    monkeypatch.setattr(kobo, "ub", SimpleNamespace(
        app_DB_path="app.db",
        session=session,
        KoboSyncedBooks=synced_model,
        ArchivedBook=SimpleNamespace(
            book_id=column("archived.book_id"),
            user_id=column("archived.user_id"),
            last_modified=column("archived.last_modified"),
            is_archived=column("archived.is_archived"),
        ),
        KoboReadingState=reading_state_model,
    ))

    with app.test_request_context("/kobo/token/v1/library/sync"):
        result = _unwrap(kobo.HandleSyncRequest)()

    assert result == "sync-response"
    assert token.books_last_id == 12
    assert any("books.last_modified" in str(expression) for expression in filters)
    assert any("books.id" in str(expression) for expression in filters)
    assert all("synced.book_id" not in str(expression) for expression in filters)
    assert any("books.last_modified" in str(expression) for expression in orders)


def test_get_book_format_size_uses_real_file_and_falls_back(tmp_path, monkeypatch):
    library = tmp_path / "library"
    book_file = library / "Author" / "Book" / "book.epub"
    book_file.parent.mkdir(parents=True)
    book_file.write_bytes(b"1234567890")
    monkeypatch.setattr(kobo.config, "get_book_path", lambda: str(library))
    book_data = SimpleNamespace(name="book", format="EPUB", uncompressed_size=99)
    book = SimpleNamespace(path="Author/Book", id=1)

    assert kobo.get_book_format_size(book, book_data) == 10

    book_data = SimpleNamespace(name="missing", format="EPUB", uncompressed_size=77)
    assert kobo.get_book_format_size(book, book_data) == 77


def test_sync_batches_new_entitlements_and_skips_duplicate_formats(monkeypatch, app):
    """Nickel preflights every offered book; cap NewEntitlement per response."""
    app.wsgi_app.is_proxied = True
    token = SimpleNamespace(
        books_last_modified=datetime(2024, 1, 1),
        books_last_created=datetime.min,
        books_last_id=-1,
        reading_state_last_modified=datetime(2024, 1, 1),
    )
    monkeypatch.setattr(
        kobo, "SyncToken",
        SimpleNamespace(SyncToken=SimpleNamespace(from_headers=lambda headers: token)),
    )
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(
        role_download=lambda: True,
        id=7,
        kobo_only_shelves_sync=False,
        name="tester",
    ))
    monkeypatch.setattr(kobo.config, "config_kepubifypath", False, raising=False)
    monkeypatch.setattr(kobo, "pending_redownload_device_key", lambda: "device")
    monkeypatch.setattr(kobo.kobo_sync_status, "pending_redownload_ids", lambda key: set())
    monkeypatch.setattr(kobo.kobo_sync_status, "consume_pending_redownload",
                        lambda book_id, device_key=None: None)
    monkeypatch.setattr(kobo.kobo_sync_status, "mark_pending_redownload",
                        lambda book_id, device_key=None: None)
    monkeypatch.setattr(kobo.kobo_sync_status, "add_synced_books", lambda book_id: None)
    monkeypatch.setattr(kobo, "get_book_binary_change_time",
                        lambda book: datetime(2024, 1, 1))
    monkeypatch.setattr(kobo, "book_binary_changed_with_edit",
                        lambda book, binary_change_time=None: False)
    monkeypatch.setattr(kobo, "book_binary_changed_since",
                        lambda book, timestamp, binary_change_time=None: False)
    monkeypatch.setattr(kobo, "get_download_url_for_book",
                        lambda *args, **kwargs: "download-url")
    monkeypatch.setattr(kobo, "get_or_create_reading_state",
                        lambda book_id: SimpleNamespace(
                            last_modified=datetime(2024, 1, 1 + book_id)))
    monkeypatch.setattr(kobo, "get_kobo_reading_state_response",
                        lambda book, state: {"LastModified": state.last_modified})
    monkeypatch.setattr(kobo, "get_metadata",
                        lambda book: {"Title": book.uuid, "RevisionId": book.uuid})
    monkeypatch.setattr(kobo, "sync_shelves", lambda *args, **kwargs: None)

    sync_results = []
    cont_flags = []

    def capture_response(sync_token, results, set_cont=False):
        sync_results.extend(results)
        cont_flags.append(set_cont)
        return "sync-response"

    monkeypatch.setattr(kobo, "generate_sync_response", capture_response)

    def make_row(book_id, date_added=None):
        book = SimpleNamespace(
            id=book_id,
            uuid="uuid-{}".format(book_id),
            timestamp=datetime(2024, 1, 1 + book_id),
            last_modified=datetime(2024, 1, 1 + book_id),
            path="Author/Book",
            data=[SimpleNamespace(name="book", format="EPUB", uncompressed_size=5)],
        )
        return SimpleNamespace(
            Books=book,
            is_archived=False,
            last_modified=None,
            date_added=date_added,
        )

    paged_rows = [make_row(book_id) for book_id in (1, 2, 2, 3, 4, 5, 6, 7)]
    # A book on two Kobo shelves has a second row with a newer date_added.
    # Dedup must keep that row so the cursor does not leave it for next sync.
    rows = paged_rows + [make_row(5, date_added=datetime(2024, 1, 6, 12))]
    query = RecordingQuery(rows=rows, count=len(rows))
    books_model = SimpleNamespace(
        id=column("books.id"),
        timestamp=column("books.timestamp"),
        last_modified=column("books.last_modified"),
    )
    reading_state_model = SimpleNamespace(
        book_id=column("reading.book_id"),
        user_id=column("reading.user_id"),
        last_modified=column("reading.last_modified"),
    )

    def session_query(*args, **kwargs):
        if args and args[0] is reading_state_model:
            return RecordingQuery()
        return query

    monkeypatch.setattr(kobo, "db", SimpleNamespace(
        Books=books_model,
        Data=SimpleNamespace(format=column("books.format")),
    ))
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        reconnect_db=lambda *args, **kwargs: None,
        session=SimpleNamespace(query=session_query),
        common_filters=lambda **kwargs: column("common_filter"),
    ))
    monkeypatch.setattr(kobo, "ub", SimpleNamespace(
        app_DB_path="app.db",
        session=SimpleNamespace(query=lambda *args, **kwargs: RecordingQuery()),
        ArchivedBook=SimpleNamespace(
            book_id=column("archived.book_id"),
            user_id=column("archived.user_id"),
            last_modified=column("archived.last_modified"),
            is_archived=column("archived.is_archived"),
        ),
        KoboReadingState=reading_state_model,
    ))

    with app.test_request_context("/kobo/token/v1/library/sync"):
        assert _unwrap(kobo.HandleSyncRequest)() == "sync-response"

    assert cont_flags == [True]
    assert len(sync_results) == kobo.NEW_ENTITLEMENT_LIMIT
    offered_ids = [item["NewEntitlement"]["BookEntitlement"]["Id"] for item in sync_results]
    assert offered_ids == ["uuid-{}".format(book_id) for book_id in (1, 2, 3, 4, 5)]
    # The cursor must not advance into the deferred part of the page.
    assert token.books_last_id == 5
    assert token.books_last_modified == datetime(2024, 1, 6, 12)
    assert token.books_last_created == datetime.min
    # Deferred books 6 and 7 have reading states; freezing the cursor keeps
    # them available to the continuation request instead of losing them.
    assert token.reading_state_last_modified == datetime(2024, 1, 1)

    sync_results.clear()
    query.rows = paged_rows[-2:]
    query._count = len(query.rows)
    with app.test_request_context("/kobo/token/v1/library/sync"):
        assert _unwrap(kobo.HandleSyncRequest)() == "sync-response"

    assert cont_flags == [True, False]
    offered_ids = [item["NewEntitlement"]["BookEntitlement"]["Id"] for item in sync_results]
    assert offered_ids == ["uuid-6", "uuid-7"]
    assert token.books_last_id == 7
    assert token.books_last_modified == datetime(2024, 1, 8)
    assert token.books_last_created == datetime(2024, 1, 8)
    assert token.reading_state_last_modified == datetime(2024, 1, 8)


def test_store_book_ids_collects_ids_from_every_supported_field():
    item = {
        "NewEntitlement": {
            "BookEntitlement": {
                "Id": "Entitlement-GUID",
                "RevisionId": "Revision-1",
                "CrossRevisionId": "Cross-1",
            },
            "BookMetadata": {
                "EntitlementId": "Metadata-Entitlement",
                "RevisionId": "Metadata-Revision",
                "CrossRevisionId": "Metadata-Cross",
                "WorkId": "Work-1",
                "ExternalIds": [
                    {"Name": "ISBN", "Value": "978-1"},
                    "bare-id",
                ],
            },
        }
    }

    assert kobo._store_book_ids(item) == {
        "entitlement-guid",
        "revision-1",
        "cross-1",
        "metadata-entitlement",
        "metadata-revision",
        "metadata-cross",
        "work-1",
        "978-1",
        "bare-id",
    }


def test_store_book_ids_handles_reading_state_and_malformed_items():
    assert kobo._store_book_ids(
        {"ChangedReadingState": {"ReadingState": {"EntitlementId": "Store-GUID"}}}
    ) == {"store-guid"}
    assert kobo._store_book_ids("not-a-dict") == set()
    assert kobo._store_book_ids({"NewEntitlement": "not-a-dict"}) == set()
    assert kobo._store_book_ids({
        "NewEntitlement": {
            "BookEntitlement": "not-a-dict",
            "BookMetadata": {
                "ExternalIds": {"ISBN": "978-1"},
            },
        }
    }) == {"978-1"}
    assert kobo._store_book_ids({
        "NewEntitlement": {"BookMetadata": "not-a-dict"}
    }) == set()
    assert kobo._store_item_title("not-a-dict") == "?"


def test_filter_duplicate_store_results_keeps_unmapped_books():
    store_results = [
        {
            "NewEntitlement": {
                "BookEntitlement": {"Id": "Store-GUID"},
                "BookMetadata": {"Title": "Already in the library"},
            }
        },
        {
            "ChangedProductMetadata": {
                "BookMetadata": {"Title": "Only in the store", "WorkId": "other-work"}
            }
        },
        {"ChangedReadingState": {"ReadingState": {"EntitlementId": "store-guid"}}},
        "not-an-entitlement",
    ]

    assert kobo._filter_duplicate_store_results(store_results, set()) is store_results

    filtered = kobo._filter_duplicate_store_results(store_results, {"store-guid"})
    assert filtered == [store_results[1], "not-an-entitlement"]


def test_filter_duplicate_store_results_matches_external_ids():
    store_results = [
        {
            "NewEntitlement": {
                "BookEntitlement": {"Id": "some-store-id"},
                "BookMetadata": {
                    "Title": "Mapped by ISBN",
                    "ExternalIds": [{"Name": "ISBN", "Value": "978-1"}],
                },
            }
        }
    ]

    assert kobo._filter_duplicate_store_results(store_results, {"978-1"}) == []


def test_local_kobo_identifier_values_reads_kobo_type_case_insensitively(monkeypatch):
    class KoboIdentifierQuery(RecordingQuery):
        def filter(self, *args):
            super().filter(*args)
            if any("identifiers.type" in str(arg).lower() for arg in args):
                self.rows = [row for row in self.rows
                             if row[1].lower() == kobo.KOBO_IDENTIFIER_TYPE]
            return self

    query = KoboIdentifierQuery(rows=[("Store-GUID", "KOBO"), ("Some-ISBN", "isbn")])
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        session=SimpleNamespace(query=lambda *args: query)))
    monkeypatch.setattr(kobo, "_apply_kobo_sync_filters", lambda query: query)

    assert kobo._local_kobo_identifier_values() == {"store-guid"}
    assert any("identifiers.type" in str(item).lower() for item in query.filters)


def test_local_kobo_identifier_values_returns_empty_set_on_database_error(monkeypatch):
    class BrokenSession:
        def query(self, *args):
            raise RuntimeError("database unavailable")

    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(session=BrokenSession()))

    assert kobo._local_kobo_identifier_values() == set()


def test_local_kobo_identifier_values_ignores_ineligible_books(monkeypatch):
    query = RecordingQuery(rows=[("syncable-guid",), ("hidden-guid",)])
    query.rows = [("syncable-guid",)]
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        session=SimpleNamespace(query=lambda *args: query)))
    monkeypatch.setattr(kobo, "_apply_kobo_sync_filters", lambda query: query)

    assert kobo._local_kobo_identifier_values() == {"syncable-guid"}


def test_local_kobo_identifier_values_does_not_bind_all_eligible_book_ids(monkeypatch):
    query = RecordingQuery(rows=[("store-guid",)])

    def fail_if_called():
        raise AssertionError("eligible book IDs should not be loaded into memory")

    monkeypatch.setattr(kobo, "_kobo_sync_eligible_book_ids", fail_if_called)
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        session=SimpleNamespace(query=lambda *args: query)))
    monkeypatch.setattr(kobo, "_apply_kobo_sync_filters", lambda query: query)

    assert kobo._local_kobo_identifier_values() == {"store-guid"}


def test_kobo_sync_eligible_book_ids_applies_user_filters(monkeypatch):
    books_model = SimpleNamespace(id=column("books.id"))
    data_model = SimpleNamespace(format=column("data.format"))
    shelf_link = SimpleNamespace(book_id=column("shelf_link.book_id"))
    shelf_model = SimpleNamespace(
        user_id=column("shelf.user_id"),
        kobo_sync=column("shelf.kobo_sync"),
    )
    common_filters_calls = []
    query = RecordingQuery(rows=[(11,), (12,)])
    monkeypatch.setattr(
        kobo, "current_user", SimpleNamespace(id=7, kobo_only_shelves_sync=1))
    monkeypatch.setattr(kobo, "db", SimpleNamespace(
        Books=books_model, Data=data_model))
    monkeypatch.setattr(kobo, "ub", SimpleNamespace(
        BookShelf=shelf_link, Shelf=shelf_model))
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        session=SimpleNamespace(query=lambda *args: query),
        common_filters=lambda **kwargs: (
            common_filters_calls.append(kwargs) or column("common_filter")),
    ))

    assert kobo._kobo_sync_eligible_book_ids() == {11, 12}
    assert common_filters_calls == [{"allow_show_archived": True}]
    assert data_model in query.joins
    assert shelf_link in query.joins
    assert shelf_model in query.joins
    assert any("shelf.user_id" in str(f) for f in query.filters)
    assert any("shelf.kobo_sync" in str(f) for f in query.filters)


def test_kobo_sync_eligible_book_ids_without_shelf_filter(monkeypatch):
    books_model = SimpleNamespace(id=column("books.id"))
    data_model = SimpleNamespace(format=column("data.format"))
    shelf_link = SimpleNamespace(book_id=column("shelf_link.book_id"))
    shelf_model = SimpleNamespace(
        user_id=column("shelf.user_id"),
        kobo_sync=column("shelf.kobo_sync"),
    )
    query = RecordingQuery(rows=[(21,)])
    monkeypatch.setattr(
        kobo, "current_user", SimpleNamespace(id=7, kobo_only_shelves_sync=0))
    monkeypatch.setattr(kobo, "db", SimpleNamespace(
        Books=books_model, Data=data_model))
    monkeypatch.setattr(kobo, "ub", SimpleNamespace(
        BookShelf=shelf_link, Shelf=shelf_model))
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        session=SimpleNamespace(query=lambda *args: query),
        common_filters=lambda **kwargs: column("common_filter"),
    ))

    assert kobo._kobo_sync_eligible_book_ids() == {21}
    assert data_model in query.joins
    assert shelf_link not in query.joins
    assert shelf_model not in query.joins


def test_generate_sync_response_suppresses_store_books_mapped_to_the_library(monkeypatch, app):
    store_results = [
        {
            "NewEntitlement": {
                "BookEntitlement": {"Id": "Store-GUID"},
                "BookMetadata": {"Title": "Duplicate"},
            }
        },
        {
            "NewEntitlement": {
                "BookEntitlement": {"Id": "store-only-guid"},
                "BookMetadata": {"Title": "Store only"},
            }
        },
    ]
    store_response = SimpleNamespace(
        headers={
            "x-kobo-synctoken": "store-token",
            "x-kobo-sync": "continue",
            "x-kobo-sync-mode": "incremental",
            "x-kobo-recent-reads": "recent",
        },
        json=lambda: store_results,
    )
    engine = create_engine("sqlite://")
    db.Base.metadata.create_all(engine, tables=[db.Identifiers.__table__])
    session = scoped_session(sessionmaker(bind=engine))
    session.add(db.Identifiers("Store-GUID", "kobo", 1))
    session.commit()
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    monkeypatch.setattr(kobo, "make_request_to_kobo_store", lambda token: store_response)
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(session=session))
    monkeypatch.setattr(kobo, "_local_kobo_identifier_values", lambda: {"store-guid"})

    token = SyncTokenService.SyncToken()
    with app.app_context():
        response = kobo.generate_sync_response(token, [{"Local": True}])

    payload = json.loads(response.get_data(as_text=True))
    assert payload == [{"Local": True}, store_results[1]]
    # The store cursor must still advance even though its duplicate was dropped.
    assert token.raw_kobo_store_token == "store-token"
    assert response.headers["x-kobo-sync"] == "continue"
    assert response.headers["x-kobo-sync-mode"] == "incremental"
    assert response.headers["x-kobo-recent-reads"] == "recent"
    session.remove()


def test_generate_sync_response_keeps_store_book_when_local_copy_is_not_syncable(monkeypatch, app):
    store_results = [
        {
            "NewEntitlement": {
                "BookEntitlement": {"Id": "eligible-guid"},
                "BookMetadata": {"Title": "Mapped to syncable local book"},
            }
        },
        {
            "NewEntitlement": {
                "BookEntitlement": {"Id": "hidden-guid"},
                "BookMetadata": {"Title": "Mapped to hidden local book"},
            }
        },
    ]
    store_response = SimpleNamespace(
        headers={
            "x-kobo-synctoken": "store-token",
            "x-kobo-sync": "continue",
            "x-kobo-sync-mode": "incremental",
            "x-kobo-recent-reads": "recent",
        },
        json=lambda: store_results,
    )
    engine = create_engine("sqlite://")
    db.Base.metadata.create_all(engine, tables=[db.Identifiers.__table__])
    session = scoped_session(sessionmaker(bind=engine))
    session.add_all([
        db.Identifiers("eligible-guid", "kobo", 1),
        db.Identifiers("hidden-guid", "kobo", 2),
    ])
    session.commit()
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    monkeypatch.setattr(kobo, "make_request_to_kobo_store", lambda token: store_response)
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(session=session))
    monkeypatch.setattr(kobo, "_local_kobo_identifier_values", lambda: {"eligible-guid"})

    token = SyncTokenService.SyncToken()
    with app.app_context():
        response = kobo.generate_sync_response(token, [{"Local": True}])

    payload = json.loads(response.get_data(as_text=True))
    # Only the mapped book that can actually reach the device is suppressed.
    assert payload == [{"Local": True}, store_results[1]]
    session.remove()


def test_kobo_store_identifier_for_book_reads_mapped_identifier(monkeypatch):
    class IdentifierQuery(RecordingQuery):
        def first(self):
            return self.rows[0] if self.rows else None

    query = IdentifierQuery(rows=[("store-guid",)])
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        session=SimpleNamespace(query=lambda *args: query)))

    assert kobo._kobo_store_identifier_for_book(SimpleNamespace(id=12)) == "store-guid"
    assert kobo._kobo_store_identifier_for_book(None) is None


def test_kobo_store_identifier_for_book_handles_missing_and_errors(monkeypatch):
    class EmptyQuery(RecordingQuery):
        def first(self):
            return None

    class BrokenQuery(RecordingQuery):
        def first(self):
            raise RuntimeError("db broken")

    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        session=SimpleNamespace(query=lambda *args: EmptyQuery())))
    assert kobo._kobo_store_identifier_for_book(SimpleNamespace(id=12)) is None

    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        session=SimpleNamespace(query=lambda *args: BrokenQuery())))
    assert kobo._kobo_store_identifier_for_book(SimpleNamespace(id=12)) is None


def test_proxy_mapped_kobo_product_request_rewrites_nextread_store_id(monkeypatch, app):
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    book = SimpleNamespace(id=12)
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        get_book_by_uuid=lambda uuid: book if uuid == "local-uuid" else None))
    monkeypatch.setattr(kobo, "_kobo_store_identifier_for_book", lambda book: "store-guid")

    store_response = SimpleNamespace(
        content=b'{"Product": "recommendations"}',
        status_code=201,
        headers={"Content-Type": "application/json", "connection": "keep-alive"},
    )
    request_call = Mock(return_value=store_response)

    with app.test_request_context(
        "/kobo/token/v1/products/local-uuid/nextread?token=abc",
        method="POST",
        data=b'{"Count": 5}',
        headers={"X-Kobo-DeviceId": "device-1"},
    ):
        with patch.object(kobo.requests, "request", request_call):
            response = kobo._proxy_mapped_kobo_product_request("local-uuid")

    assert response.status_code == 201
    assert response.get_data() == b'{"Product": "recommendations"}'
    assert "connection" not in {key.lower() for key, _ in response.headers}
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert request_call.call_count == 1
    args, kwargs = request_call.call_args
    assert kwargs["method"] == "POST"
    assert kwargs["url"] == "https://storeapi.kobo.com/v1/products/store-guid/nextread?token=abc"
    assert kwargs["data"] == b'{"Count": 5}'
    assert kwargs["headers"]["X-Kobo-DeviceId"] == "device-1"


def test_proxy_mapped_kobo_product_request_rewrites_trailing_segment(monkeypatch, app):
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        get_book_by_uuid=lambda uuid: SimpleNamespace(id=12)))
    monkeypatch.setattr(kobo, "_kobo_store_identifier_for_book", lambda book: "store-guid")
    request_call = Mock(return_value=SimpleNamespace(
        content=b"{}", status_code=200, headers={}))

    with app.test_request_context("/kobo/token/v1/products/local-uuid/related"):
        with patch.object(kobo.requests, "request", request_call):
            response = kobo._proxy_mapped_kobo_product_request("local-uuid")

    assert response.status_code == 200
    assert request_call.call_args.kwargs["url"].endswith("/v1/products/store-guid/related")


def test_product_detail_routes_pass_only_the_product_id(app):
    app.register_blueprint(kobo.kobo)
    adapter = app.url_map.bind("localhost")
    for endpoint in ("recommendations", "nextread", "related"):
        for suffix in ("", "/"):
            rule, values = adapter.match(
                "/kobo/token/v1/products/local-uuid/{}{}".format(endpoint, suffix))
            assert rule == "kobo.HandleProductsRequest"
            assert values["dummy"] == "local-uuid"


def test_proxy_mapped_kobo_product_request_guardrails(monkeypatch, app):
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", False, raising=False)
    with app.test_request_context("/kobo/token/v1/products/local-uuid/nextread"):
        assert kobo._proxy_mapped_kobo_product_request("local-uuid") is None

    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        get_book_by_uuid=lambda uuid: SimpleNamespace(id=12)))
    monkeypatch.setattr(kobo, "_kobo_store_identifier_for_book", lambda book: "store-guid")

    with app.test_request_context("/kobo/token/v1/products/local-uuid/prices"):
        assert kobo._proxy_mapped_kobo_product_request("local-uuid") is None

    monkeypatch.setattr(kobo, "get_store_url_for_current_request", lambda: "https://storeapi.kobo.com/v1/products/other/nextread")
    with app.test_request_context("/kobo/token/v1/products/local-uuid/nextread"):
        assert kobo._proxy_mapped_kobo_product_request("local-uuid") is None


def test_proxy_mapped_kobo_product_request_falls_back_on_book_lookup_error(monkeypatch, app):
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)

    def broken_get_book_by_uuid(uuid):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        get_book_by_uuid=broken_get_book_by_uuid))
    fallback = Mock(return_value="proxied")
    monkeypatch.setattr(kobo, "redirect_or_proxy_request", fallback)

    with app.test_request_context(
        "/kobo/token/v1/products/local-uuid/recommendations"
    ):
        assert _unwrap(kobo.HandleProductsRequest)("local-uuid") == "proxied"
    assert fallback.call_count == 1


def test_proxy_mapped_kobo_product_request_returns_empty_on_store_error(monkeypatch, app):
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        get_book_by_uuid=lambda uuid: SimpleNamespace(id=12)))
    monkeypatch.setattr(kobo, "_kobo_store_identifier_for_book", lambda book: "store-guid")

    with app.test_request_context("/kobo/token/v1/products/local-uuid/nextread"):
        with patch.object(kobo.requests, "request", side_effect=RuntimeError("boom")):
            response = kobo._proxy_mapped_kobo_product_request("local-uuid")

    assert response.status_code == 200
    assert response.get_json() == {}


def test_handle_products_request_falls_back_without_mapping(monkeypatch, app):
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        get_book_by_uuid=lambda uuid: None))
    fallback = Mock(return_value="proxied")
    monkeypatch.setattr(kobo, "redirect_or_proxy_request", fallback)

    with app.test_request_context(
        "/kobo/token/v1/products/local-uuid/recommendations", method="POST"
    ):
        assert _unwrap(kobo.HandleProductsRequest)("local-uuid") == "proxied"
    assert fallback.call_count == 1


def test_handle_products_request_returns_mapped_response(monkeypatch, app):
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    monkeypatch.setattr(
        kobo, "_proxy_mapped_kobo_product_request",
        lambda product_id: "mapped-response")

    with app.test_request_context(
        "/kobo/token/v1/products/local-uuid/recommendations"
    ):
        assert _unwrap(kobo.HandleProductsRequest)("local-uuid") == "mapped-response"


def test_redirect_or_proxy_request_hardens_proxied_store_response(monkeypatch, app):
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    store_response = SimpleNamespace(
        content=b'{"Error": "expired"}',
        status_code=401,
        headers={
            "Content-Type": "text/plain",
            "connection": "close",
            "content-length": "18",
        },
    )
    monkeypatch.setattr(kobo, "make_request_to_kobo_store", lambda: store_response)

    with app.test_request_context(
        "/kobo/token/v1/products/local-uuid/nextread", method="POST"
    ):
        response = kobo.redirect_or_proxy_request()

    assert response.status_code == 401
    assert response.get_data() == b'{"Error": "expired"}'
    assert response.headers["Content-Type"] == "text/plain"
    assert "connection" not in {key.lower() for key, _ in response.headers}
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_handle_init_request_hardens_proxied_store_response(monkeypatch, app):
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    store_response = SimpleNamespace(
        content=b"expired",
        status_code=401,
        headers={"Content-Type": "text/plain", "connection": "close"},
        json=lambda: {"Error": "expired"},
    )
    monkeypatch.setattr(kobo, "make_request_to_kobo_store", lambda: store_response)

    with app.test_request_context("/kobo/token/v1/initialization"):
        response = _unwrap(kobo.HandleInitRequest)()

    assert response.status_code == 401
    assert response.get_data() == b"expired"
    assert response.headers["Content-Type"] == "text/plain"
    assert "connection" not in {key.lower() for key, _ in response.headers}
    assert response.headers["X-Content-Type-Options"] == "nosniff"

def test_mapped_local_books_by_store_id_groups_rows(monkeypatch):
    class Row:
        def __init__(self, *vals):
            self.vals = vals
        def __getitem__(self, i):
            return self.vals[i]
        def __len__(self):
            return len(self.vals)

    b1 = SimpleNamespace(id=1, uuid="u1")
    b2 = SimpleNamespace(id=2, uuid="u2")
    b3 = SimpleNamespace(id=3, uuid="u3")
    query = RecordingQuery(rows=[Row("Store-GUID", b1), Row("store-guid", b2), Row("other", b3)])
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        session=SimpleNamespace(query=lambda *args: query),
        common_filters=lambda **kwargs: column("common_filter")))
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(kobo_only_shelves_sync=False))

    mapped = kobo._mapped_local_books_by_store_id()

    assert mapped["store-guid"] == [b1, b2]
    assert mapped["other"] == b3


def test_mapped_local_books_by_store_id_returns_empty_on_error(monkeypatch):
    class BrokenSession:
        def query(self, *args):
            raise RuntimeError("boom")
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(session=BrokenSession()))
    assert kobo._mapped_local_books_by_store_id() == {}


def test_store_cover_url_extracts_image_url():
    item = {"NewEntitlement": {"BookMetadata": {"Images": [{"ImageUrl": "https://img/cover.jpg"}]}}}
    assert kobo._store_cover_url(item) == "https://img/cover.jpg"
    item2 = {"NewEntitlement": {"BookMetadata": {"CoverImageId": "abc123"}}}
    assert kobo._store_cover_url(item2).endswith("/abc123/1650/2200/false/image.jpg")


def test_ensure_local_cover_from_store_fetches_when_missing(monkeypatch, tmp_path):
    book = SimpleNamespace(has_cover=False, path="Author/Book", title="Book")
    monkeypatch.setattr(kobo.config, "get_book_path", lambda: str(tmp_path), raising=False)
    monkeypatch.setattr(kobo.config, "config_use_google_drive", False, raising=False)
    monkeypatch.setattr(kobo, "_store_cover_url", lambda item: "https://img/cover.jpg")

    class FakeResp:
        status_code = 200
        content = b"jpegdata"
        headers = {"content-type": "image/jpeg"}
    monkeypatch.setattr(kobo.requests, "get", lambda *a, **k: FakeResp())

    class FakeSession:
        def merge(self, obj): self.merged = obj
        def commit(self): self.committed = True
        def rollback(self): self.rolled_back = True
    fake_session = FakeSession()
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(session=fake_session))

    assert kobo._ensure_local_cover_from_store(book, {"dummy": True}) is True
    assert book.has_cover == 1
    cover = tmp_path / "Author" / "Book" / "cover.jpg"
    assert cover.read_bytes() == b"jpegdata"


def test_ensure_local_cover_from_store_skips_when_cover_exists(monkeypatch):
    book = SimpleNamespace(has_cover=True)
    assert kobo._ensure_local_cover_from_store(book, {}) is False


def test_merge_local_metadata_into_store_item_preserves_download_and_overlays_local(monkeypatch):
    monkeypatch.setattr(kobo, "current_time", lambda: "2026-01-01T00:00:00Z")
    local_book = SimpleNamespace(uuid="local-uuid", has_cover=True)
    monkeypatch.setattr(kobo, "get_metadata", lambda book: {
        "Title": "Local Title", "Description": "Local desc", "DownloadUrls": ["should-not-win"],
        "EntitlementId": "wrong", "Publisher": "Local Pub"})
    monkeypatch.setattr(kobo, "get_cover_image_id", lambda book: "local-cover-id")
    item = {"NewEntitlement": {
        "BookEntitlement": {"Id": "store-id", "RevisionId": "store-rev"},
        "BookMetadata": {
            "Title": "Store Title", "EntitlementId": "store-id", "RevisionId": "store-rev",
            "CrossRevisionId": "store-cross", "WorkId": "store-work",
            "DownloadUrls": [{"Format": "KEPUB", "Url": "https://store/download"}],
            "ExternalIds": ["ext1"],
        },
        "ReadingState": {"EntitlementId": "store-id", "StatusInfo": {"Status": "Reading"}, "Statistics": {"PercentRead": 1}},
    }}

    merged = kobo._merge_local_metadata_into_store_item(item, local_book)
    meta = merged["NewEntitlement"]["BookMetadata"]
    ent = merged["NewEntitlement"]["BookEntitlement"]
    rs = merged["NewEntitlement"]["ReadingState"]

    assert meta["Title"] == "Local Title"
    assert meta["Description"] == "Local desc"
    assert meta["Publisher"] == "Local Pub"
    assert meta["DownloadUrls"] == [{"Format": "KEPUB", "Url": "https://store/download"}]
    assert meta["EntitlementId"] == "local-uuid"
    assert meta["RevisionId"] == "local-uuid"
    assert meta["CrossRevisionId"] == "local-uuid"
    assert meta["WorkId"] == "local-uuid"
    assert meta["CoverImageId"] == "local-cover-id"
    assert "store-id" in meta["ExternalIds"]
    assert ent["Id"] == "local-uuid"
    assert ent["Accessibility"] == "Full"
    assert ent["ActivePeriod"]["From"] == "2026-01-01T00:00:00Z"
    assert rs["EntitlementId"] == "local-uuid"
    assert "StatusInfo" not in rs
    assert "Statistics" not in rs


def test_filter_duplicate_store_results_merges_multiple_mapped_local_books(monkeypatch):
    monkeypatch.setattr(kobo, "current_time", lambda: "2026-01-01T00:00:00Z")
    monkeypatch.setattr(kobo, "get_cover_image_id", lambda b: f"cover-{b.uuid}")
    monkeypatch.setattr(kobo, "_ensure_local_cover_from_store", lambda *a, **k: False)
    monkeypatch.setattr(kobo, "get_metadata", lambda book: {"Title": book.title, "Description": book.desc})

    store_item = {"NewEntitlement": {
        "BookEntitlement": {"Id": "store-id"},
        "BookMetadata": {"EntitlementId": "store-id", "Title": "Store", "DownloadUrls": [{"Url": "u"}]},
        "ReadingState": {"EntitlementId": "store-id", "StatusInfo": {"Status": "Reading"}},
    }}
    b1 = SimpleNamespace(uuid="u1", title="Local 1", desc="d1", has_cover=True, data=[])
    b2 = SimpleNamespace(uuid="u2", title="Local 2", desc="d2", has_cover=False, data=[SimpleNamespace(format="KEPUB")])
    b3 = SimpleNamespace(uuid="u3", title="Local 3", desc="d3", has_cover=False, data=[])

    result = kobo._filter_duplicate_store_results([store_item], {"store-id": [b1, b2, b3]})

    assert len(result) == 2
    titles = [r["NewEntitlement"]["BookMetadata"]["Title"] for r in result]
    assert titles == ["Local 1", "Local 3"]
    assert result[0]["NewEntitlement"]["BookMetadata"]["EntitlementId"] == "u1"
    assert result[1]["NewEntitlement"]["BookMetadata"]["EntitlementId"] == "u3"
    for r in result:
        assert r["NewEntitlement"]["BookMetadata"]["DownloadUrls"] == [{"Url": "u"}]
        assert "StatusInfo" not in r["NewEntitlement"]["ReadingState"]
    assert store_item["NewEntitlement"]["BookMetadata"]["Title"] == "Store"


def test_generate_sync_response_merges_mapped_metadata_only_books(monkeypatch, app):
    store_results = [
        {"NewEntitlement": {
            "BookEntitlement": {"Id": "store-guid"},
            "BookMetadata": {"Title": "Store title", "EntitlementId": "store-guid", "DownloadUrls": [{"Url": "https://kobo/dl"}]},
            "ReadingState": {"EntitlementId": "store-guid", "StatusInfo": {"Status": "Reading"}},
        }},
        {"NewEntitlement": {"BookEntitlement": {"Id": "other"}, "BookMetadata": {"Title": "Other"}}},
    ]
    store_response = SimpleNamespace(
        headers={"x-kobo-synctoken": "store-token", "x-kobo-sync": "continue"},
        json=lambda: store_results)
    local_book = SimpleNamespace(uuid="local-uuid", title="Local title", has_cover=False, data=[])
    captured = {}

    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    monkeypatch.setattr(kobo, "make_request_to_kobo_store", lambda token: store_response)
    monkeypatch.setattr(kobo, "_mapped_local_books_by_store_id", lambda: {"store-guid": local_book})
    monkeypatch.setattr(kobo, "_ensure_local_cover_from_store", lambda *a, **k: False)
    monkeypatch.setattr(kobo, "get_metadata", lambda b: {"Title": b.title, "Description": "local"})
    monkeypatch.setattr(kobo, "get_cover_image_id", lambda b: "cover")
    monkeypatch.setattr(kobo, "current_time", lambda: "2026-01-01T00:00:00Z")
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(name="admin"))
    monkeypatch.setattr(kobo.kobo_store_import, "capture_store_sync_results",
                        lambda results, user: captured.setdefault("results", results))

    token = SyncTokenService.SyncToken()
    with app.app_context():
        response = kobo.generate_sync_response(token, [{"Local": True}])

    payload = json.loads(response.get_data(as_text=True))
    # local mapped entitlement comes first; other store item remains
    assert payload[0] == {"Local": True}
    merged = payload[1]["NewEntitlement"]["BookMetadata"]
    assert merged["Title"] == "Local title"
    assert merged["EntitlementId"] == "local-uuid"
    assert merged["DownloadUrls"] == [{"Url": "https://kobo/dl"}]
    assert payload[2]["NewEntitlement"]["BookMetadata"]["Title"] == "Other"
    # capture saw only unmapped candidate (other)
    assert [i["NewEntitlement"]["BookMetadata"]["Title"] for i in captured["results"]] == ["Other"]


def test_handle_metadata_request_serves_merged_local_store_for_metadata_only_book(monkeypatch, app):
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    book = SimpleNamespace(uuid="local-uuid", data=[], has_cover=True,
                           identifiers=[SimpleNamespace(type="kobo", val="store-id")])
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(get_book_by_uuid=lambda u: book))
    monkeypatch.setattr(kobo, "_fetch_store_book_metadata", lambda store_id: {
        "Title": "Store", "DownloadUrls": [{"Url": "u"}], "EntitlementId": "store-id", "RevisionId": "store-id"})
    monkeypatch.setattr(kobo, "get_metadata", lambda b: {"Title": "Local", "Description": "Local desc"})
    monkeypatch.setattr(kobo, "get_cover_image_id", lambda b: "local-cover")
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(is_authenticated=True, role_download=lambda: True))

    with app.test_request_context("/kobo/token/v1/library/local-uuid/metadata"):
        resp = _unwrap(kobo.HandleMetadataRequest)("local-uuid")

    payload = json.loads(resp.get_data(as_text=True))
    assert payload[0]["Title"] == "Local"
    assert payload[0]["Description"] == "Local desc"
    assert payload[0]["DownloadUrls"] == [{"Url": "u"}]
    assert payload[0]["EntitlementId"] == "local-uuid"
    assert payload[0]["CoverImageId"] == "local-cover"


def test_handle_metadata_request_falls_back_when_proxy_disabled(monkeypatch, app):
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", False, raising=False)
    book = SimpleNamespace(uuid="local-uuid", data=[], has_cover=False,
                           identifiers=[SimpleNamespace(type="kobo", val="store-id")])
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(get_book_by_uuid=lambda u: book))
    called = {}
    def _proxy():
        called["called"] = True
        return "proxied"
    monkeypatch.setattr(kobo, "redirect_or_proxy_request", _proxy)
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(is_authenticated=True, role_download=lambda: True))

    with app.test_request_context("/kobo/token/v1/library/local-uuid/metadata"):
        resp = _unwrap(kobo.HandleMetadataRequest)("local-uuid")

    assert called["called"] is True
    assert resp == "proxied"


def test_ensure_local_cover_from_store_branches(monkeypatch, tmp_path):
    # missing url
    monkeypatch.setattr(kobo.config, "config_use_google_drive", False, raising=False)
    monkeypatch.setattr(kobo, "_store_cover_url", lambda item: None)
    book = SimpleNamespace(has_cover=False, path="A/B", title="B")
    assert kobo._ensure_local_cover_from_store(book, {}) is False

    # google drive
    monkeypatch.setattr(kobo.config, "config_use_google_drive", True, raising=False)
    monkeypatch.setattr(kobo, "_store_cover_url", lambda item: "https://img")
    assert kobo._ensure_local_cover_from_store(book, {}) is False

    # bad response/content-type
    monkeypatch.setattr(kobo.config, "config_use_google_drive", False, raising=False)
    monkeypatch.setattr(kobo.config, "get_book_path", lambda: str(tmp_path), raising=False)
    class BadResp:
        status_code = 200
        content = b"data"
        headers = {"content-type": "text/html"}
    monkeypatch.setattr(kobo.requests, "get", lambda *a, **k: BadResp())
    fake_session = SimpleNamespace(merge=lambda o: None, commit=lambda: None, rollback=lambda: None)
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(session=fake_session))
    assert kobo._ensure_local_cover_from_store(book, {}) is False


def test_fetch_store_book_metadata_paths(monkeypatch, app):
    # success list payload
    with app.test_request_context("/kobo/x", headers={"Host": "local", "Content-Length": "0"}):
        monkeypatch.setattr(kobo.requests, "get", lambda *a, **k: SimpleNamespace(status_code=200, json=lambda: [{"a": 1}]))
        assert kobo._fetch_store_book_metadata("id") == {"a": 1}
    # non-200
    with app.test_request_context("/kobo/x"):
        monkeypatch.setattr(kobo.requests, "get", lambda *a, **k: SimpleNamespace(status_code=500, json=lambda: {}))
        assert kobo._fetch_store_book_metadata("id") is None
    # bad json
    with app.test_request_context("/kobo/x"):
        class Bad:
            status_code = 200
            def json(self):
                raise ValueError("nope")
        monkeypatch.setattr(kobo.requests, "get", lambda *a, **k: Bad())
        assert kobo._fetch_store_book_metadata("id") is None
    # exception
    with app.test_request_context("/kobo/x"):
        def boom(*a, **k):
            raise RuntimeError("boom")
        monkeypatch.setattr(kobo.requests, "get", boom)
        assert kobo._fetch_store_book_metadata("id") is None


def test_mapped_store_id_for_book_and_merge_guards(monkeypatch):
    book = SimpleNamespace(identifiers=[SimpleNamespace(type="KOBO", val=" store-id ")])
    assert kobo._mapped_store_id_for_book(book) == "store-id"
    assert kobo._mapped_store_id_for_book(SimpleNamespace(identifiers=[])) is None

    # merge guards
    assert kobo._merge_local_metadata_into_store_item("notdict", None) == "notdict"
    item = {"NewEntitlement": "notdict"}
    assert kobo._merge_local_metadata_into_store_item(item, SimpleNamespace(uuid="u")) == item


def test_generate_sync_response_handles_non_json_and_non_list(monkeypatch, app):
    token = SyncTokenService.SyncToken()
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(name="admin"))

    class BadJson:
        headers = {"x-kobo-synctoken": "t"}
        status_code = 200
        text = "not json"
        def json(self):
            raise ValueError("bad")
    monkeypatch.setattr(kobo, "make_request_to_kobo_store", lambda t: BadJson())
    monkeypatch.setattr(kobo, "_mapped_local_books_by_store_id", lambda: {})
    monkeypatch.setattr(kobo, "_local_kobo_identifier_values", lambda: set())
    monkeypatch.setattr(kobo.kobo_store_import, "capture_store_sync_results", lambda *a, **k: None)
    with app.app_context():
        resp = kobo.generate_sync_response(token, [{"Local": True}])
    payload = json.loads(resp.get_data(as_text=True))
    assert payload == [{"Local": True}]

    # non-list
    class ObjResp:
        headers = {"x-kobo-synctoken": "t2"}
        status_code = 200
        text = "{}"
        def json(self):
            return {"oops": True}
    monkeypatch.setattr(kobo, "make_request_to_kobo_store", lambda t: ObjResp())
    token2 = SyncTokenService.SyncToken()
    with app.app_context():
        resp = kobo.generate_sync_response(token2, [])
    assert json.loads(resp.get_data(as_text=True)) == []


def test_handle_metadata_request_no_store_metadata_falls_back(monkeypatch, app):
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    book = SimpleNamespace(uuid="local-uuid", data=[], has_cover=False,
                           identifiers=[SimpleNamespace(type="kobo", val="store-id")])
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(get_book_by_uuid=lambda u: book))
    monkeypatch.setattr(kobo, "_fetch_store_book_metadata", lambda store_id: None)
    called = {}
    def _proxy():
        called["called"] = True
        return "proxied"
    monkeypatch.setattr(kobo, "redirect_or_proxy_request", _proxy)
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(is_authenticated=True, role_download=lambda: True))
    with app.test_request_context("/kobo/token/v1/library/local-uuid/metadata"):
        resp = _unwrap(kobo.HandleMetadataRequest)("local-uuid")
    assert called["called"] is True
    assert resp == "proxied"


def test_mapped_local_books_by_store_id_kobo_only_shelves_sync(monkeypatch):
    query = RecordingQuery(rows=[])
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        session=SimpleNamespace(query=lambda *args: query),
        common_filters=lambda **kwargs: column("common_filter")))
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(kobo_only_shelves_sync=True, id=7))

    mapped = kobo._mapped_local_books_by_store_id()

    assert mapped == {}
    assert query.joins  # shelf joins applied


def test_mapped_local_books_by_store_id_ignores_bad_rows(monkeypatch):
    b = SimpleNamespace(id=1)
    query = RecordingQuery(rows=[("store-only",), ("", b), ("ok", b)])
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        session=SimpleNamespace(query=lambda *args: query),
        common_filters=None))
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(kobo_only_shelves_sync=False))

    mapped = kobo._mapped_local_books_by_store_id()

    assert mapped == {"ok": b}


def test_store_cover_url_fallbacks():
    assert kobo._store_cover_url("nope") is None
    assert kobo._store_cover_url({"NewEntitlement": {"BookMetadata": {"Images": ["bad", {"Url": " https://img/u "}]}}}) == "https://img/u"
    # No Images entry: falls back to CoverImageId-derived CDN URL.
    assert kobo._store_cover_url({"NewEntitlement": {"BookMetadata": {"CoverImageId": "id-1"}}}).endswith("/id-1/1650/2200/false/image.jpg")
    assert kobo._store_cover_url({"NewEntitlement": {"BookMetadata": {}}}) is None


def test_ensure_local_cover_from_store_exception_rolls_back(monkeypatch, tmp_path):
    book = SimpleNamespace(has_cover=False, path="A/B", title="B")
    monkeypatch.setattr(kobo.config, "config_use_google_drive", False, raising=False)
    monkeypatch.setattr(kobo.config, "get_book_path", lambda: str(tmp_path), raising=False)
    monkeypatch.setattr(kobo, "_store_cover_url", lambda item: "https://img/cover.jpg")

    def boom(*a, **k):
        raise RuntimeError("network down")
    monkeypatch.setattr(kobo.requests, "get", boom)

    state = {"rolled_back": False}
    fake_session = SimpleNamespace(merge=lambda o: None, commit=lambda: None,
                                   rollback=lambda: state.__setitem__("rolled_back", True))
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(session=fake_session))

    assert kobo._ensure_local_cover_from_store(book, {"x": 1}) is False
    assert state["rolled_back"] is True


def test_merge_local_metadata_into_store_item_no_uuid_and_missing_entitlement(monkeypatch):
    monkeypatch.setattr(kobo, "current_time", lambda: "2026-01-01T00:00:00Z")
    local_book = SimpleNamespace(uuid="", has_cover=False)
    monkeypatch.setattr(kobo, "get_metadata", lambda book: {"Title": "Local"})
    monkeypatch.setattr(kobo, "get_cover_image_id", lambda book: "cover")
    item = {"NewEntitlement": {
        "BookMetadata": {"EntitlementId": "store-id", "Title": "Store", "DownloadUrls": [{"Url": "u"}]},
        # no BookEntitlement / ReadingState
    }}

    merged = kobo._merge_local_metadata_into_store_item(item, local_book)
    meta = merged["NewEntitlement"]["BookMetadata"]
    assert meta["Title"] == "Local"
    assert meta["DownloadUrls"] == [{"Url": "u"}]
    # no local uuid means store ids remain
    assert meta["EntitlementId"] == "store-id"


def test_generate_sync_response_handles_bad_json_and_non_list(monkeypatch, app):
    token = SyncTokenService.SyncToken()
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(name="admin"))
    monkeypatch.setattr(kobo, "_mapped_local_books_by_store_id", lambda: {})
    monkeypatch.setattr(kobo, "_local_kobo_identifier_values", lambda: set())
    captured = {}
    monkeypatch.setattr(kobo.kobo_store_import, "capture_store_sync_results",
                        lambda results, user: captured.setdefault("results", results))

    class BadJson:
        headers = {"x-kobo-synctoken": "t"}
        status_code = 502
        text = "<html>bad</html>"
        def json(self):
            raise ValueError("bad")
    monkeypatch.setattr(kobo, "make_request_to_kobo_store", lambda t: BadJson())
    with app.app_context():
        resp = kobo.generate_sync_response(token, [{"Local": True}])
    assert json.loads(resp.get_data(as_text=True)) == [{"Local": True}]
    assert captured["results"] == []

    class NotList:
        headers = {"x-kobo-synctoken": "t2"}
        status_code = 200
        text = "{}"
        def json(self):
            return {"oops": True}
    captured.clear()
    monkeypatch.setattr(kobo, "make_request_to_kobo_store", lambda t: NotList())
    token2 = SyncTokenService.SyncToken()
    with app.app_context():
        resp = kobo.generate_sync_response(token2, [])
    assert json.loads(resp.get_data(as_text=True)) == []
    assert captured["results"] == []


def test_generate_sync_response_store_error_is_swallowed(monkeypatch, app):
    token = SyncTokenService.SyncToken()
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    monkeypatch.setattr(kobo, "make_request_to_kobo_store", lambda t: (_ for _ in ()).throw(RuntimeError("boom")))
    with app.app_context():
        resp = kobo.generate_sync_response(token, [{"Local": True}])
    assert json.loads(resp.get_data(as_text=True)) == [{"Local": True}]


def test_handle_metadata_request_preserves_download_fields_and_handles_no_cover(monkeypatch, app):
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    book = SimpleNamespace(uuid="local-uuid", data=[], has_cover=False,
                           identifiers=[SimpleNamespace(type="kobo", val="store-id")])
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(get_book_by_uuid=lambda u: book))
    monkeypatch.setattr(kobo, "_fetch_store_book_metadata", lambda store_id: {
        "Title": "Store", "DownloadUrls": [{"Url": "store-url"}], "EntitlementId": "store-id", "RevisionId": "store-id",
        "IsPreOrder": False})
    # include preserved fields in local metadata to hit continue branches
    monkeypatch.setattr(kobo, "get_metadata", lambda b: {"Title": "Local", "DownloadUrls": ["local-should-not-win"], "IsPreOrder": True})
    monkeypatch.setattr(kobo, "get_cover_image_id", lambda b: (_ for _ in ()).throw(AssertionError("no cover")))
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(is_authenticated=True, role_download=lambda: True))

    with app.test_request_context("/kobo/token/v1/library/local-uuid/metadata"):
        resp = _unwrap(kobo.HandleMetadataRequest)("local-uuid")

    payload = json.loads(resp.get_data(as_text=True))
    assert payload[0]["Title"] == "Local"
    # store download/auth fields preserved over local values
    assert payload[0]["DownloadUrls"] == [{"Url": "store-url"}]
    assert payload[0]["IsPreOrder"] is False
    assert "CoverImageId" not in payload[0]


def test_mapped_store_id_for_book_handles_bad_identifiers(monkeypatch):
    class Bad:
        @property
        def identifiers(self):
            raise RuntimeError("boom")
    assert kobo._mapped_store_id_for_book(Bad()) is None

def test_merge_local_metadata_into_store_item_no_uuid_and_missing_entitlement(monkeypatch):
    monkeypatch.setattr(kobo, "current_time", lambda: "2026-01-01T00:00:00Z")
    local_book = SimpleNamespace(uuid="", has_cover=False)
    monkeypatch.setattr(kobo, "get_metadata", lambda book: {"Title": "Local"})
    monkeypatch.setattr(kobo, "get_cover_image_id", lambda book: "cover")
    item = {"NewEntitlement": {
        "BookMetadata": {"EntitlementId": "store-id", "Title": "Store", "DownloadUrls": [{"Url": "u"}]},
        # no BookEntitlement / ReadingState
    }}

    merged = kobo._merge_local_metadata_into_store_item(item, local_book)
    meta = merged["NewEntitlement"]["BookMetadata"]
    assert meta["Title"] == "Local"
    assert meta["DownloadUrls"] == [{"Url": "u"}]
    # no local uuid means store ids remain
    assert meta["EntitlementId"] == "store-id"


def test_generate_sync_response_handles_bad_json_and_non_list(monkeypatch, app):
    token = SyncTokenService.SyncToken()
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(name="admin"))
    monkeypatch.setattr(kobo, "_mapped_local_books_by_store_id", lambda: {})
    monkeypatch.setattr(kobo, "_local_kobo_identifier_values", lambda: set())
    captured = {}
    monkeypatch.setattr(kobo.kobo_store_import, "capture_store_sync_results",
                        lambda results, user: captured.setdefault("results", results))

    class BadJson:
        headers = {"x-kobo-synctoken": "t"}
        status_code = 502
        text = "<html>bad</html>"
        def json(self):
            raise ValueError("bad")
    monkeypatch.setattr(kobo, "make_request_to_kobo_store", lambda t: BadJson())
    with app.app_context():
        resp = kobo.generate_sync_response(token, [{"Local": True}])
    assert json.loads(resp.get_data(as_text=True)) == [{"Local": True}]
    assert captured["results"] == []

    class NotList:
        headers = {"x-kobo-synctoken": "t2"}
        status_code = 200
        text = "{}"
        def json(self):
            return {"oops": True}
    captured.clear()
    monkeypatch.setattr(kobo, "make_request_to_kobo_store", lambda t: NotList())
    token2 = SyncTokenService.SyncToken()
    with app.app_context():
        resp = kobo.generate_sync_response(token2, [])
    assert json.loads(resp.get_data(as_text=True)) == []
    assert captured["results"] == []


def test_generate_sync_response_store_error_is_swallowed(monkeypatch, app):
    token = SyncTokenService.SyncToken()
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    monkeypatch.setattr(kobo, "make_request_to_kobo_store", lambda t: (_ for _ in ()).throw(RuntimeError("boom")))
    with app.app_context():
        resp = kobo.generate_sync_response(token, [{"Local": True}])
    assert json.loads(resp.get_data(as_text=True)) == [{"Local": True}]



def test_mapped_store_id_for_book_handles_bad_identifiers(monkeypatch):
    class Bad:
        @property
        def identifiers(self):
            raise RuntimeError("boom")
    assert kobo._mapped_store_id_for_book(Bad()) is None


def test_store_cover_url_skips_bad_images_and_uses_image_id(monkeypatch):
    # images has entries but none usable -> falls back to image id
    item = {"NewEntitlement": {"BookMetadata": {"Images": [{"ImageUrl": ""}, {"no": "url"}], "ImageId": "abc123"}}}
    assert kobo._store_cover_url(item).endswith("/abc123/1650/2200/false/image.jpg")
    # image id missing/blank
    assert kobo._store_cover_url({"NewEntitlement": {"BookMetadata": {"Images": [{"ImageUrl": ""}], "CoverImageId": "  "}}}) is None


def test_ensure_local_cover_from_store_handles_missing_url_and_write_errors(monkeypatch, tmp_path):
    book = SimpleNamespace(has_cover=False, path="A/B", title="B")
    monkeypatch.setattr(kobo.config, "config_use_google_drive", False, raising=False)
    monkeypatch.setattr(kobo.config, "get_book_path", lambda: str(tmp_path), raising=False)
    # no url
    monkeypatch.setattr(kobo, "_store_cover_url", lambda item: None)
    assert kobo._ensure_local_cover_from_store(book, {}) is False

    # response not ok
    monkeypatch.setattr(kobo, "_store_cover_url", lambda item: "https://img/cover.jpg")
    class BadResp:
        status_code = 404
        content = b"x"
        headers = {"content-type": "image/jpeg"}
    monkeypatch.setattr(kobo.requests, "get", lambda *a, **k: BadResp())
    fake_session = SimpleNamespace(merge=lambda o: None, commit=lambda: None, rollback=lambda: None)
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(session=fake_session))
    assert kobo._ensure_local_cover_from_store(book, {}) is False


def test_merge_local_metadata_no_uuid_still_clears_nothing_when_no_entitlement(monkeypatch):
    monkeypatch.setattr(kobo, "current_time", lambda: "2026-01-01T00:00:00Z")
    local_book = SimpleNamespace(uuid="", has_cover=False)
    monkeypatch.setattr(kobo, "get_metadata", lambda book: {"Title": "Local", "DownloadUrls": ["x"]})
    item = {"ChangedEntitlement": {
        "BookMetadata": {"EntitlementId": "store-id", "Title": "Store", "DownloadUrls": [{"Url": "u"}]},
        "BookEntitlement": {"Id": "store-id"},
        "ReadingState": {"EntitlementId": "store-id", "StatusInfo": {"Status": "Reading"}},
    }}
    merged = kobo._merge_local_metadata_into_store_item(item, local_book)
    ent = merged["ChangedEntitlement"]["BookEntitlement"]
    # no local uuid => keep store id but still set activation fields
    assert ent["Id"] == "store-id"
    assert ent["Accessibility"] == "Full"
    # reading state not rewritten without local uuid
    assert merged["ChangedEntitlement"]["ReadingState"]["EntitlementId"] == "store-id"


def test_handle_metadata_request_mapped_book_no_uuid(monkeypatch, app):
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    book = SimpleNamespace(uuid="", data=[], has_cover=False,
                           identifiers=[SimpleNamespace(type="kobo", val="store-id")])
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(get_book_by_uuid=lambda u: book))
    monkeypatch.setattr(kobo, "_fetch_store_book_metadata", lambda store_id: {
        "Title": "Store", "DownloadUrls": [{"Url": "u"}], "EntitlementId": "store-id"})
    monkeypatch.setattr(kobo, "get_metadata", lambda b: {"Title": "Local"})
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(is_authenticated=True, role_download=lambda: True))

    with app.test_request_context("/kobo/token/v1/library/local-uuid/metadata"):
        resp = _unwrap(kobo.HandleMetadataRequest)("local-uuid")

    payload = json.loads(resp.get_data(as_text=True))
    assert payload[0]["Title"] == "Local"
    assert payload[0]["EntitlementId"] == "store-id"  # unchanged when no local uuid


def test_mapped_store_id_for_book_skips_blank_identifier(monkeypatch):
    book = SimpleNamespace(identifiers=[
        SimpleNamespace(type="kobo", val="   "),
        SimpleNamespace(type="kobo", val="store-id"),
    ])
    assert kobo._mapped_store_id_for_book(book) == "store-id"


def test_mapped_local_books_by_store_id_handles_index_error_row(monkeypatch):
    class BadRow:
        def __getitem__(self, idx):
            raise IndexError("boom")
    query = RecordingQuery(rows=[BadRow()])
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(
        session=SimpleNamespace(query=lambda *args: query),
        common_filters=None))
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(kobo_only_shelves_sync=False))
    assert kobo._mapped_local_books_by_store_id() == {}


def test_ensure_local_cover_from_store_rollback_failure_is_swallowed(monkeypatch, tmp_path):
    book = SimpleNamespace(has_cover=False, path="A/B", title="B")
    monkeypatch.setattr(kobo.config, "config_use_google_drive", False, raising=False)
    monkeypatch.setattr(kobo.config, "get_book_path", lambda: str(tmp_path), raising=False)
    monkeypatch.setattr(kobo, "_store_cover_url", lambda item: "https://img/cover.jpg")
    monkeypatch.setattr(kobo.requests, "get", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("network down")))
    fake_session = SimpleNamespace(merge=lambda o: None, commit=lambda: None,
                                   rollback=lambda: (_ for _ in ()).throw(RuntimeError("rb fail")))
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(session=fake_session))
    assert kobo._ensure_local_cover_from_store(book, {"x": 1}) is False


def test_merge_local_metadata_into_store_item_non_dict_returns_item():
    assert kobo._merge_local_metadata_into_store_item("not-a-dict", SimpleNamespace(uuid="u")) == "not-a-dict"


def test_fetch_store_book_metadata_shapes(monkeypatch, app):
    # list with no dicts
    class R:
        status_code = 200
        def json(self):
            return ["x", 1]
    monkeypatch.setattr(kobo.requests, "get", lambda *a, **k: R())
    with app.test_request_context("/kobo/x", headers={"X-Kobo-UserKey": "u"}):
        assert kobo._fetch_store_book_metadata("id") is None

    # dict payload
    class R2:
        status_code = 200
        def json(self):
            return {"Title": "T"}
    monkeypatch.setattr(kobo.requests, "get", lambda *a, **k: R2())
    with app.test_request_context("/kobo/x", headers={"X-Kobo-UserKey": "u"}):
        assert kobo._fetch_store_book_metadata("id") == {"Title": "T"}

    # unexpected type
    class R3:
        status_code = 200
        def json(self):
            return 123
    monkeypatch.setattr(kobo.requests, "get", lambda *a, **k: R3())
    with app.test_request_context("/kobo/x", headers={"X-Kobo-UserKey": "u"}):
        assert kobo._fetch_store_book_metadata("id") is None


def test_handle_metadata_request_no_store_id_and_no_metadata(monkeypatch, app):
    monkeypatch.setattr(kobo.config, "config_kobo_proxy", True, raising=False)
    # no store id mapping -> falls through to redirect/proxy
    book = SimpleNamespace(uuid="local-uuid", data=[], has_cover=False, identifiers=[])
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(get_book_by_uuid=lambda u: book))
    monkeypatch.setattr(kobo, "current_user", SimpleNamespace(is_authenticated=True, role_download=lambda: True))
    from flask import make_response as _mr
    monkeypatch.setattr(kobo, "redirect_or_proxy_request", lambda: _mr("proxied", 307))
    with app.test_request_context("/kobo/token/v1/library/local-uuid/metadata"):
        resp = _unwrap(kobo.HandleMetadataRequest)("local-uuid")
    assert resp.status_code == 307

    # mapped but store metadata fetch returns None -> falls through to redirect/proxy
    book2 = SimpleNamespace(uuid="local-uuid", data=[], has_cover=False,
                            identifiers=[SimpleNamespace(type="kobo", val="store-id")])
    monkeypatch.setattr(kobo, "calibre_db", SimpleNamespace(get_book_by_uuid=lambda u: book2))
    monkeypatch.setattr(kobo, "_fetch_store_book_metadata", lambda store_id: None)
    with app.test_request_context("/kobo/token/v1/library/local-uuid/metadata"):
        resp = _unwrap(kobo.HandleMetadataRequest)("local-uuid")
    assert resp.status_code == 307
