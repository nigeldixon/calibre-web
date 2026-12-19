"""Regression tests for SQLite helpers required by Calibre's schema triggers."""
import os
import sqlite3
from types import SimpleNamespace

from sqlalchemy import text

from cps import db


def _make_metadata_db(path):
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, datatype TEXT);
        CREATE TABLE books (
            id INTEGER PRIMARY KEY,
            title TEXT,
            sort TEXT,
            last_modified TEXT
        );
        CREATE TRIGGER books_update_trg AFTER UPDATE ON books BEGIN
            UPDATE books SET sort=title_sort(NEW.title)
            WHERE id=NEW.id AND OLD.title <> NEW.title;
        END;
        INSERT INTO books (id, title, sort, last_modified)
        VALUES (1662, 'Test Book', 'Test Book', '2026-01-01 00:00:00+00:00');
        """
    )
    connection.commit()
    connection.close()


def _config(tmp_path):
    return SimpleNamespace(
        config_calibre_dir=str(tmp_path),
        config_title_regex=r"^(A|The|An)(\s+|(?<='))",
        config_books_per_page=10,
        config_random_books=0,
        config_restricted_column=0,
        invalidate=lambda *args: None,
    )


def _prepare_db(tmp_path):
    metadata_path = str(tmp_path / "metadata.db")
    app_db_path = str(tmp_path / "app.db")
    _make_metadata_db(metadata_path)
    sqlite3.connect(app_db_path).close()
    return app_db_path


def test_book_update_works_without_explicit_create_functions(tmp_path, app, monkeypatch):
    """A book write must not fail when the title_sort UDF was never requested.

    Calibre's metadata.db installs an AFTER UPDATE trigger on books that calls
    title_sort. SQLite functions are per-connection, so relying on callers to
    remember create_functions(config) makes operations such as format deletion
    fail with "no such function: title_sort" on a fresh connection.
    """
    app_db_path = _prepare_db(tmp_path)
    config = _config(tmp_path)
    monkeypatch.setattr(db.CalibreDB, "config", config)
    monkeypatch.setattr(db.CalibreDB, "config_calibre_dir", str(tmp_path))
    monkeypatch.setattr(db.CalibreDB, "app_db_path", app_db_path)

    database = db.CalibreDB()
    database.init_app(app)
    session = None
    try:
        with app.app_context():
            session = database.session
            session.execute(
                text("UPDATE books SET last_modified=:last_modified WHERE books.id = :book_id"),
                {"last_modified": "2026-12-17 10:56:33.007179", "book_id": 1662},
            )
            session.commit()

            row = session.execute(
                text("SELECT sort, last_modified FROM books WHERE id=1662")
            ).fetchone()
            assert row[1] == "2026-12-17 10:56:33.007179"
    finally:
        if session is not None:
            session.close()
            bind = session.bind
            if bind is not None:
                bind.dispose()


def test_create_functions_accepts_explicit_config(tmp_path, app, monkeypatch):
    """Explicit create_functions(config) must apply that config's title regex."""
    app_db_path = _prepare_db(tmp_path)
    base_config = _config(tmp_path)
    monkeypatch.setattr(db.CalibreDB, "config", base_config)
    monkeypatch.setattr(db.CalibreDB, "config_calibre_dir", str(tmp_path))
    monkeypatch.setattr(db.CalibreDB, "app_db_path", app_db_path)

    database = db.CalibreDB()
    database.init_app(app)
    session = None
    try:
        with app.app_context():
            session = database.session
            # Use a config that strips a different article so we can observe it.
            database.create_functions(SimpleNamespace(config_title_regex=r"^(Das|The|An)(\s+|(?<='))"))
            session.execute(text("UPDATE books SET title='Das Boot' WHERE id=1662"))
            session.commit()
            row = session.execute(text("SELECT sort FROM books WHERE id=1662")).fetchone()
            assert row[0] == "Boot, Das"
    finally:
        if session is not None:
            session.close()
            bind = session.bind
            if bind is not None:
                bind.dispose()


def test_register_calibre_functions_ignores_unsupported_connection():
    class NoUdfConnection:
        pass

    # Must not raise: wrappers without create_function should be tolerated.
    db.register_calibre_functions(NoUdfConnection())


def test_register_calibre_functions_ignores_non_callable_create_function():
    class WeirdConnection:
        create_function = "nope"

    db.register_calibre_functions(WeirdConnection())


def test_register_calibre_functions_ignores_sqlite_operational_error():
    class BadConnection:
        def create_function(self, *args):
            raise sqlite3.OperationalError("boom")

    db.register_calibre_functions(BadConnection())


def test_title_sort_uses_default_regex_and_handles_no_article():
    config = SimpleNamespace(config_title_regex=None)

    assert db.title_sort("Zoo", config) == "Zoo"
    assert db.title_sort("The Book", config) == "Book, The"


def test_registered_title_sort_handles_no_article(tmp_path, app, monkeypatch):
    app_db_path = _prepare_db(tmp_path)
    config = _config(tmp_path)
    monkeypatch.setattr(db.CalibreDB, "config", config)
    monkeypatch.setattr(db.CalibreDB, "config_calibre_dir", str(tmp_path))
    monkeypatch.setattr(db.CalibreDB, "app_db_path", app_db_path)

    database = db.CalibreDB()
    database.init_app(app)
    session = None
    try:
        with app.app_context():
            session = database.session
            session.execute(text("UPDATE books SET title='Zoo' WHERE id=1662"))
            session.commit()
            row = session.execute(text("SELECT sort FROM books WHERE id=1662")).fetchone()
            assert row[0] == "Zoo"
    finally:
        if session is not None:
            session.close()
            bind = session.bind
            if bind is not None:
                bind.dispose()


def test_calibre_db_connection_fallback(monkeypatch):
    database = db.CalibreDB()

    class RawConn:
        connection = "dbapi-inner"

    class Wrapper:
        connection = RawConn()

        @property
        def driver_connection(self):
            raise AttributeError("old sqlalchemy path unavailable")

    class Session:
        def connection(self):
            return Wrapper()

    monkeypatch.setattr(db.CalibreDB, "session", Session(), raising=False)

    assert database._connection() == "dbapi-inner"


def test_register_calibre_functions_uses_default_when_config_missing(monkeypatch):
    """Default regex is used when neither arg nor CalibreDB.config provides one."""
    monkeypatch.setattr(db.CalibreDB, "config", None)
    con = sqlite3.connect(":memory:")
    try:
        db.register_calibre_functions(con)
        assert con.execute("select title_sort('The Book')").fetchone()[0] == "Book, The"
        assert con.execute("select title_sort('Zoo')").fetchone()[0] == "Zoo"
        assert con.execute("select lower('ÄBC')").fetchone()[0] == "abc"
        uuid_value = con.execute("select uuid4()").fetchone()[0]
        assert isinstance(uuid_value, str) and len(uuid_value) == 36
    finally:
        con.close()

