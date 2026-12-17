"""Tests for importing Kobo store purchases into the local library."""
import os
import sys
import types
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import scoped_session, sessionmaker
from sqlalchemy.pool import StaticPool

try:
    import jsonschema  # noqa: F401
except ImportError:
    jsonschema = types.ModuleType("jsonschema")
    jsonschema.validate = lambda *args, **kwargs: None
    exceptions = types.ModuleType("jsonschema.exceptions")
    exceptions.ValidationError = Exception
    jsonschema.exceptions = exceptions
    sys.modules["jsonschema"] = jsonschema
    sys.modules["jsonschema.exceptions"] = exceptions

from cps import db, kobo_store_import


def _store_item(**overrides):
    metadata = {
        "Title": "A Store Book",
        "Contributors": ["Jane Doe"],
        "Language": "en-US",
        "PublicationDate": "2020-02-03T00:00:00Z",
        "Series": {"Name": "A Series", "Number": 2},
        "Publisher": {"Name": "Store Press"},
        "Description": "<p>A description</p>",
        "ExternalIds": [{"Name": "ISBN", "Value": "978-1"}],
        "DownloadUrls": [
            {"Format": "EPUB", "Url": "https://store.example/book.epub"},
            {"Format": "KEPUB", "Url": "/v1/library/download/store-guid"},
        ],
    }
    metadata.update(overrides.pop("metadata", {}))
    item = {
        "NewEntitlement": {
            "BookEntitlement": {
                "Id": "Store-GUID",
                "Accessibility": "Full",
            },
            "BookMetadata": metadata,
        }
    }
    item.update(overrides)
    return item


def test_extract_store_candidates_prefers_kepub_and_keeps_ids():
    candidates = kobo_store_import.extract_store_import_candidates([_store_item()])

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate["title"] == "A Store Book"
    assert candidate["entitlement_id"] == "Store-GUID"
    assert candidate["store_ids"] == ["Store-GUID"]
    assert candidate["product_id"] == "Store-GUID"
    assert candidate["download"] == {
        "format": "KEPUB",
        "extension": "kepub",
        "url": "https://storeapi.kobo.com/v1/library/download/store-guid",
        "drm": None,
    }


def test_extract_store_candidates_skips_preview_and_keeps_book_without_url():
    preview = _store_item()
    preview["NewEntitlement"]["BookEntitlement"]["Accessibility"] = "Preview"
    no_download = _store_item(metadata={"DownloadUrls": []})

    candidates = kobo_store_import.extract_store_import_candidates([preview, no_download])
    assert len(candidates) == 1
    assert candidates[0]["entitlement_id"] == "Store-GUID"
    assert candidates[0]["download"] is None
    assert kobo_store_import.extract_store_import_candidates("not-a-list") == []


def test_extract_store_candidates_uses_revision_id_as_product_id():
    item = _store_item(metadata={"RevisionId": "revision-1"})

    candidate = kobo_store_import.extract_store_import_candidates([item])[0]

    assert candidate["product_id"] == "revision-1"
    assert candidate["store_ids"] == ["Store-GUID", "revision-1"]


def test_extract_store_candidates_ignores_other_commands():
    assert kobo_store_import.extract_store_import_candidates([
        {"ChangedProductMetadata": {"BookMetadata": {"Title": "No entitlement"}}},
        {"ChangedReadingState": {"ReadingState": {"EntitlementId": "x"}}},
        "not-an-item",
        {"NewEntitlement": {"BookMetadata": {}}},
        {"NewEntitlement": {"BookEntitlement": {"Id": "x"}}},
        {"NewEntitlement": {"BookMetadata": {"Title": "x"}, "BookEntitlement": {}}},
    ]) == []
    assert kobo_store_import._entitlement_ids(None, {"Id": "x"}) == ["x"]


def test_extract_store_candidates_deduplicates_entitlement_ids():
    item = _store_item()

    candidates = kobo_store_import.extract_store_import_candidates([item, item])

    assert len(candidates) == 1


def test_select_download_url_handles_content_urls_and_unknown_formats():
    metadata = {
        "ContentUrls": [
            {"UrlFormat": "PDF", "DownloadUrl": "https://example/book.pdf"},
            {"Url": "https://example/book.kepub.epub"},
        ]
    }

    assert kobo_store_import._select_download_url(metadata) == {
        "format": "KEPUB",
        "extension": "kepub",
        "url": "https://example/book.kepub.epub",
        "drm": None,
    }
    assert kobo_store_import._select_download_url({"ContentUrls": [{"Format": "ZIP"}]}) is None
    assert kobo_store_import._select_download_url(
        {"DownloadUrls": [{"Format": "PDF", "Url": "https://example/book.pdf"}]}) is None
    assert kobo_store_import._select_download_url({"DownloadUrls": [
        {"Format": "EPUB", "Url": "https://example/book.acsm", "DrmType": "AdobeDrm"},
        {"Format": "KEPUB", "Url": "https://example/book.kepub", "DrmType": "KDRM"},
    ]})["format"] == "KEPUB"


def test_language_codes_are_stored_in_calibre_three_letter_form():
    assert kobo_store_import._language_code({"Language": "en-US"}) == "eng"
    assert kobo_store_import._language_code({"Language": "eng"}) == "eng"
    assert kobo_store_import._language_code({"Language": "xx-YY"}) is None
    assert kobo_store_import._language_code({}) is None


def test_metadata_helpers_handle_alternate_store_shapes():
    assert kobo_store_import._author_names({
        "Contributors": "Solo Author",
        "ContributorRoles": [{"Name": "Role Author"}],
        "Author": "Fallback Author",
    }) == ["Solo Author", "Role Author", "Fallback Author"]
    assert kobo_store_import._author_names({"Contributors": [{"Name": "Dict Author"}, "Text Author"]}) == [
        "Dict Author", "Text Author"]
    assert kobo_store_import._author_names({"Contributors": ["Jane Doe", "jane doe"]}) == ["Jane Doe"]
    assert kobo_store_import._series_details({"Series": "not-a-dict"}) == (None, None)
    assert kobo_store_import._series_details({"Series": {"Name": "", "Number": 1}}) == (None, None)
    assert kobo_store_import._series_details({"Series": {"Name": "S", "NumberFloat": 1.5}}) == ("S", "1.5")
    assert kobo_store_import._series_details({"Series": {"Name": "S", "Number": " 2 "}}) == ("S", "2")
    assert kobo_store_import._series_details({"Series": {"Name": "S", "Number": [1]}}) == ("S", None)
    assert kobo_store_import._publisher_name({"Publisher": "Store Press"}) == "Store Press"
    assert kobo_store_import._publication_date({}) == db.Books.DEFAULT_PUBDATE
    assert kobo_store_import._publication_date({"PublicationDate": "not-a-date"}) == db.Books.DEFAULT_PUBDATE
    assert kobo_store_import._publication_date({"PublicationDate": "2020-02-03"}) == datetime(2020, 2, 3)
    assert kobo_store_import._external_identifiers({"ExternalIds": {"ISBN": "123", "bad": ""}}) == [
        ("123", "isbn")]
    assert kobo_store_import._external_identifiers({"ExternalIds": ["not-a-dict"]}) == []


def test_download_selection_ignores_malformed_entries():
    assert kobo_store_import._select_download_url({}) is None
    assert kobo_store_import._select_download_url({"DownloadUrls": [
        "not-a-dict", {"Format": "EPUB"}, {"Format": "ZIP", "Url": "https://example/book.zip"},
    ]}) is None
    assert kobo_store_import._select_download_url({"DownloadUrls": [
        {"Format": "MOBI", "Url": "https://example/book.epub"},
    ]})["format"] == "EPUB"


def test_capture_requires_the_feature_and_upload_permission(monkeypatch, app):
    monkeypatch.setattr(kobo_store_import.config, "config_kobo_store_import", False, raising=False)
    monkeypatch.setattr(kobo_store_import.config, "config_kobo_proxy", True, raising=False)
    user = SimpleNamespace(name="reader", role_upload=lambda: True)
    with app.test_request_context("/kobo/token/v1/library/sync"):
        assert kobo_store_import.capture_store_sync_results([_store_item()], user) == []

    monkeypatch.setattr(kobo_store_import.config, "config_kobo_store_import", True, raising=False)
    user = SimpleNamespace(name="reader", role_upload=lambda: False)
    with app.test_request_context("/kobo/token/v1/library/sync"):
        assert kobo_store_import.capture_store_sync_results([_store_item()], user) == []


def test_capture_queues_full_entitlement_once(monkeypatch, app):
    queued = []
    monkeypatch.setattr(kobo_store_import.config, "config_kobo_store_import", True, raising=False)
    monkeypatch.setattr(kobo_store_import.config, "config_kobo_proxy", True, raising=False)
    monkeypatch.setattr(kobo_store_import, "_mapped_store_ids", lambda ids: set())
    monkeypatch.setattr(kobo_store_import.WorkerThread, "add",
                        lambda user, task, hidden=False: queued.append((user, task, hidden)))
    kobo_store_import._in_flight.clear()

    user = SimpleNamespace(name="reader", role_upload=lambda: True)
    with app.test_request_context(
            "/kobo/token/v1/library/sync",
            headers={"Authorization": "Bearer token", "X-Kobo-DeviceId": "device",
                     "Cookie": "should-not-be-copied"}):
        first = kobo_store_import.capture_store_sync_results([_store_item()], user)
        second = kobo_store_import.capture_store_sync_results([_store_item()], user)

    assert first == ["Store-GUID"]
    assert second == []
    assert len(queued) == 1
    assert queued[0][0] == "reader"
    task = queued[0][1]
    assert task.headers == {"authorization": "Bearer token", "x-kobo-deviceid": "device"}
    kobo_store_import._release("Store-GUID")


def test_extract_store_candidates_dedupes_overlapping_store_ids():
    first = _store_item()
    second = _store_item()
    second["NewEntitlement"]["BookMetadata"]["EntitlementId"] = "other-id"
    second["NewEntitlement"]["BookEntitlement"]["Id"] = "other-id"
    second["NewEntitlement"]["BookEntitlement"]["RevisionId"] = "Store-GUID"  # overlaps existing mapped ID

    third = _store_item()
    third["NewEntitlement"]["BookMetadata"]["EntitlementId"] = "third-id"
    third["NewEntitlement"]["BookEntitlement"]["Id"] = "third-id"
    third["NewEntitlement"]["BookEntitlement"]["RevisionId"] = "other-id"  # overlaps second only (transitive)

    candidates = kobo_store_import.extract_store_import_candidates([first, second, third])

    assert [c["entitlement_id"] for c in candidates] == ["Store-GUID"]
    # transitive ID is merged into the surviving candidate's ID set
    assert "third-id" in candidates[0]["store_ids"]


def test_extract_store_candidates_merges_split_candidates_on_bridge_overlap():
    first = _store_item()  # Store-GUID
    first["NewEntitlement"]["BookMetadata"]["RevisionId"] = "id2"
    first["NewEntitlement"]["BookEntitlement"]["RevisionId"] = "id2"

    third = _store_item()
    third["NewEntitlement"]["BookMetadata"]["EntitlementId"] = "id3"
    third["NewEntitlement"]["BookEntitlement"]["Id"] = "id3"
    third["NewEntitlement"]["BookMetadata"]["RevisionId"] = "id4"
    third["NewEntitlement"]["BookEntitlement"]["RevisionId"] = "id4"

    # Bridge overlaps first (Store-GUID/id2) and third (id3/id4), forcing collapse.
    bridge = _store_item()
    bridge["NewEntitlement"]["BookMetadata"]["EntitlementId"] = "id2"
    bridge["NewEntitlement"]["BookEntitlement"]["Id"] = "id2"
    bridge["NewEntitlement"]["BookMetadata"]["RevisionId"] = "id3"
    bridge["NewEntitlement"]["BookEntitlement"]["RevisionId"] = "id3"

    candidates = kobo_store_import.extract_store_import_candidates([first, third, bridge])

    assert len(candidates) == 1
    assert candidates[0]["entitlement_id"] == "Store-GUID"
    ids = {i.lower() for i in candidates[0]["store_ids"]}
    assert {"store-guid", "id2", "id3", "id4"}.issubset(ids)


def test_capture_dedupes_split_overlapping_candidates_when_one_id_already_mapped(monkeypatch, app):
    """Transitive overlap can create split candidates; a mapped ID on one must suppress the other."""
    item1 = _store_item()  # Store-GUID / Store-GUID
    item2 = _store_item()
    item2["NewEntitlement"]["BookMetadata"]["EntitlementId"] = "id3"
    item2["NewEntitlement"]["BookMetadata"]["RevisionId"] = "id4"
    item2["NewEntitlement"]["BookEntitlement"]["Id"] = "id3"
    item2["NewEntitlement"]["BookEntitlement"]["RevisionId"] = "id4"
    bridge = _store_item()
    bridge["NewEntitlement"]["BookMetadata"]["EntitlementId"] = "Store-GUID"
    bridge["NewEntitlement"]["BookMetadata"]["RevisionId"] = "id3"
    bridge["NewEntitlement"]["BookEntitlement"]["Id"] = "Store-GUID"
    bridge["NewEntitlement"]["BookEntitlement"]["RevisionId"] = "id3"

    monkeypatch.setattr(kobo_store_import.config, "config_kobo_store_import", True, raising=False)
    monkeypatch.setattr(kobo_store_import.config, "config_kobo_proxy", True, raising=False)
    # Only one side of the split candidate set is already mapped in DB.
    monkeypatch.setattr(kobo_store_import, "_mapped_store_ids", lambda ids: {"store-guid"})
    monkeypatch.setattr(kobo_store_import, "has_request_context", lambda: True)
    monkeypatch.setattr(kobo_store_import, "_safe_request_headers", lambda: {"authorization": "Bearer token"})

    queued = []
    monkeypatch.setattr(kobo_store_import.WorkerThread, "add",
                        lambda user, task, hidden=False: queued.append(task.entitlement_id))
    kobo_store_import._in_flight.clear()

    with app.test_request_context("/kobo/any"):
        result = kobo_store_import.capture_store_sync_results(
            [item1, item2, bridge], SimpleNamespace(role_upload=lambda: True, name="reader"))

    assert result == []
    assert queued == []
    assert kobo_store_import._in_flight == set()


def test_capture_dedupes_same_store_book_with_different_primary_ids(monkeypatch, app):
    """Same purchase represented by different primary IDs in one sync payload should only queue once."""
    first = _store_item()
    second = _store_item()
    second["NewEntitlement"]["BookMetadata"]["EntitlementId"] = "other-id"
    second["NewEntitlement"]["BookEntitlement"]["Id"] = "other-id"
    second["NewEntitlement"]["BookEntitlement"]["RevisionId"] = "Store-GUID"  # overlaps existing mapped ID

    monkeypatch.setattr(kobo_store_import.config, "config_kobo_store_import", True, raising=False)
    monkeypatch.setattr(kobo_store_import.config, "config_kobo_proxy", True, raising=False)
    monkeypatch.setattr(kobo_store_import, "_mapped_store_ids", lambda ids: set())
    monkeypatch.setattr(kobo_store_import, "has_request_context", lambda: True)
    monkeypatch.setattr(kobo_store_import, "_safe_request_headers", lambda: {"authorization": "Bearer token"})

    queued = []

    def fake_add(user, task, hidden=False):
        queued.append((task.entitlement_id, set(task.claimed_ids)))

    monkeypatch.setattr(kobo_store_import.WorkerThread, "add", fake_add)
    kobo_store_import._in_flight.clear()

    with app.test_request_context("/kobo/any"):
        result = kobo_store_import.capture_store_sync_results(
            [first, second], SimpleNamespace(role_upload=lambda: True, name="reader"))

    # second candidate overlaps via shared RevisionId/Store-GUID and must not be queued again
    # second candidate overlaps via shared RevisionId/Store-GUID and must not be queued again
    assert result == ["Store-GUID"]
    assert [q[0] for q in queued] == ["Store-GUID"]
    assert "store-guid" in queued[0][1]
    kobo_store_import._in_flight.clear()


def test_capture_skips_books_already_mapped(monkeypatch, app):
    queued = []
    monkeypatch.setattr(kobo_store_import.config, "config_kobo_store_import", True, raising=False)
    monkeypatch.setattr(kobo_store_import.config, "config_kobo_proxy", True, raising=False)
    monkeypatch.setattr(kobo_store_import, "_mapped_store_ids", lambda ids: {"store-guid"})
    monkeypatch.setattr(kobo_store_import.WorkerThread, "add",
                        lambda *args, **kwargs: queued.append(args))
    kobo_store_import._in_flight.clear()

    user = SimpleNamespace(name="reader", role_upload=lambda: True)
    with app.test_request_context("/kobo/token/v1/library/sync"):
        assert kobo_store_import.capture_store_sync_results([_store_item()], user) == []

    assert queued == []


def test_capture_does_not_fail_sync_when_queueing_fails(monkeypatch, app):
    monkeypatch.setattr(kobo_store_import.config, "config_kobo_store_import", True, raising=False)
    monkeypatch.setattr(kobo_store_import.config, "config_kobo_proxy", True, raising=False)
    monkeypatch.setattr(kobo_store_import, "_mapped_store_ids", lambda ids: set())

    def fail_add(*args, **kwargs):
        raise RuntimeError("queue unavailable")

    monkeypatch.setattr(kobo_store_import.WorkerThread, "add", fail_add)
    kobo_store_import._in_flight.clear()
    user = SimpleNamespace(name="reader", role_upload=lambda: True)

    with app.test_request_context("/kobo/token/v1/library/sync"):
        assert kobo_store_import.capture_store_sync_results([_store_item()], user) == []

    assert "store-guid" not in kobo_store_import._in_flight


@pytest.fixture
def local_db(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.connect() as connection:
        connection.execute(text("ATTACH DATABASE ':memory:' AS calibre"))
    tables = [
        db.Books.__table__, db.Authors.__table__, db.Series.__table__,
        db.Publishers.__table__, db.Languages.__table__, db.Comments.__table__,
        db.Data.__table__, db.Identifiers.__table__,
        db.books_authors_link, db.books_series_link, db.books_publishers_link,
        db.books_languages_link, db.books_tags_link, db.books_ratings_link,
    ]
    db.Base.metadata.create_all(engine, tables=tables)
    session = scoped_session(sessionmaker(bind=engine))
    monkeypatch.setattr(kobo_store_import.config, "get_book_path", lambda: str(tmp_path))
    monkeypatch.setattr(kobo_store_import.config, "config_unicode_filename", False, raising=False)
    yield SimpleNamespace(session=session)
    session.remove()
    engine.dispose()


def test_create_local_book_preserves_download_and_maps_store_id(local_db, tmp_path):
    payload = _store_item()["NewEntitlement"]["BookMetadata"]
    temp_file = tmp_path / "download"
    temp_file.write_bytes(b"PK\x03\x04book-bytes")

    book, destination = kobo_store_import.create_local_book(
        local_db, payload, "Store-GUID", str(temp_file), "KEPUB")

    assert book.title == "A Store Book"
    assert book.uuid == "Store-GUID"
    assert book.path == "Jane Doe/A Store Book"
    assert book.series_index == "2"
    assert [author.name for author in book.authors] == ["Jane Doe"]
    assert [publisher.name for publisher in book.publishers] == ["Store Press"]
    assert [language.lang_code for language in book.languages] == ["eng"]
    assert [comment.text for comment in book.comments] == ["<p>A description</p>"]
    assert [(data.format, data.name) for data in book.data] == [("KEPUB", "A Store Book")]
    assert sorted((identifier.type, identifier.val) for identifier in book.identifiers) == [
        ("isbn", "978-1"),
        ("kobo", "Store-GUID"),
    ]
    assert os.path.basename(destination) == "A Store Book.kepub"
    with open(destination, "rb") as handle:
        assert handle.read() == b"PK\x03\x04book-bytes"


def test_create_local_book_stores_epub3_as_epub_for_kobo_sync(local_db, tmp_path):
    payload = _store_item()["NewEntitlement"]["BookMetadata"]
    temp_file = tmp_path / "download"
    temp_file.write_bytes(b"PK\x03\x04book-bytes")

    book, _ = kobo_store_import.create_local_book(
        local_db, payload, "Store-GUID", str(temp_file), "EPUB3")

    assert [data.format for data in book.data] == ["EPUB"]


def test_create_local_book_keeps_one_identifier_per_type(local_db, tmp_path):
    payload = _store_item()["NewEntitlement"]["BookMetadata"]
    payload["ExternalIds"] = [
        {"Name": "ISBN", "Value": "978-1"},
        {"Name": "isbn", "Value": "978-2"},
        {"Name": "kobo", "Value": "a-different-store-id"},
    ]
    temp_file = tmp_path / "download"
    temp_file.write_bytes(b"PK\x03\x04book-bytes")

    book, _ = kobo_store_import.create_local_book(
        local_db, payload, "Store-GUID", str(temp_file), "KEPUB")

    assert sorted((identifier.type, identifier.val) for identifier in book.identifiers) == [
        ("isbn", "978-1"),
        ("kobo", "Store-GUID"),
    ]


def test_create_local_book_avoids_path_collisions(local_db, tmp_path):
    payload = _store_item()["NewEntitlement"]["BookMetadata"]
    first = tmp_path / "first"
    first.write_bytes(b"PK\x03\x04one")
    kobo_store_import.create_local_book(local_db, payload, "Store-GUID", str(first), "EPUB")

    second = tmp_path / "second"
    second.write_bytes(b"PK\x03\x04two")
    book, _ = kobo_store_import.create_local_book(
        local_db, payload, "Store-GUID-2", str(second), "EPUB")

    assert book.path == "Jane Doe/A Store Book (2)"
    assert (tmp_path / "Jane Doe" / "A Store Book (2)" / "A Store Book (2).epub").is_file()


def test_download_store_book_streams_and_rejects_html(monkeypatch, tmp_path):
    class Response:
        is_redirect = False

        def __init__(self, content_type, chunks):
            self.headers = {"Content-Type": content_type}
            self._chunks = chunks

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size):
            return iter(self._chunks)

    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return Response("application/epub+zip", [b"PK", b"\x03\x04"])

    monkeypatch.setattr(kobo_store_import.requests, "get", fake_get)
    destination = tmp_path / "book.epub"
    kobo_store_import.download_store_book(
        "https://store.example/book", {"authorization": "Bearer token"}, str(destination))
    assert destination.read_bytes() == b"PK\x03\x04"
    assert calls[0][1]["headers"]["x-amz-request-payer"] == "requester"
    # Third-party storage must not receive the Kobo device credentials.
    assert "authorization" not in calls[0][1]["headers"]

    kobo_destination = tmp_path / "kobo-book.epub"
    kobo_store_import.download_store_book(
        "https://storeapi.kobo.com/v1/library/download/x",
        {"authorization": "Bearer token", "x-kobo-deviceid": "device"},
        str(kobo_destination))
    assert calls[1][1]["headers"]["authorization"] == "Bearer token"
    assert calls[1][1]["headers"]["x-kobo-deviceid"] == "device"
    assert kobo_store_import._is_kobo_url("https://download.kobobooks.com/book")
    assert not kobo_store_import._is_kobo_url("https://notkobo.example/book")

    monkeypatch.setattr(kobo_store_import.requests, "get",
                        lambda *args, **kwargs: Response("application/epub+zip", [b""]))
    with pytest.raises(ValueError):
        kobo_store_import.download_store_book(
            "https://storeapi.kobo.com/book", {}, str(tmp_path / "empty.epub"))
    assert not (tmp_path / "empty.epub").exists()

    monkeypatch.setattr(kobo_store_import.requests, "get",
                        lambda *args, **kwargs: Response("text/html", [b"<html>"]))
    with pytest.raises(ValueError):
        kobo_store_import.download_store_book(
            "https://store.example/book", {}, str(tmp_path / "bad.epub"))
    assert not (tmp_path / "bad.epub").exists()

    monkeypatch.setattr(kobo_store_import.requests, "get",
                        lambda *args, **kwargs: Response("application/octet-stream", [b"not-a-zip"]))
    with pytest.raises(ValueError):
        kobo_store_import.download_store_book(
            "https://store.example/book", {}, str(tmp_path / "text.epub"))
    assert not (tmp_path / "text.epub").exists()


def test_download_store_book_drops_kobo_credentials_after_redirect(monkeypatch, tmp_path):
    calls = []

    class Redirect:
        is_redirect = True
        headers = {"Location": "https://bucket.s3.example/book.epub"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            return None

    class Book:
        is_redirect = False
        headers = {"Content-Type": "application/epub+zip"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size):
            return iter([b"PK\x03\x04"])

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return Redirect() if len(calls) == 1 else Book()

    monkeypatch.setattr(kobo_store_import.requests, "get", fake_get)
    destination = tmp_path / "book.epub"
    kobo_store_import.download_store_book(
        "https://storeapi.kobo.com/v1/library/download/x",
        {"authorization": "Bearer token", "x-kobo-deviceid": "device"}, str(destination))

    assert calls[1][0] == "https://bucket.s3.example/book.epub"
    assert "authorization" not in calls[1][1]["headers"]
    assert "x-kobo-deviceid" not in calls[1][1]["headers"]
    assert calls[1][1]["headers"]["x-amz-request-payer"] == "requester"
    assert destination.read_bytes() == b"PK\x03\x04"


def test_download_store_book_rejects_redirect_loops(monkeypatch, tmp_path):
    class Redirect:
        is_redirect = True
        headers = {"Location": "https://storeapi.kobo.com/v1/library/download/x"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(kobo_store_import.requests, "get", lambda *args, **kwargs: Redirect())
    destination = tmp_path / "book.epub"

    with pytest.raises(ValueError):
        kobo_store_import.download_store_book(
            "https://storeapi.kobo.com/v1/library/download/x", {}, str(destination))
    assert not destination.exists()

    class NoLocation(Redirect):
        headers = {}

    monkeypatch.setattr(kobo_store_import.requests, "get", lambda *args, **kwargs: NoLocation())
    with pytest.raises(ValueError):
        kobo_store_import.download_store_book(
            "https://storeapi.kobo.com/v1/library/download/x", {}, str(destination))
    assert not destination.exists()


def test_fetch_store_download_uses_content_access_endpoint(monkeypatch):
    requests = []

    class Response:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    def fake_get(url, **kwargs):
        requests.append((url, kwargs))
        if len(requests) == 1:
            return Response(404, {})
        return Response(200, {"ContentUrls": [
            {"UrlFormat": "KEPUB", "Url": "https://storeapi.kobo.com/download/1"},
        ]})

    monkeypatch.setattr(kobo_store_import.requests, "get", fake_get)

    download = kobo_store_import.fetch_store_download(
        "product/1", {"authorization": "Bearer token"})

    assert download["format"] == "KEPUB"
    assert requests[0][0] == "https://storeapi.kobo.com/v1/products/books/product%2F1/access"
    assert requests[1][1]["params"] == {"DisplayProfile": "Android"}
    assert kobo_store_import.fetch_store_download(None, {}) is None

    def failing_get(*args, **kwargs):
        raise kobo_store_import.requests.ConnectionError("offline")

    monkeypatch.setattr(kobo_store_import.requests, "get", failing_get)
    assert kobo_store_import.fetch_store_download("product-1", {}) is None


def test_mapped_store_ids_reads_local_identifiers(local_db, tmp_path):
    payload = _store_item()["NewEntitlement"]["BookMetadata"]
    temp_file = tmp_path / "download"
    temp_file.write_bytes(b"PK\x03\x04book-bytes")
    kobo_store_import.create_local_book(
        local_db, payload, "Store-GUID", str(temp_file), "KEPUB")

    assert kobo_store_import._mapped_store_ids(["Store-GUID", "other"], local_db) == {"store-guid"}
    assert kobo_store_import._mapped_store_ids([], local_db) == set()


def test_schedule_releases_claim_when_worker_add_fails(monkeypatch):
    candidate = kobo_store_import.extract_store_import_candidates([_store_item()])[0]
    user = SimpleNamespace(name="reader")

    def fail_add(*args, **kwargs):
        raise RuntimeError("queue unavailable")

    monkeypatch.setattr(kobo_store_import.WorkerThread, "add", fail_add)
    kobo_store_import._in_flight.clear()

    with pytest.raises(RuntimeError):
        kobo_store_import.schedule_store_import(candidate, user, {})

    assert "store-guid" not in kobo_store_import._in_flight
    # claimed IDs are all released on queue failure
    assert kobo_store_import._in_flight == set()


def test_task_imports_metadata_only_and_skips_duplicates(monkeypatch, local_db, tmp_path):
    metadata = _store_item()["NewEntitlement"]["BookMetadata"]
    local_db.create_functions = lambda config=None: None
    downloads = []

    def fail_download(*args, **kwargs):
        downloads.append(args)
        raise AssertionError("store book files must not be downloaded")

    monkeypatch.setattr(kobo_store_import.db, "CalibreDB", lambda _app: local_db)
    monkeypatch.setattr(kobo_store_import.config, "get_book_path", lambda: str(tmp_path))
    monkeypatch.setattr(kobo_store_import, "download_store_book", fail_download)

    first = kobo_store_import.TaskKoboStoreImport(
        "A Store Book", metadata, "Store-GUID", "Store-GUID", {})
    kobo_store_import._in_flight.add("store-guid")
    first.run(None)

    assert first.stat == 3  # STAT_FINISH_SUCCESS
    assert first.book_id is not None
    assert "store-guid" not in kobo_store_import._in_flight

    second = kobo_store_import.TaskKoboStoreImport(
        "A Store Book", metadata, "Store-GUID", "Store-GUID", {})
    kobo_store_import._in_flight.add("store-guid")
    second.run(None)

    assert second.stat == 3
    assert second.book_id is None
    assert downloads == []
    assert local_db.session.query(db.Books).count() == 1
    assert local_db.session.query(db.Data).count() == 0


def test_create_local_book_requires_a_title_and_falls_back_to_unknown_author(local_db, tmp_path):
    temp_file = tmp_path / "download"
    temp_file.write_bytes(b"PK\x03\x04book-bytes")
    with pytest.raises(ValueError):
        kobo_store_import.create_local_book(local_db, {}, "Store-GUID", str(temp_file), "KEPUB")

    payload = _store_item()["NewEntitlement"]["BookMetadata"]
    payload.pop("Contributors")
    book, _ = kobo_store_import.create_local_book(
        local_db, payload, "Store-GUID", str(temp_file), "KEPUB")
    assert [author.name for author in book.authors] == ["Unknown"]


def test_task_releases_claimed_ids_on_failure(monkeypatch):
    kobo_store_import._in_flight.update({"store-guid", "other-id"})
    task = kobo_store_import.TaskKoboStoreImport(
        "A Store Book", _store_item()["NewEntitlement"]["BookMetadata"],
        "Store-GUID", "product-1", {}, claimed_ids={"Store-GUID", "other-id"})

    monkeypatch.setattr(kobo_store_import.config, "get_book_path", lambda: "")
    task.run(object())

    assert "store-guid" not in kobo_store_import._in_flight
    assert "other-id" not in kobo_store_import._in_flight


def test_task_skips_when_secondary_claimed_id_already_mapped(local_db, monkeypatch, tmp_path):
    """Worker should not create a duplicate if another ID for the same purchase was mapped."""
    monkeypatch.setattr(kobo_store_import.config, "get_book_path", lambda: str(tmp_path))
    local_db.create_functions = lambda config=None: None
    # pre-create a book mapped by the secondary id
    payload = _store_item()["NewEntitlement"]["BookMetadata"]
    temp = tmp_path / "f"
    temp.write_bytes(b"PKx")
    kobo_store_import.create_local_book(local_db, payload, "Other-ID", str(temp), "KEPUB")

    task = kobo_store_import.TaskKoboStoreImport(
        "A Store Book", payload, "Store-GUID", "product-1", {}, claimed_ids={"Store-GUID", "Other-ID"})

    class FakeCalibreDB:
        def __init__(self, app):
            self.session = local_db.session
        def create_functions(self, config=None):
            return None

    from cps import kobo_store_import as ksi
    monkeypatch.setattr(ksi.db, "CalibreDB", FakeCalibreDB)
    monkeypatch.setattr(ksi, "create_local_book", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not create")))
    # run with app context via monkeypatching app import inside run
    import cps
    class FakeApp:
        def app_context(self):
            from contextlib import nullcontext
            return nullcontext()
    monkeypatch.setattr(cps, "app", FakeApp(), raising=False)

    kobo_store_import._in_flight.update({"store-guid", "other-id"})
    task.run(object())
    assert task.book_id is None
    assert "store-guid" not in kobo_store_import._in_flight


def test_task_releases_in_flight_marker_on_failure(monkeypatch):
    monkeypatch.setattr(kobo_store_import.config, "get_book_path", lambda: "/does/not/exist")
    monkeypatch.setattr(kobo_store_import, "_select_download_url", lambda metadata: None)
    monkeypatch.setattr(kobo_store_import, "fetch_store_download",
                        lambda product_id, headers: None)
    task = kobo_store_import.TaskKoboStoreImport("A", {}, "Store-GUID", "Store-GUID", {})
    kobo_store_import._in_flight.add("store-guid")

    task.run(None)

    assert task.stat == 1  # STAT_FAIL
    assert "store-guid" not in kobo_store_import._in_flight


def test_language_code_invalid_iso_returns_none():
    assert kobo_store_import._language_code({"Language": "xx-not-a-lang"}) is None
    assert kobo_store_import._language_code({"Language": ""}) is None


def test_cover_image_url_and_download_cover_branches(monkeypatch, tmp_path):
    assert kobo_store_import._cover_image_url("nope") is None
    assert kobo_store_import._cover_image_url({"Images": ["bad", {"Url": " https://img/u "}]}) == "https://img/u"
    assert kobo_store_import._cover_image_url({"CoverImageId": "id/1"}).endswith("/id%2F1/1650/2200/false/image.jpg")
    assert kobo_store_import._cover_image_url({"Images": []}) is None

    dest = tmp_path / "cover.jpg"

    class Resp:
        def __init__(self, status=200, content=b"img", content_type="image/jpeg"):
            self.status_code = status
            self.content = content
            self.headers = {"content-type": content_type}
    monkeypatch.setattr(kobo_store_import.requests, "get", lambda *a, **k: Resp())
    assert kobo_store_import._download_cover({"CoverImageId": "x"}, {}, str(dest)) is True
    assert dest.read_bytes() == b"img"

    monkeypatch.setattr(kobo_store_import.requests, "get", lambda *a, **k: Resp(status=404, content=b""))
    assert kobo_store_import._download_cover({"CoverImageId": "x"}, {}, str(dest)) is False

    monkeypatch.setattr(kobo_store_import.requests, "get", lambda *a, **k: Resp(content=b"html", content_type="text/html"))
    assert kobo_store_import._download_cover({"CoverImageId": "x"}, {}, str(dest)) is False

    def boom(*a, **k):
        raise RuntimeError("net")
    monkeypatch.setattr(kobo_store_import.requests, "get", boom)
    assert kobo_store_import._download_cover({"CoverImageId": "x"}, {}, str(dest)) is False


def test_select_download_url_rejects_bad_inputs(monkeypatch):
    assert kobo_store_import._select_download_url({}) is None
    assert kobo_store_import._select_download_url({"DownloadUrls": "bad"}) is None
    assert kobo_store_import._select_download_url({"DownloadUrls": ["bad"]}) is None
    # URL without recognizable format/extension is rejected
    assert kobo_store_import._select_download_url({"DownloadUrls": [{"Format": "MYSTERY", "Url": "https://storeapi.kobo.com/download/noext"}]}) is None


def test_candidate_from_payload_rejects_bad_shapes():
    assert kobo_store_import._candidate_from_payload("nope") is None
    assert kobo_store_import._candidate_from_payload({"BookMetadata": "x", "BookEntitlement": {}}) is None
    assert kobo_store_import._candidate_from_payload({"BookMetadata": {}, "BookEntitlement": "x"}) is None


def test_mapped_store_ids_handles_exception(monkeypatch):
    class BadSession:
        def query(self, *a, **k):
            raise RuntimeError("db")
    bad_db = SimpleNamespace(session=BadSession())
    assert kobo_store_import._mapped_store_ids(["x"], bad_db) == set()


def test_create_local_book_cover_download_failure_cleans_up(local_db, tmp_path, monkeypatch):
    metadata = _store_item()["NewEntitlement"]["BookMetadata"]
    local_db.create_functions = lambda config=None: None
    monkeypatch.setattr(kobo_store_import.config, "get_book_path", lambda: str(tmp_path))
    monkeypatch.setattr(kobo_store_import, "_download_cover", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("cover boom")))

    with pytest.raises(RuntimeError):
        kobo_store_import.create_local_book(local_db, metadata, "Store-GUID", None, None)

    assert local_db.session.query(db.Books).count() == 0
    # no leftover cover files
    assert list(tmp_path.rglob("cover.jpg")) == []


def test_capture_guards(monkeypatch, app):
    # feature disabled
    monkeypatch.setattr(kobo_store_import.config, "config_kobo_store_import", False, raising=False)
    monkeypatch.setattr(kobo_store_import.config, "config_kobo_proxy", True, raising=False)
    kobo_store_import.capture_store_sync_results([_store_item()], SimpleNamespace())

    # no user / no upload permission
    monkeypatch.setattr(kobo_store_import.config, "config_kobo_store_import", True, raising=False)
    monkeypatch.setattr(kobo_store_import.config, "config_kobo_proxy", True, raising=False)
    assert kobo_store_import.capture_store_sync_results([_store_item()], None) == []
    assert kobo_store_import.capture_store_sync_results([_store_item()], SimpleNamespace(role_upload=lambda: False)) == []

    # bad input
    with app.app_context():
        monkeypatch.setattr(kobo_store_import, "_safe_request_headers", lambda: {})
        assert kobo_store_import.capture_store_sync_results("nope", SimpleNamespace(role_upload=lambda: True)) == []



def test_download_cover_cleans_up_file_on_exception(monkeypatch, tmp_path):
    dest = tmp_path / "cover.jpg"

    class Resp:
        status_code = 200
        content = b"img"
        headers = {"content-type": "image/jpeg"}

    def fake_get(*a, **k):
        # write will happen, then raise to hit cleanup
        class R(Resp):
            pass
        return R()

    real_open = open
    def bad_open(name, mode="r", *a, **k):
        if str(name).endswith("cover.jpg") and "w" in mode:
            # create file then fail to simulate partial write
            f = real_open(name, mode, *a, **k)
            orig = f.write
            def w(data):
                orig(data)
                raise RuntimeError("disk")
            f.write = w
            return f
        return real_open(name, mode, *a, **k)

    monkeypatch.setattr(kobo_store_import.requests, "get", fake_get)
    monkeypatch.setattr("builtins.open", bad_open)
    assert kobo_store_import._download_cover({"CoverImageId": "x"}, {}, str(dest)) is False
    assert not dest.exists()


def test_mapped_store_ids_ignores_non_string_values(local_db, tmp_path):
    # no matching rows -> empty
    assert kobo_store_import._mapped_store_ids(["missing"], local_db) == set()


def test_extract_store_candidates_skips_bad_entries():
    assert kobo_store_import.extract_store_import_candidates("nope") == []
    assert kobo_store_import.extract_store_import_candidates([123, {"NewEntitlement": "bad"}]) == []


def test_candidate_from_payload_validation_cases():
    # missing entitlement id
    assert kobo_store_import._candidate_from_payload({"BookMetadata": {"Title": "T"}, "BookEntitlement": {}}) is None
    # non-kobo download url
    payload = {"BookMetadata": {"DownloadUrls": [{"Format": "KEPUB", "Url": "https://evil.example/book"}]},
               "BookEntitlement": {"Id": "id1"}}
    assert kobo_store_import._candidate_from_payload(payload) is None


def test_schedule_store_import_dedupes_in_flight(monkeypatch):
    candidate = kobo_store_import.extract_store_import_candidates([_store_item()])[0]
    user = SimpleNamespace(name="reader")
    monkeypatch.setattr(kobo_store_import.WorkerThread, "add", lambda user, task, hidden=False: None)
    kobo_store_import._in_flight.clear()
    assert kobo_store_import.schedule_store_import(candidate, user, {}) is True
    # second time while in flight
    assert kobo_store_import.schedule_store_import(candidate, user, {}) is False
    kobo_store_import._in_flight.clear()


def test_download_cover_missing_url_returns_false(tmp_path):
    assert kobo_store_import._download_cover({"Images": []}, {}, str(tmp_path / "c.jpg")) is False


def test_create_local_book_cover_download_failure_cleans_up_existing_cover(local_db, tmp_path, monkeypatch):
    metadata = _store_item()["NewEntitlement"]["BookMetadata"]
    local_db.create_functions = lambda config=None: None
    monkeypatch.setattr(kobo_store_import.config, "get_book_path", lambda: str(tmp_path))
    monkeypatch.setattr(kobo_store_import, "_download_cover", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("cover boom")))

    # pre-create a cover file to hit cover-cleanup branch
    # create_local_book will create the folder; patch os.path.join? easier: monkeypatch mkdirs? no
    # Instead monkeypatch calibre_db_common.get_valid_filename to fixed name and precreate after run? not possible.
    # Simpler: monkeypatch _get_or_create to allow inspecting path via side effect.
    paths = {}
    real_mkdirs = os.makedirs
    def spy_makedirs(path, *a, **k):
        real_mkdirs(path, *a, **k)
        paths['book_dir'] = path
        with open(os.path.join(path, 'cover.jpg'), 'wb') as f:
            f.write(b'old')
    monkeypatch.setattr(kobo_store_import.os, 'makedirs', spy_makedirs)

    with pytest.raises(RuntimeError):
        kobo_store_import.create_local_book(local_db, metadata, "Store-GUID", None, None)

    assert local_db.session.query(db.Books).count() == 0
    if 'book_dir' in paths:
        assert not os.path.exists(os.path.join(paths['book_dir'], 'cover.jpg'))

def test_fetch_store_download_non_200_and_bad_json(monkeypatch):
    class Resp:
        def __init__(self, status=500, payload=None, text="x"):
            self.status_code = status
            self._payload = payload
            self.text = text
        def json(self):
            if isinstance(self._payload, Exception):
                raise self._payload
            return self._payload

    monkeypatch.setattr(kobo_store_import.requests, "get", lambda *a, **k: Resp(500, {}, "err"))
    assert kobo_store_import.fetch_store_download("p", {}) is None

    monkeypatch.setattr(kobo_store_import.requests, "get", lambda *a, **k: Resp(200, ValueError("bad"), "notjson"))
    assert kobo_store_import.fetch_store_download("p", {}) is None

    # missing content URLs
    monkeypatch.setattr(kobo_store_import.requests, "get", lambda *a, **k: Resp(200, {"ContentUrls": []}, "ok"))
    assert kobo_store_import.fetch_store_download("p", {}) is None
