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


def test_book_update_works_without_explicit_create_functions(tmp_path, app, monkeypatch):
    """A book write must not fail when the title_sort UDF was never requested.

    Calibre's metadata.db installs an AFTER UPDATE trigger on books that calls
    title_sort. SQLite functions are per-connection, so relying on callers to
    remember create_functions(config) makes operations such as format deletion
    fail with "no such function: title_sort" on a fresh connection.
    """
    metadata_path = str(tmp_path / "metadata.db")
    app_db_path = str(tmp_path / "app.db")
    _make_metadata_db(metadata_path)
    sqlite3.connect(app_db_path).close()

    config = SimpleNamespace(
        config_calibre_dir=str(tmp_path),
        config_title_regex=r"^(A|The|An)(\s+|(?<='))",
        config_books_per_page=10,
        config_random_books=0,
        config_restricted_column=0,
        invalidate=lambda *args: None,
    )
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
