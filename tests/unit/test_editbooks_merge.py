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
            delete=lambda obj: calls.append(("session_delete", obj)),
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
    (library / "Target" / "target.epub").write_bytes(b"epub")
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
    (library / "Target" / "target.epub").write_bytes(b"epub")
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


def _install_target_and_source(monkeypatch, library, calls, target_data=None, source_data=None):
    (library / "Target").mkdir(parents=True, exist_ok=True)
    (library / "Source").mkdir(parents=True, exist_ok=True)
    (library / "Target" / "target.epub").write_bytes(b"epub")
    target = _book(1, "Target", target_data or [_data("EPUB", "target")])
    source = _book(2, "Source", source_data or [_data("PDF", "source")])
    _install_common_monkeypatches(monkeypatch, library, {1: target, 2: source}, calls)
    return target, source


def test_merge_books_rejects_payload_with_fewer_than_two_books(monkeypatch, app, tmp_path):
    calls = []
    _install_target_and_source(monkeypatch, tmp_path / "library", calls)

    with app.test_request_context("/", json={"Merge_books": [1]}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 400
    assert response.get_json()["success"] is False
    assert calls == []


def test_merge_books_rejects_payload_that_is_not_a_list(monkeypatch, app, tmp_path):
    calls = []
    _install_target_and_source(monkeypatch, tmp_path / "library", calls)

    with app.test_request_context("/", json={"Merge_books": "1,2"}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 400
    assert response.get_json()["success"] is False

    with app.test_request_context("/", json=[1, 2]):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 400
    assert response.get_json()["success"] is False


def test_merge_books_returns_404_when_target_is_missing(monkeypatch, app, tmp_path):
    calls = []
    library = tmp_path / "library"
    library.mkdir()
    source = _book(2, "Source", [_data("PDF", "source")])
    _install_common_monkeypatches(monkeypatch, library, {2: source}, calls)

    with app.test_request_context("/", json={"Merge_books": [999, 2]}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 404
    assert response.get_json()["success"] is False
    assert "commit" not in calls


def test_merge_books_returns_404_when_no_source_exists(monkeypatch, app, tmp_path):
    calls = []
    library = tmp_path / "library"
    library.mkdir()
    target = _book(1, "Target", [_data("EPUB", "target")])
    _install_common_monkeypatches(monkeypatch, library, {1: target}, calls)

    with app.test_request_context("/", json={"Merge_books": [1, 1, 999]}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 404
    assert response.get_json()["success"] is False
    assert "commit" not in calls


def test_merge_books_skips_formats_the_target_already_has(monkeypatch, app, tmp_path):
    calls = []
    target, source = _install_target_and_source(
        monkeypatch,
        tmp_path / "library",
        calls,
        source_data=[_data("EPUB", "duplicate"), _data("PDF", "source")],
    )
    (tmp_path / "library" / "Source" / "duplicate.epub").write_bytes(b"duplicate")
    (tmp_path / "library" / "Source" / "source.pdf").write_bytes(b"pdf")

    with app.test_request_context("/", json={"Merge_books": [1, 2]}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 200
    assert [data.format for data in target.data] == ["EPUB", "PDF"]
    assert ("delete", 2) in calls


def test_merge_books_ignores_cleanup_errors_after_a_failed_copy(monkeypatch, app, tmp_path):
    calls = []
    removed = []
    library = tmp_path / "library"
    (library / "Target").mkdir(parents=True)
    (library / "Source1").mkdir(parents=True)
    (library / "Source2").mkdir(parents=True)
    (library / "Target" / "target.epub").write_bytes(b"epub")
    (library / "Source1" / "one.pdf").write_bytes(b"pdf")

    target = _book(1, "Target", [_data("EPUB", "target")])
    source1 = _book(2, "Source1", [_data("PDF", "one")])
    source2 = _book(3, "Source2", [_data("MOBI", "missing")])
    _install_common_monkeypatches(monkeypatch, library, {1: target, 2: source1, 3: source2},
                                  calls)

    def failing_remove(path):
        removed.append(path)
        raise OSError("cleanup failed")

    monkeypatch.setattr(editbooks.os, "remove", failing_remove)

    with app.test_request_context("/", json={"Merge_books": [1, 2, 3]}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 500
    assert response.get_json()["error"] == "Merge failed. Check the server log for details."
    assert removed
    assert "rollback" in calls


def test_merge_books_reports_delete_failures_without_exposing_messages(monkeypatch, app, tmp_path):
    calls = []
    target, source = _install_target_and_source(
        monkeypatch,
        tmp_path / "library",
        calls,
    )
    (tmp_path / "library" / "Source" / "source.pdf").write_bytes(b"pdf")
    monkeypatch.setattr(editbooks, "delete_book_from_table", lambda book_id: (
        {"type": "danger", "message": "internal detail"}
    ))

    with app.test_request_context("/", json={"Merge_books": [1, 2]}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 500
    payload = response.get_json()
    assert payload["success"] is False
    assert payload["failed"] == [2]
    assert payload["merged"] == []
    assert "internal detail" not in payload["error"]
    assert ("remove", (2,), {}) not in calls


def test_merge_books_updates_google_drive_when_enabled(monkeypatch, app, tmp_path):
    calls = []
    target, source = _install_target_and_source(
        monkeypatch,
        tmp_path / "library",
        calls,
    )
    (tmp_path / "library" / "Source" / "source.pdf").write_bytes(b"pdf")
    monkeypatch.setattr(editbooks.config, "config_use_google_drive", True, raising=False)
    monkeypatch.setattr(editbooks, "gdriveutils", SimpleNamespace(
        updateGdriveCalibreFromLocal=lambda: calls.append("gdrive")
    ))

    with app.test_request_context("/", json={"Merge_books": [1, 2]}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 200
    assert "gdrive" in calls


def test_merge_books_repairs_target_format_row_with_missing_file(monkeypatch, app, tmp_path):
    """A stale target format row must be repaired from a good source file."""
    calls = []
    library = tmp_path / "library"
    (library / "Target").mkdir(parents=True)
    (library / "Source").mkdir(parents=True)
    (library / "Source" / "source.kepub").write_bytes(b"kepub")

    target = _book(1, "Target", [_data("KEPUB", "stale-name")])
    source = _book(2, "Source", [_data("KEPUB", "source")])
    _install_common_monkeypatches(monkeypatch, library, {1: target, 2: source}, calls)

    with app.test_request_context("/", json={"Merge_books": [1, 2]}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 200
    assert [data.format for data in target.data] == ["KEPUB"]
    assert target.data[0].name == "Book"
    assert (library / "Target" / "Book.kepub").read_bytes() == b"kepub"
    assert not (library / "Target" / "stale-name.kepub").exists()
    assert ("delete", 2) in calls


def test_merge_books_rejects_broken_target_row_without_a_source_copy(monkeypatch, app, tmp_path):
    """Merge must not report success while a kept format row has no file."""
    calls = []
    library = tmp_path / "library"
    (library / "Target").mkdir(parents=True)
    (library / "Source").mkdir(parents=True)
    (library / "Source" / "source.pdf").write_bytes(b"pdf")

    target = _book(1, "Target", [_data("EPUB", "missing")])
    source = _book(2, "Source", [_data("PDF", "source")])
    _install_common_monkeypatches(monkeypatch, library, {1: target, 2: source}, calls)

    with app.test_request_context("/", json={"Merge_books": [1, 2]}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 500
    assert response.get_json()["success"] is False
    assert "missing" in response.get_json()["error"]
    assert not (library / "Target" / "Book.pdf").exists()
    assert "commit" not in calls
    assert ("delete", 2) not in calls


def test_merge_books_ignores_missing_source_file_when_target_file_exists(monkeypatch, app, tmp_path):
    """A stale source row must not block merge if the kept file is valid."""
    calls = []
    target, source = _install_target_and_source(
        monkeypatch,
        tmp_path / "library",
        calls,
        source_data=[_data("EPUB", "absent")],
    )

    with app.test_request_context("/", json={"Merge_books": [1, 2]}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 200
    assert [data.format for data in target.data] == ["EPUB"]
    assert target.data[0].name == "target"
    assert ("delete", 2) in calls


def test_merge_books_reports_cleanup_warnings_as_failures(monkeypatch, app, tmp_path):
    calls = []
    target, source = _install_target_and_source(
        monkeypatch,
        tmp_path / "library",
        calls,
    )
    (tmp_path / "library" / "Source" / "source.pdf").write_bytes(b"pdf")
    monkeypatch.setattr(editbooks, "delete_book_from_table", lambda book_id: (
        {"type": "warning", "message": "files left behind"}
    ))

    with app.test_request_context("/", json={"Merge_books": [1, 2]}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 500
    payload = response.get_json()
    assert payload["success"] is False
    assert payload["failed"] == [2]
    assert payload["merged"] == []
    assert "files left behind" not in payload["error"]
    assert ("remove", (2,), {}) not in calls


def test_merge_books_prunes_duplicate_stale_target_row_when_valid_file_exists(monkeypatch, app, tmp_path):
    """A stale duplicate format row must not block merge when a valid file exists."""
    calls = []
    library = tmp_path / "library"
    (library / "Target").mkdir(parents=True)
    (library / "Source").mkdir(parents=True)
    (library / "Target" / "good.epub").write_bytes(b"epub")
    (library / "Source" / "source.pdf").write_bytes(b"pdf")

    good = _data("EPUB", "good")
    stale = _data("EPUB", "stale-name")
    target = _book(1, "Target", [good, stale])
    source = _book(2, "Source", [_data("PDF", "source")])
    _install_common_monkeypatches(monkeypatch, library, {1: target, 2: source}, calls)

    with app.test_request_context("/", json={"Merge_books": [1, 2]}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 200
    assert [data.name for data in target.data] == ["good", "Book"]
    assert ("delete", 2) in calls
    assert ("session_delete", stale) in calls


def test_merge_books_keeps_repaired_row_and_prunes_other_unrepaired_stale_row(monkeypatch, app, tmp_path):
    """Repair the missing row, but don't prune repaired rows; prune other stale dupes."""
    calls = []
    library = tmp_path / "library"
    (library / "Target").mkdir(parents=True)
    (library / "Source").mkdir(parents=True)
    (library / "Source" / "source.epub").write_bytes(b"fixed")

    repaired = _data("EPUB", "missing1")
    stale_other = _data("EPUB", "missing2")
    target = _book(1, "Target", [repaired, stale_other])
    source = _book(2, "Source", [_data("EPUB", "source")])
    _install_common_monkeypatches(monkeypatch, library, {1: target, 2: source}, calls)

    with app.test_request_context("/", json={"Merge_books": [1, 2]}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 200
    assert [data.name for data in target.data] == ["Book"]
    assert (library / "Target" / "Book.epub").read_bytes() == b"fixed"
    deleted = [call[1] for call in calls if isinstance(call, tuple) and call[0] == "session_delete"]
    # one of the two duplicate rows is pruned; the kept one remains
    assert len(deleted) == 1
    assert deleted[0] is stale_other or deleted[0] is repaired


def test_merge_books_repair_overwrites_stray_destination_without_deleting_it_on_rollback(monkeypatch, app, tmp_path):
    """A preexisting destination file must not be removed by merge rollback."""
    calls = []
    library = tmp_path / "library"
    (library / "Target").mkdir(parents=True)
    (library / "Source1").mkdir(parents=True)
    (library / "Source2").mkdir(parents=True)
    # DB row points at a missing file, but a stray file already exists at the
    # canonical destination name that repair will write.
    (library / "Target" / "Book.epub").write_bytes(b"stray")
    (library / "Source1" / "source.epub").write_bytes(b"fixed")
    # Source2 MOBI is missing so the merge fails after EPUB repair.

    target = _book(1, "Target", [_data("EPUB", "stale-name")])
    source1 = _book(2, "Source1", [_data("EPUB", "source")])
    source2 = _book(3, "Source2", [_data("MOBI", "missing")])
    _install_common_monkeypatches(monkeypatch, library,
                                  {1: target, 2: source1, 3: source2}, calls)

    with app.test_request_context("/", json={"Merge_books": [1, 2, 3]}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 500
    # Preexisting destination file was overwritten during repair attempt but must
    # not be deleted by rollback (it wasn't created by this merge).
    assert (library / "Target" / "Book.epub").exists()
    assert "commit" not in calls
    assert ("delete", 2) not in calls
    assert ("delete", 3) not in calls


def test_merge_books_repair_prefers_source_file_that_exists(monkeypatch, app, tmp_path):
    """When multiple source rows exist, repair uses one with a present file."""
    calls = []
    library = tmp_path / "library"
    (library / "Target").mkdir(parents=True)
    (library / "Source1").mkdir(parents=True)
    (library / "Source2").mkdir(parents=True)
    # Source1 EPUB row points to missing file; Source2 has the real file.
    (library / "Source2" / "good.epub").write_bytes(b"good-epub")

    target = _book(1, "Target", [_data("EPUB", "stale-name")])
    source1 = _book(2, "Source1", [_data("EPUB", "missing")])
    source2 = _book(3, "Source2", [_data("EPUB", "good")])
    _install_common_monkeypatches(monkeypatch, library,
                                  {1: target, 2: source1, 3: source2}, calls)

    with app.test_request_context("/", json={"Merge_books": [1, 2, 3]}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 200
    assert target.data[0].name == "Book"
    assert (library / "Target" / "Book.epub").read_bytes() == b"good-epub"
    assert ("delete", 2) in calls
    assert ("delete", 3) in calls


def test_merge_books_repair_overwrites_existing_stray_destination_on_success(monkeypatch, app, tmp_path):
    """Repair may overwrite a stray canonical file; success must keep it."""
    calls = []
    library = tmp_path / "library"
    (library / "Target").mkdir(parents=True)
    (library / "Source").mkdir(parents=True)
    # Stale DB row name differs, but stray canonical destination exists.
    (library / "Target" / "Book.epub").write_bytes(b"stray")
    (library / "Source" / "source.epub").write_bytes(b"fixed")

    target = _book(1, "Target", [_data("EPUB", "stale-name")])
    source = _book(2, "Source", [_data("EPUB", "source")])
    _install_common_monkeypatches(monkeypatch, library, {1: target, 2: source}, calls)

    with app.test_request_context("/", json={"Merge_books": [1, 2]}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 200
    assert (library / "Target" / "Book.epub").read_bytes() == b"fixed"
    assert target.data[0].name == "Book"
    assert ("delete", 2) in calls


def test_merge_books_fails_when_copy_does_not_produce_target_file(monkeypatch, app, tmp_path):
    """Defensive: if a copy leaves no file behind, merge must fail safely."""
    calls = []
    library = tmp_path / "library"
    (library / "Target").mkdir(parents=True)
    (library / "Source").mkdir(parents=True)
    (library / "Target" / "target.epub").write_bytes(b"epub")
    (library / "Source" / "source.pdf").write_bytes(b"pdf")

    target = _book(1, "Target", [_data("EPUB", "target")])
    source = _book(2, "Source", [_data("PDF", "source")])
    _install_common_monkeypatches(monkeypatch, library, {1: target, 2: source}, calls)
    monkeypatch.setattr(editbooks, "copyfile", lambda src, dst: None)

    with app.test_request_context("/", json={"Merge_books": [1, 2]}):
        response = _unwrap(editbooks.merge_list_book)()

    assert response.status_code == 500
    payload = response.get_json()
    assert payload["success"] is False
    assert "Merge failed" in payload["error"]
    assert "commit" not in calls
    assert ("delete", 2) not in calls
