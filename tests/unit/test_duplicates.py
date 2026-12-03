"""Unit tests for duplicate-title detection."""
from types import SimpleNamespace

from cps.db import CalibreDB, group_duplicate_title_rows, normalize_duplicate_title


def test_normalize_duplicate_title_ignores_case_accents_punctuation_and_spacing():
    assert normalize_duplicate_title("  The   Hobbit!  ") == normalize_duplicate_title("the hobbit")
    assert normalize_duplicate_title("Café") == normalize_duplicate_title("Cafe")
    assert normalize_duplicate_title("A&B") == normalize_duplicate_title("a and b")
    assert normalize_duplicate_title("") == ""
    assert normalize_duplicate_title(None) == ""


def test_group_duplicate_title_rows_keeps_only_real_duplicates_and_orders_by_size():
    rows = [
        (1, "The Hobbit"),
        (2, "the hobbit."),
        (3, "Unique"),
        (4, ""),
        (5, "A & B"),
        (6, "a and b"),
        (7, "Café"),
        (8, "Cafe"),
    ]

    groups, total_groups, total_books = group_duplicate_title_rows(rows)

    assert groups == [[5, 6], [7, 8], [1, 2]]
    assert total_groups == 3
    assert total_books == 6


def test_group_duplicate_title_rows_limit_reports_full_totals():
    rows = [(1, "Book"), (2, "book"), (3, "Other"), (4, "other")]

    groups, total_groups, total_books = group_duplicate_title_rows(rows, limit=1)

    assert len(groups) == 1
    assert total_groups == 2
    assert total_books == 4


class _Query:
    def __init__(self, rows):
        self.rows = rows

    def filter(self, *args, **kwargs):
        return self

    def options(self, *args, **kwargs):
        return self

    def all(self):
        return self.rows


class _Session:
    def __init__(self, title_rows, books):
        self.title_rows = title_rows
        self.books = books
        self.calls = 0

    def query(self, *args):
        self.calls += 1
        if self.calls == 1:
            return _Query(self.title_rows)
        return _Query(self.books)


def test_find_duplicate_title_groups_returns_empty_when_no_titles_match():
    class _FakeCalibreDB(CalibreDB):
        def __init__(self, session):
            self._session = session

        @property
        def session(self):
            return self._session

        def common_filters(self, **kwargs):
            return None

    database = _FakeCalibreDB(_Session([(1, "Book"), (2, "Unique")], []))

    groups, total_groups, total_books = database.find_duplicate_title_groups()

    assert groups == []
    assert total_groups == 0
    assert total_books == 0


def test_find_duplicate_title_groups_loads_books_for_matched_titles():
    title_rows = [(1, "Book"), (2, "book"), (3, "Unique")]
    books = [
        SimpleNamespace(id=1, title="Book", data=[], authors=[]),
        SimpleNamespace(id=2, title="book", data=[], authors=[]),
        SimpleNamespace(id=3, title="Unique", data=[], authors=[]),
    ]
    class _FakeCalibreDB(CalibreDB):
        def __init__(self, session):
            self._session = session

        @property
        def session(self):
            return self._session

        def common_filters(self, **kwargs):
            return None

    database = _FakeCalibreDB(_Session(title_rows, books))

    groups, total_groups, total_books = database.find_duplicate_title_groups()

    assert [[book.id for book in group] for group in groups] == [[1, 2]]
    assert total_groups == 1
    assert total_books == 2


def _unwrap(func):
    seen = set()
    while hasattr(func, "__wrapped__") and func not in seen:
        seen.add(func)
        func = func.__wrapped__
    return func


def test_duplicate_books_route_builds_groups_and_default_targets(monkeypatch, app):
    from cps import web

    book1 = SimpleNamespace(id=1, data=[], authors=[], title="Book")
    book2 = SimpleNamespace(id=2, data=[object(), object()], authors=[], title="book")
    book3 = SimpleNamespace(id=3, data=[object()], authors=[], title="Other")
    book4 = SimpleNamespace(id=4, data=[], authors=[], title="other")
    groups = [[book1, book2], [book3, book4]]

    monkeypatch.setattr(web, "calibre_db", SimpleNamespace(
        find_duplicate_title_groups=lambda: (groups, 2, 4),
    ))
    monkeypatch.setattr(web, "current_user", SimpleNamespace(
        role_edit=lambda: True,
        role_admin=lambda: False,
        role_delete_books=lambda: True,
    ))
    monkeypatch.setattr(web, "render_title_template", lambda template, **kwargs: kwargs)

    with app.test_request_context("/duplicates"):
        rendered = _unwrap(web.duplicate_books)()

    assert rendered["title"] == "Duplicate Books"
    assert rendered["page"] == "duplicates"
    assert rendered["total_groups"] == 2
    assert rendered["total_books"] == 4
    assert rendered["can_delete"] is True
    # The book with the most formats wins; ties fall back to the lowest id.
    assert [group["target"].id for group in rendered["groups"]] == [2, 3]


def test_duplicate_books_route_requires_edit_permission(monkeypatch, app):
    import pytest
    from werkzeug.exceptions import Forbidden
    from cps import web

    monkeypatch.setattr(web, "current_user", SimpleNamespace(
        role_edit=lambda: False,
        role_admin=lambda: False,
    ))

    with app.test_request_context("/duplicates"):
        with pytest.raises(Forbidden):
            _unwrap(web.duplicate_books)()
