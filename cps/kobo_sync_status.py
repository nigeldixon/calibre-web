# -*- coding: utf-8 -*-

#  This file is part of the Calibre-Web (https://github.com/janeczku/calibre-web)
#    Copyright (C) 2021 OzzieIsaacs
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


from .cw_login import current_user
from . import ub
from datetime import datetime, timezone
from sqlalchemy.sql.expression import or_, and_, true
# from sqlalchemy import exc


# Add the current book id to kobo_synced_books table for current user, if entry is already present,
# do nothing (safety precaution)
def add_synced_books(book_id):
    is_present = ub.session.query(ub.KoboSyncedBooks).filter(ub.KoboSyncedBooks.book_id == book_id)\
        .filter(ub.KoboSyncedBooks.user_id == current_user.id).count()
    if not is_present:
        synced_book = ub.KoboSyncedBooks()
        synced_book.user_id = current_user.id
        synced_book.book_id = book_id
        ub.session.add(synced_book)
        ub.session_commit()


# Track the gap between the two Kobo entitlement messages needed to replace a
# downloaded file: Preview clears it, then the next sync sends Full to fetch it.
def _filter_device(query, model, device_key):
    if device_key is None:
        return query
    column = getattr(model, "device_id", None)
    if column is None:
        return query
    return query.filter(column == device_key)


def pending_redownload_ids(device_key=None):
    session = getattr(ub, "session", None)
    model = getattr(ub, "KoboPendingRedownload", None)
    if session is None or model is None:
        return set()
    query = session.query(model).filter(model.user_id == current_user.id)
    return {row.book_id for row in _filter_device(query, model, device_key)}


def mark_pending_redownload(book_id, device_key=None):
    model = getattr(ub, "KoboPendingRedownload", None)
    if getattr(ub, "session", None) is None or model is None:
        return
    device_key = device_key or ''
    if book_id in pending_redownload_ids(device_key):
        return
    pending = model()
    pending.user_id = current_user.id
    pending.book_id = book_id
    pending.device_id = device_key
    ub.session.add(pending)
    ub.session_commit()


def consume_pending_redownload(book_id, device_key=None):
    session = getattr(ub, "session", None)
    model = getattr(ub, "KoboPendingRedownload", None)
    if session is None or model is None:
        return
    query = session.query(model)\
        .filter(model.book_id == book_id)\
        .filter(model.user_id == current_user.id)
    query = _filter_device(query, model, device_key)
    query.delete()
    ub.session_commit()


def _sync_state_query(device_key=None):
    session = getattr(ub, "session", None)
    model = getattr(ub, "KoboDeviceSyncState", None)
    if session is None or model is None:
        return None, None
    query = session.query(model).filter(model.user_id == current_user.id)
    return session, _filter_device(query, model, device_key)


def continuation_token(device_key=None, request_token=""):
    """Return the advanced token for a device replaying the same request token."""
    if not request_token:
        return ""
    session, query = _sync_state_query(device_key)
    if query is None:
        return ""
    row = query.filter_by(request_token=request_token).first()
    return row.response_token if row else ""


def latest_continuation_token(device_key=None):
    """Return the newest cursor saved for this device, whatever token was replayed."""
    session, query = _sync_state_query(device_key)
    if query is None:
        return ""
    row = query.order_by(ub.KoboDeviceSyncState.id.desc()).first()
    return row.response_token if row else ""


def save_continuation_token(device_key=None, request_token="", response_token=""):
    """Remember the cursor emitted for the token the device keeps replaying."""
    session, query = _sync_state_query(device_key)
    if query is None or not request_token or not response_token:
        return
    row = query.filter_by(request_token=request_token).first()
    if row is None:
        row = ub.KoboDeviceSyncState()
        row.user_id = current_user.id
        row.device_id = device_key or ''
        row.request_token = request_token
        session.add(row)
    row.response_token = response_token
    ub.session_commit()


def clear_continuation_tokens(device_key=None):
    """Drop continuation cursors, e.g. after a foreign token triggers a reset."""
    session, query = _sync_state_query(device_key)
    if query is None:
        return
    query.delete()
    ub.session_commit()


def clear_all_continuation_tokens(user_id, session=None):
    """Drop every continuation cursor for a user after a forced full sync."""
    model = getattr(ub, "KoboDeviceSyncState", None)
    active_session = session or getattr(ub, "session", None)
    if model is None or active_session is None:
        return
    active_session.query(model).filter(model.user_id == user_id).delete()
    if session is None:
        ub.session_commit()


# Select all entries of current book in kobo_synced_books table, which are from current user and delete them
def remove_synced_book(book_id, all=False, session=None):
    if not all:
        user = ub.KoboSyncedBooks.user_id == current_user.id
    else:
        user = true()
    if not session:
        ub.session.query(ub.KoboSyncedBooks).filter(ub.KoboSyncedBooks.book_id == book_id).filter(user).delete()
        ub.session_commit()
    else:
        session.query(ub.KoboSyncedBooks).filter(ub.KoboSyncedBooks.book_id == book_id).filter(user).delete()
        ub.session_commit(_session=session)


# If state == none, it will toggle the archive state of the passed book_id. 
# state = true archives it, state = false unarchives it
def change_archived_books(book_id, state=None, message=None):
    archived_book = ub.session.query(ub.ArchivedBook).filter(and_(ub.ArchivedBook.user_id == int(current_user.id),
                                                                  ub.ArchivedBook.book_id == book_id)).first()
    if not archived_book: # and (state == True or state == None):
        archived_book = ub.ArchivedBook(user_id=current_user.id, book_id=book_id)

    archived_book.is_archived = state if state != None else not archived_book.is_archived
    archived_book.last_modified = datetime.now(timezone.utc)        # toDo. Check utc timestamp

    ub.session.merge(archived_book)
    ub.session_commit(message)
    return archived_book.is_archived


# select all books which are synced by the current user and do not belong to a synced shelf and set them to archive
# select all shelves from current user which are synced and do not belong to the "only sync" shelves
def update_on_sync_shelfs(user_id):
    books_to_archive = (ub.session.query(ub.KoboSyncedBooks)
                        .join(ub.BookShelf, ub.KoboSyncedBooks.book_id == ub.BookShelf.book_id, isouter=True)
                        .join(ub.Shelf, ub.Shelf.user_id == user_id, isouter=True)
                        .filter(or_(ub.Shelf.kobo_sync == 0, ub.Shelf.kobo_sync==None))
                        .filter(ub.KoboSyncedBooks.user_id == user_id).all())
    for b in books_to_archive:
        change_archived_books(b.book_id, True)
        ub.session.query(ub.KoboSyncedBooks) \
            .filter(ub.KoboSyncedBooks.book_id == b.book_id) \
            .filter(ub.KoboSyncedBooks.user_id == user_id).delete()
        ub.session_commit()

    # Search all shelf which are currently not synced
    shelves_to_archive = ub.session.query(ub.Shelf).filter(ub.Shelf.user_id == user_id).filter(
        ub.Shelf.kobo_sync == 0).all()
    for a in shelves_to_archive:
        ub.session.add(ub.ShelfArchive(uuid=a.uuid, user_id=user_id))
        ub.session_commit()
