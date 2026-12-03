"""Unit tests for merging books from the library list."""
from types import SimpleNamespace

from cps import editbooks


def _unwrap(func):
    """Call the original function behind the route/permission decorators."""
    seen = set()
    while hasattr(func, "__wrapped__") and func not in seen:
        seen.add(func)
        func = func.__wrapped__
    return func


class _FakeData:
    def __init__(self, book, book_format, uncompressed_size, name):
        self.book = book
        self.format = book_format
        self.uncompressed_size = uncompressed_size
        self.name = name


def _install_common_monkeypatches(monkeypatch, library, books, calls, can_delete=True,
                                  commit=None, rollback=None):
    monkeypatch.setattr(editbooks, "current_user", SimpleNamespace(
        id=1,
        role_delete_books=lambda: can_delete,
    ))
    monkeypatch.setattr(editbooks, "db", SimpleNamespace(Data=_FakeData))
    monkeypatch.setattr(editbooks, "calibre_db", SimpleNamespace(
        get_book=lambda book_id: books.get(book_id),
        create_functions=lambda config: calls.append("functions"),
        set_metadata_dirty=lambda book_id: calls.append(("dirty", book_id)),
        session=SimpleNamespace(
            commit=commit or (lambda: calls.append("commit")),
            rollback=rollback or (lambda: calls.append("rollback")),
        ),
    ))
    monkeypatch.setattr(editbooks, "helper", SimpleNamespace(
        get_valid_filename=lambda value, chars: value,
    ))
    monkeypatch.setattr(editbooks.config, "config_use_google_drive", False, raising=False)
    monkeypatch.setattr(editbooks.config, "get_book_path", lambda: str(library))
    monkeypatch.setattr(editbooks, "delete_book_from_table", lambda book_id: (
        calls.append(("delete", book_id)) or None
    ))
    monkeypatch.setattr(editbooks, "kobo_sync_status", SimpleNamespace(
        remove_synced_book=lambda *args, **kwargs: calls.append(("remove", args, kwargs))
    ))


def _book(book_id, path, data):
    return SimpleNamespace(id=book_id, title="Book", authors=[], path=path, data=data,
                           last_modified=None)


def _data(book_format, name):
    return SimpleNamespace(format=book_format, name=name, uncompressed_size=1)


def test_merge_books_copies_every_source_and_deletes_all_sources(monkeypatch, app, tmp_path):
    calls = []
    library = tmp_path / "library"
    (library / "Target").mkdir(parents=True)
    (library / "Source1").mkdir(parents=True)
    (library / "Source2").mkdir(parents=True)
    (library / "Source1" / "one.pdf").write_bytes(b"pdf")
    (library / "Source2" / "two.mobi").write_bytes(b"mobi")

    target = _book(1, "Target", [_data("EPUB", "target")])
    source1 = _book(2, "Source1", [_data("PDF", "one")])
    source2 = _book(3, "Source2", [_data("MOBI", "two")])
    books = {1: target, 2: source1, 3: source2}
    _install_common_monkeypatches(monkeypatch, library, books, calls)

    with app.test_request_context("/", json={"Merge_books": [1, 2, 3]}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 200
    assert response.get_json()["success"] is True
    assert [data.format for data in target.data] == ["EPUB", "PDF", "MOBI"]
    assert ("delete", 2) in calls
    assert ("delete", 3) in calls
    assert ("remove", (2,), {}) in calls
    assert ("remove", (3,), {}) in calls
    assert (library / "Target" / "Book.pdf").exists()
    assert (library / "Target" / "Book.mobi").exists()


def test_merge_books_requires_delete_permission_before_copying(monkeypatch, app, tmp_path):
    calls = []
    library = tmp_path / "library"
    library.mkdir()
    target = _book(1, "Target", [_data("EPUB", "target")])
    source = _book(2, "Source", [_data("PDF", "source")])
    _install_common_monkeypatches(monkeypatch, library, {1: target, 2: source}, calls,
                                  can_delete=False)
    monkeypatch.setattr(editbooks, "copyfile", lambda *args: calls.append(("copy", args)))

    with app.test_request_context("/", json={"Merge_books": [1, 2]}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 403
    assert response.get_json()["success"] is False
    assert "commit" not in calls
    assert not any(isinstance(call, tuple) and call[0] == "copy" for call in calls)
    assert not any(isinstance(call, tuple) and call[0] == "delete" for call in calls)


def test_merge_books_rolls_back_and_cleans_up_when_a_copy_fails(monkeypatch, app, tmp_path):
    calls = []
    library = tmp_path / "library"
    (library / "Target").mkdir(parents=True)
    (library / "Source1").mkdir(parents=True)
    (library / "Source2").mkdir(parents=True)
    (library / "Source1" / "one.pdf").write_bytes(b"pdf")
    # Source2's MOBI file is intentionally missing.

    target = _book(1, "Target", [_data("EPUB", "target")])
    source1 = _book(2, "Source1", [_data("PDF", "one")])
    source2 = _book(3, "Source2", [_data("MOBI", "missing")])
    _install_common_monkeypatches(monkeypatch, library, {1: target, 2: source1, 3: source2},
                                  calls)

    with app.test_request_context("/", json={"Merge_books": [1, 2, 3]}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 500
    assert response.get_json()["success"] is False
    assert "rollback" in calls
    assert "commit" not in calls
    assert not any(isinstance(call, tuple) and call[0] == "delete" for call in calls)
    assert not (library / "Target" / "Book.pdf").exists()
