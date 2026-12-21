#!/usr/bin/env python
# -*- coding: utf-8 -*-

#  This file is part of the Calibre-Web (https://github.com/janeczku/calibre-web)
#    Copyright (C) 2018-2019 shavitmichael, OzzieIsaacs
#
#  This program is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with this program. If not, see <http://www.gnu.org/licenses/>.

import base64
from contextlib import contextmanager
from copy import deepcopy
import hashlib
from datetime import datetime, timedelta, timezone
import os
import posixpath
import shutil
import tempfile
from types import SimpleNamespace
import uuid
import zipfile
from time import gmtime, strftime
import json
import time
from urllib.parse import unquote
import requests

from flask import (
    Blueprint,
    request,
    make_response,
    jsonify,
    current_app,
    url_for,
    redirect,
    render_template,
    abort,
    Response
)
from flask_wtf.csrf import generate_csrf
from .cw_login import current_user
from werkzeug.datastructures import Headers
from sqlalchemy import func
from sqlalchemy.sql.expression import and_, or_
from sqlalchemy.exc import IntegrityError, OperationalError, StatementError
from sqlalchemy.orm.exc import StaleDataError

from . import config, logger, kobo_auth, db, calibre_db, helper, shelf as shelf_lib, ub, csrf, kobo_sync_status, \
    kobo_store_import
from . import isoLanguages, limiter
from .epub import get_epub_layout
from . import epub_chapters
from .constants import COVER_THUMBNAIL_SMALL, COVER_THUMBNAIL_MEDIUM, COVER_THUMBNAIL_LARGE, BASE_DIR
from .helper import get_download_link
from .services import SyncToken as SyncToken
from .web import download_required
from .kobo_auth import requires_kobo_auth, get_auth_token

KOBO_FORMATS = {"KEPUB": ["KEPUB"], "EPUB": ["EPUB3", "EPUB"]}
KOBO_STOREAPI_URL = "https://storeapi.kobo.com"
# Identifier type used to link a local Calibre book to the same book in the
# Kobo store. The column collation is NOCASE, so "kobo" and "KOBO" are equal.
KOBO_IDENTIFIER_TYPE = "kobo"
_STORE_BOOK_WRAPPER_KEYS = (
    "NewEntitlement",
    "ChangedEntitlement",
    "DeletedEntitlement",
    "ChangedProductMetadata",
)
SYNC_TOKEN_HEADER = SyncToken.SyncToken.SYNC_TOKEN_HEADER  # nosec


def pending_redownload_device_key():
    """Identity for the pending Preview-to-Full exchange on one Kobo device."""
    device_id = request.headers.get("X-Kobo-DeviceId", "") or ""
    auth_token = get_auth_token() or ""
    # This is an internal database key, not response content. Join the opaque
    # values directly so request data is never used as a formatted string.
    return ":".join((auth_token, device_id))


def reset_foreign_sync_token(sync_token):
    """Give a token from another sync session exactly one full resync.

    The device may have been syncing with Kobo's store, or with another
    Calibre-Web installation, immediately before being pointed here. Its
    timestamps therefore say nothing about this library. A per-user sync id
    stored in both the database and the token identifies tokens issued by this
    installation; anything else is reset once and stamped with the current id.
    Continuation requests carry the new id and sync normally.
    """
    expected = getattr(current_user, "kobo_sync_id", "") or ""
    token_id = getattr(sync_token, "kobo_sync_id", "") or ""
    if token_id == expected:
        return False

    log.info("Kobo sync token belongs to another sync session; resetting cursors once")
    sync_token.books_last_created = datetime.min
    sync_token.books_last_modified = datetime.min
    sync_token.books_last_id = -1
    sync_token.archive_last_modified = datetime.min
    sync_token.reading_state_last_modified = datetime.min
    sync_token.tags_last_modified = datetime.min
    sync_token.kobo_sync_id = expected
    return True


def _wants_continuation():
    """Nickel sets this header on every replayed full-sync request."""
    return (request.headers.get("X-Kobo-sync", "") or "").lower() == "continue"


def _continuation_for_current_sync(token):
    """Only reuse a saved cursor if it was issued by this installation."""
    if not token:
        return ""
    try:
        parsed = SyncToken.SyncToken.from_headers({SYNC_TOKEN_HEADER: token})
    except Exception:
        return ""
    expected = getattr(current_user, "kobo_sync_id", "") or ""
    if (getattr(parsed, "kobo_sync_id", "") or "") != expected:
        return ""
    return token


KOBO_IMAGEHOST_URL = "https://cdn.kobo.com/book-images"

SYNC_ITEM_LIMIT = 100
# Nickel only auto-downloads the first five NewEntitlement entries in a sync
# response, but it preflights the size of every offered book. Offering a whole
# library at once makes it report "Your eReader is Full" before it downloads
# anything, so send new books in small batches and continue the sync afterwards.
NEW_ENTITLEMENT_LIMIT = 5

kobo = Blueprint("kobo", __name__, url_prefix="/kobo/<auth_token>")
kobo_auth.disable_failed_auth_redirect_for_blueprint(kobo)
kobo_auth.register_url_value_preprocessor(kobo)

log = logger.create()


class ChapterDatabaseError(Exception):
    """The chapter files changed but the database update failed."""


@contextmanager
def _restorable_files(paths):
    """Restore ``paths`` from copies if the caller raises before success."""
    created = []
    restorable = []
    try:
        for path in paths:
            directory = os.path.dirname(os.path.abspath(path)) or '.'
            handle, backup_path = tempfile.mkstemp(
                prefix='.kobo-chapter-backup-',
                suffix=os.path.splitext(path)[1],
                dir=directory)
            os.close(handle)
            created.append(backup_path)
            shutil.copy2(path, backup_path)
            restorable.append((path, backup_path))
        yield
    except Exception:
        for path, backup_path in restorable:
            try:
                if os.path.exists(backup_path):
                    os.replace(backup_path, path)
            except OSError as exc:
                log.error("Kobo chapter restore failed for %s: %s", path, exc)
        raise
    finally:
        for backup_path in created:
            try:
                os.unlink(backup_path)
            except OSError:
                pass


def get_store_url_for_current_request():
    # Programmatically modify the current url to point to the official Kobo store
    __, __, request_path_with_auth_token = request.full_path.rpartition("/kobo/")
    __, __, request_path = request_path_with_auth_token.rstrip("?").partition(
        "/"
    )
    return KOBO_STOREAPI_URL + "/" + request_path


CONNECTION_SPECIFIC_HEADERS = [
    "connection",
    "content-encoding",
    "content-length",
    "transfer-encoding",
]


def _build_kobo_proxy_response(content, status_code, headers):
    """Build a response for content proxied from the Kobo store."""
    response = current_app.response_class(content, status=status_code)
    response.headers["Content-Type"] = "application/json; charset=utf-8"
    for key, value in headers.items():
        if key.lower() not in CONNECTION_SPECIFIC_HEADERS:
            response.headers[key] = value
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def get_kobo_activated():
    return config.config_kobo_sync


def make_request_to_kobo_store(sync_token=None):
    outgoing_headers = Headers(request.headers)
    outgoing_headers.remove("Host")
    if sync_token:
        sync_token.set_kobo_store_header(outgoing_headers)

    store_response = requests.request(
        method=request.method,
        url=get_store_url_for_current_request(),
        headers=outgoing_headers,
        data=request.get_data(),
        allow_redirects=False,
        timeout=(2, 10)
    )
    log.debug("Content: " + str(store_response.content))
    log.debug("StatusCode: " + str(store_response.status_code))
    return store_response


def redirect_or_proxy_request(auth=False):
    if config.config_kobo_proxy:
        try:
            if request.method == "GET":
                alfa = redirect(get_store_url_for_current_request(), 307)
                return alfa
            else:
                # The Kobo device turns other request types into GET requests on redirects,
                # so we instead proxy to the Kobo store ourselves.
                store_response = make_request_to_kobo_store()
                return _build_kobo_proxy_response(
                    store_response.content, store_response.status_code, store_response.headers)
        except Exception as e:
            log.error("Failed to receive or parse response from Kobo's endpoint: {}".format(e))
            if auth:
                return make_calibre_web_auth_response()
    return make_response(jsonify({}))


def convert_to_kobo_timestamp_string(timestamp):
    try:
        return timestamp.strftime("%Y-%m-%dT%H:%M:%SZ")
    except AttributeError as exc:
        log.debug("Timestamp not valid: {}".format(exc))
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _full_sync_in_progress(sync_token):
    """A capped initial/reset sync advances by book id, not timestamp."""
    return (getattr(sync_token, "books_last_created", None) == datetime.min
            and getattr(sync_token, "books_last_id", -1) >= 0)


def _max_created_through(books_last_id, only_kobo_shelves):
    """Created cursor covering every book emitted by a capped full sync."""
    if books_last_id < 0:
        return datetime.min
    query = (calibre_db.session.query(func.max(db.Books.timestamp))
             .join(db.Data)
             .filter(db.Data.format.in_(KOBO_FORMATS))
             .filter(calibre_db.common_filters(allow_show_archived=True))
             .filter(db.Books.id <= books_last_id))
    if only_kobo_shelves:
        query = (query.join(ub.BookShelf, db.Books.id == ub.BookShelf.book_id)
                 .join(ub.Shelf)
                 .filter(ub.Shelf.user_id == current_user.id)
                 .filter(ub.Shelf.kobo_sync))
    return _naive_utc(query.scalar()) or datetime.min


def book_change_filter(sync_token, change_timestamp):
    """Select changes newer than the device token, using the book id for ties."""
    if _full_sync_in_progress(sync_token):
        return db.Books.id > sync_token.books_last_id
    if sync_token.books_last_id > -1:
        return or_(
            change_timestamp > sync_token.books_last_modified,
            and_(change_timestamp == sync_token.books_last_modified,
                 db.Books.id > sync_token.books_last_id),
        )
    return change_timestamp > sync_token.books_last_modified


def _changed_entry_timestamp(row):
    """Recreate the SQL change timestamp used to order sync rows."""
    book = row.Books
    book_timestamp = getattr(book, "last_modified", None) or getattr(book, "timestamp", None)
    candidates = (
        book_timestamp,
        getattr(row, "last_modified", None),
        getattr(row, "date_added", None),
    )
    values = [_naive_utc(value) for value in candidates if value is not None]
    return max(values) if values else None


def _dedupe_changed_books(books, order_by_id=False):
    """Return one row per book, using that book's latest change row.

    Shelf-mode queries can return several rows for a book with different
    ``date_added`` values. Keeping the first row would leave a newer timestamp
    behind the cursor and offer the same book again on the next sync.
    """
    latest = {}
    for row in books:
        timestamp = _changed_entry_timestamp(row) or datetime.min
        book_id = row.Books.id
        previous = latest.get(book_id)
        if previous is None or timestamp > previous[0]:
            latest[book_id] = (timestamp, row)
    if order_by_id:
        return [row for _, row in sorted(
            latest.values(), key=lambda item: item[1].Books.id)]
    return [row for _, row in sorted(
        latest.values(), key=lambda item: (item[0], item[1].Books.id))]


@kobo.route("/v1/library/sync")
@requires_kobo_auth
def HandleSyncRequest():
    if not current_user.role_download():
        log.info("Users need download permissions for syncing library to Kobo reader")
        return abort(403)
    request_token = request.headers.get(SYNC_TOKEN_HEADER, "")
    sync_token = SyncToken.SyncToken.from_headers(request.headers)
    device_key = pending_redownload_device_key()
    # Nickel keeps replaying the token that started a continue sequence. A saved
    # response token proves this continuation was issued by this installation,
    # even when the replayed token itself came from another sync session.
    continued = _continuation_for_current_sync(
        kobo_sync_status.continuation_token(device_key, request_token))
    if not continued and _wants_continuation():
        # Nickel may normalize the replayed token. On a continue request the
        # newest cursor saved for this device is authoritative.
        candidate = kobo_sync_status.latest_continuation_token(device_key)
        continued = _continuation_for_current_sync(candidate)
        if candidate and not continued:
            kobo_sync_status.clear_continuation_tokens(device_key)
    if continued:
        sync_token = SyncToken.SyncToken.from_headers(
            {SYNC_TOKEN_HEADER: continued})
    elif reset_foreign_sync_token(sync_token):
        # The old cursor belongs to another sync session, so any page saved
        # for this device must not be reused.
        kobo_sync_status.clear_continuation_tokens(device_key)
    log.info("Kobo library sync request received")
    log.debug("SyncToken: {}".format(sync_token))
    log.debug("Download link format {}".format(get_download_url_for_book('[bookid]', '[bookformat]')))
    if not current_app.wsgi_app.is_proxied:
        log.debug('Kobo: Received unproxied request, changed request port to external server port')

    new_books_last_modified = sync_token.books_last_modified  # needed for sync selected shelfs only
    new_books_last_created = sync_token.books_last_created  # needed to distinguish between new and changed entitlement
    new_reading_state_last_modified = sync_token.reading_state_last_modified

    new_archived_last_modified = datetime.min
    sync_results = []

    # We reload the book database so that the user gets a fresh view of the library
    # in case of external changes (e.g: adding a book through Calibre).
    calibre_db.reconnect_db(config, ub.app_DB_path)
    pending_device = device_key
    pending_ids = kobo_sync_status.pending_redownload_ids(pending_device)

    only_kobo_shelves = current_user.kobo_only_shelves_sync

    # Archive/unarchive changes have their own timestamp. Include it in the
    # book change cursor so a removal is selected even when only the archive
    # row changed since the device's last sync. Older Calibre libraries can
    # have a missing last_modified, so fall back to the book's timestamp.
    book_last_modified = func.coalesce(db.Books.last_modified, db.Books.timestamp)
    archive_change_timestamp = func.coalesce(ub.ArchivedBook.last_modified, book_last_modified)

    full_sync = _full_sync_in_progress(sync_token)
    if only_kobo_shelves:
        book_change_timestamp = func.max(book_last_modified, archive_change_timestamp,
                                         ub.BookShelf.date_added)
        changed_entries = calibre_db.session.query(db.Books,
                                                   ub.ArchivedBook.last_modified,
                                                   ub.BookShelf.date_added,
                                                   ub.ArchivedBook.is_archived)
        changed_entries = (changed_entries
                           .join(db.Data).outerjoin(ub.ArchivedBook, and_(db.Books.id == ub.ArchivedBook.book_id,
                                                                          ub.ArchivedBook.user_id == current_user.id))
                           .filter(book_change_filter(sync_token, book_change_timestamp))
                           .filter(db.Data.format.in_(KOBO_FORMATS))
                           .filter(calibre_db.common_filters(allow_show_archived=True))
                           .join(ub.BookShelf, db.Books.id == ub.BookShelf.book_id)
                           .join(ub.Shelf)
                           .filter(ub.Shelf.user_id == current_user.id)
                           .filter(ub.Shelf.kobo_sync))
        order_args = ((db.Books.id,) if full_sync else
                      (book_change_timestamp, db.Books.id, ub.ArchivedBook.last_modified))
        changed_entries = changed_entries.order_by(*order_args).distinct()
    else:
        book_change_timestamp = func.max(book_last_modified, archive_change_timestamp)
        changed_entries = calibre_db.session.query(db.Books,
                                                   ub.ArchivedBook.last_modified,
                                                   ub.ArchivedBook.is_archived)
        changed_entries = (changed_entries
                           .join(db.Data).outerjoin(ub.ArchivedBook, and_(db.Books.id == ub.ArchivedBook.book_id,
                                                                          ub.ArchivedBook.user_id == current_user.id))
                           .filter(book_change_filter(sync_token, book_change_timestamp))
                           .filter(calibre_db.common_filters(allow_show_archived=True))
                           .filter(db.Data.format.in_(KOBO_FORMATS)))
        order_args = ((db.Books.id,) if full_sync else
                      (book_change_timestamp, db.Books.id))
        changed_entries = changed_entries.order_by(*order_args)

    reading_states_in_new_entitlements = []
    paged_rows = changed_entries.limit(SYNC_ITEM_LIMIT).all()
    books = _dedupe_changed_books(paged_rows, order_by_id=full_sync)

    # A rewritten book is offered as Preview first so Nickel drops the old
    # download. The next request must send it as New so Nickel fetches the
    # replacement file; include those books even though their timestamp is no
    # longer newer than the sync cursor.
    if pending_ids:
        known_ids = {row.Books.id for row in books}
        for pending_book in calibre_db.session.query(db.Books)\
                .filter(db.Books.id.in_(pending_ids)).all():
            if pending_book.id not in known_ids:
                books.append(SimpleNamespace(
                    Books=pending_book,
                    is_archived=False,
                    last_modified=None,
                    date_added=pending_book.timestamp,
                    pending_addition=True,
                ))

    # Prepare all entries before emitting any of them. A capped batch must not
    # advance the sync cursor past books that were deferred to the next page.
    prepared = []
    for book in books:
        formats = [data.format for data in book.Books.data]
        if 'KEPUB' not in formats and config.config_kepubifypath and 'EPUB' in formats:
            helper.convert_book_format(book.Books.id, config.get_book_path(), 'EPUB', 'KEPUB', current_user.name)

        kobo_reading_state = get_or_create_reading_state(book.Books.id)
        metadata = get_metadata(book.Books)
        entitlement = {
            "BookEntitlement": create_book_entitlement(book.Books, archived=(book.is_archived==True)),
            "BookMetadata": metadata,
        }

        ts_created = _naive_utc(book.Books.timestamp)
        date_added = _naive_utc(getattr(book, "date_added", None))
        if ts_created is None:
            ts_created = date_added or datetime.min
        elif date_added is not None:
            ts_created = max(ts_created, date_added)

        binary_change_time = get_book_binary_change_time(book.Books)
        binary_missing = binary_change_time is None
        binary_changed = False if binary_missing else book_binary_changed_with_edit(
            book.Books, binary_change_time=binary_change_time)
        # The creation cursor belongs to this device's sync token, so it is the
        # authority for whether the book is new *here*. A user-wide delivered
        # ledger would suppress NewEntitlement on a second/reset device.
        is_new = ts_created > sync_token.books_last_created
        archive_timestamp = getattr(book, "last_modified", None)
        archive_changed = bool(
            archive_timestamp and _naive_utc(archive_timestamp) > sync_token.books_last_modified
        )
        binary_changed_since_sync = False if binary_missing else book_binary_changed_since(
            book.Books, sync_token.books_last_modified,
            binary_change_time=binary_change_time)
        pending = book.Books.id in pending_ids
        if binary_missing and pending:
            # The device was mid Preview->Full exchange but the file is gone.
            # Clear the pending state and avoid forcing a download of nothing.
            kobo_sync_status.consume_pending_redownload(book.Books.id, pending_device)
            pending = False
        force_new = (not binary_missing) and pending and not binary_changed_since_sync
        if binary_missing:
            # Broken DB/file state: never ask the device to download a missing file.
            # Emit metadata only so the sync cursor advances instead of looping.
            is_new = False
            force_new = False
            binary_changed = False
        metadata_only = not is_new and not archive_changed and not binary_changed
        reading_state_changed = kobo_reading_state.last_modified > sync_token.reading_state_last_modified
        if binary_missing:
            log.error(
                "Kobo sync: missing book file for id %s (%s); skipping re-download cycle",
                book.Books.id, getattr(book.Books, "title", ""))

        prepared.append({
            "book": book,
            "entitlement": entitlement,
            "metadata": metadata,
            "ts_created": ts_created,
            "binary_changed": binary_changed,
            "is_new": is_new,
            "pending": pending,
            "force_new": force_new,
            "metadata_only": metadata_only,
            "reading_state_changed": reading_state_changed,
            "kobo_reading_state": kobo_reading_state,
        })

    log.debug("Books to Sync: {}".format(len(prepared)))
    cont_sync = False
    defer_new_entitlements = False
    new_entitlements = 0
    emitted_books = []
    for item in prepared:
        book = item["book"]
        is_new_offer = item["force_new"] or item["is_new"]
        if is_new_offer and new_entitlements >= NEW_ENTITLEMENT_LIMIT:
            # Defer this book and everything after it. The device asks for the
            # rest with X-Kobo-sync: continue.
            cont_sync = True
            defer_new_entitlements = True
            break

        metadata = item["metadata"]
        entitlement = item["entitlement"]
        if item["metadata_only"] and not item["pending"]:
            # ChangedEntitlement invalidates the downloaded file on the device
            # without updating its metadata. A metadata-only edit must use
            # ChangedProductMetadata instead, so the book stays downloaded.
            sync_results.append({
                "ChangedProductMetadata": {"BookMetadata": _metadata_for_changed_product(metadata)}
            })
            log.debug("Kobo: metadata-only update for book id %s", book.Books.id)
        else:
            if item["reading_state_changed"]:
                entitlement["ReadingState"] = get_kobo_reading_state_response(
                    book.Books, item["kobo_reading_state"])
                new_reading_state_last_modified = max(
                    new_reading_state_last_modified, item["kobo_reading_state"].last_modified)
                reading_states_in_new_entitlements.append(book.Books.id)

            if item["force_new"]:
                # Second half of the Preview-to-Full exchange. Accessibility
                # changed on the device, so Nickel downloads the new file.
                sync_results.append({"NewEntitlement": entitlement})
                kobo_sync_status.consume_pending_redownload(
                    book.Books.id, pending_device)
                log.debug("Kobo: completing pending re-download for book id %s", book.Books.id)
            elif item["is_new"]:
                sync_results.append({"NewEntitlement": entitlement})
            elif item["binary_changed"] and not book.is_archived:
                # ChangedEntitlement drops the old download; the Full message
                # must wait for the next sync request to trigger re-download.
                sync_results.append(_preview_update_entitlement(entitlement))
                kobo_sync_status.mark_pending_redownload(
                    book.Books.id, pending_device)
                cont_sync = True
                log.debug("Kobo: queued Preview re-download for book id %s", book.Books.id)
            else:
                sync_results.append({"ChangedEntitlement": entitlement})

        # Reading state for a metadata-only update is emitted separately below;
        # a ChangedProductMetadata command must not carry it.

        if is_new_offer:
            new_entitlements += 1
        emitted_books.append(book)

        effective_last_modified = _changed_entry_timestamp(book)
        if effective_last_modified:
            new_books_last_modified = max(
                effective_last_modified, new_books_last_modified
            )

        new_books_last_created = max(item["ts_created"], new_books_last_created)
        kobo_sync_status.add_synced_books(book.Books.id)

    # The cursor must come from the last changed-page book actually emitted:
    # not from a deferred row later in the page, and not from a pending
    # re-download appended after the page was read.
    paged_books = [book for book in emitted_books
                   if not getattr(book, "pending_addition", False)]
    books_last_id = (paged_books[-1].Books.id if paged_books
                     else sync_token.books_last_id)

    for archived in emitted_books:
        archived_timestamp = _naive_utc(getattr(archived, "last_modified", None))
        if archived.is_archived and archived_timestamp:
            new_archived_last_modified = max(
                new_archived_last_modified, archived_timestamp
            )

    # Count the deduplicated page, not raw shelf/data join rows: 1,720 rows
    # for 50 books must not keep the sync in continue mode forever.
    book_count = len(books)
    # A full raw page may still hide later books behind shelf/data duplicates.
    cont_sync |= len(paged_rows) >= SYNC_ITEM_LIMIT
    log.debug("Remaining books to Sync: {}".format(book_count))
    # generate reading state data
    changed_reading_states = ub.session.query(ub.KoboReadingState)

    if only_kobo_shelves:
        changed_reading_states = changed_reading_states.join(ub.BookShelf,
                                                             ub.KoboReadingState.book_id == ub.BookShelf.book_id)\
            .join(ub.Shelf)\
            .filter(current_user.id == ub.Shelf.user_id)\
            .filter(ub.Shelf.kobo_sync,
                    or_(
                        ub.KoboReadingState.last_modified > sync_token.reading_state_last_modified,
                        func.datetime(ub.BookShelf.date_added) > sync_token.books_last_modified
                    )).distinct()
    else:
        changed_reading_states = changed_reading_states.filter(
            ub.KoboReadingState.last_modified > sync_token.reading_state_last_modified)

    changed_reading_states = changed_reading_states.filter(
        and_(ub.KoboReadingState.user_id == current_user.id,
             ub.KoboReadingState.book_id.notin_(reading_states_in_new_entitlements)))\
        .order_by(ub.KoboReadingState.last_modified)
    cont_sync |= bool(changed_reading_states.count() > SYNC_ITEM_LIMIT)
    for kobo_reading_state in changed_reading_states.limit(SYNC_ITEM_LIMIT).all():
        book = calibre_db.session.query(db.Books).filter(db.Books.id == kobo_reading_state.book_id).one_or_none()
        if book:
            sync_results.append({
                "ChangedReadingState": {
                    "ReadingState": get_kobo_reading_state_response(book, kobo_reading_state)
                }
            })
            new_reading_state_last_modified = max(new_reading_state_last_modified, kobo_reading_state.last_modified)

    sync_shelves(sync_token, sync_results, only_kobo_shelves)

    # update last created timestamp to distinguish between new and changed entitlements
    if not cont_sync:
        if full_sync:
            new_books_last_created = max(
                new_books_last_created,
                _max_created_through(books_last_id, only_kobo_shelves))
        sync_token.books_last_created = new_books_last_created
    sync_token.books_last_modified = new_books_last_modified
    sync_token.books_last_id = books_last_id
    sync_token.archive_last_modified = new_archived_last_modified
    # A deferred new book may carry an older reading-state timestamp than a
    # book emitted earlier in this page. Advancing this cursor here would lose
    # that update permanently; leave it for the continuation request.
    if not defer_new_entitlements:
        sync_token.reading_state_last_modified = new_reading_state_last_modified

    response = generate_sync_response(sync_token, sync_results, cont_sync)
    headers = getattr(response, "headers", {})
    kobo_sync_status.save_continuation_token(
        device_key, request_token, headers.get(SYNC_TOKEN_HEADER, ""))
    return response


def _normalize_kobo_id(value):
    """Normalize a Kobo ID for case-insensitive comparison."""
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    return value or None


def _apply_kobo_sync_filters(query):
    """Apply the format, visibility and shelf filters used for local sync."""
    query = (query.join(db.Data)
             .filter(db.Data.format.in_(KOBO_FORMATS))
             .filter(calibre_db.common_filters(allow_show_archived=True)))
    if getattr(current_user, "kobo_only_shelves_sync", False):
        query = (query.join(ub.BookShelf, db.Books.id == ub.BookShelf.book_id)
                      .join(ub.Shelf)
                      .filter(ub.Shelf.user_id == current_user.id)
                      .filter(ub.Shelf.kobo_sync))
    return query


def _kobo_sync_eligible_book_ids():
    """Local book IDs that can actually be offered to the current Kobo user.

    This mirrors the format, visibility and shelf filters used for local sync
    results. A store item must only be suppressed when the mapped local book
    can reach the device; otherwise the user would lose access to it entirely.
    """
    query = _apply_kobo_sync_filters(calibre_db.session.query(db.Books.id))
    return {row[0] for row in query.all()}


def _local_kobo_identifier_values():
    """Kobo IDs mapped to local books that this Kobo user can sync.

    A local book is linked to its Kobo store counterpart by adding an
    identifier of type ``kobo`` whose value is one of the IDs the store uses
    for that book. Only identifiers on locally syncable books count, so a
    store copy is never suppressed without a local replacement.
    """
    try:
        query = (calibre_db.session.query(db.Identifiers.val)
                 .join(db.Books, db.Identifiers.book == db.Books.id))
        query = _apply_kobo_sync_filters(query)
        rows = (query.filter(func.lower(db.Identifiers.type) == KOBO_IDENTIFIER_TYPE)
                .all())
    except Exception as exc:
        log.error_or_exception("Failed to read syncable local Kobo identifiers: {}".format(exc))
        return set()

    values = set()
    for row in rows:
        value = _normalize_kobo_id(row[0])
        if value:
            values.add(value)
    return values


def _mapped_local_books_by_store_id():
    """Local books mapped to Kobo store IDs, keyed by normalized store ID.

    Only books visible/syncable for the current user are included. Unlike
    ``_local_kobo_identifier_values`` this does not require a local KOBO file,
    so metadata-only mapped records can still customize the store entitlement.
    """
    try:
        query = (calibre_db.session.query(db.Identifiers.val, db.Books)
                 .join(db.Books, db.Identifiers.book == db.Books.id))
        common_filters = getattr(calibre_db, "common_filters", None)
        if callable(common_filters):
            query = query.filter(common_filters(allow_show_archived=True))
        query = query.filter(func.lower(db.Identifiers.type) == KOBO_IDENTIFIER_TYPE)
        if getattr(current_user, "kobo_only_shelves_sync", False):
            query = (query.join(ub.BookShelf, db.Books.id == ub.BookShelf.book_id)
                          .join(ub.Shelf)
                          .filter(ub.Shelf.user_id == current_user.id)
                          .filter(ub.Shelf.kobo_sync))
        rows = query.all()
    except Exception as exc:
        log.error_or_exception("Failed to read mapped local Kobo books: {}".format(exc))
        return {}

    mapped = {}
    for row in rows:
        # SQLAlchemy Row is tuple-like but not a tuple subclass. Index first and
        # only fall back to the whole object for tests/mocks returning scalars.
        try:
            store_id = row[0]
            book = row[1] if len(row) > 1 else None
        except (TypeError, KeyError, IndexError):
            store_id, book = row, None
        key = _normalize_kobo_id(store_id)
        if key and book is not None:
            mapped.setdefault(key, []).append(book)
    # Backward-compatible single-book shape for callers/tests expecting one book.
    return {k: (v[0] if len(v) == 1 else v) for k, v in mapped.items()}



def _add_store_id(ids, value):
    value = _normalize_kobo_id(value)
    if value:
        ids.add(value)


def _add_store_entitlement_ids(ids, entitlement):
    if not isinstance(entitlement, dict):
        return
    for key in ("Id", "RevisionId", "CrossRevisionId"):
        _add_store_id(ids, entitlement.get(key))


def _add_store_metadata_ids(ids, metadata):
    if not isinstance(metadata, dict):
        return
    for key in ("EntitlementId", "RevisionId", "CrossRevisionId", "WorkId"):
        _add_store_id(ids, metadata.get(key))

    external_ids = metadata.get("ExternalIds")
    if isinstance(external_ids, list):
        for external in external_ids:
            if isinstance(external, dict):
                _add_store_id(ids, external.get("Value"))
            else:
                _add_store_id(ids, external)
    elif isinstance(external_ids, dict):
        for value in external_ids.values():
            _add_store_id(ids, value)


def _store_book_ids(item):
    """Collect every ID a Kobo store sync item uses for its book."""
    if not isinstance(item, dict):
        return set()

    ids = set()
    for key in _STORE_BOOK_WRAPPER_KEYS:
        payload = item.get(key)
        if not isinstance(payload, dict):
            continue
        _add_store_entitlement_ids(ids, payload.get("BookEntitlement"))
        _add_store_metadata_ids(ids, payload.get("BookMetadata"))
        # A few store commands put the IDs directly on the wrapper instead of
        # nesting them under BookEntitlement/BookMetadata.
        _add_store_entitlement_ids(ids, payload)
        _add_store_metadata_ids(ids, payload)

    reading_state = item.get("ChangedReadingState")
    if isinstance(reading_state, dict):
        state = reading_state.get("ReadingState")
        if isinstance(state, dict):
            _add_store_id(ids, state.get("EntitlementId"))
    return ids


def _store_item_title(item):
    if not isinstance(item, dict):
        return "?"
    for key in _STORE_BOOK_WRAPPER_KEYS:
        payload = item.get(key)
        if not isinstance(payload, dict):
            continue
        metadata = payload.get("BookMetadata")
        if isinstance(metadata, dict):
            title = metadata.get("Title")
            if isinstance(title, str) and title.strip():
                return title.strip()
    return "?"


def _book_has_kobo_format(book):
    return any(getattr(data, "format", None) in KOBO_FORMATS for data in (getattr(book, "data", None) or []))


def _store_cover_url(item):
    if not isinstance(item, dict):
        return None
    for wrapper in _STORE_BOOK_WRAPPER_KEYS:
        payload = item.get(wrapper)
        if not isinstance(payload, dict):
            continue
        metadata = payload.get("BookMetadata")
        if not isinstance(metadata, dict):
            continue
        images = metadata.get("Images")
        if isinstance(images, list):
            for image in images:
                if not isinstance(image, dict):
                    continue
                url = image.get("ImageUrl") or image.get("Url")
                if isinstance(url, str) and url.strip():
                    return url.strip()
        image_id = metadata.get("CoverImageId") or metadata.get("ImageId")
        if isinstance(image_id, str) and image_id.strip():
            image_id = image_id.strip()
            return "https://cdn.kobo.com/book-images/{}/{}/{}/false/image.jpg".format(
                image_id, 1650, 2200)
    return None


def _ensure_local_cover_from_store(book, item):
    """Local covers win; if missing, refetch from the store during sync."""
    if not book or getattr(book, "has_cover", False):
        return False
    if getattr(config, "config_use_google_drive", False):
        return False
    url = _store_cover_url(item)
    if not url:
        return False
    try:
        book_dir = os.path.join(config.get_book_path(), book.path)
        os.makedirs(book_dir, exist_ok=True)
        cover_path = os.path.join(book_dir, "cover.jpg")
        response = requests.get(url, timeout=(5, 20), allow_redirects=True)
        if response.status_code != 200 or not response.content:
            return False
        content_type = (response.headers.get("content-type") or "").lower()
        if content_type and not content_type.startswith("image/"):
            return False
        with open(cover_path, "wb") as cover_file:
            cover_file.write(response.content)
        book.has_cover = 1
        calibre_db.session.merge(book)
        calibre_db.session.commit()
        return True
    except Exception as exc:
        try:
            calibre_db.session.rollback()
        except Exception:
            pass
        log.debug("Kobo: could not refetch cover for '%s': %s", getattr(book, "title", "?"), exc)
        return False


def _merge_local_metadata_into_store_item(item, local_book):
    """Use local Calibre metadata but keep the store's download data.

    Metadata-only mapped books are exposed as distinct local entitlements (local
    UUID) so multiple local records can map to the same store purchase and still
    appear separately on device. Store download URLs/price/access fields are
    preserved so Kobo fulfills the actual file.
    """
    if not isinstance(item, dict):
        return item
    for wrapper in ("NewEntitlement", "ChangedEntitlement"):
        payload = item.get(wrapper)
        if not isinstance(payload, dict):
            continue
        store_metadata = payload.get("BookMetadata")
        if not isinstance(store_metadata, dict):
            continue
        local_metadata = get_metadata(local_book)
        local_uuid = str(getattr(local_book, "uuid", "") or "")
        store_entitlement_id = store_metadata.get("EntitlementId") or (payload.get("BookEntitlement") or {}).get("Id")
        merged = dict(store_metadata)
        # Preserve store download/auth fields; local display metadata wins.
        for key, value in local_metadata.items():
            if key in ("DownloadUrls", "CurrentDisplayPrice", "CurrentLoveDisplayPrice",
                       "IsEligibleForKoboLove", "IsInternetArchive", "IsPreOrder", "IsSocialEnabled"):
                continue
            merged[key] = value
        # Keep local cover identity when we have/will have a local cover.
        if getattr(local_book, "has_cover", False):
            merged["CoverImageId"] = get_cover_image_id(local_book)
        if local_uuid:
            merged["EntitlementId"] = local_uuid
            merged["RevisionId"] = local_uuid
            merged["CrossRevisionId"] = local_uuid
            merged["WorkId"] = local_uuid
            ext = list(merged.get("ExternalIds") or [])
            for sid in (store_entitlement_id, store_metadata.get("RevisionId"),
                        store_metadata.get("CrossRevisionId"), store_metadata.get("WorkId")):
                sid = _normalize_kobo_id(sid)
                if sid and sid not in ext:
                    ext.append(sid)
            merged["ExternalIds"] = ext
        payload["BookMetadata"] = merged
        entitlement = payload.get("BookEntitlement")
        if isinstance(entitlement, dict):
            if local_uuid:
                entitlement["Id"] = local_uuid
                entitlement["RevisionId"] = local_uuid
                entitlement["CrossRevisionId"] = local_uuid
            # A fresh activation makes Nickel treat this as a newly activated
            # entitlement and fetch the store file again.
            now = current_time()
            entitlement["ActivePeriod"] = {"From": now}
            entitlement["LastModified"] = now
            entitlement["Accessibility"] = "Full"
            entitlement["IsRemoved"] = False
        # Don't carry over store reading progress into a distinct local entitlement.
        if local_uuid:
            reading_state = payload.get("ReadingState")
            if isinstance(reading_state, dict):
                reading_state["EntitlementId"] = local_uuid
                reading_state.pop("StatusInfo", None)
                reading_state.pop("Statistics", None)
                reading_state.pop("CurrentBookmark", None)
                reading_state.pop("PriorityTimestamp", None)
        return item
    return item


def _filter_duplicate_store_results(store_results, local_books_by_id):
    """Suppress mapped store items, or merge local metadata when no local file exists.

    ``local_books_by_id`` may be a dict of normalized store ID -> local db.Books
    (new behavior) or a set of normalized store IDs (legacy behavior: suppress).
    """
    if not local_books_by_id or not isinstance(store_results, (list, tuple)):
        return store_results

    is_mapping = isinstance(local_books_by_id, dict)
    filtered = []
    for item in store_results:
        store_ids = _store_book_ids(item)
        matched_key = next((store_id for store_id in store_ids if store_id in local_books_by_id), None)
        if not matched_key:
            filtered.append(item)
            continue

        if not is_mapping:
            log.debug(
                "Kobo: not forwarding store book '%s'; it is already in the local library",
                _store_item_title(item))
            continue

        local_books = local_books_by_id[matched_key]
        if not isinstance(local_books, (list, tuple)):
            local_books = [local_books]
        for local_book in local_books:
            if _book_has_kobo_format(local_book):
                log.debug(
                    "Kobo: not forwarding store book '%s'; local copy with file is available",
                    _store_item_title(item))
                continue

            # Local metadata wins, but Kobo supplies the actual file.
            _ensure_local_cover_from_store(local_book, item)
            merged_item = deepcopy(item)
            filtered.append(_merge_local_metadata_into_store_item(merged_item, local_book))
            log.debug(
                "Kobo: merged local metadata into store book '%s' as local '%s' (no local file; using Kobo download)",
                _store_item_title(item), getattr(local_book, 'uuid', '?'))
    return filtered


def generate_sync_response(sync_token, sync_results, set_cont=False):
    extra_headers = {}
    if config.config_kobo_proxy and not set_cont:
        # Merge in sync results from the official Kobo store.
        try:
            store_response = make_request_to_kobo_store(sync_token)

            try:
                store_sync_results = store_response.json()
            except ValueError:
                log.warning("Kobo: store sync returned non-JSON (status %s): %s",
                            getattr(store_response, "status_code", "?"),
                            str(getattr(store_response, "text", ""))[:300])
                store_sync_results = []
            if not isinstance(store_sync_results, (list, tuple)):
                log.warning("Kobo: unexpected store sync response (status %s): %s",
                            getattr(store_response, "status_code", "?"), str(store_sync_results)[:500])
                store_sync_results = []
            local_books_by_store_id = _mapped_local_books_by_store_id()
            log.info("Kobo: store sync returned %s items; %s mapped local books",
                     len(store_sync_results), len(local_books_by_store_id))
            if local_books_by_store_id:
                all_mapped_ids = set(local_books_by_store_id.keys())
                # Only import candidates that are not already mapped to a local book.
                metadata_only_results = _filter_duplicate_store_results(store_sync_results, all_mapped_ids)
                kobo_store_import.capture_store_sync_results(metadata_only_results, current_user)
                store_sync_results = _filter_duplicate_store_results(store_sync_results, local_books_by_store_id)
                # Nickel only auto-downloads the first five NewEntitlement
                # entries, so offer mapped store books before unrelated ones.
                mapped_keys = set(local_books_by_store_id)
                mapped_first = [item for item in store_sync_results
                                if _store_book_ids(item) & mapped_keys]
                other_items = [item for item in store_sync_results
                               if not (_store_book_ids(item) & mapped_keys)]
                store_sync_results = mapped_first + other_items
            else:
                # Legacy fallback (and for partially-mocked test contexts).
                local_ids = _local_kobo_identifier_values()
                store_sync_results = _filter_duplicate_store_results(store_sync_results, local_ids)
                kobo_store_import.capture_store_sync_results(store_sync_results, current_user)
            sync_results += store_sync_results
            sync_token.merge_from_store_response(store_response)
            extra_headers["x-kobo-sync"] = store_response.headers.get("x-kobo-sync")
            extra_headers["x-kobo-sync-mode"] = store_response.headers.get("x-kobo-sync-mode")
            extra_headers["x-kobo-recent-reads"] = store_response.headers.get("x-kobo-recent-reads")

        except Exception as ex:
            log.error_or_exception("Failed to receive or parse response from Kobo's sync endpoint: {}".format(ex))
    if set_cont:
        extra_headers["x-kobo-sync"] = "continue"
    sync_token.to_headers(extra_headers)

    # log.debug("Kobo Sync Content: {}".format(sync_results))
    # jsonify decodes the Unicode string different to what kobo expects
    return _build_kobo_proxy_response(json.dumps(sync_results), 200, extra_headers)


def _store_metadata_url(book_uuid):
    return KOBO_STOREAPI_URL + "/v1/library/" + book_uuid + "/metadata"


def _fetch_store_book_metadata(store_book_uuid):
    outgoing_headers = Headers(request.headers)
    outgoing_headers.remove("Host")
    outgoing_headers.pop("Content-Length", None)
    try:
        store_response = requests.get(
            _store_metadata_url(store_book_uuid),
            headers=outgoing_headers,
            data=request.get_data(),
            allow_redirects=False,
            timeout=(2, 10),
        )
    except Exception as exc:
        log.debug("Kobo: store metadata fetch failed for %s: %s", store_book_uuid, exc)
        return None
    if store_response.status_code != 200:
        return None
    try:
        payload = store_response.json()
    except ValueError:
        return None
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                return item
        return None
    if isinstance(payload, dict):
        return payload
    return None


def _mapped_store_id_for_book(book):
    try:
        for identifier in getattr(book, "identifiers", []) or []:
            if str(getattr(identifier, "type", "")).lower() == KOBO_IDENTIFIER_TYPE:
                value = _normalize_kobo_id(getattr(identifier, "val", ""))
                if value:
                    return value
    except Exception:
        pass
    return None


@kobo.route("/v1/library/<book_uuid>/metadata")
@requires_kobo_auth
@download_required
def HandleMetadataRequest(book_uuid):
    if not current_app.wsgi_app.is_proxied:
        log.debug('Kobo: Received unproxied request, changed request port to external server port')
    log.info("Kobo library metadata request received for book %s" % book_uuid)
    book = calibre_db.get_book_by_uuid(book_uuid)
    if not book or not book.data:
        if book and not book.data and config.config_kobo_proxy:
            store_id = _mapped_store_id_for_book(book)
            if store_id:
                store_metadata = _fetch_store_book_metadata(store_id)
                if isinstance(store_metadata, dict):
                    # Local metadata wins, but keep store download/auth fields.
                    local_metadata = get_metadata(book)
                    local_uuid = str(getattr(book, "uuid", "") or "")
                    merged = dict(store_metadata)
                    for key, value in local_metadata.items():
                        if key in ("DownloadUrls", "CurrentDisplayPrice", "CurrentLoveDisplayPrice",
                                   "IsEligibleForKoboLove", "IsInternetArchive", "IsPreOrder", "IsSocialEnabled"):
                            continue
                        merged[key] = value
                    if getattr(book, "has_cover", False):
                        merged["CoverImageId"] = get_cover_image_id(book)
                    if local_uuid:
                        merged["EntitlementId"] = local_uuid
                        merged["RevisionId"] = local_uuid
                        merged["CrossRevisionId"] = local_uuid
                        merged["WorkId"] = local_uuid
                    response = make_response(json.dumps([merged], ensure_ascii=False))
                    response.headers["Content-Type"] = "application/json; charset=utf-8"
                    log.info("Kobo: served merged local/store metadata for mapped book %s (store %s)", book_uuid, store_id)
                    return response
        log.info("Book %s not found in database", book_uuid)
        return redirect_or_proxy_request()

    metadata = get_metadata(book)
    response = make_response(json.dumps([metadata], ensure_ascii=False))
    response.headers["Content-Type"] = "application/json; charset=utf-8"
    return response


def _book_format_path(book, book_data):
    return os.path.join(config.get_book_path(), book.path,
                        book_data.name + "." + book_data.format.lower())


def _wants_chapter_json():
    return 'application/json' in request.headers.get('Accept', '').lower()


def _chapter_form_url(book_uuid):
    return url_for(
        "kobo.HandleChapterForm",
        auth_token=get_auth_token(),
        book_uuid=book_uuid,
    )


def _chapter_book_details(book, book_formats):
    """Small, display-only summary for the chapter form."""
    authors = [
        str(getattr(author, "name", "")).strip()
        for author in (getattr(book, "authors", None) or [])
    ]
    authors = ", ".join(author for author in authors if author)

    series = ""
    if getattr(book, "series", None):
        series = str(get_series(book))
        series_index = getattr(book, "series_index", None)
        if isinstance(series_index, (int, float)) and series_index:
            series = "{} #{}".format(series, series_index)

    publisher = ""
    if getattr(book, "publishers", None):
        publisher = str(get_publisher(book) or "")

    language = ""
    if getattr(book, "languages", None):
        language = str(get_language(book) or "")

    return {
        "title": getattr(book, "title", "") or "",
        "authors": authors or "Unknown",
        "series": series,
        "publisher": publisher,
        "language": language,
        "formats": ", ".join(sorted({
            str(getattr(book_format, "format", ""))
            for book_format in book_formats
        })),
        "uuid": str(getattr(book, "uuid", "") or ""),
    }


def _chapter_cover_url(book):
    return url_for(
        "kobo.HandleCoverImageRequest",
        auth_token=get_auth_token(),
        book_uuid=get_cover_image_id(book),
        width=180,
        height=270,
        isGreyscale="false",
    )


def _chapter_duplicate_warning(toc_entries, target):
    """Warn when Nickel will hide an older mark at the same location."""
    if target is None:
        return ""
    matches = [
        entry for entry in (toc_entries or [])
        if entry.get("path") == target.href
    ]
    if not matches:
        return ""
    labels = ", ".join(
        "“{}”".format(entry.get("label") or entry.get("href") or target.href)
        for entry in matches[:2]
    )
    if len(matches) > 2:
        labels += " and {} more".format(len(matches) - 2)
    return (
        "A chapter already exists at this location ({}). Nickel only shows the "
        "latest chapter at a location, so saving here replaces what you see in "
        "the reader.".format(labels)
    )


def _chapter_form_response(book_uuid, candidates, name, selected_location,
                           custom_location, book_title="", error=None, status=200,
                           initial_location="", initial_custom_location="",
                           client="", book_info=None, cover_url="",
                           toc_entries=None, duplicate_warning=""):
    if _wants_chapter_json():
        payload = {
            "success": error is None,
            "book_uuid": book_uuid,
            "candidates": candidates,
        }
        if error:
            payload["error"] = error
        else:
            payload["name"] = name
            payload["location"] = selected_location or custom_location
        return make_response(jsonify(payload), status)

    return make_response(render_template(
        "kobo_chapter_form.html",
        book_uuid=book_uuid,
        candidates=candidates,
        name=name or "",
        selected_location=selected_location or "",
        custom_location=custom_location or "",
        book_title=book_title,
        error=error,
        form_action=_chapter_form_url(book_uuid),
        form_security=SimpleNamespace(csrf_token=generate_csrf()),
        initial_location=initial_location or "",
        initial_custom_location=initial_custom_location or "",
        client=client or "",
        book_info=book_info or {},
        cover_url=cover_url,
        toc_entries=toc_entries or [],
        duplicate_warning=duplicate_warning,
    ), status)


def _chapter_result_response(book_uuid, ok, message, status=200, **extra):
    if _wants_chapter_json():
        payload = {"success": ok, "message": message, "book_uuid": book_uuid}
        payload.update(extra)
        return make_response(jsonify(payload), status)

    return make_response(render_template(
        "kobo_chapter_result.html",
        ok=ok,
        message=message,
        **extra
    ), status)


def _chapter_target_exists(structure, target):
    target_path = epub_chapters.archive_target_path(structure.opf_dir, target)
    return any(item["path"] == target_path for item in structure.candidates)


def _normalized_location_text(raw_location, opf_dir):
    """Return a canonical string for comparing prefilled and submitted values."""
    try:
        target = epub_chapters.normalize_location(raw_location, opf_dir)
    except epub_chapters.ChapterLocationError:
        return (raw_location or "").strip()
    return epub_chapters.target_to_string(target)


def _chapter_target_for_structure(target, structure):
    """Resolve one location against a format's manifest.

    Kobo records chapter files by name, while EPUB/KEPUB manifests may place
    them in different folders. Accept an unambiguous filename match so a
    device-supplied location can still address both rewritten formats.
    """
    if _chapter_target_exists(structure, target):
        return target

    wanted = posixpath.basename(target.href).lower()
    matches = [
        item for item in structure.candidates
        if posixpath.basename(item["href"].partition('#')[0]).lower() == wanted
    ]
    if len(matches) != 1:
        return None

    try:
        resolved = epub_chapters.normalize_location(
            matches[0]["href"], structure.opf_dir)
    except epub_chapters.ChapterLocationError:
        return None
    if target.fragment:
        resolved = resolved._replace(fragment=target.fragment)
    return resolved


def _get_chapter_book_context(book_uuid, allow_missing=False):
    book = calibre_db.get_book_by_uuid(book_uuid)
    if not book:
        if allow_missing:
            return None, _chapter_api_response(
                False, error="Book not found in this library.")
        return None, _chapter_result_response(
            book_uuid, False, "Book not found in this library.", 404)

    book_formats = [
        data for data in book.data if data.format in ("EPUB", "KEPUB")]
    if not book_formats:
        if allow_missing:
            return None, _chapter_api_response(
                False, error="This book has no EPUB or KEPUB format.")
        return None, _chapter_result_response(
            book_uuid, False, "This book has no EPUB or KEPUB format.", 400)

    format_entries = []
    for book_format in book_formats:
        path = _book_format_path(book, book_format)
        try:
            structure = epub_chapters.read_epub_structure(path)
        except Exception as exc:
            log.error("Kobo chapter form: cannot inspect %s: %s", path, exc)
            if allow_missing:
                return None, _chapter_api_response(
                    False, error="The book file could not be read.")
            return None, _chapter_result_response(
                book_uuid, False, "The book file could not be read.", 400)
        format_entries.append({
            "data": book_format,
            "format": book_format.format,
            "path": path,
            "structure": structure,
        })

    reference = next(
        (entry for entry in format_entries if entry["format"] == "KEPUB"),
        format_entries[0])
    structure = reference["structure"]
    try:
        toc_entries = epub_chapters.read_toc_entries(
            reference["path"], structure=structure)
    except Exception as exc:
        log.warning("Kobo chapter form: cannot read current TOC: %s", exc)
        toc_entries = []

    return {
        "book": book,
        "book_formats": book_formats,
        "format_entries": format_entries,
        "reference": reference,
        "structure": structure,
        "toc_entries": toc_entries,
    }, None


def _resolve_chapter_save(book_uuid, ctx, name, raw_location):
    structure = ctx["structure"]
    toc_entries = ctx["toc_entries"]
    format_entries = ctx["format_entries"]

    if not name or len(name) > 200:
        return None, {
            "status": 400,
            "error": "Enter a chapter name (200 characters or fewer).",
            "duplicate_warning": "",
        }
    if not raw_location or len(raw_location) > 1000:
        return None, {
            "status": 400,
            "error": "Choose or enter a chapter location.",
            "duplicate_warning": "",
        }

    try:
        target = epub_chapters.normalize_location(raw_location, structure.opf_dir)
        duplicate_warning = _chapter_duplicate_warning(toc_entries, target)
    except epub_chapters.ChapterLocationError:
        return None, {
            "status": 400,
            "error": "That location is not a valid relative chapter path.",
            "duplicate_warning": "",
        }

    format_targets = []
    for entry in format_entries:
        format_target = _chapter_target_for_structure(target, entry["structure"])
        if format_target is None:
            error = "That location is not a chapter in this book."
            if len(format_entries) > 1:
                error = "That location is not a chapter in the {} format.".format(
                    entry["format"])
            return None, {
                "status": 400,
                "error": error,
                "duplicate_warning": duplicate_warning,
            }
        format_targets.append(format_target)

    return {
        "name": name,
        "target": target,
        "format_targets": format_targets,
        "duplicate_warning": duplicate_warning,
    }, None


def _apply_chapter_save(book_uuid, ctx, save):
    book = ctx["book"]
    format_entries = ctx["format_entries"]
    target = save["target"]
    name = save["name"]
    format_targets = save["format_targets"]
    duplicate_warning = save["duplicate_warning"]

    rewritten = []
    try:
        with _restorable_files([entry["path"] for entry in format_entries]):
            for entry, format_target in zip(format_entries, format_targets):
                members = epub_chapters.rewrite_epub_toc(
                    entry["path"], name, format_target,
                    structure=entry["structure"])
                entry["data"].uncompressed_size = os.path.getsize(entry["path"])
                rewritten.append({
                    "format": entry["format"],
                    "members": members,
                })

            try:
                # Register Calibre's SQLite helpers before flushing the book
                # update; otherwise a fresh process can fail with
                # "no such function: title_sort".
                calibre_db.create_functions(config)
                book.last_modified = datetime.now(timezone.utc)
                calibre_db.set_metadata_dirty(book.id)
                calibre_db.session.commit()
            except (IntegrityError, OperationalError, StaleDataError) as exc:
                calibre_db.session.rollback()
                raise ChapterDatabaseError(str(exc)) from exc
    except ChapterDatabaseError as exc:
        log.error_or_exception("Database error while saving chapter: {}".format(exc))
        return None, {
            "status": 500,
            "error": "The book file changed but the database could not be updated.",
            "duplicate_warning": duplicate_warning,
        }
    except Exception as exc:
        log.error("Kobo chapter save failed for %s: %s", book_uuid, exc)
        return None, {
            "status": 500,
            "error": "The book could not be updated.",
            "duplicate_warning": duplicate_warning,
        }

    location = epub_chapters.target_to_string(target)
    log.info("Kobo chapter %r added to book %s at %s", name, book_uuid, location)
    return {
        "name": name,
        "location": location,
        "formats": [item["format"] for item in rewritten],
        "rewritten": rewritten,
        "duplicate_warning": duplicate_warning,
    }, None


def _chapter_check_response(book_uuid, served, book_title="", error=None):
    """Minimal JSON response used by the device launcher as an allow-list."""
    payload = {"book_uuid": book_uuid, "served": bool(served)}
    if book_title:
        payload["title"] = book_title
    if error:
        payload["error"] = error
    return make_response(jsonify(payload), 200)


def _valid_chapter_client(client):
    """Device-generated session ids are short, opaque and shell-safe."""
    if not client or len(client) > 80:
        return False
    return all(char.isalnum() or char in "-_" for char in client)


def _chapter_marker_dir():
    override = os.environ.get('CALIBRE_WEB_CHAPTER_MARKER_DIR')
    directory = override or os.path.join(
        tempfile.gettempdir(), 'calibre-web-kobo-chapters')
    os.makedirs(directory, mode=0o700, exist_ok=True)
    cutoff = time.time() - 86400
    for name in os.listdir(directory):
        path = os.path.join(directory, name)
        try:
            if os.path.getmtime(path) < cutoff:
                os.unlink(path)
        except OSError:
            pass
    return directory


def _chapter_marker_path(client, book_uuid):
    token = get_auth_token() or ''
    digest = hashlib.sha256(
        '{}|{}|{}'.format(token, client, book_uuid).encode('utf-8')).hexdigest()
    return os.path.join(_chapter_marker_dir(), digest + '.json')


def _record_chapter_save(client, book_uuid, name, location):
    """Record a successful save so the device can add a local TOC row."""
    if not _valid_chapter_client(client):
        return
    # The launcher parses line-oriented output; keep values on one line.
    def one_line(value):
        return str(value).replace('\r', ' ').replace('\n', ' ').replace('\0', ' ')

    directory = _chapter_marker_dir()
    handle, temporary = tempfile.mkstemp(
        prefix='.chapter-save-', suffix='.json', dir=directory)
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as marker:
            json.dump({
                'saved': True,
                'name': one_line(name),
                'location': one_line(location),
                'saved_at': datetime.now(timezone.utc).isoformat(),
            }, marker)
        os.replace(temporary, _chapter_marker_path(client, book_uuid))
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _read_chapter_save(client, book_uuid):
    if not _valid_chapter_client(client):
        return {}
    try:
        with open(_chapter_marker_path(client, book_uuid), encoding='utf-8') as marker:
            data = json.load(marker)
        if not isinstance(data, dict) or not data.get('saved'):
            return {}
        return data
    except (OSError, ValueError):
        return {}


def _chapter_device_result_response(data):
    """Line format the Kobo shell launcher can parse without a JSON parser."""
    lines = ['saved=1' if data.get('saved') else 'saved=0']
    if data.get('saved'):
        lines.append('name=' + str(data.get('name', '')))
        lines.append('location=' + str(data.get('location', '')))
    return Response(
        '\n'.join(lines) + '\n', content_type='text/plain; charset=utf-8')


def _chapter_api_line(value):
    return str(value).replace('\r', ' ').replace('\n', ' ').replace('\0', ' ')


def _chapter_api_response(saved, status=200, name=None, location=None, error=None):
    """Line protocol for the device. Defaults to 200 even for save failures so
    minimal wget builds return the body instead of discarding it on HTTP 4xx."""
    lines = ['saved=1' if saved else 'saved=0']
    if saved:
        lines.append('name=' + _chapter_api_line(name or ''))
        lines.append('location=' + _chapter_api_line(location or ''))
    else:
        lines.append('error=' + _chapter_api_line(error or 'Unknown error'))
    return Response(
        '\n'.join(lines) + '\n',
        content_type='text/plain; charset=utf-8',
        status=status)


@csrf.exempt
@kobo.route("/chapters/<book_uuid>/result", methods=["GET"])
@requires_kobo_auth
@download_required
def HandleChapterResult(book_uuid):
    """Report a completed save to the device launcher."""
    if not (current_user.role_edit() or current_user.role_admin()):
        abort(403)

    client = request.args.get("client", "").strip()
    data = _read_chapter_save(client, book_uuid)
    if data:
        # A launch owns one save marker; consuming it prevents stale retries.
        try:
            os.unlink(_chapter_marker_path(client, book_uuid))
        except OSError:
            pass
    if _wants_chapter_json():
        payload = {"book_uuid": book_uuid, "saved": bool(data)}
        payload.update({
            key: data[key] for key in ("name", "location") if key in data})
        return make_response(jsonify(payload), 200)
    return _chapter_device_result_response(data)


@csrf.exempt
@kobo.route("/chapters/<book_uuid>/api", methods=["GET", "POST"])
@requires_kobo_auth
@download_required
def HandleChapterApi(book_uuid):
    """Device-facing chapter-mark endpoint with compact plain-text responses."""
    if not (current_user.role_edit() or current_user.role_admin()):
        return _chapter_api_response(False, error="Forbidden")

    source = request.form if request.method == "POST" else request.args
    name = source.get("name", "").strip()
    raw_location = source.get("location", "").strip()
    client = source.get("client", "").strip()

    ctx, error_response = _get_chapter_book_context(book_uuid, allow_missing=True)
    if error_response is not None:
        return error_response

    save, error = _resolve_chapter_save(book_uuid, ctx, name, raw_location)
    if error is not None:
        return _chapter_api_response(False, error=error["error"])

    result, error = _apply_chapter_save(book_uuid, ctx, save)
    if error is not None:
        return _chapter_api_response(False, error=error["error"])

    try:
        _record_chapter_save(client, book_uuid, result["name"], result["location"])
    except Exception as exc:
        log.warning("Could not record chapter save for device: %s", exc)

    return _chapter_api_response(
        True, 200, name=result["name"], location=result["location"])


@csrf.exempt
@kobo.route("/chapters/<book_uuid>", methods=["GET", "POST"])
@requires_kobo_auth
@download_required
def HandleChapterForm(book_uuid):
    """Show and process the Kobo chapter-mark form for one Calibre book."""
    if not (current_user.role_edit() or current_user.role_admin()):
        abort(403)

    check_only = request.method == "GET" and request.args.get("check") == "1"
    device_title = request.args.get("name", "").strip()[:200]

    book = calibre_db.get_book_by_uuid(book_uuid)
    if not book:
        log.info("Kobo chapter form: book %s not found in this library", book_uuid)
        if check_only:
            return _chapter_check_response(
                book_uuid, False, device_title, "Book not found in this library.")
        message = "Book not found in this library."
        if device_title:
            message = "'{}' is not in this calibre-web library. Sync it from calibre-web first.".format(
                device_title)
        return _chapter_result_response(book_uuid, False, message, 404)

    book_formats = [
        data for data in book.data if data.format in ("EPUB", "KEPUB")]
    if check_only:
        if book_formats:
            return _chapter_check_response(
                book_uuid, True, getattr(book, "title", "") or device_title)
        return _chapter_check_response(
            book_uuid, False, getattr(book, "title", "") or device_title,
            "This book has no EPUB or KEPUB format.")

    ctx, error_response = _get_chapter_book_context(book_uuid)
    if error_response is not None:
        return error_response

    book = ctx["book"]
    format_entries = ctx["format_entries"]
    structure = ctx["structure"]
    toc_entries = ctx["toc_entries"]
    candidates = [{
        "value": candidate["href"],
        "label": candidate["label"],
    } for candidate in structure.candidates]

    book_info = _chapter_book_details(book, book_formats)
    cover_url = _chapter_cover_url(book)
    duplicate_warning = ""

    def form_response(name, selected_location, custom_location, **kwargs):
        return _chapter_form_response(
            book_uuid, candidates, name, selected_location, custom_location,
            book_title=book.title, book_info=book_info, cover_url=cover_url,
            toc_entries=toc_entries, duplicate_warning=duplicate_warning,
            **kwargs)

    if request.method == "GET":
        name = device_title
        raw_location = request.args.get("location", "").strip()
        selected_location = ""
        custom_location = ""
        if raw_location:
            try:
                target = epub_chapters.normalize_location(
                    raw_location, structure.opf_dir)
                custom_location = epub_chapters.target_to_string(target)
                if _chapter_target_exists(structure, target):
                    selected_location = target.href
                duplicate_warning = _chapter_duplicate_warning(toc_entries, target)
            except epub_chapters.ChapterLocationError:
                custom_location = raw_location[:1000]
        return form_response(
            name, selected_location, custom_location,
            initial_location=selected_location,
            initial_custom_location=custom_location,
            client=request.args.get("client", "").strip())

    client = request.form.get("client", "").strip()
    name = request.form.get("name", "").strip()
    selected_location = request.form.get("location", "").strip()
    custom_location = request.form.get("location_custom", "").strip()
    initial_location = request.form.get("initial_location", "").strip()
    initial_custom_location = request.form.get("initial_location_custom", "").strip()
    if not name or len(name) > 200:
        return form_response(
            name[:200], selected_location, custom_location,
            error="Enter a chapter name (200 characters or fewer).",
            status=400,
            initial_location=initial_location,
            initial_custom_location=initial_custom_location,
            client=client)

    # A prefilled free-text value must not beat a dropdown selection the user
    # actually changed. Compare normalized paths: Kobo may send an OPF-prefixed
    # location while the form stores the path relative to the OPF folder.
    custom_changed = (
        _normalized_location_text(custom_location, structure.opf_dir)
        != _normalized_location_text(initial_custom_location, structure.opf_dir)
    )
    if custom_location and custom_changed:
        raw_location = custom_location
    elif selected_location and selected_location != initial_location:
        raw_location = selected_location
    else:
        raw_location = custom_location or selected_location

    save, error = _resolve_chapter_save(book_uuid, ctx, name, raw_location)
    if error is not None:
        duplicate_warning = error.get("duplicate_warning", "")
        return form_response(
            name, "", (raw_location or "")[:1000],
            error=error["error"], status=error["status"],
            initial_location=initial_location,
            initial_custom_location=initial_custom_location,
            client=client)

    duplicate_warning = save["duplicate_warning"]
    result, error = _apply_chapter_save(book_uuid, ctx, save)
    if error is not None:
        return _chapter_result_response(
            book_uuid, False, error["error"], error["status"])

    try:
        _record_chapter_save(client, book_uuid, result["name"], result["location"])
    except Exception as exc:
        # The server rewrite is durable; device-side feedback is best-effort.
        log.warning("Could not record chapter save for device: %s", exc)
    return _chapter_result_response(
        book_uuid,
        True,
        "Chapter mark saved. The book will update on your next device sync.",
        name=result["name"],
        location=result["location"],
        formats=result["formats"],
        rewritten=result["rewritten"],
        duplicate_warning=result["duplicate_warning"],
    )


def get_book_format_binary_version(book, book_data):
    try:
        st = os.stat(_book_format_path(book, book_data))
        return "{}-{}".format(st.st_mtime_ns, st.st_size)
    except Exception:
        return str(book_data.uncompressed_size or 0)


def get_book_format_size(book, book_data):
    """Report the bytes Nickel will actually download.

    Calibre's ``uncompressed_size`` can be stale after manual file edits, and
    it describes uncompressed content rather than the EPUB/KEPUB on disk. A
    wrong size makes Nickel misjudge free space before it starts any download.
    """
    try:
        return os.stat(_book_format_path(book, book_data)).st_size
    except (OSError, TypeError, AttributeError):
        return book_data.uncompressed_size


def _naive_utc(timestamp):
    if timestamp is None or timestamp.tzinfo is None:
        return timestamp
    return timestamp.astimezone(timezone.utc).replace(tzinfo=None)


_BINARY_CHANGE_UNSET = object()


def get_book_binary_change_time(book):
    """Return when a Kobo-readable book file last changed, or None if unknown."""
    formats = [data for data in (getattr(book, "data", None) or [])
               if data.format in KOBO_FORMATS]
    candidates = [data for data in formats if data.format == "KEPUB"] or formats
    latest = None
    for book_data in candidates:
        try:
            st = os.stat(_book_format_path(book, book_data))
        except (OSError, TypeError, AttributeError):
            # No reliable file evidence: the caller must fail closed.
            return None
        changed = datetime.fromtimestamp(st.st_mtime, timezone.utc).replace(tzinfo=None)
        latest = changed if latest is None else max(latest, changed)
    return latest


def book_binary_changed_since(book, sync_timestamp, binary_change_time=_BINARY_CHANGE_UNSET):
    binary_change = (get_book_binary_change_time(book)
                     if binary_change_time is _BINARY_CHANGE_UNSET else binary_change_time)
    if binary_change is None:
        return True
    return binary_change > _naive_utc(sync_timestamp)


def book_binary_changed_with_edit(book, binary_change_time=_BINARY_CHANGE_UNSET):
    """Did the edit that stamped ``last_modified`` also rewrite the book file?"""
    binary_change = (get_book_binary_change_time(book)
                     if binary_change_time is _BINARY_CHANGE_UNSET else binary_change_time)
    effective_last_modified = _naive_utc(book.last_modified or book.timestamp)
    if binary_change is None or effective_last_modified is None:
        return True
    # File writes and the last_modified stamp happen in the same transaction,
    # so the file mtime can be a moment before the database timestamp.
    return binary_change >= effective_last_modified - timedelta(seconds=5)


def get_cover_image_id(book):
    book_uuid = str(book.uuid)
    if getattr(config, "config_use_google_drive", False):
        return book_uuid
    try:
        cover_path = os.path.join(config.get_book_path(), book.path, "cover.jpg")
        st = os.stat(cover_path)
        return "{}__cover{}-{}".format(book_uuid, st.st_mtime_ns, st.st_size)
    except (OSError, TypeError, AttributeError):
        return book_uuid


def normalize_cover_image_id(cover_uuid):
    """Strip the cache-busting suffix before looking up a local cover."""
    if "__cover" not in cover_uuid:
        return cover_uuid
    return cover_uuid.rsplit("__cover", 1)[0]


def _metadata_for_changed_product(metadata):
    """Build the payload nickel expects for a ChangedProductMetadata command."""
    changed = dict(metadata)
    roles = changed.get("ContributorRoles")
    if roles:
        changed["ContributorRoles"] = [
            dict(role, Role="Author") if isinstance(role, dict) else role
            for role in roles
        ]
    return changed


def get_download_url_for_book(book_id, book_format, version=None):
    if version is not None:
        try:
            if hasattr(version, "timestamp"):
                version = int(version.replace(tzinfo=timezone.utc).timestamp()) if version.tzinfo is None else int(version.timestamp())
            else:
                version = str(version)
        except Exception:
            version = None
    if not current_app.wsgi_app.is_proxied:
        if ':' in request.host and not request.host.endswith(']'):
            host = "".join(request.host.split(':')[:-1])
        else:
            host = request.host

        url = "{url_scheme}://{url_base}:{url_port}/kobo/{auth_token}/download/{book_id}/{book_format}".format(
            url_scheme=request.scheme,
            url_base=host,
            url_port=config.config_external_port,
            auth_token=get_auth_token(),
            book_id=book_id,
            book_format=book_format.lower()
        )
        return "{}?v={}".format(url, version) if version is not None else url
    params = dict(
        auth_token=get_auth_token(),
        book_id=book_id,
        book_format=book_format.lower(),
        _external=True,
    )
    if version is not None:
        params["v"] = version
    return url_for("kobo.download_book", **params)


def create_book_entitlement(book, archived):
    book_uuid = str(book.uuid)
    last_modified = book.last_modified or book.timestamp
    created = convert_to_kobo_timestamp_string(book.timestamp)
    return {
        "Accessibility": "Full",
        # Kobo treats a new ActivePeriod as a newly activated entitlement,
        # which clears the downloaded copy. Keep it tied to the book's
        # creation time so updates stay under the same entitlement.
        "ActivePeriod": {"From": created},
        "Created": created,
        "CrossRevisionId": book_uuid,
        "Id": book_uuid,
        "IsRemoved": archived,
        "IsHiddenFromArchive": False,
        "IsLocked": False,
        "LastModified": convert_to_kobo_timestamp_string(last_modified),
        "OriginCategory": "Imported",
        "RevisionId": book_uuid,
        "Status": "Active",
    }


def _preview_update_entitlement(entitlement):
    """Build the first half of a rewritten-book re-download.

    A bare ``ChangedEntitlement`` clears the Kobo's downloaded copy but does
    not fetch the new file. Sending ``Accessibility: Preview`` makes the next
    sync's ``NewEntitlement`` with ``Accessibility: Full`` trigger the fetch.
    Those two messages must be in separate sync responses. The entitlement
    keeps any pending ``ReadingState``; dropping it here would lose a device
    reading-position update that has already been excluded from the separate
    ``ChangedReadingState`` command.
    """
    preview = deepcopy(entitlement)
    preview_entitlement = preview.setdefault("BookEntitlement", {})
    preview_entitlement["Accessibility"] = "Preview"
    preview_entitlement["IsRemoved"] = False
    return {"ChangedEntitlement": preview}


def current_time():
    return strftime("%Y-%m-%dT%H:%M:%SZ", gmtime())



def get_description(book):
    if not book.comments:
        return None
    return book.comments[0].text


def get_author(book):
    if not book.authors:
        return {"Contributors": None}
    author_list = []
    autor_roles = []
    for author in book.authors:
        autor_roles.append({"Name": author.name})
        author_list.append(author.name)
    return {"ContributorRoles": autor_roles, "Contributors": author_list}


def get_publisher(book):
    if not book.publishers:
        return None
    return book.publishers[0].name


def get_series(book):
    if not book.series:
        return None
    return book.series[0].name


def get_seriesindex(book):
    return book.series_index if isinstance(book.series_index, float) else 1


def get_language(book):
    if not book.languages:
        return 'en'
    return isoLanguages.get(part3=book.languages[0].lang_code).part1


def get_metadata(book):
    download_urls = []
    kepub = [data for data in book.data if data.format == 'KEPUB']

    for book_data in kepub if len(kepub) > 0 else book.data:
        if book_data.format not in KOBO_FORMATS:
            continue
        for kobo_format in KOBO_FORMATS[book_data.format]:
            # log.debug('Id: %s, Format: %s' % (book.id, kobo_format))
            try:
                if get_epub_layout(book, book_data) == 'pre-paginated':
                    kobo_format = 'EPUB3FL'
                download_urls.append(
                    {
                        "Format": kobo_format,
                        "Size": get_book_format_size(book, book_data),
                        "Url": get_download_url_for_book(book.id, book_data.format,
                                                       get_book_format_binary_version(book, book_data)),
                        # The Kobo forma accepts platforms: (Generic, Android)
                        "Platform": "Generic",
                        # "DrmType": "None", # Not required
                    }
                )
            except (zipfile.BadZipfile, FileNotFoundError) as e:
                log.error(e)

    book_uuid = book.uuid
    metadata = {
        "Categories": ["00000000-0000-0000-0000-000000000001", ],
        # "Contributors": get_author(book),
        "CoverImageId": get_cover_image_id(book),
        "CrossRevisionId": book_uuid,
        "CurrentDisplayPrice": {"CurrencyCode": "USD", "TotalAmount": 0},
        "CurrentLoveDisplayPrice": {"TotalAmount": 0},
        "Description": get_description(book),
        "DownloadUrls": download_urls,
        "EntitlementId": book_uuid,
        "ExternalIds": [],
        "Genre": "00000000-0000-0000-0000-000000000001",
        "IsEligibleForKoboLove": False,
        "IsInternetArchive": False,
        "IsPreOrder": False,
        "IsSocialEnabled": True,
        "Language": get_language(book),
        "PhoneticPronunciations": {},
        "PublicationDate": convert_to_kobo_timestamp_string(book.pubdate),
        "Publisher": {"Imprint": "", "Name": get_publisher(book), },
        "RevisionId": book_uuid,
        "Title": book.title,
        "WorkId": book_uuid,
    }
    metadata.update(get_author(book))

    if get_series(book):
        name = get_series(book)
        try:
            metadata["Series"] = {
                "Name": get_series(book),
                "Number": get_seriesindex(book),        # ToDo Check int() ?
                "NumberFloat": float(get_seriesindex(book)),
                # Get a deterministic id based on the series name.
                "Id": str(uuid.uuid3(uuid.NAMESPACE_DNS, name)),
            }
        except Exception as e:
            print(e)
    return metadata



@csrf.exempt
@kobo.route("/v1/library/tags", methods=["POST", "DELETE"])
@requires_kobo_auth
# Creates a Shelf with the given items, and returns the shelf's uuid.
def HandleTagCreate():
    # catch delete requests, otherwise they are handled in the book delete handler
    if request.method == "DELETE":
        abort(405)
    name, items = None, None
    try:
        shelf_request = request.json
        name = shelf_request["Name"]
        items = shelf_request["Items"]
        if not name:
            raise TypeError
    except (KeyError, TypeError):
        log.debug("Received malformed v1/library/tags request.")
        abort(400, description="Malformed tags POST request. Data has empty 'Name', missing 'Name' or 'Items' field")

    shelf = ub.session.query(ub.Shelf).filter(ub.Shelf.name == name, ub.Shelf.user_id ==
                                              current_user.id).one_or_none()
    if shelf and not shelf_lib.check_shelf_edit_permissions(shelf):
        abort(401, description="User is unauthaurized to create shelf.")

    if not shelf:
        shelf = ub.Shelf(user_id=current_user.id, name=name, uuid=str(uuid.uuid4()))
        ub.session.add(shelf)

    items_unknown_to_calibre = add_items_to_shelf(items, shelf)
    if items_unknown_to_calibre:
        log.debug("Received request to add unknown books to a collection. Silently ignoring items.")
    ub.session_commit()
    return make_response(jsonify(str(shelf.uuid)), 201)


@csrf.exempt
@kobo.route("/v1/library/tags/<tag_id>", methods=["DELETE", "PUT"])
@requires_kobo_auth
def HandleTagUpdate(tag_id):
    shelf = ub.session.query(ub.Shelf).filter(ub.Shelf.uuid == tag_id,
                                              ub.Shelf.user_id == current_user.id).one_or_none()
    if not shelf:
        log.debug("Received Kobo tag update request on a collection unknown to CalibreWeb")
        if config.config_kobo_proxy:
            return redirect_or_proxy_request()
        else:
            abort(404, description="Collection isn't known to CalibreWeb")

    if request.method == "DELETE":
        if not shelf_lib.delete_shelf_helper(shelf):
            abort(401, description="Error deleting Shelf")
    else:
        name = None
        try:
            shelf_request = request.json
            name = shelf_request["Name"]
        except (KeyError, TypeError):
            log.debug("Received malformed v1/library/tags rename request.")
            abort(400, description="Malformed tags POST request. Data is missing 'Name' field")

        shelf.name = name
        ub.session.merge(shelf)
        ub.session_commit()
    return make_response(' ', 200)


# Adds items to the given shelf.
def add_items_to_shelf(items, shelf):
    book_ids_already_in_shelf = set([book_shelf.book_id for book_shelf in shelf.books])
    items_unknown_to_calibre = []
    for item in items:
        try:
            if item["Type"] != "ProductRevisionTagItem":
                items_unknown_to_calibre.append(item)
                continue

            book = calibre_db.get_book_by_uuid(item["RevisionId"])
            if not book:
                items_unknown_to_calibre.append(item)
                continue

            book_id = book.id
            if book_id not in book_ids_already_in_shelf:
                shelf.books.append(ub.BookShelf(book_id=book_id))
        except KeyError:
            items_unknown_to_calibre.append(item)
    return items_unknown_to_calibre


@csrf.exempt
@kobo.route("/v1/library/tags/<tag_id>/items", methods=["POST"])
@requires_kobo_auth
def HandleTagAddItem(tag_id):
    items = None
    try:
        tag_request = request.json
        items = tag_request["Items"]
    except (KeyError, TypeError):
        log.debug("Received malformed v1/library/tags/<tag_id>/items/delete request.")
        abort(400, description="Malformed tags POST request. Data is missing 'Items' field")

    shelf = ub.session.query(ub.Shelf).filter(ub.Shelf.uuid == tag_id,
                                              ub.Shelf.user_id == current_user.id).one_or_none()
    if not shelf:
        log.debug("Received Kobo request on a collection unknown to CalibreWeb")
        abort(404, description="Collection isn't known to CalibreWeb")

    if not shelf_lib.check_shelf_edit_permissions(shelf):
        abort(401, description="User is unauthaurized to edit shelf.")

    items_unknown_to_calibre = add_items_to_shelf(items, shelf)
    if items_unknown_to_calibre:
        log.debug("Received request to add an unknown book to a collection. Silently ignoring item.")

    ub.session.merge(shelf)
    ub.session_commit()
    return make_response('', 201)


@csrf.exempt
@kobo.route("/v1/library/tags/<tag_id>/items/delete", methods=["POST"])
@requires_kobo_auth
def HandleTagRemoveItem(tag_id):
    items = None
    try:
        tag_request = request.json
        items = tag_request["Items"]
    except (KeyError, TypeError):
        log.debug("Received malformed v1/library/tags/<tag_id>/items/delete request.")
        abort(400, description="Malformed tags POST request. Data is missing 'Items' field")

    shelf = ub.session.query(ub.Shelf).filter(ub.Shelf.uuid == tag_id,
                                              ub.Shelf.user_id == current_user.id).one_or_none()
    if not shelf:
        log.debug(
            "Received a request to remove an item from a Collection unknown to CalibreWeb.")
        abort(404, description="Collection isn't known to CalibreWeb")

    if not shelf_lib.check_shelf_edit_permissions(shelf):
        abort(401, description="User is unauthaurized to edit shelf.")

    items_unknown_to_calibre = []
    for item in items:
        try:
            if item["Type"] != "ProductRevisionTagItem":
                items_unknown_to_calibre.append(item)
                continue

            book = calibre_db.get_book_by_uuid(item["RevisionId"])
            if not book:
                items_unknown_to_calibre.append(item)
                continue

            shelf.books.filter(ub.BookShelf.book_id == book.id).delete()
        except KeyError:
            items_unknown_to_calibre.append(item)
    ub.session_commit()

    if items_unknown_to_calibre:
        log.debug("Received request to remove an unknown book to a collecition. Silently ignoring item.")

    return make_response('', 200)


# Add new, changed, or deleted shelves to the sync_results.
# Note: Public shelves that aren't owned by the user aren't supported.
def sync_shelves(sync_token, sync_results, only_kobo_shelves=False):
    new_tags_last_modified = sync_token.tags_last_modified
    # transmit all archived shelfs independent of last sync (why should this matter?)
    for shelf in ub.session.query(ub.ShelfArchive).filter(ub.ShelfArchive.user_id == current_user.id):
        new_tags_last_modified = max(shelf.last_modified, new_tags_last_modified)
        sync_results.append({
            "DeletedTag": {
                "Tag": {
                    "Id": shelf.uuid,
                    "LastModified": convert_to_kobo_timestamp_string(shelf.last_modified)
                }
            }
        })
        ub.session.delete(shelf)
        ub.session_commit()

    extra_filters = []
    if only_kobo_shelves:
        for shelf in ub.session.query(ub.Shelf).filter(
            func.datetime(ub.Shelf.last_modified) > sync_token.tags_last_modified,
            ub.Shelf.user_id == current_user.id,
            not ub.Shelf.kobo_sync
        ):
            sync_results.append({
                "DeletedTag": {
                    "Tag": {
                        "Id": shelf.uuid,
                        "LastModified": convert_to_kobo_timestamp_string(shelf.last_modified)
                    }
                }
            })
        extra_filters.append(ub.Shelf.kobo_sync)

    shelflist = ub.session.query(ub.Shelf).outerjoin(ub.BookShelf).filter(
        or_(func.datetime(ub.Shelf.last_modified) > sync_token.tags_last_modified,
            func.datetime(ub.BookShelf.date_added) > sync_token.tags_last_modified),
        ub.Shelf.user_id == current_user.id,
        *extra_filters
    ).distinct().order_by(func.datetime(ub.Shelf.last_modified).asc())

    for shelf in shelflist:
        if not shelf_lib.check_shelf_view_permissions(shelf):
            continue

        new_tags_last_modified = max(shelf.last_modified, new_tags_last_modified)

        tag = create_kobo_tag(shelf)
        if not tag:
            continue

        if shelf.created > sync_token.tags_last_modified:
            sync_results.append({
                "NewTag": tag
            })
        else:
            sync_results.append({
                "ChangedTag": tag
            })
    sync_token.tags_last_modified = new_tags_last_modified
    ub.session_commit()


# Creates a Kobo "Tag" object from an ub.Shelf object
def create_kobo_tag(shelf):
    tag = {
        "Created": convert_to_kobo_timestamp_string(shelf.created),
        "Id": shelf.uuid,
        "Items": [],
        "LastModified": convert_to_kobo_timestamp_string(shelf.last_modified),
        "Name": shelf.name,
        "Type": "UserTag"
    }
    for book_shelf in shelf.books:
        book = calibre_db.get_book(book_shelf.book_id)
        if not book:
            log.info("Book (id: %s) in BookShelf (id: %s) not found in book database",  book_shelf.book_id, shelf.id)
            continue
        tag["Items"].append(
            {
                "RevisionId": book.uuid,
                "Type": "ProductRevisionTagItem"
            }
        )
    return {"Tag": tag}


@csrf.exempt
@kobo.route("/v1/library/<book_uuid>/state", methods=["GET", "PUT"])
@requires_kobo_auth
def HandleStateRequest(book_uuid):
    book = calibre_db.get_book_by_uuid(book_uuid)
    if not book or not book.data:
        log.info("Book %s not found in database", book_uuid)
        return redirect_or_proxy_request()

    kobo_reading_state = get_or_create_reading_state(book.id)

    if request.method == "GET":
        return jsonify([get_kobo_reading_state_response(book, kobo_reading_state)])
    else:
        update_results_response = {"EntitlementId": book_uuid}

        try:
            request_data = request.json
            request_reading_state = request_data["ReadingStates"][0]

            request_bookmark = request_reading_state["CurrentBookmark"]
            if request_bookmark:
                current_bookmark = kobo_reading_state.current_bookmark
                current_bookmark.progress_percent = request_bookmark["ProgressPercent"]
                current_bookmark.content_source_progress_percent = request_bookmark["ContentSourceProgressPercent"]
                location = request_bookmark["Location"]
                if location:
                    current_bookmark.location_value = location["Value"]
                    current_bookmark.location_type = location["Type"]
                    current_bookmark.location_source = location["Source"]
                update_results_response["CurrentBookmarkResult"] = {"Result": "Success"}

            request_statistics = request_reading_state["Statistics"]
            if request_statistics:
                statistics = kobo_reading_state.statistics
                statistics.spent_reading_minutes = int(request_statistics["SpentReadingMinutes"])
                statistics.remaining_time_minutes = int(request_statistics["RemainingTimeMinutes"])
                update_results_response["StatisticsResult"] = {"Result": "Success"}

            request_status_info = request_reading_state["StatusInfo"]
            if request_status_info:
                book_read = kobo_reading_state.book_read_link
                new_book_read_status = get_ub_read_status(request_status_info["Status"])
                if new_book_read_status == ub.ReadBook.STATUS_IN_PROGRESS \
                        and new_book_read_status != book_read.read_status:
                    book_read.times_started_reading += 1
                    book_read.last_time_started_reading = datetime.now(timezone.utc)
                book_read.read_status = new_book_read_status
                update_results_response["StatusInfoResult"] = {"Result": "Success"}
        except (KeyError, TypeError, ValueError, StatementError):
            log.debug("Received malformed v1/library/<book_uuid>/state request.")
            ub.session.rollback()
            abort(400, description="Malformed request data is missing 'ReadingStates' key")

        ub.session.merge(kobo_reading_state)
        ub.session_commit()
        update_results_response["LastModified"] = convert_to_kobo_timestamp_string(kobo_reading_state.last_modified)
        update_results_response["PriorityTimestamp"] = convert_to_kobo_timestamp_string(kobo_reading_state.priority_timestamp)
        return jsonify({
            "RequestResult": "Success",
            "UpdateResults": [update_results_response],
        })


def get_read_status_for_kobo(ub_book_read):
    enum_to_string_map = {
        None: "ReadyToRead",
        ub.ReadBook.STATUS_UNREAD: "ReadyToRead",
        ub.ReadBook.STATUS_FINISHED: "Finished",
        ub.ReadBook.STATUS_IN_PROGRESS: "Reading",
    }
    return enum_to_string_map[ub_book_read.read_status]


def get_ub_read_status(kobo_read_status):
    string_to_enum_map = {
        None: None,
        "ReadyToRead": ub.ReadBook.STATUS_UNREAD,
        "Finished": ub.ReadBook.STATUS_FINISHED,
        "Reading": ub.ReadBook.STATUS_IN_PROGRESS,
    }
    return string_to_enum_map[kobo_read_status]


def get_or_create_reading_state(book_id):
    book_read = ub.session.query(ub.ReadBook).filter(ub.ReadBook.book_id == book_id,
                                                     ub.ReadBook.user_id == int(current_user.id)).one_or_none()
    if not book_read:
        book_read = ub.ReadBook(user_id=current_user.id, book_id=book_id)
    if not book_read.kobo_reading_state:
        kobo_reading_state = ub.KoboReadingState(user_id=book_read.user_id, book_id=book_id)
        kobo_reading_state.current_bookmark = ub.KoboBookmark()
        kobo_reading_state.statistics = ub.KoboStatistics()
        book_read.kobo_reading_state = kobo_reading_state
    ub.session.add(book_read)
    ub.session_commit()
    return book_read.kobo_reading_state


def get_kobo_reading_state_response(book, kobo_reading_state):
    return {
        "EntitlementId": book.uuid,
        "Created": convert_to_kobo_timestamp_string(book.timestamp),
        "LastModified": convert_to_kobo_timestamp_string(kobo_reading_state.last_modified),
        # AFAICT PriorityTimestamp is always equal to LastModified.
        "PriorityTimestamp": convert_to_kobo_timestamp_string(kobo_reading_state.priority_timestamp),
        "StatusInfo": get_status_info_response(kobo_reading_state.book_read_link),
        "Statistics": get_statistics_response(kobo_reading_state.statistics),
        "CurrentBookmark": get_current_bookmark_response(kobo_reading_state.current_bookmark),
    }


def get_status_info_response(book_read):
    resp = {
        "LastModified": convert_to_kobo_timestamp_string(book_read.last_modified),
        "Status": get_read_status_for_kobo(book_read),
        "TimesStartedReading": book_read.times_started_reading,
    }
    if book_read.last_time_started_reading:
        resp["LastTimeStartedReading"] = convert_to_kobo_timestamp_string(book_read.last_time_started_reading)
    return resp


def get_statistics_response(statistics):
    resp = {
        "LastModified": convert_to_kobo_timestamp_string(statistics.last_modified),
    }
    if statistics.spent_reading_minutes:
        resp["SpentReadingMinutes"] = statistics.spent_reading_minutes
    if statistics.remaining_time_minutes:
        resp["RemainingTimeMinutes"] = statistics.remaining_time_minutes
    return resp


def _clean_progress(value):
    """Return progress as int if it's a whole number, preserving Kobo device expectations."""
    if value is not None and value == int(value):
        return int(value)
    return value


def get_current_bookmark_response(current_bookmark):
    resp = {
        "LastModified": convert_to_kobo_timestamp_string(current_bookmark.last_modified),
    }
    if current_bookmark.progress_percent is not None:
        resp["ProgressPercent"] = _clean_progress(current_bookmark.progress_percent)
    if current_bookmark.content_source_progress_percent is not None:
        resp["ContentSourceProgressPercent"] = _clean_progress(current_bookmark.content_source_progress_percent)
    if current_bookmark.location_value:
        resp["Location"] = {
            "Value": current_bookmark.location_value,
            "Type": current_bookmark.location_type,
            "Source": current_bookmark.location_source,
        }
    return resp


@kobo.route("/<book_uuid>/<width>/<height>/<isGreyscale>/image.jpg", defaults={'Quality': ""})
@kobo.route("/<book_uuid>/<width>/<height>/<Quality>/<isGreyscale>/image.jpg")
@requires_kobo_auth
def HandleCoverImageRequest(book_uuid, width, height, Quality, isGreyscale):
    try:
        if int(height) > 1000:
            resolution = COVER_THUMBNAIL_LARGE
        elif int(height) > 500:
            resolution = COVER_THUMBNAIL_MEDIUM
        else:
            resolution = COVER_THUMBNAIL_SMALL
    except ValueError:
        log.error("Requested height %s of book %s is invalid" % (book_uuid, height))
        resolution = COVER_THUMBNAIL_SMALL
    book_cover = helper.get_book_cover_with_uuid(
        normalize_cover_image_id(book_uuid), resolution=resolution
    )
    if book_cover:
        log.debug("Serving local cover image of book %s" % book_uuid)
        return book_cover

    if not config.config_kobo_proxy:
        log.debug("Returning 404 for cover image of unknown book %s" % book_uuid)
        # additional proxy request make no sense, -> direct return
        return abort(404)

    log.debug("Redirecting request for cover image of unknown book %s to Kobo" % book_uuid)
    return redirect(KOBO_IMAGEHOST_URL +
                    "/{book_uuid}/{width}/{height}/false/image.jpg".format(book_uuid=book_uuid,
                                                                           width=width,
                                                                           height=height), 307)


@kobo.route("")
def TopLevelEndpoint():
    return make_response(jsonify({}))


@csrf.exempt
@kobo.route("/v1/library/<book_uuid>", methods=["DELETE"])
@requires_kobo_auth
def HandleBookDeletionRequest(book_uuid):
    log.info("Kobo book delete request received for book %s" % book_uuid)
    book = calibre_db.get_book_by_uuid(book_uuid)
    if not book:
        log.info("Book %s not found in database", book_uuid)
        return redirect_or_proxy_request()

    book_id = book.id
    is_archived = kobo_sync_status.change_archived_books(book_id, True)
    if is_archived:
        kobo_sync_status.remove_synced_book(book_id)
    return "", 204


# TODO: Implement the following routes
@csrf.exempt
@kobo.route("/v1/library/<dummy>", methods=["DELETE", "GET", "POST"])
@kobo.route("/v1/library/<dummy>/preview", methods=["POST"])
def HandleUnimplementedRequest(dummy=None):
    [limiter.limiter.clear(limit.limit, *limit.request_args) for limit in limiter.current_limits]
    log.debug("Unimplemented Library Request received: %s (request is forwarded to kobo if configured)",
              request.base_url)
    return redirect_or_proxy_request()


# TODO: Implement the following routes
@csrf.exempt
@kobo.route("/v1/user/loyalty/<dummy>", methods=["GET", "POST"])
@kobo.route("/v1/user/profile", methods=["GET", "POST"])
@kobo.route("/v1/user/wishlist", methods=["GET", "POST"])
@kobo.route("/v1/user/recommendations", methods=["GET", "POST"])
@kobo.route("/v1/analytics/<dummy>", methods=["GET", "POST"])
@kobo.route("/v1/assets", methods=["GET"])
def HandleUserRequest(dummy=None):
    [limiter.limiter.clear(limit.limit, *limit.request_args) for limit in limiter.current_limits]
    log.debug("Unimplemented User Request received: %s (request is forwarded to kobo if configured)", request.base_url)
    return redirect_or_proxy_request()


@csrf.exempt
@kobo.route("/v1/user/loyalty/benefits", methods=["GET"])
def handle_benefits():
    [limiter.limiter.clear(limit.limit, *limit.request_args) for limit in limiter.current_limits]
    if config.config_kobo_proxy:
        return redirect_or_proxy_request()
    else:
        return make_response(jsonify({"Benefits": {}}))


@csrf.exempt
@kobo.route("/v1/analytics/gettests", methods=["GET", "POST"])
def handle_getests():
    [limiter.limiter.clear(limit.limit, *limit.request_args) for limit in limiter.current_limits]
    if config.config_kobo_proxy:
        return redirect_or_proxy_request()
    else:
        testkey = request.headers.get("X-Kobo-userkey", "")
        return make_response(jsonify({"Result": "Success", "TestKey": testkey, "Tests": {}}))


def _kobo_store_identifier_for_book(book):
    """Return a mapped Kobo store identifier for a local book, or None."""
    if not book:
        return None
    try:
        row = (calibre_db.session.query(db.Identifiers.val)
               .filter(db.Identifiers.book == book.id)
               .filter(func.lower(db.Identifiers.type) == KOBO_IDENTIFIER_TYPE)
               .order_by(db.Identifiers.id)
               .first())
    except Exception as exc:
        log.debug("Failed to read Kobo store identifier for book %s: %s", book.id, exc)
        return None
    if not row:
        return None
    value = row[0]
    return value.strip() if isinstance(value, str) and value.strip() else None


def _proxy_mapped_kobo_product_request(product_id):
    """Proxy product requests to the mapped Kobo store ID when available.

    When a local book is linked to a Kobo store book via a ``kobo``
    identifier, product-related requests such as next-read and
    recommendations should use the store ID so Kobo can return the store
    edition's recommendations.
    """
    if not config.config_kobo_proxy or not product_id:
        return None

    path = request.path.rstrip("/")
    if not path.endswith(("/recommendations", "/nextread", "/related")):
        return None

    try:
        book = calibre_db.get_book_by_uuid(product_id)
    except Exception as exc:
        log.debug("Failed to find local book for mapped Kobo product request %s: %s",
                  product_id, exc)
        return None
    store_id = _kobo_store_identifier_for_book(book)
    if not store_id or store_id == product_id:
        return None

    store_url = get_store_url_for_current_request()
    product_segment = "/{}/".format(product_id)
    if product_segment not in store_url:
        return None
    store_url = store_url.replace(product_segment, "/{}/".format(store_id), 1)
    outgoing_headers = Headers(request.headers)
    outgoing_headers.remove("Host")
    try:
        store_response = requests.request(
            method=request.method,
            url=store_url,
            headers=outgoing_headers,
            data=request.get_data(),
            allow_redirects=False,
            timeout=(2, 10),
        )
    except Exception as ex:
        log.error_or_exception(
            "Failed to proxy mapped Kobo product request for {}: {}".format(product_id, ex))
        return make_response(jsonify({}))

    return _build_kobo_proxy_response(
        store_response.content, store_response.status_code, store_response.headers)


@csrf.exempt
@kobo.route("/v1/products/<dummy>/prices", methods=["GET", "POST"])
@kobo.route("/v1/products/<dummy>/recommendations", methods=["GET", "POST"])
@kobo.route("/v1/products/<dummy>/recommendations/", methods=["GET", "POST"])
@kobo.route("/v1/products/<dummy>/nextread", methods=["GET", "POST"])
@kobo.route("/v1/products/<dummy>/nextread/", methods=["GET", "POST"])
@kobo.route("/v1/products/<dummy>/related", methods=["GET", "POST"])
@kobo.route("/v1/products/<dummy>/related/", methods=["GET", "POST"])
@kobo.route("/v1/products/<dummy>/reviews", methods=["GET", "POST"])
@kobo.route("/v1/products/featured/<dummy>", methods=["GET", "POST"])
@kobo.route("/v1/products/featured/", methods=["GET", "POST"])
@kobo.route("/v1/products/books/external/<dummy>", methods=["GET", "POST"])
@kobo.route("/v1/products/books/series/<dummy>", methods=["GET", "POST"])
@kobo.route("/v1/products/books/<dummy>", methods=["GET", "POST"])
@kobo.route("/v1/products/books/<dummy>/", methods=["GET", "POST"])
@kobo.route("/v1/products/dailydeal", methods=["GET", "POST"])
@kobo.route("/v1/products/deals", methods=["GET", "POST"])
@kobo.route("/v1/products", methods=["GET", "POST"])
@kobo.route("/v1/products/<path:dummy>", methods=["GET", "POST"])
@kobo.route("/v1/products/<path:dummy>/", methods=["GET", "POST"])
@kobo.route("/v1/affiliate", methods=["GET", "POST"])
@kobo.route("/v1/deals", methods=["GET", "POST"])
def HandleProductsRequest(dummy=None):
    [limiter.limiter.clear(limit.limit, *limit.request_args) for limit in limiter.current_limits]
    log.debug("Unimplemented Products Request received: %s (request is forwarded to kobo if configured)",
              request.base_url)
    if dummy:
        mapped_response = _proxy_mapped_kobo_product_request(dummy)
        if mapped_response is not None:
            return mapped_response
    return redirect_or_proxy_request()


def make_calibre_web_auth_response():
    # As described in kobo_auth.py, CalibreWeb doesn't make use practical use of this auth/device API call for
    # authentation (nor for authorization). We return a dummy response just to keep the device happy.
    content = request.get_json()
    AccessToken = base64.b64encode(os.urandom(24)).decode('utf-8')
    RefreshToken = base64.b64encode(os.urandom(24)).decode('utf-8')
    return make_response(
        jsonify(
            {
                "AccessToken": AccessToken,
                "RefreshToken": RefreshToken,
                "TokenType": "Bearer",
                "TrackingId": str(uuid.uuid4()),
                "UserKey": content.get('UserKey', ""),
            }
        )
    )


@csrf.exempt
@kobo.route("/v1/auth/refresh", methods=["POST"])
@kobo.route("/v1/auth/device", methods=["POST"])
@requires_kobo_auth
def HandleAuthRequest():
    log.debug('Kobo Auth request')
    if config.config_kobo_proxy:
        try:
            return redirect_or_proxy_request(auth=True)
        except Exception:
            log.error("Failed to receive or parse response from Kobo's auth endpoint. Falling back to un-proxied mode.")
    return make_calibre_web_auth_response()


@kobo.route("/v1/initialization")
@requires_kobo_auth
def HandleInitRequest():
    log.info('Init')

    kobo_resources = None
    if config.config_kobo_proxy:
        try:
            store_response = make_request_to_kobo_store()
            store_response_json = store_response.json()
            if "Resources" in store_response_json:
                kobo_resources = store_response_json["Resources"]
            else:
                # HACK: This should maybe only happen when we get an "expired token" response?
                return _build_kobo_proxy_response(
                    store_response.content, store_response.status_code, store_response.headers)
        except Exception:
            log.error("Failed to receive or parse response from Kobo's init endpoint. Falling back to un-proxied mode.")
    if not kobo_resources:
        kobo_resources = NATIVE_KOBO_RESOURCES()

    if not current_app.wsgi_app.is_proxied:
        log.debug('Kobo: Received unproxied request, changed request port to external server port')
        if ':' in request.host and not request.host.endswith(']'):
            host = "".join(request.host.split(':')[:-1])
        else:
            host = request.host
        calibre_web_url = "{url_scheme}://{url_base}:{url_port}".format(
            url_scheme=request.scheme,
            url_base=host,
            url_port=config.config_external_port
        )
        log.debug('Kobo: Received unproxied request, changed request url to %s', calibre_web_url)
        kobo_resources["image_host"] = calibre_web_url
        kobo_resources["image_url_quality_template"] = unquote(calibre_web_url +
                                                               url_for("kobo.HandleCoverImageRequest",
                                                                       auth_token=get_auth_token(),
                                                                       book_uuid="{ImageId}",
                                                                       width="{width}",
                                                                       height="{height}",
                                                                       Quality='{Quality}',
                                                                       isGreyscale='isGreyscale'))
        kobo_resources["image_url_template"] = unquote(calibre_web_url +
                                                       url_for("kobo.HandleCoverImageRequest",
                                                               auth_token=get_auth_token(),
                                                               book_uuid="{ImageId}",
                                                               width="{width}",
                                                               height="{height}",
                                                               isGreyscale='false'))
        kobo_resources["library_sync"] = calibre_web_url + url_for("kobo.HandleSyncRequest",
                                                                    auth_token=kobo_auth.get_auth_token())
    else:
        kobo_resources["image_host"] = url_for("web.index", _external=True).strip("/")
        kobo_resources["image_url_quality_template"] = unquote(url_for("kobo.HandleCoverImageRequest",
                                                                       auth_token=get_auth_token(),
                                                                       book_uuid="{ImageId}",
                                                                       width="{width}",
                                                                       height="{height}",
                                                                       Quality='{Quality}',
                                                                       isGreyscale='isGreyscale',
                                                                       _external=True))
        kobo_resources["image_url_template"] = unquote(url_for("kobo.HandleCoverImageRequest",
                                                               auth_token=get_auth_token(),
                                                               book_uuid="{ImageId}",
                                                               width="{width}",
                                                               height="{height}",
                                                               isGreyscale='false',
                                                               _external=True))
        kobo_resources["library_sync"] = url_for("kobo.HandleSyncRequest",
                                                  auth_token=kobo_auth.get_auth_token(),
                                                  _external=True)

    response = make_response(jsonify({"Resources": kobo_resources}))
    response.headers["x-kobo-apitoken"] = "e30="

    return response


@kobo.route("/download/<book_id>/<book_format>")
@requires_kobo_auth
@download_required
def download_book(book_id, book_format):
    return get_download_link(book_id, book_format, "kobo")


def NATIVE_KOBO_RESOURCES():
    kobo_file = os.path.join(BASE_DIR, "kobo_resources.txt")
    try:
        if os.path.isfile(kobo_file):
            with open(kobo_file, "r") as f:
                lines = f.read()
            return json.loads(lines)
    except Exception as e:
        log.error(e)
    return {
        "account_page": "https://www.kobo.com/account/settings",
        "account_page_rakuten": "https://my.rakuten.co.jp/",
        "add_device": "https://storeapi.kobo.com/v1/user/add-device",
        "add_entitlement": "https://storeapi.kobo.com/v1/library/{RevisionIds}",
        "affiliaterequest": "https://storeapi.kobo.com/v1/affiliate",
        "assets": "https://storeapi.kobo.com/v1/assets",
        "audiobook": "https://storeapi.kobo.com/v1/products/audiobooks/{ProductId}",
        "audiobook_detail_page": "https://www.kobo.com/{region}/{language}/audiobook/{slug}",
        "audiobook_landing_page": "https://www.kobo.com/{region}/{language}/audiobooks",
        "audiobook_preview": "https://storeapi.kobo.com/v1/products/audiobooks/{Id}/preview",
        "audiobook_purchase_withcredit": "https://storeapi.kobo.com/v1/store/audiobook/{Id}",
        "audiobook_subscription_orange_deal_inclusion_url": "https://authorize.kobo.com/inclusion",
        "authorproduct_recommendations": "https://storeapi.kobo.com/v1/products/books/authors/recommendations",
        "autocomplete": "https://storeapi.kobo.com/v1/products/autocomplete",
        "blackstone_header": {
            "key": "x-amz-request-payer",
            "value": "requester"
        },
        "book": "https://storeapi.kobo.com/v1/products/books/{ProductId}",
        "book_detail_page": "https://www.kobo.com/{region}/{language}/ebook/{slug}",
        "book_detail_page_rakuten": "http://books.rakuten.co.jp/rk/{crossrevisionid}",
        "book_landing_page": "https://www.kobo.com/ebooks",
        "book_subscription": "https://storeapi.kobo.com/v1/products/books/subscriptions",
        "browse_history": "https://storeapi.kobo.com/v1/user/browsehistory",
        "categories": "https://storeapi.kobo.com/v1/categories",
        "categories_page": "https://www.kobo.com/ebooks/categories",
        "category": "https://storeapi.kobo.com/v1/categories/{CategoryId}",
        "category_featured_lists": "https://storeapi.kobo.com/v1/categories/{CategoryId}/featured",
        "category_products": "https://storeapi.kobo.com/v1/categories/{CategoryId}/products",
        "checkout_borrowed_book": "https://storeapi.kobo.com/v1/library/borrow",
        "client_authd_referral": "https://authorize.kobo.com/api/AuthenticatedReferral/client/v1/getLink",
        "configuration_data": "https://storeapi.kobo.com/v1/configuration",
        "content_access_book": "https://storeapi.kobo.com/v1/products/books/{ProductId}/access",
        "customer_care_live_chat": "https://v2.zopim.com/widget/livechat.html?key=Y6gwUmnu4OATxN3Tli4Av9bYN319BTdO",
        "daily_deal": "https://storeapi.kobo.com/v1/products/dailydeal",
        "deals": "https://storeapi.kobo.com/v1/deals",
        "delete_entitlement": "https://storeapi.kobo.com/v1/library/{Ids}",
        "delete_tag": "https://storeapi.kobo.com/v1/library/tags/{TagId}",
        "delete_tag_items": "https://storeapi.kobo.com/v1/library/tags/{TagId}/items/delete",
        "device_auth": "https://storeapi.kobo.com/v1/auth/device",
        "device_refresh": "https://storeapi.kobo.com/v1/auth/refresh",
        "dictionary_host": "https://ereaderfiles.kobo.com",
        "discovery_host": "https://discovery.kobobooks.com",
        "ereaderdevices": "https://storeapi.kobo.com/v2/products/EReaderDeviceFeeds",
        "eula_page": "https://www.kobo.com/termsofuse?style=onestore",
        "exchange_auth": "https://storeapi.kobo.com/v1/auth/exchange",
        "external_book": "https://storeapi.kobo.com/v1/products/books/external/{Ids}",
        "facebook_sso_page": "https://authorize.kobo.com/signin/provider/Facebook/login?returnUrl=http://kobo.com/",
        "featured_list": "https://storeapi.kobo.com/v1/products/featured/{FeaturedListId}",
        "featured_lists": "https://storeapi.kobo.com/v1/products/featured",
        "free_books_page": {
            "EN": "https://www.kobo.com/{region}/{language}/p/free-ebooks",
            "FR": "https://www.kobo.com/{region}/{language}/p/livres-gratuits",
            "IT": "https://www.kobo.com/{region}/{language}/p/libri-gratuiti",
            "NL": "https://www.kobo.com/{region}/{language}/List/bekijk-het-overzicht-van-gratis-ebooks/QpkkVWnUw8sxmgjSlCbJRg",
            "PT": "https://www.kobo.com/{region}/{language}/p/livros-gratis"
        },
        "fte_feedback": "https://storeapi.kobo.com/v1/products/ftefeedback",
        "funnel_metrics": "https://storeapi.kobo.com/v1/funnelmetrics",
        "get_download_keys": "https://storeapi.kobo.com/v1/library/downloadkeys",
        "get_download_link": "https://storeapi.kobo.com/v1/library/downloadlink",
        "get_tests_request": "https://storeapi.kobo.com/v1/analytics/gettests",
        "giftcard_epd_redeem_url": "https://www.kobo.com/{storefront}/{language}/redeem-ereader",
        "giftcard_redeem_url": "https://www.kobo.com/{storefront}/{language}/redeem",
        "gpb_flow_enabled": "False",
        "help_page": "http://www.kobo.com/help",
        "image_host": "//cdn.kobo.com/book-images/",
        "image_url_quality_template": "https://cdn.kobo.com/book-images/{ImageId}/{Width}/{Height}/{Quality}/{IsGreyscale}/image.jpg",
        "image_url_template": "https://cdn.kobo.com/book-images/{ImageId}/{Width}/{Height}/false/image.jpg",
        "instapaper_enabled": "True",
        "instapaper_env_url": "https://www.instapaper.com/api/kobo",
        "instapaper_link_account_start": "https://authorize.kobo.com/{region}/{language}/linkinstapaper",
        "kobo_audiobooks_credit_redemption": "False",
        "kobo_audiobooks_enabled": "True",
        "kobo_audiobooks_orange_deal_enabled": "False",
        "kobo_audiobooks_subscriptions_enabled": "False",
        "kobo_display_price": "True",
        "kobo_dropbox_link_account_enabled": "False",
        "kobo_google_tax": "False",
        "kobo_googledrive_link_account_enabled": "False",
        "kobo_nativeborrow_enabled": "False",
        "kobo_onedrive_link_account_enabled": "False",
        "kobo_onestorelibrary_enabled": "False",
        "kobo_privacyCentre_url": "https://www.kobo.com/privacy",
        "kobo_redeem_enabled": "True",
        "kobo_shelfie_enabled": "False",
        "kobo_subscriptions_enabled": "True",
        "kobo_superpoints_enabled": "True",
        "kobo_wishlist_enabled": "True",
        "library_book": "https://storeapi.kobo.com/v1/user/library/books/{LibraryItemId}",
        "library_items": "https://storeapi.kobo.com/v1/user/library",
        "library_metadata": "https://storeapi.kobo.com/v1/library/{Ids}/metadata",
        "library_prices": "https://storeapi.kobo.com/v1/user/library/previews/prices",
        "library_search": "https://storeapi.kobo.com/v1/library/search",
        "library_sync": "https://storeapi.kobo.com/v1/library/sync",
        "love_dashboard_page": "https://www.kobo.com/{region}/{language}/kobosuperpoints",
        "love_points_redemption_page": "https://www.kobo.com/{region}/{language}/KoboSuperPointsRedemption?productId={ProductId}",
        "magazine_landing_page": "https://www.kobo.com/emagazines",
        "more_sign_in_options": "https://authorize.kobo.com/signin?returnUrl=http://kobo.com/#allProviders",
        "notebooks": "https://storeapi.kobo.com/api/internal/notebooks",
        "notifications_registration_issue": "https://storeapi.kobo.com/v1/notifications/registration",
        "oauth_host": "https://oauth.kobo.com",
        "password_retrieval_page": "https://www.kobo.com/passwordretrieval.html",
        "personalizedrecommendations": "https://storeapi.kobo.com/v2/users/personalizedrecommendations",
        "pocket_link_account_start": "https://authorize.kobo.com/{region}/{language}/linkpocket",
        "post_analytics_event": "https://storeapi.kobo.com/v1/analytics/event",
        "ppx_purchasing_url": "https://purchasing.kobo.com",
        "privacy_page": "https://www.kobo.com/privacypolicy?style=onestore",
        "product_nextread": "https://storeapi.kobo.com/v1/products/{ProductIds}/nextread",
        "product_prices": "https://storeapi.kobo.com/v1/products/{ProductIds}/prices",
        "product_recommendations": "https://storeapi.kobo.com/v1/products/{ProductId}/recommendations",
        "product_reviews": "https://storeapi.kobo.com/v1/products/{ProductIds}/reviews",
        "products": "https://storeapi.kobo.com/v1/products",
        "productsv2": "https://storeapi.kobo.com/v2/products",
        "provider_external_sign_in_page": "https://authorize.kobo.com/ExternalSignIn/{providerName}?returnUrl=http://kobo.com/",
        "quickbuy_checkout": "https://storeapi.kobo.com/v1/store/quickbuy/{PurchaseId}/checkout",
        "quickbuy_create": "https://storeapi.kobo.com/v1/store/quickbuy/purchase",
        "rakuten_token_exchange": "https://storeapi.kobo.com/v1/auth/rakuten_token_exchange",
        "rating": "https://storeapi.kobo.com/v1/products/{ProductId}/rating/{Rating}",
        "reading_services_host": "https://readingservices.kobo.com",
        "reading_state": "https://storeapi.kobo.com/v1/library/{Ids}/state",
        "redeem_interstitial_page": "https://www.kobo.com",
        "registration_page": "https://authorize.kobo.com/signup?returnUrl=http://kobo.com/",
        "related_items": "https://storeapi.kobo.com/v1/products/{Id}/related",
        "remaining_book_series": "https://storeapi.kobo.com/v1/products/books/series/{SeriesId}",
        "rename_tag": "https://storeapi.kobo.com/v1/library/tags/{TagId}",
        "review": "https://storeapi.kobo.com/v1/products/reviews/{ReviewId}",
        "review_sentiment": "https://storeapi.kobo.com/v1/products/reviews/{ReviewId}/sentiment/{Sentiment}",
        "shelfie_recommendations": "https://storeapi.kobo.com/v1/user/recommendations/shelfie",
        "sign_in_page": "https://authorize.kobo.com/signin?returnUrl=http://kobo.com/",
        "social_authorization_host": "https://social.kobobooks.com:8443",
        "social_host": "https://social.kobobooks.com",
        "store_home": "www.kobo.com/{region}/{language}",
        "store_host": "www.kobo.com",
        "store_newreleases": "https://www.kobo.com/{region}/{language}/List/new-releases/961XUjtsU0qxkFItWOutGA",
        "store_search": "https://www.kobo.com/{region}/{language}/Search?Query={query}",
        "store_top50": "https://www.kobo.com/{region}/{language}/ebooks/Top",
        "subs_landing_page": "https://www.kobo.com/{region}/{language}/plus",
        "subs_management_page": "https://www.kobo.com/{region}/{language}/account/subscriptions",
        "subs_plans_page": "https://www.kobo.com/{region}/{language}/plus/plans",
        "subs_purchase_buy_templated": "https://www.kobo.com/{region}/{language}/Checkoutoption/{ProductId}/{TierId}",
        "tag_items": "https://storeapi.kobo.com/v1/library/tags/{TagId}/Items",
        "tags": "https://storeapi.kobo.com/v1/library/tags",
        "taste_profile": "https://storeapi.kobo.com/v1/products/tasteprofile",
        "terms_of_sale_page": "https://authorize.kobo.com/{region}/{language}/terms/termsofsale",
        "update_accessibility_to_preview": "https://storeapi.kobo.com/v1/library/{EntitlementIds}/preview",
        "use_one_store": "True",
        "user_loyalty_benefits": "https://storeapi.kobo.com/v1/user/loyalty/benefits",
        "user_platform": "https://storeapi.kobo.com/v1/user/platform",
        "user_profile": "https://storeapi.kobo.com/v1/user/profile",
        "user_ratings": "https://storeapi.kobo.com/v1/user/ratings",
        "user_recommendations": "https://storeapi.kobo.com/v1/user/recommendations",
        "user_reviews": "https://storeapi.kobo.com/v1/user/reviews",
        "user_wishlist": "https://storeapi.kobo.com/v1/user/wishlist",
        "userguide_host": "https://ereaderfiles.kobo.com",
        "wishlist_page": "https://www.kobo.com/{region}/{language}/account/wishlist"
    }
