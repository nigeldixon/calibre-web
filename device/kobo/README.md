# Kobo / NickelMenu launcher for calibre-web chapter marks

These files turn the server endpoint into a one-tap action on the device.

By default the launcher asks for the chapter name with a native NickelDBus
line-edit dialog and posts it directly to the chapter API. The older modal
browser form is kept in reserve and can be enabled with `--browser`.

The launcher does **not** call any hypothesis-specific server code. It only:

1. Reads `api_endpoint=` from `.kobo/Kobo/Kobo eReader.conf` to get the calibre-web host and Kobo auth token.
2. Reads the current book from `.kobo/KoboReader.sqlite` (`ContentID` = Calibre UUID, `Title`, `ChapterIDBookmarked`).
3. Reads the fresh book UUID and page state recorded by the page tracker, instead of relying on Kobo's stale current-book/bookmark fields.
4. Checks with calibre-web that the UUID is served by this library.
5. Shows a native **Add chapter mark** dialog with one textbox. Selected text is
   used as a placeholder hint; NickelDBus cannot preset a line-edit value.
6. POSTs `name` and the invisible current `location` to:

   ```
   /kobo/<token>/chapters/<uuid>/api
   ```

7. Adds an additive `ContentType=899` TOC row to `KoboReader.sqlite` only when
   the API reports a successful save. The new row is cloned from an existing
   chapter row so Nickel gets the same native fields it would have imported from
   the book. The book row is deliberately left untouched: writing its
   `ChapterIDBookmarked` makes Nickel leave the open book and return to the
   cover. The downloaded file is also unchanged. Nickel does not reload cached
   chapter labels while the book is open, so the reader list updates straight
   away and the header catches up on reopen/sync.

The browser fallback still opens `/kobo/<token>/chapters/<uuid>` with the name
and location prefilled. Its form shows the book's cover, author, series,
publisher, language, formats, and current table of contents, and warns when a
location already has a chapter because Nickel only displays the latest mark.

## Prerequisites

| Component | Why |
|---|---|
| NickelMenu | Adds the menu entry. Install `KoboRoot.tgz` into `.kobo/` and reboot. |
| NickelDBus | Provides `qndb` with `dlgConfirmCreate`/`dlgConfirmTextInput` and `rvPageChanged`. The browser fallback also needs `bwmOpenBrowser`. Install `KoboRoot.tgz` into `.kobo/` and reboot. |
| Bundled `sqlite3-armv7` | Statically linked SQLite CLI used to read the current book. Stock Kobo firmware has no `sqlite3` command; no extra install is needed. |
| calibre-web Kobo sync | The `api_endpoint=` line must already point at calibre-web. Generate it from **Profile → Kobo Sync Token → Create/View**. |
| Book must be synced from calibre-web | Synced books have `ContentID` equal to the Calibre UUID. USB-sideloaded books have a path there and cannot be used with this endpoint. |
| `wget` | Used for the server-side allow-list check and for posting the native dialog result. BusyBox builds without `--post-data` fall back to a GET request to the same API; a failed POST is never retried as GET, because the server may already have appended the TOC entry. The browser fallback also uses `wget` to poll the result marker. |

## Install the complete package

From the repo root:

```sh
device/kobo/build-kobo-root.sh
```

This writes `device/kobo/KoboRoot.tgz`. Copy that file to the Kobo as:

```text
KOBOeReader/.kobo/KoboRoot.tgz
```

Safely eject and reboot. The package installs:

```text
etc/init.d/calibre-web-chapters                         <- starts/stops the tracker
etc/init.d/on-animator.sh                               <- boot hook that starts the tracker
mnt/onboard/.adds/nm/calibre-web-chapters               <- NickelMenu config
mnt/onboard/.adds/calibre-web-chapters/add_chapter.sh   <- launcher
mnt/onboard/.adds/calibre-web-chapters/track_page.sh    <- page tracker
mnt/onboard/.adds/calibre-web-chapters/sqlite3-armv7    <- bundled SQLite CLI
```

A `KoboRoot.tgz` overwrites the files it contains. Runtime files such as `debug.log`, `last-error.log`, `tracker.log`, and `page-state.dat` are **not** included, so they survive redeploys. Runtime files deliberately use non-book extensions so Nickel does not list them as books; legacy `.txt` files are removed on first start after an upgrade. The NickelMenu filename is unique, so other NickelMenu config files are not overwritten.

Kobo's `rcS` calls `/etc/init.d/on-animator.sh` on every boot, so the package
replaces that script with a wrapper that starts the tracker and then shows the
stock boot animation. The wrapper also starts the common KFMon and fmon hooks
when their files are present. If you have another custom `on-animator.sh`
patch, reapply it after installing this package.

## Visible menu

The default config keeps the menu minimal:

- Reader overflow menu → **Add chapter mark** (native dialog)
- Selection menu → **Add chapter mark** (native dialog with selected text as a hint)

NickelMenu configuration is static, so an item cannot be hidden per book. Instead, **Add chapter mark** asks calibre-web whether the current UUID is served. If it is not, the launcher shows a toast and does not show the dialog, which is the practical equivalent of hiding the action for unserved books.

Diagnostic and fallback entries are present but commented out in `.adds/nm/calibre-web-chapters`. Uncomment and reboot to use them:

- Add chapter mark from the main menu (uses the most recently read book).
- Add chapter in browser mode from the reader or selection menu.
- Add chapter debug / reader debug (write `debug.log` without showing a dialog).
- Browser menu → **Quit** (needed on firmware 4.23+ to leave the browser).
- Start chapter tracker (normally unnecessary; the init script starts it at boot).
- Reload page tracker (useful after copying a new `track_page.sh`).

## Manual install / quick iteration

If you are iterating on scripts, you can copy individual files over USB instead of rebuilding the package each time:

```text
KOBOeReader/
├── .adds/
│   ├── nm/
│   │   └── calibre-web-chapters        <- device/kobo/nickelmenu-config
│   └── calibre-web-chapters/
│       ├── add_chapter.sh              <- device/kobo/add_chapter.sh
│       ├── track_page.sh               <- device/kobo/track_page.sh
│       └── sqlite3-armv7               <- device/kobo/sqlite3-armv7
```

Keep the scripts executable:

```sh
chmod +x /mnt/onboard/.adds/calibre-web-chapters/add_chapter.sh \
         /mnt/onboard/.adds/calibre-web-chapters/track_page.sh \
         /mnt/onboard/.adds/calibre-web-chapters/sqlite3-armv7
```

Then safely eject and reboot so NickelMenu picks up config changes. Manual copies do not install the `on-animator.sh` boot hook, so use the full package for persistent startup after a reboot. To pick up only a new `track_page.sh`, uncomment **Reload page tracker** once, or run `/etc/init.d/calibre-web-chapters restart` over SSH.

## Use

1. Open the book you want to mark in Nickel. The tracker starts automatically at boot.
2. Read to the place you want to mark. The tracker records page changes while the book is open.
3. Tap the reader menu → **Add chapter mark**. Alternatively, select text and use the selection menu → **Add chapter mark** to show that text as a hint in the dialog.
4. Type the chapter name and press **Save**. The current location is carried over invisibly from the reader page (or from Kobo's bookmark when no tracker state is available). Pressing **Cancel** does nothing.
5. The launcher posts the name and location to calibre-web, then adds the chapter to the reader's table of contents immediately; the header catches up when you reopen the book or sync. No browser is opened.
6. Run **Sync** on the device. Nickel uses a two-step entitlement exchange for rewritten books: the book may briefly disappear on the first pass, then it is fetched again on the immediately following sync pass and becomes the durable copy of the same chapter mark.

To use the older form instead, uncomment the browser menu entry, reboot, and
invoke `add_chapter.sh --browser`. It opens the modal browser with one textbox
and a prefilled name/location; press **Save chapter**, then use the modal
browser's own Close control when the fire-and-forget result page appears.

## Verify device-side detection

No SSH is needed. Mount the Kobo over USB and inspect:

```text
.adds/calibre-web-chapters/page-state.dat
```

While reading, it should contain something like:

```text
view=ReadingView
page=14
uuid=0872dd2d-b2a8-40ed-b5a1-c79936259829
title=Test Chapters
last_page=14
max_page=14
resets=1
updated=1764223800
```

The UUID and title are captured when Nickel opens the reader, so the launcher does not have to guess the current book from `ReadStatus`/`DateLastRead`. A page change updates `page`, and `max_page` tracks the current chapter. A KEPUB chapter change normally returns to page 1 from the chapter's high page, which increments `resets`. The launcher combines that with `KoboReader.sqlite` to choose the chapter file.

For more detail, uncomment one of the debug menu entries, reboot, and run it. **Add chapter (debug)** writes `/mnt/onboard/.adds/calibre-web-chapters/debug.log` containing the device architecture, selected SQLite reader, parsed endpoint, UUID, title, final URL, and tracker state. Copy that file off the device when reporting an issue.

You can also run the launcher manually over SSH/telnet:

```sh
sh /mnt/onboard/.adds/calibre-web-chapters/add_chapter.sh --debug
cat /mnt/onboard/.adds/calibre-web-chapters/debug.log
```

Errors are appended to `last-error.log` in the same folder and also shown as a toast. Tracker errors go to `tracker.log`.

## Host-side tests

The launcher and tracker logic can be exercised on a development machine with stub `sqlite3`, `python` and `qndb` executables on PATH. These environment variables redirect device paths and helpers for those tests:

| Variable | Device default |
|---|---|
| `KOBO_ADDON_DIR` | `/mnt/onboard/.adds/calibre-web-chapters` |
| `KOBO_EREADER_CONF` | `/mnt/onboard/.kobo/Kobo/Kobo eReader.conf` |
| `KOBO_READER_DB` | `/mnt/onboard/.kobo/KoboReader.sqlite` |
| `KOBO_SQLITE` | bundled `sqlite3-armv7`, then any system `sqlite3` |
| `KOBO_SQLITE_SYSTEM_PATHS` | `/usr/bin/sqlite3 /usr/local/bin/sqlite3` |
| `KOBO_DIALOG_TIMEOUT` | `600000` ms wait for the native dialog response |
| `KOBO_RESULT_ATTEMPTS` | `150` polls for a successful browser form save |
| `KOBO_RESULT_INTERVAL` | `2` seconds between result polls |
| `KOBO_WGET_POST_SUPPORTED` | auto-detected from `wget --help` |
| `KOBO_TRACKER_SLEEP` | `2` second idle backoff after a subscription with no events |
| `KOBO_TRACKER_SUBSCRIBE_TIMEOUT` | `5000` ms qndb signal timeout, so restarts never wait on a blocked subscription |
| `KOBO_TRACKER_STOP_TIMEOUT` | `8` seconds to wait for the old tracker before force-stopping it |
| `KOBO_TRACKER_INIT_PIDFILE` | `/var/run/calibre-web-chapters.pid` |
| `KOBO_ON_ANIMATOR_INIT` | `/etc/init.d/calibre-web-chapters` (boot hook test override) |
| `KOBO_ON_ANIMATOR_PICKEL` | `/usr/local/Kobo/pickel` (boot hook test override) |
| `KOBO_ON_ANIMATOR_CONFIG` | `/bin/kobo_config.sh` (boot hook test override) |
| `KOBO_ON_ANIMATOR_FMON` | `/mnt/onboard/.adds/fmon/fmon.sh` (boot hook test override) |
| `KOBO_ON_ANIMATOR_IMAGES` | `/etc/images` (boot hook test override) |
| `KOBO_ON_ANIMATOR_USEC` | `250000` microseconds between animation frames |
| `KOBO_PACKAGE_OUTPUT` | `device/kobo/KoboRoot.tgz` |

These overrides are test-only; NickelMenu invokes the scripts without them, so the standard Kobo paths are used on the device. See `tests/unit/test_kobo_device_launcher.py` for config parsing, database reader selection, tracker state, URL building, package layout and error-path coverage.

## Rebuilding the bundled SQLite CLI

`sqlite3-armv7` is a stripped, statically linked ARMv7 hard-float build of the public-domain SQLite shell. To rebuild it from source with Podman:

```sh
device/kobo/build-sqlite3.sh
```

The script downloads the pinned SQLite amalgamation, patches out static-glibc `passwd` lookups, and writes `device/kobo/sqlite3-armv7`. The single NickelMenu entry stays dynamic: it reads whichever book is currently open from `KoboReader.sqlite`.

## Notes / caveats

- Nickel does not write the reading position to `KoboReader.sqlite` on page turns. The page tracker fills that gap using NickelDBus `rvPageChanged`.
- On firmware 4.46, `___NumPages` is `-1`; the tracker therefore uses page-number resets for KEPUB chapter detection. A reset is only counted when page numbering returns to 1 from at least page 5 at the chapter's high page, so ordinary backward turns are ignored. Very short chapters can still leave the estimate wrong. The form intentionally does not expose a location override; reopen the book at the intended page and run **Add chapter mark** again if the estimate is wrong.
- Tracker state stays fresh through idle reading while its PID file points at a live `track_page.sh`; the five-minute timestamp check is only a fallback for devices where that check is unavailable. If no fresh tracker state exists, the launcher falls back to its old `ReadStatus`/`DateLastRead` query and to `ChapterIDBookmarked`, both of which may be stale.
- Both the launcher and tracker probe each SQLite reader before using it. A bundled ARM binary that cannot execute (including signal deaths such as `SIGILL`) is skipped in favour of a system `sqlite3` or Python's `sqlite3` module.
- The launcher's server check uses `GET /kobo/<token>/chapters/<uuid>?check=1`, which returns `{"served": true}` or `{"served": false}` without opening a dialog or form. If the check says the book is not served, sync that book from calibre-web first.
- The native flow posts to `GET/POST /kobo/<token>/chapters/<uuid>/api`, which returns line-oriented `saved=1`, `name=...`, `location=...` or `saved=0`, `error=...`. Application failures still use HTTP 200 so minimal `wget` builds deliver the error body. The launcher uses the server-normalized name and location for the local TOC row.
- In browser fallback mode, a successful form save writes a one-shot, session-scoped marker on the server. The launcher reads it from `GET /kobo/<token>/chapters/<uuid>/result?client=<session>` and then removes it, so a later launch cannot replay a stale mark.
- The local TOC row is cloned from an existing native chapter row and points at the existing chapter via `ChapterIDBookmarked`; it never rewrites or replaces the downloaded EPUB/KEPUB. When the target already has a native TOC row, that row is updated in place with the new title and moved to the end, matching what Nickel does when it reimports the rewritten book. Invented `ContentID` suffixes are avoided because Nickel can fail to open documents through them. Rows left by older launcher versions with an empty `___UserID` are removed for the current book. If the local update fails, the server-side TOC rewrite still converges on the next sync.
- Nickel caches chapter labels while a book is open, so changing `KoboReader.sqlite` updates the reader's chapter list but not the header text until the book is reopened or Nickel reimports the file. The launcher deliberately does not close the reader or force a rescan.
- `ChapterIDBookmarked` is Kobo-generated and often looks like `OEBPS/Text/chapter1.xhtml#kobo.1.1`. The matching TOC row uses `uuid!OEBPS!Text/chapter1.xhtml-1`; path separators after the OPF directory are preserved, and only the trailing number is the TOC depth. The server strips `#kobo.*` / `#point(...)` fragments, so the chapter target is the clean path.
- The native dialog textbox starts empty. Selected text from the selection menu is only a placeholder hint; NickelDBus exposes no method to prefill a line-edit value, so the text must be typed.
- Both flows need Wi-Fi for the server check and save; opening the browser URL normally makes Nickel connect automatically.
- Nickel's embedded browser does not allow a page to close itself with `window.close()`, and NickelDBus has no close-browser method. The browser fallback result page therefore has no auto-close, in-page Close, or Back to form control; use the modal browser's own Close button.
- If the bundled ARM binary cannot execute on a device, the launcher falls back to any system `sqlite3` or Python `sqlite3` module available.
- If NickelDBus is not installed, the menu item shows a toast and writes to `last-error.log`; nothing is written to the book.
