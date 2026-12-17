# -*- coding: utf-8 -*-

#  This file is part of the Calibre-Web (https://github.com/janeczku/calibre-web)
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

"""Import Kobo store purchases into the local Calibre library.

The Kobo store sync carries the metadata of every entitlement, and either the
URL Nickel would use to download the book or the product id needed to ask the
store's content-access endpoint for it. When the optional store-import feature
is enabled, a full entitlement is captured from the sync response and handed to
the background task queue. The task downloads the bytes exactly as the store
serves them, creates the Calibre book record and links it to the store book
with a ``kobo`` identifier. The existing sync de-duplication then suppresses
the store copy on the next request.

The downloaded file is never unpacked, converted or modified: DRM-protected
store files must stay byte-identical so the device remains able to read them
with its own keys.
"""

import os
import re
import tempfile
import threading
from datetime import datetime, timezone
from urllib.parse import quote, urljoin, urlsplit

import requests
from flask import has_request_context
from sqlalchemy import func

from . import calibre_db, config, db, helper, isoLanguages, logger
from .services.worker import CalibreTask, WorkerThread

log = logger.create()

KOBO_IDENTIFIER_TYPE = "kobo"
KOBO_STOREAPI_URL = "https://storeapi.kobo.com/"
KOBO_CONTENT_ACCESS_URL = KOBO_STOREAPI_URL + "v1/products/books/{}/access"
KOBO_IMAGE_URL = "https://cdn.kobo.com/book-images/{image_id}/{width}/{height}/false/image.jpg"

# Store formats in the order we prefer them. KEPUB is the format Nickel can
# display with its own reading features, so it wins over the plain EPUB entry.
# PDF is deliberately absent: Calibre-Web's Kobo sync only offers KEPUB/EPUB,
# so a PDF-only purchase could never replace the store copy on the device.
_FORMAT_PREFERENCE = {
    "KEPUB": 0,
    "EPUB3": 1,
    "EPUB": 2,
    "EPUB3FL": 3,
}
_FORMAT_EXTENSIONS = {
    "KEPUB": "kepub",
    "EPUB": "epub",
    "EPUB3": "epub",
    "EPUB3FL": "epub",
}
_KOBO_SYNC_FORMATS = {"KEPUB": "KEPUB", "EPUB": "EPUB", "EPUB3": "EPUB", "EPUB3FL": "EPUB"}
_STORE_WRAPPER_KEYS = ("NewEntitlement", "ChangedEntitlement")
_HEADER_ALLOWLIST = (
    "authorization",
    "user-agent",
    "accept",
    "accept-language",
    "x-kobo-userkey",
    "x-kobo-deviceid",
    "x-kobo-devicemodel",
    "x-kobo-deviceos",
    "x-kobo-deviceosversion",
    "x-kobo-appversion",
    "x-kobo-platformid",
    "x-kobo-serialnumber",
    "x-kobo-affiliatename",
)

# Entitlements currently being imported in this process. The sync endpoint can
# be called again while a download is still running; without this guard the
# same store book would be imported twice.
_in_flight = set()
_in_flight_lock = threading.Lock()


def _normalize_text(value):
    if not isinstance(value, str):
        return ""
    return value.strip()


def _normalize_store_id(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def _entitlement_ids(metadata, entitlement):
    ids = []
    for source in (entitlement, metadata):
        if not isinstance(source, dict):
            continue
        for key in ("Id", "EntitlementId", "RevisionId"):
            value = _normalize_store_id(source.get(key))
            if value and value not in ids:
                ids.append(value)
    return ids


def _select_download_url(metadata):
    """Choose the store download entry Nickel would use for this book."""
    downloads = metadata.get("DownloadUrls")
    if not isinstance(downloads, list):
        downloads = metadata.get("ContentUrls")
    if not isinstance(downloads, list):
        return None

    candidates = []
    for entry in downloads:
        if not isinstance(entry, dict):
            continue
        url = _normalize_text(entry.get("Url") or entry.get("DownloadUrl"))
        if not url:
            continue
        drm = _normalize_text(entry.get("DrmType") or entry.get("DRMType"))
        if drm.lower() == "adobedrm":
            # Adobe DRM is an .acsm licence, not a readable book file.
            continue
        book_format = _normalize_text(entry.get("Format") or entry.get("UrlFormat")).upper()
        if book_format not in _FORMAT_EXTENSIONS:
            # An unknown format can still be attached when the URL makes the
            # file type obvious. Otherwise the local book would be unusable.
            lower_url = url.lower()
            if "kepub" in lower_url:
                book_format = "KEPUB"
            else:
                match = re.search(r"\.([a-z0-9]{2,5})(?:[?#]|$)", url, re.IGNORECASE)
                if not match or match.group(1).lower() not in _FORMAT_EXTENSIONS.values():
                    continue
                book_format = next(
                    name for name, extension in _FORMAT_EXTENSIONS.items()
                    if extension == match.group(1).lower()
                )
        rank = _FORMAT_PREFERENCE.get(book_format, len(_FORMAT_PREFERENCE))
        candidates.append((rank, book_format, entry, url))

    if not candidates:
        return None

    _, book_format, entry, url = sorted(candidates, key=lambda item: item[0])[0]

    return {
        "format": book_format,
        "extension": _FORMAT_EXTENSIONS[book_format],
        "url": urljoin(KOBO_STOREAPI_URL, url),
        "drm": _normalize_text(entry.get("DrmType") or entry.get("DRMType")) or None,
    }


def _author_names(metadata):
    names = []
    seen = set()

    def add_name(value):
        name = _normalize_text(value)
        if name and name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)

    contributors = metadata.get("Contributors")
    if isinstance(contributors, str):
        contributors = [contributors]
    if isinstance(contributors, list):
        for contributor in contributors:
            if isinstance(contributor, dict):
                add_name(contributor.get("Name"))
            else:
                add_name(contributor)

    roles = metadata.get("ContributorRoles")
    if isinstance(roles, list):
        for role in roles:
            if isinstance(role, dict):
                add_name(role.get("Name"))

    add_name(metadata.get("Author"))
    return names


def _series_details(metadata):
    series = metadata.get("Series")
    if not isinstance(series, dict):
        return None, None
    name = _normalize_text(series.get("Name"))
    if not name:
        return None, None
    number = series.get("Number")
    if number is None:
        number = series.get("NumberFloat")
    if isinstance(number, (int, float)):
        number = str(number)
    elif isinstance(number, str):
        number = number.strip()
    else:
        number = None
    return name, number


def _publisher_name(metadata):
    publisher = metadata.get("Publisher")
    if isinstance(publisher, dict):
        return _normalize_text(publisher.get("Name"))
    return _normalize_text(publisher)


def _language_code(metadata):
    language = _normalize_text(metadata.get("Language"))
    if not language:
        return None
    language = language.replace("_", "-").split("-")[0].lower()
    try:
        record = (isoLanguages.get(part3=language) if len(language) == 3
                  else isoLanguages.get(part1=language))
    except Exception:
        return None
    if record is None:
        return None
    # Calibre stores the three-letter ISO code, and Kobo sync converts it back
    # with ``isoLanguages.get(part3=...)`` when building the entitlement.
    return getattr(record, "part3", None) or language


def _publication_date(metadata):
    value = _normalize_text(metadata.get("PublicationDate"))
    if not value:
        return db.Books.DEFAULT_PUBDATE
    value = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return db.Books.DEFAULT_PUBDATE
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _external_identifiers(metadata):
    identifiers = []
    external_ids = metadata.get("ExternalIds")
    if isinstance(external_ids, list):
        for external in external_ids:
            if not isinstance(external, dict):
                continue
            name = _normalize_text(external.get("Name")).lower()
            value = _normalize_text(external.get("Value"))
            if name and value:
                identifiers.append((value, name))
    elif isinstance(external_ids, dict):
        for name, value in external_ids.items():
            name = _normalize_text(name).lower()
            value = _normalize_text(value)
            if name and value:
                identifiers.append((value, name))
    return identifiers


def _cover_image_url(metadata):
    if not isinstance(metadata, dict):
        return None
    images = metadata.get("Images")
    if isinstance(images, list):
        for image in images:
            if not isinstance(image, dict):
                continue
            url = _normalize_text(image.get("ImageUrl") or image.get("Url"))
            if url:
                return url
    image_id = _normalize_text(metadata.get("CoverImageId") or metadata.get("ImageId"))
    if image_id:
        return KOBO_IMAGE_URL.format(
            image_id=quote(image_id, safe=""),
            width=1650, height=2200)
    return None


def _download_cover(metadata, headers, destination):
    url = _cover_image_url(metadata)
    if not url:
        return False
    try:
        response = requests.get(url, headers=_download_headers(url, headers),
                                timeout=(5, 20), allow_redirects=True)
        if response.status_code != 200 or not response.content:
            return False
        content_type = (response.headers.get("content-type") or "").lower()
        if content_type and not content_type.startswith("image/"):
            return False
        with open(destination, "wb") as cover_file:
            cover_file.write(response.content)
        return True
    except Exception as exc:
        log.debug("Kobo: could not download cover for '%s': %s",
                  metadata.get("Title"), exc)
        try:
            if os.path.exists(destination):
                os.unlink(destination)
        except OSError:
            pass
        return False


def _candidate_from_payload(payload):
    if not isinstance(payload, dict):
        return None
    metadata = payload.get("BookMetadata")
    entitlement = payload.get("BookEntitlement")
    if not isinstance(metadata, dict) or not isinstance(entitlement, dict):
        return None

    accessibility = _normalize_text(entitlement.get("Accessibility")) or "Full"
    if accessibility.lower() != "full":
        return None

    ids = _entitlement_ids(metadata, entitlement)
    if not ids:
        return None

    title = _normalize_text(metadata.get("Title"))
    if not title:
        return None

    # Store sync responses do not always embed the download URL; the device
    # normally asks the content-access endpoint for it. Keep the candidate and
    # resolve the URL in the background task when it is missing here.
    product_id = (_normalize_store_id(metadata.get("RevisionId"))
                  or _normalize_store_id(metadata.get("Id"))
                  or ids[0])

    return {
        "entitlement_id": ids[0],
        "store_ids": ids,
        "metadata": metadata,
        "download": _select_download_url(metadata),
        "product_id": product_id,
        "title": title,
    }


def extract_store_import_candidates(store_results):
    """Return full, downloadable store entitlements from a sync response."""
    if not isinstance(store_results, (list, tuple)):
        return []

    candidates = []
    seen = set()
    for item in store_results:
        if not isinstance(item, dict):
            continue
        for wrapper_key in _STORE_WRAPPER_KEYS:
            candidate = _candidate_from_payload(item.get(wrapper_key))
            if not candidate:
                continue
            keys = _store_id_keys(candidate.get("store_ids") or [candidate.get("entitlement_id")])
            if keys & seen:
                # Merge overlapping IDs so chained/transitive duplicates collapse to
                # one candidate and DB/in-flight checks see the full ID set.
                matches = [existing for existing in candidates
                           if keys & _store_id_keys(existing.get("store_ids") or [existing.get("entitlement_id")])]
                if matches:
                    primary = matches[0]
                    merged = list(primary.get("store_ids") or [primary.get("entitlement_id")])
                    for source in [candidate] + matches[1:]:
                        for sid in (source.get("store_ids") or [source.get("entitlement_id")]):
                            if isinstance(sid, str) and sid and sid.lower() not in _store_id_keys(merged):
                                merged.append(sid)
                    primary["store_ids"] = merged
                    for other in matches[1:]:
                        candidates.remove(other)
                seen.update(keys)
                continue
            seen.update(keys)
            candidates.append(candidate)
    return candidates


def _safe_request_headers():
    """Copy only the store headers the download endpoint needs."""
    # Imported lazily so the module can be imported in worker threads without a
    # Flask request object. The caller must be in a request context.
    from flask import request

    headers = {}
    for name in _HEADER_ALLOWLIST:
        value = request.headers.get(name)
        if value:
            headers[name] = value
    return headers


def _mapped_store_ids(ids, local_db=None):
    """Store IDs already linked to any local book, regardless of visibility."""
    ids = [store_id for store_id in ids if store_id]
    if not ids:
        return set()
    try:
        session = local_db.session if local_db is not None else calibre_db.session
        rows = (session.query(db.Identifiers.val)
                .filter(func.lower(db.Identifiers.type) == KOBO_IDENTIFIER_TYPE)
                .filter(db.Identifiers.val.in_(ids))
                .all())
    except Exception as exc:
        log.error_or_exception("Failed to read local Kobo store mappings: {}".format(exc))
        return set()
    return {row[0].lower() for row in rows if isinstance(row[0], str)}


def _user_can_import(user):
    role_upload = getattr(user, "role_upload", None)
    return bool(role_upload()) if callable(role_upload) else False


def _store_id_keys(store_ids):
    if isinstance(store_ids, str):
        store_ids = [store_ids]
    return {store_id.lower() for store_id in (store_ids or []) if isinstance(store_id, str) and store_id}


def _claim(store_ids):
    keys = _store_id_keys(store_ids)
    if not keys:
        return None
    with _in_flight_lock:
        if keys & _in_flight:
            return None
        _in_flight.update(keys)
        return keys


def _release(store_ids):
    keys = _store_id_keys(store_ids)
    if not keys:
        return
    with _in_flight_lock:
        for key in keys:
            _in_flight.discard(key)


def schedule_store_import(candidate, user, headers):
    """Queue one captured store entitlement for background import."""
    claimed = _claim(candidate.get("store_ids") or [candidate.get("entitlement_id")])
    if not claimed:
        log.debug("Kobo: store import already running for %s", candidate["entitlement_id"])
        return False

    task = TaskKoboStoreImport(candidate["title"], candidate["metadata"],
                               candidate["entitlement_id"], candidate.get("product_id"),
                               headers, claimed)
    try:
        WorkerThread.add(getattr(user, "name", "System"), task)
    except Exception:
        _release(claimed)
        raise
    log.info("Kobo: queued store import for '%s' (%s)",
             candidate["title"], candidate["entitlement_id"])
    return True


class TaskKoboStoreImport(CalibreTask):
    """Import store metadata (and cover) for one Kobo store entitlement.

    The DRM'd book file is intentionally not downloaded/stored. The local record
    holds editable Calibre metadata and a ``kobo`` identifier; when the store
    entitlement is seen during sync, local metadata is overlaid but the store's
    own download URLs/IDs are kept so Kobo supplies the actual file.
    """

    def __init__(self, title, metadata, entitlement_id, product_id, headers, claimed_ids=None):
        super(TaskKoboStoreImport, self).__init__("Import from Kobo Store")
        self.title = title
        self.metadata = metadata
        self.entitlement_id = entitlement_id
        self.product_id = product_id
        self.headers = dict(headers or {})
        self.claimed_ids = set(claimed_ids or [entitlement_id])
        self.book_id = None

    def run(self, worker_thread):
        from cps import app

        try:
            if not config.get_book_path():
                self._handleError("Calibre library path is not configured")
                return

            with app.app_context():
                local_db = db.CalibreDB(app)
                local_db.create_functions(config)
                if _mapped_store_ids(self.claimed_ids or [self.entitlement_id], local_db):
                    log.info("Kobo: store book '%s' was imported by another request", self.title)
                    self._handleSuccess()
                    return
                book, _destination = create_local_book(
                    local_db, self.metadata, self.entitlement_id,
                    file_path=None, book_format=None, headers=self.headers)
                self.book_id = book.id
            log.info("Kobo: imported store metadata '%s' as local book %s (no file)",
                     self.title, self.book_id)
            self.progress = 1
            self._handleSuccess()
        except Exception as exc:
            log.error_or_exception("Kobo: store import failed for '{}': {}".format(
                self.title, exc))
            self._handleError(str(exc))
        finally:
            self.message = self.title
            _release(self.claimed_ids or [self.entitlement_id])

    @property
    def name(self):
        return "Import from Kobo Store"

    @property
    def is_cancellable(self):
        return False


def capture_store_sync_results(store_results, user):
    """Capture full store entitlements from a proxied sync response.

    Called only while serving the Kobo sync request, so the device headers are
    available to authorize the subsequent download. Books already mapped to a
    local copy are left alone.
    """
    if not getattr(config, "config_kobo_store_import", False):
        return []
    if not getattr(config, "config_kobo_proxy", False):
        return []
    if not _user_can_import(user):
        log.debug("Kobo: user has no upload permission; not importing store books")
        return []
    if not has_request_context():
        return []

    candidates = extract_store_import_candidates(store_results)
    if not candidates:
        return []

    mapped = _mapped_store_ids(
        [store_id for candidate in candidates for store_id in candidate["store_ids"]])
    headers = _safe_request_headers()
    queued = []
    for candidate in candidates:
        candidate_ids = _store_id_keys(candidate.get("store_ids") or [candidate.get("entitlement_id")])
        if candidate_ids & mapped:
            log.debug("Kobo: store book '%s' is already in the library", candidate["title"])
            # Propagate all IDs so transitively-linked candidates in this batch
            # are also recognized as already mapped.
            mapped.update(candidate_ids)
            continue
        try:
            if schedule_store_import(candidate, user, headers):
                queued.append(candidate["entitlement_id"])
                # Prevent duplicate queueing when later candidates represent the
                # same purchase but use a different primary ID.
                mapped.update(candidate_ids)
            else:
                # Already in flight; mark IDs as seen for the rest of this batch.
                mapped.update(candidate_ids)
        except Exception as exc:
            # A broken task queue must not fail the device's sync request.
            log.error_or_exception(
                "Kobo: could not queue store import for '{}': {}".format(
                    candidate["title"], exc))
    return queued


def _get_or_create(session, model, name, **values):
    instance = (session.query(model)
                .filter(func.lower(model.name) == name.lower())
                .first())
    if instance:
        return instance
    instance = model(name, **values)
    session.add(instance)
    session.flush()
    return instance


def _unique_path(session, path):
    candidate = path
    suffix = 2
    while session.query(db.Books.id).filter(func.lower(db.Books.path) == candidate.lower()).first():
        candidate = "{} ({})".format(path, suffix)
        suffix += 1
    return candidate


def _book_title_dir(title):
    return helper.get_valid_filename(title, chars=96)


def create_local_book(local_db, metadata, entitlement_id, file_path, book_format, headers=None):
    """Create Calibre records for one captured Kobo store entitlement.

    If ``file_path`` is provided the bytes are moved into the library as a local
    format. If it is ``None`` (metadata-only import), no book file is stored and
    no ``db.Data`` row is created; the Kobo store remains the source of the
    DRM'd file.
    """
    title = _normalize_text(metadata.get("Title"))
    if not title:
        raise ValueError("Store entitlement has no title")

    session = local_db.session
    title_dir = _book_title_dir(title)
    authors = _author_names(metadata)
    if not authors:
        authors = [helper.get_sorted_author("Unknown") or "Unknown"]
    author_dir = _book_title_dir(authors[0])
    path = _unique_path(session, os.path.join(author_dir, title_dir).replace("\\", "/"))

    sort_title = helper.get_sorted_author(title) if hasattr(helper, 'get_sorted_author') else title
    author_sort = " & ".join(helper.get_sorted_author(name) for name in authors)
    # Keep sorts simple/stable; avoid relying on DB title_sort collation in worker.
    pubdate = _publication_date(metadata)
    book = db.Books(title, title, author_sort,
                    datetime.now(timezone.utc), pubdate, "1",
                    datetime.now(timezone.utc), path, 0, [], [], None)
    # Reuse the store's content id so Nickel can match DRM keys and reading
    # state it already has for this purchase, but never collide with an
    # existing unrelated local book UUID.
    desired_uuid = (_normalize_store_id(metadata.get("RevisionId"))
                    or _normalize_store_id(metadata.get("Id"))
                    or entitlement_id)
    if desired_uuid:
        existing = session.query(db.Books.id).filter(db.Books.uuid == desired_uuid).first()
        if not existing:
            book.uuid = desired_uuid
    session.add(book)
    session.flush()

    for author_name in authors:
        book.authors.append(_get_or_create(
            session, db.Authors, author_name,
            sort=helper.get_sorted_author(author_name), link=""))

    series_name, series_number = _series_details(metadata)
    if series_name:
        book.series.append(_get_or_create(
            session, db.Series, series_name, sort=helper.get_sorted_author(series_name)))
        book.series_index = series_number or "1"

    publisher = _publisher_name(metadata)
    if publisher:
        book.publishers.append(_get_or_create(
            session, db.Publishers, publisher, sort=helper.get_sorted_author(publisher)))

    language = _language_code(metadata)
    if language:
        language_record = (session.query(db.Languages)
                           .filter(func.lower(db.Languages.lang_code) == language)
                           .first())
        if not language_record:
            language_record = db.Languages(language)
            session.add(language_record)
            session.flush()
        book.languages.append(language_record)

    description = _normalize_text(metadata.get("Description"))
    if description:
        session.add(db.Comments(description, book.id))

    book_dir = os.path.join(config.get_book_path(), path)
    os.makedirs(book_dir, exist_ok=True)
    data_name = os.path.basename(path)
    destination = None
    stored_format = None
    if file_path and book_format:
        stored_format = _KOBO_SYNC_FORMATS.get(book_format.upper(), book_format.upper())
        extension = _FORMAT_EXTENSIONS.get(book_format.upper(), stored_format.lower())
        destination = os.path.join(book_dir, "{}.{}".format(data_name, extension))
        os.replace(file_path, destination)

    try:
        if destination and stored_format:
            session.add(db.Data(book.id, stored_format, os.path.getsize(destination), data_name))
        identifier_values = [(entitlement_id, KOBO_IDENTIFIER_TYPE)]
        identifier_values.extend(_external_identifiers(metadata))
        seen_types = set()
        for value, identifier_type in identifier_values:
            identifier_type = identifier_type.lower()
            if not value or identifier_type in seen_types:
                continue
            # Calibre stores at most one identifier per book and type.
            seen_types.add(identifier_type)
            session.add(db.Identifiers(value, identifier_type, book.id))
        cover_path = os.path.join(book_dir, "cover.jpg")
        if _download_cover(metadata, headers, cover_path):
            book.has_cover = 1
        session.commit()
    except Exception:
        session.rollback()
        try:
            if destination and os.path.exists(destination):
                os.unlink(destination)
        except OSError:
            pass
        try:
            cover_path = os.path.join(book_dir, "cover.jpg")
            if os.path.exists(cover_path):
                os.unlink(cover_path)
        except OSError:
            pass
        raise

    return book, destination


def _is_kobo_url(url):
    host = (urlsplit(url).hostname or "").lower()
    return (host == "kobo.com" or host.endswith(".kobo.com")
            or host == "kobobooks.com" or host.endswith(".kobobooks.com"))


def _download_headers(url, headers):
    """Limit the captured device credentials to Kobo hosts.

    Store URLs often redirect to third-party object storage. Sending the Kobo
    ``Authorization`` header to those hosts can make the signed request fail,
    so only the harmless request headers are kept for non-Kobo downloads.
    """
    request_headers = dict(headers or {})
    if not _is_kobo_url(url):
        request_headers = {
            name: value for name, value in request_headers.items()
            if name in ("user-agent", "accept", "accept-language")
        }
        request_headers.setdefault("x-amz-request-payer", "requester")
    return request_headers


def fetch_store_download(product_id, headers):
    """Ask the store content-access endpoint for a booked entitlement's file.

    Kobo's sync response does not always carry ``DownloadUrls``. Nickel then
    asks the content-access endpoint, which is what the device's captured
    credentials authorize, so the import does the same.
    """
    if not product_id:
        return None
    url = KOBO_CONTENT_ACCESS_URL.format(quote(str(product_id), safe=""))
    for params in ({}, {"DisplayProfile": "Android"}):
        try:
            response = requests.get(url, headers=dict(headers or {}),
                                    params=params, timeout=(5, 20))
            if response.status_code != 200:
                continue
            download = _select_download_url(response.json())
            if download:
                return download
        except (requests.RequestException, ValueError) as exc:
            log.debug("Kobo: content access request failed for %s: %s", product_id, exc)
    return None


def download_store_book(url, headers, destination):
    """Download one store file exactly as served.

    Kobo hands out Bearer tokens with a limited lifetime and expects the same
    device headers on the download request. Redirects are followed manually so
    the captured Kobo credentials are only ever sent to Kobo hosts: store URLs
    commonly redirect to third-party object storage. That storage may also be
    requester-pays, so ``x-amz-request-payer`` is sent on those hops.
    """
    current_url = url
    try:
        response = None
        for _ in range(5):
            with requests.get(current_url, headers=_download_headers(current_url, headers),
                              stream=True, allow_redirects=False,
                              timeout=(5, 120)) as response:
                if not response.is_redirect:
                    response.raise_for_status()
                    content_type = (response.headers.get("Content-Type") or "").lower()
                    if content_type.startswith(("text/html", "application/json")):
                        raise ValueError("Store returned an error page instead of a book file")
                    with open(destination, "wb") as target:
                        for chunk in response.iter_content(chunk_size=256 * 1024):
                            if chunk:
                                target.write(chunk)
                    break
                location = response.headers.get("Location")
            if not location:
                raise ValueError("Store redirect has no target")
            current_url = urljoin(current_url, location)
        else:
            raise ValueError("Store download redirected too many times")
        size = os.path.getsize(destination)
        if not size:
            raise ValueError("Store returned an empty book file")
        with open(destination, "rb") as downloaded:
            if downloaded.read(2) != b"PK":
                raise ValueError("Store returned a file that is not an EPUB container")
    except Exception:
        try:
            os.unlink(destination)
        except OSError:
            pass
        raise


