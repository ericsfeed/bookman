#!/usr/bin/env python3
"""Bookman: a personal bookmark manager for Safari.

Standard library only. Listens on 127.0.0.1 only. Data lives outside the code,
in the data folder (see "Data folder" below). It makes no outbound connections unless
you turn on site icons: then it fetches each bookmarked site's icon directly from that
site (no third-party services). Bookman asks before turning them on.

Commands you'll use:
  bookman                      start Bookman (if needed) and open it in Safari
  bookman help                 show this help
  bookman ingest [safari|chrome|firefox|all] [--yes]
                               bring in bookmarks straight from the browsers' own
                               files: preview the changes, or apply them with --yes.
                               Safari needs Full Disk Access (see Help in Bookman)

Other commands:
  bookman import FILE [--chrome] [--yes]
                               preview (with --yes, apply) a file you copied: Safari's
                               Bookmarks.plist or export, or a Chrome export with --chrome
  bookman restore FILE.json    load a Bookman JSON export into an empty database
  bookman icons [on|off]       fetch missing site icons now (contacts each bookmarked
                               site), or turn background icon fetching on or off
  bookman where                show where the data folder is
  bookman install [--data DIR] add the `bookman` command, plus Bookman.app and
                               Bookman Ingest.app in ~/Applications for Spotlight
  bookman uninstall            remove them again (your data is kept)
  bookman serve                run the server in the foreground (for troubleshooting)

Data folder (first match wins):
  1. $BOOKMAN_DATA
  2. the path in ~/.config/bookman/data-dir   (set with: bookman install --data DIR)
  3. ~/Library/Application Support/Bookman

Full guide, including importing: click Help in Bookman.
"""
from __future__ import annotations

import base64
import errno
import hashlib
import hmac
import html
import http.client
import io
import ipaddress
import json
import os
import plistlib
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urljoin, urlsplit, urlunsplit

APP_DIR = Path(__file__).resolve().parent
CONFIG_FILE = Path.home() / ".config" / "bookman" / "data-dir"
DEFAULT_DATA_DIR = Path.home() / "Library" / "Application Support" / "Bookman"


def find_data_dir() -> Path:
    """The data folder: $BOOKMAN_DATA, else the one saved by `bookman install --data`, else the default."""
    env = os.environ.get("BOOKMAN_DATA")
    if env:
        return Path(env).expanduser()
    try:
        configured = CONFIG_FILE.read_text().strip()
        if configured:
            return Path(configured).expanduser()
    except OSError:
        pass
    return DEFAULT_DATA_DIR


DATA_DIR = find_data_dir()
STATIC_DIR = APP_DIR / "static"
HOST = "127.0.0.1"
# Each account on the Mac gets its own port (47000 + its user ID, e.g. 47501), so two people
# sharing a Mac never land in each other's Bookman. is_running() also checks that the
# server it finds belongs to this account (see SERVER_KEY).
DEFAULT_PORT = 47000 + os.getuid() % 10000


def port_from_env() -> int:
    """$BOOKMAN_PORT if it's a valid port number, else the default (with a note on stderr)."""
    raw = os.environ.get("BOOKMAN_PORT")
    if raw is None:
        return DEFAULT_PORT
    try:
        port = int(raw.strip())
        if 1 <= port <= 65535:
            return port
    except ValueError:
        pass
    print(f"bookman: BOOKMAN_PORT={raw!r} isn't a port number (1-65535), so using {DEFAULT_PORT}.",
          file=sys.stderr)
    return DEFAULT_PORT


PORT = port_from_env()
IDLE_SECONDS = 600          # shut down after 10 minutes with no open, visible tab
KEEP_BACKUPS = 3
REMIND_DAYS = 30
MAX_BODY = 32 * 1024 * 1024
ICON_MAX = 256 * 1024        # largest icon accepted
PAGE_MAX = 512 * 1024        # how much of a home page is read to find its icon
ICON_RETRY_DAYS = 7          # retry sites with no icon yet (or that were down); found icons are kept for good
ICON_WORKERS = 8
ICONS_META = "fetch_icons"   # meta key: None = not asked yet, "on" or "off" (the user's choice)
# Icon requests present themselves as Safari on a Mac. Some sites block or change their reply
# for unfamiliar software, and a common browser blends in: an honest "Bookman" would tell
# every bookmarked site that you use Bookman, and an unusual name is easier to track.
# Disclosed in the README (Site icons).
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/18.0 Safari/605.1.15")

SCHEMA = """
CREATE TABLE IF NOT EXISTS bookmarks(
  id INTEGER PRIMARY KEY,
  url_key TEXT NOT NULL UNIQUE,
  url TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  safari_title TEXT,                 -- title as last seen in a Safari export
  title_edited INTEGER NOT NULL DEFAULT 0,
  notes TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL CHECK (source IN ('safari', 'app')),
  in_safari INTEGER,                 -- NULL: never in Safari, 1: in last export, 0: gone
  safari_order INTEGER,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  archived_at REAL                   -- NULL: shown; set: hidden in the Archive
);
CREATE TABLE IF NOT EXISTS tags(
  bookmark_id INTEGER NOT NULL REFERENCES bookmarks(id) ON DELETE CASCADE,
  name TEXT NOT NULL COLLATE NOCASE,
  kind TEXT NOT NULL CHECK (kind IN ('user', 'folder')),
  PRIMARY KEY (bookmark_id, name, kind)
);
CREATE TABLE IF NOT EXISTS rules(
  id INTEGER PRIMARY KEY,
  domain TEXT NOT NULL COLLATE NOCASE,
  tag TEXT NOT NULL COLLATE NOCASE,
  UNIQUE (domain, tag)
);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS icons(
  host TEXT PRIMARY KEY,             -- host[:port]
  data BLOB,                         -- NULL: no icon found
  ctype TEXT,
  fetched_at REAL NOT NULL
);
"""


class NotFound(Exception):
    pass


class CannotOpen(Exception):
    """The database can't be used safely: damaged, made by a newer Bookman, or moved away."""


SCHEMA_VERSION = 1   # PRAGMA user_version; raise it with each change to the database's layout
BUSY = ("Bookman's database is busy with another change, such as an import running in Terminal. "
        "Nothing was changed. Try again in a moment.")


def is_busy(e: BaseException) -> bool:
    """Another process (a Terminal command beside the server) held the database for over 5 seconds."""
    return isinstance(e, sqlite3.OperationalError) and "database is locked" in str(e)


# ---------------------------------------------------------------- a full disk
# SQLite undoes a change the disk can't hold, so a full disk never leaves the database
# half-changed. These helpers turn it into one clear message, and keep logging from failing.

DISK_FULL = ("Your disk is full, so Bookman couldn't save that. Nothing was changed. "
             "Free up some space and try again.")
SPACE_MARGIN = 20 * 1024 * 1024        # kept free on top of what an import or restore needs
LOW_SPACE = 1024 * 1024 * 1024         # below this, Settings warns that the disk is nearly full


class DiskFull(Exception):
    def __init__(self, message=DISK_FULL, **data):
        super().__init__(message)
        self.data = data   # for an import: whether deleting older backups would make room


MAKE_ROOM_HINT = ("Deleting Bookman's older backups would make enough room: open Bookman, then "
                  "Settings › Delete backups, and try again.")


def disk_full_message(e: BaseException) -> str:
    """The one line to show for a full disk, with the backups hint when it would help."""
    if not isinstance(e, DiskFull):
        return DISK_FULL
    return f"{e} {MAKE_ROOM_HINT}" if e.data.get("can_make_room") else str(e)


def is_disk_full(e: BaseException, folder: Path = None) -> bool:
    """True if e means the disk is full. With no space at all, SQLite can't create its journal
    and says only "unable to open database file" or "disk I/O error"; those count as a full
    disk only if folder's disk really is nearly out of space."""
    if isinstance(e, DiskFull):
        return True
    if isinstance(e, OSError) and e.errno in (errno.ENOSPC, errno.EDQUOT):
        return True
    if not isinstance(e, sqlite3.Error):
        return False
    if "disk is full" in str(e):
        return True
    if folder is not None and any(m in str(e) for m in ("unable to open database file", "disk I/O error")):
        try:
            return shutil.disk_usage(folder).free < SPACE_MARGIN
        except OSError:
            return False
    return False


def ensure_space(folder: Path, needed: int):
    """Refuse a big job up front, rather than fail halfway, if the disk lacks room for it."""
    if shutil.disk_usage(folder).free < needed + SPACE_MARGIN:
        raise DiskFull("Your disk is too full for this. Bookman needs about "
                       f"{(needed + SPACE_MARGIN) // (1024 * 1024) + 1} MB free. "
                       "Free up some space and try again. Nothing was changed.")


def log(message: str = "", error: bool = False):
    """Write to the log (the server's stderr). Never raises: a full disk mustn't turn a
    problem into a crash. error=True adds the current exception's traceback."""
    try:
        if message:
            print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}", file=sys.stderr, flush=True)
        if error:
            traceback.print_exc()
            sys.stderr.flush()
    except (OSError, ValueError):
        pass


class Conflict(Exception):
    def __init__(self, message, **data):
        super().__init__(message)
        self.data = data


# ---------------------------------------------------------------- helpers

_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean_text(value, limit: int, multiline: bool = False) -> str:
    """Text safe to store: control characters removed, spaces collapsed (unless multiline), cut to limit."""
    s = str(value or "")
    s = _CTRL.sub("", s)
    if not multiline:
        s = " ".join(s.split())
    return s.strip()[:limit]


def clean_url(value, strict: bool = True) -> str:
    """Validate a URL. strict=True (adding in the app) allows only http(s)."""
    url = str(value or "").strip()
    if not url:
        raise ValueError("A URL is required.")
    if len(url) > 4096 or _CTRL.search(url) or any(c.isspace() for c in url):
        raise ValueError("That URL is not valid.")
    if strict and not re.match(r"[A-Za-z][A-Za-z0-9+.-]*:(?!\d)", url):
        url = "https://" + url  # "example.com/page" -> "https://example.com/page"
    try:
        parts = urlsplit(url)
    except ValueError:
        raise ValueError("That URL is not valid.")
    if not parts.scheme:
        raise ValueError("That URL is not valid.")
    if strict and (parts.scheme.lower() not in ("http", "https") or not parts.netloc):
        raise ValueError("Only http and https links can be added.")
    return url


def url_key(url: str) -> str:
    """Match key: exact URL, except scheme and domain are case-insensitive."""
    try:
        p = urlsplit(url.strip())
        return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path, p.query, p.fragment))
    except ValueError:
        return url.strip()


def site_of(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def clean_tag(value) -> str:
    t = clean_text(value, 64)
    if not t:
        raise ValueError("Tags can't be empty.")
    if "/" in t:
        raise ValueError(f"Tags can't contain '/': {t}")
    return t


def clean_tags(values) -> list:
    """Valid tags with duplicates removed, ignoring case (the first spelling wins)."""
    if not isinstance(values, list):
        raise ValueError("Tags must be a list.")
    out, seen = [], set()
    for v in values:
        t = clean_tag(v)
        if t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


def clean_domain(value) -> str:
    """A rule's site, such as github.com: lower case, no scheme or www. Raises ValueError otherwise."""
    d = clean_text(value, 253).lower()
    if "://" in d:
        d = site_of(d)
    d = d.strip(".")
    if d.startswith("www."):
        d = d[4:]
    if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)*", d or "-"):
        raise ValueError("Enter a domain such as github.com")
    return d


def _lower_first(message: str) -> str:
    """For putting one error message inside another: "That URL…" -> "that URL…"."""
    return message[:1].lower() + message[1:]


def rule_matches(domain: str, url: str) -> bool:
    host = site_of(url)
    return host == domain or host.endswith("." + domain)


# ---------------------------------------------------------------- Safari export parsing

class _ExportParser(HTMLParser):
    """Reads Netscape-format bookmark files (what Safari exports)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []          # folder names for open <DL>s (None = no folder)
        self.pending = None      # folder named by the last <H3>, waiting for its <DL>
        self.in_h3 = False
        self.in_a = False
        self.text = ""
        self.attrs = {}
        self.items = []

    def _finish_a(self):
        if self.in_a:
            self.in_a = False
            href = self.attrs.get("href")
            if href:
                try:
                    added = float(self.attrs.get("add_date") or 0) or None
                except ValueError:
                    added = None
                folder = "/".join(n for n in self.stack if n)
                self.items.append({"url": href, "title": self.text, "folder": folder, "add_date": added})

    def handle_starttag(self, tag, attrs):
        if tag in ("a", "dt", "dl", "h3"):
            self._finish_a()
        if tag == "h3":
            self.in_h3, self.text = True, ""
        elif tag == "a":
            self.in_a, self.text, self.attrs = True, "", {k: (v or "") for k, v in attrs}
        elif tag == "dl":
            self.stack.append(self.pending)
            self.pending = None

    def handle_endtag(self, tag):
        if tag == "h3" and self.in_h3:
            self.in_h3 = False
            self.pending = clean_text(self.text, 200).replace("/", "-") or "Untitled folder"
        elif tag == "a":
            self._finish_a()
        elif tag == "dl":
            self._finish_a()
            if self.stack:
                self.stack.pop()

    def handle_data(self, data):
        if self.in_h3 or self.in_a:
            self.text += data


def _export_text(data: bytes) -> str:
    """The text of a Netscape bookmarks file, unpacking Safari's .zip export. Raises ValueError otherwise."""
    if len(data) > MAX_BODY:
        raise ValueError("That file is too large.")
    if data[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                names = [n for n in z.namelist()
                         if n.lower().endswith("bookmarks.html") and "__MACOSX" not in n]
                if not names:
                    raise ValueError("There is no Bookmarks.html in that zip file.")
                if z.getinfo(names[0]).file_size > MAX_BODY:
                    raise ValueError("That file is too large.")
                data = z.read(names[0])
        except zipfile.BadZipFile:
            raise ValueError("That zip file can't be read.")
    text = data.decode("utf-8", errors="replace")
    if "netscape-bookmark-file" not in text[:2000].lower():
        raise ValueError("That doesn't look like a bookmarks export.")
    return text


BOOKMAN_MARK = "<!-- Exported by Bookman -->"


def _export_kind(text: str) -> str:
    """'bookman', 'chrome' (Chrome, Firefox, Edge…) or 'safari'."""
    if BOOKMAN_MARK in text:
        return "bookman"
    if "PERSONAL_TOOLBAR_FOLDER" in text or re.search(r"<H3[^>]*ADD_DATE", text, re.I):
        return "chrome"
    if re.search(r"<A[^>]*ADD_DATE", text, re.I):
        return "bookman"  # dated links but undated folders: Bookman's own export (older versions had no mark)
    return "safari"


def parse_export(data: bytes, source: str = "any") -> list:
    """Bookmarks from an exported .html or .zip. With source 'safari' or 'chrome', files from the
    wrong browser are refused. Bookman's own export is always refused: it isn't a backup."""
    text = _export_text(data)
    kind = _export_kind(text)
    if source != "any" and kind == "bookman":
        raise ValueError("This is Bookman's own export (made for importing into Safari), so it can't be "
                         "imported here. To restore Bookman from a backup, use: bookman restore FILE.json")
    if source == "safari" and kind == "chrome":
        raise ValueError("This looks like a Chrome (or other browser) export, not Safari's. "
                         "Choose Chrome as the source.")
    if source == "chrome" and kind != "chrome":
        raise ValueError("This doesn't look like a Chrome export. In Chrome, open chrome://bookmarks, "
                         "click ⋮ › Export bookmarks, and choose that file.")
    p = _ExportParser()
    p.feed(text)
    p.close()
    p._finish_a()
    return p.items


# ---------------------------------------------------------------- Safari's own Bookmarks.plist

READING_LIST = "Reading List"
CHROME_TAGS = "(name = 'Chrome' OR name LIKE 'Chrome/%')"   # folder tags from the Chrome import
BROWSERS = ("Chrome", "Firefox")                              # other browsers: their folders become tags under their name
BROWSER_TAGS = "(" + " OR ".join(f"name = '{b}' OR name LIKE '{b}/%'" for b in BROWSERS) + ")"


SAFARI = "Safari"                                             # Safari's folders are tags under Safari/…
SAFARI_TAGS = f"(name = '{SAFARI}' OR name LIKE '{SAFARI}/%')"
RL_TAG = SAFARI + "/" + READING_LIST


def is_browser_tag(name: str) -> bool:
    n = name.lower()
    return any(n == b.lower() or n.startswith(b.lower() + "/") for b in BROWSERS)


def is_safari_tag(name: str) -> bool:
    return name.lower() == "safari" or name.lower().startswith("safari/")

SAFARI_FOLDER_NAMES = {"BookmarksBar": "Favorites", "BookmarksMenu": "Bookmarks Menu",
                       "com.apple.ReadingList": READING_LIST}
_UNIX_2001 = 978307200  # Apple's reference date (2001-01-01 UTC) in Unix time


def _unix(dt) -> float:
    return (dt - datetime(1970, 1, 1)).total_seconds()  # plistlib dates are naive UTC


def _icloud_created(leaf):
    """Creation time of the bookmark's iCloud record (earliest timestamp in Sync.Data)."""
    blob = (leaf.get("Sync") or {}).get("Data")
    times = []

    def scan(o, depth=0):
        if isinstance(o, dict):
            if isinstance(o.get("NS.time"), (int, float)):
                times.append(o["NS.time"])
            for v in o.values():
                scan(v, depth)
        elif isinstance(o, list):
            for v in o:
                scan(v, depth)
        elif isinstance(o, bytes) and o[:6] == b"bplist" and depth < 3:
            try:
                scan(plistlib.loads(o), depth + 1)
            except Exception:
                pass

    if isinstance(blob, bytes):
        scan(blob)
    times = [t for t in times if 0 < t < time.time() - _UNIX_2001]  # sane: after 2001, not in the future
    return min(times) + _UNIX_2001 if times else None


def _safari_date(leaf):
    """When a Safari bookmark was added: Safari's own date, else its iCloud record's."""
    for d in (leaf.get("dateAdded"), (leaf.get("ReadingList") or {}).get("DateAdded")):
        if isinstance(d, datetime):
            return _unix(d)
    return _icloud_created(leaf)


def is_plist(data: bytes) -> bool:
    return data[:8] == b"bplist00" or (data.lstrip()[:5] == b"<?xml" and b"<plist" in data[:1000])


def parse_safari_plist(data: bytes) -> list:
    """Bookmarks from Safari's Bookmarks.plist, with their folders and dates (see _safari_date)."""
    if len(data) > MAX_BODY:
        raise ValueError("That file is too large.")
    try:
        root = plistlib.loads(data)
    except Exception:
        raise ValueError("That Bookmarks.plist can't be read. Copy it again from ~/Library/Safari.")
    if not isinstance(root, dict) or root.get("WebBookmarkType") != "WebBookmarkTypeList":
        raise ValueError("That isn't Safari's Bookmarks.plist.")
    items = []

    def walk(node, path):
        for child in node.get("Children") or []:
            if not isinstance(child, dict):
                continue
            kind = child.get("WebBookmarkType")
            if kind == "WebBookmarkTypeList":
                title = str(child.get("Title") or "")
                name = clean_text(SAFARI_FOLDER_NAMES.get(title, title), 200).replace("/", "-") or "Untitled folder"
                walk(child, path + [name])
            elif kind == "WebBookmarkTypeLeaf" and isinstance(child.get("URLString"), str):
                title = (child.get("URIDictionary") or {}).get("title") or ""
                items.append({"url": child["URLString"], "title": str(title), "folder": "/".join(path),
                              "add_date": _safari_date(child)})

    walk(root, [])
    return items


def safari_items(data: bytes) -> list:
    """Safari source: Bookmarks.plist (has dates and the Reading List) or the export .zip/.html."""
    return parse_safari_plist(data) if is_plist(data) else parse_export(data, "safari")


# ---------------------------------------------------------------- reading browsers' own files (bookman ingest)

_CHROME_EPOCH = 11644473600  # Chrome counts microseconds from 1601-01-01
CHROME_ROOTS = (("bookmark_bar", "Bookmarks Bar"), ("other", ""), ("synced", "Mobile Bookmarks"))
FIREFOX_ROOTS = {"menu________": "Bookmarks Menu", "toolbar_____": "Bookmarks Toolbar",
                 "unfiled_____": "", "mobile______": "Mobile Bookmarks"}


def _folder_name(title) -> str:
    return clean_text(str(title or ""), 200).replace("/", "-") or "Untitled folder"


def parse_chrome_json(data: bytes) -> list:
    """Chrome's Bookmarks file (JSON). Same items as its HTML export, with dates."""
    try:
        roots = json.loads(data.decode("utf-8")).get("roots") or {}
    except Exception:
        raise ValueError("Chrome's Bookmarks file can't be read.")
    items = []

    def walk(node, path):
        for c in node.get("children") or []:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "folder":
                walk(c, path + [_folder_name(c.get("name"))])
            elif c.get("type") == "url" and isinstance(c.get("url"), str):
                try:
                    t = int(c.get("date_added") or 0) / 1e6 - _CHROME_EPOCH
                except ValueError:
                    t = 0
                items.append({"url": c["url"], "title": str(c.get("name") or ""), "folder": "/".join(path),
                              "add_date": t if 0 < t < time.time() + 86400 else None})

    for key, label in CHROME_ROOTS:
        if isinstance(roots.get(key), dict):
            walk(roots[key], [label] if label else [])
    return items


def parse_firefox_places(path: Path) -> list:
    """Firefox's places.sqlite. Read from a private copy: Firefox keeps the original locked."""
    sources = [Path(str(path) + suffix) for suffix in ("", "-wal")]
    ensure_space(Path(tempfile.gettempdir()), sum(f.stat().st_size for f in sources if f.exists()))
    with tempfile.TemporaryDirectory(prefix="bookman-") as tmp:
        for suffix in ("", "-wal"):
            src = Path(str(path) + suffix)
            if src.exists():
                shutil.copyfile(src, Path(tmp) / ("places.sqlite" + suffix))
        # The copy is treated as untrusted: opened read-only, and with trusted_schema off so
        # SQL stored in the file (triggers, views) can't call functions with side effects.
        # Not immutable=1: that would ignore the -wal file and miss recent bookmarks.
        try:
            con = sqlite3.connect((Path(tmp) / "places.sqlite").as_uri() + "?mode=ro", uri=True)
        except sqlite3.Error:
            raise ValueError("Firefox's places.sqlite can't be read.")
        try:
            con.execute("PRAGMA trusted_schema = OFF")
            rows = con.execute("SELECT b.id, b.type, b.parent, b.title, b.dateAdded, b.guid, p.url"
                               " FROM moz_bookmarks b LEFT JOIN moz_places p ON p.id = b.fk").fetchall()
        except sqlite3.DatabaseError:
            raise ValueError("Firefox's places.sqlite can't be read.")
        finally:
            con.close()
    nodes = {r[0]: r for r in rows}
    paths = {}

    def folder_path(fid, depth=0):
        """None for folders outside the bookmark roots (such as Firefox's own tag folders)."""
        if fid in paths:
            return paths[fid]
        r = nodes.get(fid)
        if r is None or depth > 50:
            return None
        if r[5] in FIREFOX_ROOTS:
            p = [FIREFOX_ROOTS[r[5]]] if FIREFOX_ROOTS[r[5]] else []
        else:
            parent = folder_path(r[2], depth + 1)
            p = None if parent is None else parent + [_folder_name(r[3])]
        paths[fid] = p
        return p

    items = []
    for r in rows:
        if r[1] != 1 or not r[6] or r[6].startswith("place:"):
            continue
        p = folder_path(r[2])
        if p is None:
            continue
        t = (r[4] or 0) / 1e6
        items.append({"url": r[6], "title": str(r[3] or ""), "folder": "/".join(p),
                      "add_date": t if 0 < t < time.time() + 86400 else None})
    return items


def browser_files(browser: str) -> list:
    """The files `bookman ingest` reads for one browser, one per profile. Nothing else is ever read:
    this is what Full Disk Access is used for."""
    home = Path.home()
    sup = home / "Library" / "Application Support"
    if browser == "safari":
        found = [home / "Library" / "Safari" / "Bookmarks.plist"]
        return [f for f in found if f.exists()]  # reading it may still be refused: see read_browser
    if browser == "chrome":
        base, name = sup / "Google" / "Chrome", "Bookmarks"
    elif browser == "firefox":
        base, name = sup / "Firefox" / "Profiles", "places.sqlite"
    else:
        raise ValueError(f"Unknown browser: {browser}")
    if not base.is_dir():
        return []
    return sorted(d / name for d in base.iterdir() if (d / name).is_file())  # PermissionError if macOS refuses


def read_browser(browser: str) -> list:
    """All bookmarks from the browser's own files (every profile). Raises PermissionError if macOS refuses."""
    items = []
    for f in browser_files(browser):
        if browser == "safari":
            items += parse_safari_plist(f.read_bytes())
        elif browser == "chrome":
            items += parse_chrome_json(f.read_bytes())
        else:
            items += parse_firefox_places(f)
    return items


# ---------------------------------------------------------------- site icons

# Icon fetching must never reach your own network (router, NAS, this Mac), even if a bookmarked
# site points there with an icon link, a redirect or a name that resolves locally. Checks:
#   1. _may_fetch / _is_private_host: every URL's host, before any request
#   2. _SafeRedirect: every redirect target
#   3. _connect_public: every address a name resolves to, before connecting
# Through a proxy, the proxy resolves names, so check 3 can't apply.

def _is_public_ip(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip.split("%")[0]).is_global  # "%": IPv6 zone such as fe80::1%en0
    except ValueError:
        return False


def _is_private_host(host: str) -> bool:
    host = host.lower().strip("[]").rstrip(".")
    if host == "localhost" or host.endswith((".local", ".localhost", ".internal", ".lan", ".home.arpa")):
        return True
    try:
        ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return False  # a name: check 3 catches names that resolve to local addresses
    return not _is_public_ip(host)


def _may_fetch(url: str) -> bool:
    """Checks 1 and 2: only http(s) URLs whose host isn't local."""
    try:
        p = urlsplit(url)
        host = p.hostname
        p.port  # raises ValueError for a malformed port
    except ValueError:
        return False
    return p.scheme.lower() in ("http", "https") and bool(host) and not _is_private_host(host)


def _connect_public(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
    """Check 3: socket.create_connection, but refuses unless every address is public."""
    host, port = address
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos or not all(_is_public_ip(sa[0]) for *_, sa in infos):
        raise OSError(f"Not fetching an icon from {host}: it is on your own network.")
    err = None
    for *_, sa in infos:
        try:
            return socket.create_connection(sa[:2], timeout, source_address)
        except OSError as e:
            err = e
    raise err


class _PublicHTTP(http.client.HTTPConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _connect_public


class _PublicHTTPS(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _connect_public  # TLS still checks the certificate against the name


def _via_proxy(req) -> bool:
    return req.has_proxy() or bool(getattr(req, "_tunnel_host", None))


class _SafeHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(http.client.HTTPConnection if _via_proxy(req) else _PublicHTTP, req)


class _SafeHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        conn = http.client.HTTPSConnection if _via_proxy(req) else _PublicHTTPS
        return self.do_open(conn, req, context=self._context)


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _may_fetch(urljoin(req.full_url, newurl)):
            raise urllib.error.URLError("Redirect to a local address refused.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def icon_opener():
    """A urllib opener that applies all three checks."""
    return urllib.request.build_opener(_SafeHTTPHandler, _SafeHTTPSHandler, _SafeRedirect)


def icon_origin(url: str):
    """(host key, origin) for a public http(s) bookmark, else None."""
    try:
        p = urlsplit(url)
        host, port = p.hostname, p.port
    except ValueError:
        return None
    scheme = p.scheme.lower()
    if scheme not in ("http", "https") or not host:
        return None
    host = host.lower()
    if _is_private_host(host):
        return None
    hp = f"[{host}]" if ":" in host else host
    if port:
        hp += f":{port}"
    return hp, f"{scheme}://{hp}"


_MAGIC = ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\x00\x00\x01\x00", "image/x-icon"),
          (b"GIF8", "image/gif"), (b"\xff\xd8\xff", "image/jpeg"))


def sniff_image(data: bytes):
    """Content type from the bytes themselves (servers often mislabel icons)."""
    if len(data) < 16:
        return None
    for magic, ctype in _MAGIC:
        if data.startswith(magic):
            return ctype
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    head = data[:1024].lstrip().lower()
    if head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in head):
        return "image/svg+xml"
    return None


class _IconLinks(HTMLParser):
    """Collects <link rel="icon"> tags from a home page."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag != "link":
            return
        a = {k: (v or "") for k, v in attrs}
        rel = a.get("rel", "").lower().split()
        if a.get("href") and ({"icon", "apple-touch-icon", "apple-touch-icon-precomposed"} & set(rel)):
            svg = "svg" in a.get("type", "").lower() or a["href"].lower().split("?")[0].endswith(".svg")
            self.links.append((svg, "icon" not in rel, a["href"]))  # raster icon first, svg last


def _get(opener, url: str, limit: int):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with opener.open(req, timeout=6) as r:
        return r.read(limit + 1), r.geturl(), r.headers.get_content_type()


def fetch_icon(origin: str, opener=None):
    """Find a site's icon. Returns (bytes, content type) or None; never raises.
    Every URL it requests must pass the local-network checks above."""
    opener = opener or icon_opener()
    candidates = []
    try:
        if not _may_fetch(origin + "/"):
            return None
        page, final, ctype = _get(opener, origin + "/", PAGE_MAX)
        if "html" in ctype:
            parser = _IconLinks()
            parser.feed(page[:PAGE_MAX].decode("utf-8", errors="replace"))
            candidates = [urljoin(final, href) for _, _, href in sorted(parser.links)[:3]]
    except Exception:
        pass
    candidates.append(origin + "/favicon.ico")
    seen = set()
    for url in candidates:
        if url in seen or not _may_fetch(url):  # an icon link may point anywhere: check it
            continue
        seen.add(url)
        try:
            data, _, _ = _get(opener, url, ICON_MAX)
        except Exception:
            continue
        ctype = sniff_image(data) if len(data) <= ICON_MAX else None
        if ctype:
            return data, ctype
    return None


class IconFetcher:
    """Fetches icons for sites that are due, one run at a time.

    start() runs only if the user turned icons on; run() (bookman icons) is an explicit request.
    A request during a run sets `again`, for one more round. `running` and `again` change only
    under `_state`, so a request can't slip between a run deciding it's done and stopping.
    """

    def __init__(self, store, enabled: bool = True):
        self.store = store
        self.enabled = enabled
        self._state = threading.Lock()
        self.running = False   # a run is in progress (the page polls while it is)
        self.again = False     # asked for during a run: do one more round

    @property
    def busy(self) -> bool:
        return self.running

    def _claim(self) -> bool:
        """True if the caller should run now; False if a run is going (it'll do another round)."""
        with self._state:
            if self.running:
                self.again = True
                return False
            self.running = True
            return True

    def start(self):
        """Fetch icons for any new sites, in the background, if the user has turned icons on."""
        if self.enabled and self.store.icons_choice() == "on" and self._claim():
            # `running` is already set, so the page's next /api/state knows to poll.
            threading.Thread(target=self._rounds, daemon=True).start()

    def run(self) -> dict:
        """Fetch now, in this thread (bookman icons). Counts are 0 if a run was already going."""
        if not self._claim():
            return {"found": 0, "missing": 0}
        return self._rounds()

    def _rounds(self) -> dict:
        """Fetch icons for every site that's due, again while more is asked for. Returns the counts."""
        found = missing = 0
        try:
            while True:
                due = self.store.icon_hosts_due()
                if due:
                    with ThreadPoolExecutor(ICON_WORKERS) as pool:
                        futures = {pool.submit(fetch_icon, origin): host for host, origin in due}
                        for f in as_completed(futures):
                            result = f.result()
                            self.store.save_icon(futures[f], result)
                            found, missing = (found + 1, missing) if result else (found, missing + 1)
                with self._state:   # done, unless more was asked for meanwhile: decided in one step
                    if not self.again:
                        self.running = False
                        return {"found": found, "missing": missing}
                    self.again = False
        except Exception:
            log(error=True)
        with self._state:   # after an error: never left "running"
            self.running = self.again = False
        return {"found": found, "missing": missing}


# ---------------------------------------------------------------- storage

class Store:
    """The database: bookmarks, tags, rules, site icons and settings, in one SQLite file.

    Tags are kind 'user' (yours) or 'folder' (a browser's folder: Safari/…, Chrome/…, Firefox/…).
    in_safari: NULL never in Safari, 1 in the latest Safari import, 0 missing from it (flagged).
    One connection is shared by the server's threads, so every use holds self.lock."""
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.data_dir, 0o700)
        self.path = self.data_dir / "bookman.db"
        self.lock = threading.RLock()
        self.shrunk = True   # False after a delete that couldn't shrink the file (see _vacuum)
        # timeout: wait up to 5 s for another process's change (a Terminal command) to finish.
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None, timeout=5)
        os.chmod(self.path, 0o600)
        self.inode = os.stat(self.path).st_ino
        self.db.row_factory = sqlite3.Row
        try:
            self._check()
            self.db.execute("PRAGMA foreign_keys = ON")
            # Overwrite deleted rows with zeros, so deleted bookmarks don't linger in the file.
            self.db.execute("PRAGMA secure_delete = ON")
            self.db.executescript(SCHEMA)
            self._migrate()
            self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        except BaseException:
            self.db.close()
            raise

    def _check(self):
        """Refuse a damaged database, or one a newer Bookman has changed, rather than make it worse."""
        backups = self.data_dir / "backups"
        damaged = (f"Bookman's database is damaged, so Bookman won't open it: {self.path}\n"
                   f"To recover: rename that file (keep it, just in case), then copy the newest file in "
                   f"{backups} to {self.path} and open Bookman again.")
        try:
            ok = self.db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.OperationalError:
            raise                                # locked, disk full...: not damage
        except sqlite3.DatabaseError as e:       # "file is not a database", "malformed"
            raise CannotOpen(f"{damaged}\n({e})")
        if not ok:
            raise CannotOpen(damaged)
        if version > SCHEMA_VERSION:
            raise CannotOpen("This database was last used by a newer version of Bookman. "
                             "Update Bookman to open it (in its folder: git pull).")

    def _migrate(self):
        """Upgrade a database made by an older version. Each step runs once, after a backup."""
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(bookmarks)")}
        if "archived_at" not in cols:
            self.backup()
            self.db.execute("ALTER TABLE bookmarks ADD COLUMN archived_at REAL")
        if self.get_meta("chrome_tags_are_folders") is None:
            if self.db.execute(f"SELECT 1 FROM tags WHERE kind='user' AND {CHROME_TAGS} LIMIT 1").fetchone():
                self.backup()
                with self.tx() as db:
                    db.execute(f"INSERT OR IGNORE INTO tags SELECT bookmark_id, name, 'folder' FROM tags"
                               f" WHERE kind='user' AND {CHROME_TAGS}")
                    db.execute(f"DELETE FROM tags WHERE kind='user' AND {CHROME_TAGS}")
            self.set_meta("chrome_tags_are_folders", "1")
        if self.get_meta("safari_tags_prefixed") is None:
            # Safari's folders used to be bare tags ("Favorites"); put them under Safari/, like Chrome/.
            old = f"kind='folder' AND NOT {BROWSER_TAGS} AND NOT {SAFARI_TAGS}"
            if self.db.execute(f"SELECT 1 FROM tags WHERE {old} LIMIT 1").fetchone():
                self.backup()
                with self.tx() as db:
                    db.execute(f"UPDATE OR IGNORE tags SET name = '{SAFARI}/' || name WHERE {old}")
                    db.execute(f"DELETE FROM tags WHERE {old}")
                    db.execute(f"INSERT OR IGNORE INTO tags SELECT id, '{SAFARI}', 'folder' FROM bookmarks b"
                               f" WHERE in_safari IS NOT NULL AND NOT EXISTS (SELECT 1 FROM tags"
                               f" WHERE bookmark_id = b.id AND kind='folder' AND {SAFARI_TAGS})")
            self.set_meta("safari_tags_prefixed", "1")

    def close(self):
        try:
            self.db.execute("PRAGMA optimize")   # keeps SQLite's query plans suited to the data
        except sqlite3.Error:
            pass
        self.db.close()

    @contextmanager
    def tx(self):
        """A transaction: everything inside is saved together, or nothing is if anything fails."""
        with self.lock:
            try:
                same = os.stat(self.path).st_ino == self.inode
            except FileNotFoundError:
                same = False
            if not same:
                raise CannotOpen("Bookman's database file was moved or deleted while Bookman was "
                                 "running, so nothing was saved. Close the Bookman page and open Bookman again.")
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield self.db
                self.db.execute("COMMIT")
            except BaseException:
                # On some errors (a full disk) SQLite has already undone the change itself.
                if self.db.in_transaction:
                    self.db.execute("ROLLBACK")
                raise

    # -- meta
    def get_meta(self, key):
        with self.lock:
            r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r[0] if r else None

    def set_meta(self, key, value):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))

    # -- reading
    def bookmarks(self, ids=None) -> list:
        """Bookmarks with their tags, as the page shows them: all of them, or just ids."""
        where, args = "", ()
        if ids is not None:
            ids = sorted({int(i) for i in ids})
            if not ids:
                return []
            where, args = f" WHERE id IN ({','.join('?' * len(ids))})", tuple(ids)
        with self.lock:
            rows = self.db.execute("SELECT * FROM bookmarks" + where, args).fetchall()
            tags = {}
            for t in self.db.execute("SELECT bookmark_id, name, kind FROM tags" + where.replace("id IN", "bookmark_id IN")
                                     + " ORDER BY name COLLATE NOCASE", args):
                tags.setdefault(t[0], {"user": [], "folder": []})[t[2]].append(t[1])
            with_icon = {r[0] for r in self.db.execute("SELECT host FROM icons WHERE data IS NOT NULL")}
        out = []
        for r in rows:
            tg = tags.get(r["id"], {"user": [], "folder": []})
            o = icon_origin(r["url"])
            out.append({
                "id": r["id"], "url": r["url"], "title": r["title"], "notes": r["notes"],
                "site": site_of(r["url"]), "source": r["source"], "in_safari": r["in_safari"],
                "safari_order": r["safari_order"], "created_at": r["created_at"],
                "updated_at": r["updated_at"], "archived_at": r["archived_at"],
                "user_tags": tg["user"], "folder_tags": tg["folder"],
                "icon": o[0] if o and o[0] in with_icon else None,
            })
        return out

    def icon_hosts_due(self, now=None) -> list:
        """(host, origin) for each site to fetch an icon for: never tried, or none found and
        last tried more than ICON_RETRY_DAYS ago. Local sites are never included."""
        now = now or time.time()
        with self.lock:
            hosts = {}
            for (url,) in self.db.execute("SELECT url FROM bookmarks"):
                o = icon_origin(url)
                if o:
                    hosts.setdefault(o[0], o[1])
            known = {r[0]: (r[1], r[2]) for r in
                     self.db.execute("SELECT host, data IS NOT NULL, fetched_at FROM icons")}
        due = []
        for host, origin in hosts.items():
            k = known.get(host)
            if k is None or (not k[0] and now - k[1] > ICON_RETRY_DAYS * 86400):
                due.append((host, origin))
        return due

    def save_icon(self, host, result):
        now = time.time()
        with self.lock:
            if result:
                self.db.execute("INSERT OR REPLACE INTO icons VALUES (?, ?, ?, ?)", (host, result[0], result[1], now))
            else:  # never replace an icon we already have
                self.db.execute("INSERT INTO icons VALUES (?, NULL, NULL, ?) "
                                "ON CONFLICT(host) DO UPDATE SET fetched_at=excluded.fetched_at"
                                " WHERE data IS NULL", (host, now))

    def icons_choice(self):
        """The user's answer to "fetch site icons?": None (not asked yet), "on" or "off"."""
        return self.get_meta(ICONS_META)

    def set_icons_choice(self, on: bool):
        self.set_meta(ICONS_META, "on" if on else "off")

    def icon(self, host):
        with self.lock:
            r = self.db.execute("SELECT data, ctype FROM icons WHERE host=? AND data IS NOT NULL",
                                (host,)).fetchone()
        return (bytes(r[0]), r[1]) if r else None

    def rules(self) -> list:
        with self.lock:
            return [dict(r) for r in self.db.execute(
                "SELECT id, domain, tag FROM rules ORDER BY domain, tag")]

    def state(self) -> dict:
        bms = self.bookmarks()
        last = self.get_meta("last_export")
        last = float(last) if last else None
        remind = bool(bms) and (last is None or time.time() - last > REMIND_DAYS * 86400)
        return {"bookmarks": bms, "rules": self.rules(), "last_export": last, "remind": remind,
                "fetch_icons": self.icons_choice()}

    # -- editing
    def _exists(self, db, key, other_than=None):
        r = db.execute("SELECT id FROM bookmarks WHERE url_key=?", (key,)).fetchone()
        return r is not None and r[0] != other_than

    def add(self, url, title="", notes="", tags=None) -> int:
        """Add a bookmark from the page. Raises Conflict if the link is already saved or archived."""
        url = clean_url(url)
        key = url_key(url)
        tags = clean_tags(tags or [])
        now = time.time()
        with self.tx() as db:
            r = db.execute("SELECT id, archived_at FROM bookmarks WHERE url_key=?", (key,)).fetchone()
            if r is not None and r["archived_at"] is not None:
                raise Conflict("That link is in your Archive.", archived_id=r["id"])
            if r is not None:
                raise Conflict("That link is already saved.")
            cur = db.execute(
                "INSERT INTO bookmarks (url_key, url, title, title_edited, notes, source, in_safari,"
                " created_at, updated_at) VALUES (?, ?, ?, 1, ?, 'app', NULL, ?, ?)",
                (key, url, clean_text(title, 500), clean_text(notes, 5000, True), now, now))
            bid = cur.lastrowid
            db.executemany("INSERT OR IGNORE INTO tags VALUES (?, ?, 'user')", [(bid, t) for t in tags])
            self._apply_rules(db, [bid])
        return bid

    def update(self, bid: int, data: dict):
        """Edit a bookmark's title, link, notes or tags. A title you edit is kept through Safari imports."""
        with self.tx() as db:
            r = db.execute("SELECT * FROM bookmarks WHERE id=?", (bid,)).fetchone()
            if r is None:
                raise NotFound("That bookmark no longer exists.")
            sets, vals = [], []
            if "title" in data:
                title = clean_text(data["title"], 500)
                if title != r["title"]:
                    sets += ["title=?", "title_edited=1"]
                    vals.append(title)
            if "url" in data:
                url = clean_url(data["url"], strict=data["url"] != r["url"])
                key = url_key(url)
                if key != r["url_key"] and self._exists(db, key, bid):
                    raise Conflict("Another bookmark already has that link.")
                if url != r["url"]:
                    sets += ["url=?", "url_key=?"]
                    vals += [url, key]
            if "notes" in data:
                sets.append("notes=?")
                vals.append(clean_text(data["notes"], 5000, True))
            if "tags" in data:
                tags = clean_tags(data["tags"])
                db.execute("DELETE FROM tags WHERE bookmark_id=? AND kind='user'", (bid,))
                db.executemany("INSERT OR IGNORE INTO tags VALUES (?, ?, 'user')", [(bid, t) for t in tags])
            sets.append("updated_at=?")
            vals.append(time.time())
            db.execute(f"UPDATE bookmarks SET {', '.join(sets)} WHERE id=?", (*vals, bid))

    def archive(self, ids, archived: bool = True) -> int:
        ids = [int(i) for i in ids]
        when = time.time() if archived else None
        with self.tx() as db:
            return sum(db.execute("UPDATE bookmarks SET archived_at=? WHERE id=?", (when, i)).rowcount for i in ids)

    def delete(self, ids) -> int:
        """Permanent. Only archived bookmarks can be deleted (archive first)."""
        ids = [int(i) for i in ids]
        with self.tx() as db:
            return sum(db.execute("DELETE FROM bookmarks WHERE id=? AND archived_at IS NOT NULL", (i,)).rowcount
                       for i in ids)

    def bulk_tags(self, ids, add=(), remove=()):
        """Add or remove your tags on several bookmarks."""
        ids = [int(i) for i in ids]
        add, remove = clean_tags(list(add)), clean_tags(list(remove))
        now = time.time()
        with self.tx() as db:
            for i in ids:
                db.executemany("INSERT OR IGNORE INTO tags SELECT id, ?, 'user' FROM bookmarks WHERE id=?",
                               [(t, i) for t in add])
                db.executemany("DELETE FROM tags WHERE bookmark_id=? AND name=? AND kind='user'",
                               [(i, t) for t in remove])
                db.execute("UPDATE bookmarks SET updated_at=? WHERE id=?", (now, i))

    def rename_tag(self, old, new):
        """Rename one of your tags everywhere, with its rules. Renaming to an existing tag merges them."""
        old, new = clean_text(old, 64), clean_tag(new)
        with self.tx() as db:
            ids = [r[0] for r in db.execute("SELECT bookmark_id FROM tags WHERE name=? AND kind='user'", (old,))]
            if not ids:
                raise NotFound("Only tags you created can be renamed. Rename Safari folders in Safari.")
            db.execute("DELETE FROM tags WHERE name=? AND kind='user'", (old,))
            db.executemany("INSERT OR IGNORE INTO tags VALUES (?, ?, 'user')", [(i, new) for i in ids])
            db.execute("UPDATE OR IGNORE rules SET tag=? WHERE tag=?", (new, old))
            # Rules left on the old name are duplicates of a rule the new name already had.
            # Tag names ignore case, so for a case-only rename "old" also matches the rules
            # just renamed: deleting would lose them.
            if old.lower() != new.lower():
                db.execute("DELETE FROM rules WHERE tag=?", (old,))

    def delete_tag(self, name) -> dict:
        """Remove one of your tags from every bookmark, and delete the auto-tag rules that add it
        (otherwise new bookmarks, imports and "Apply rules" would bring the tag back)."""
        name = clean_text(name, 64)
        with self.tx() as db:
            n = db.execute("DELETE FROM tags WHERE name=? AND kind='user'", (name,)).rowcount
            rules = db.execute("DELETE FROM rules WHERE tag=?", (name,)).rowcount
        return {"bookmarks": n, "rules": rules}

    # -- auto-tag rules
    def add_rule(self, domain, tag):
        domain, tag = clean_domain(domain), clean_tag(tag)
        with self.tx() as db:
            db.execute("INSERT OR IGNORE INTO rules (domain, tag) VALUES (?, ?)", (domain, tag))

    def delete_rule(self, rid):
        with self.tx() as db:
            db.execute("DELETE FROM rules WHERE id=?", (int(rid),))

    def apply_rules(self) -> int:
        with self.tx() as db:
            return self._apply_rules(db, None)

    def _apply_rules(self, db, ids) -> int:
        """Add rule tags to bookmarks whose site matches (all of them, or just ids). Returns tags added."""
        rules = db.execute("SELECT domain, tag FROM rules").fetchall()
        if not rules:
            return 0
        if ids is None:
            rows = db.execute("SELECT id, url FROM bookmarks").fetchall()
        else:
            rows = [db.execute("SELECT id, url FROM bookmarks WHERE id=?", (i,)).fetchone() for i in ids]
        added = 0
        for r in rows:
            for rule in rules:
                if r and rule_matches(rule["domain"], r["url"]):
                    added += db.execute("INSERT OR IGNORE INTO tags VALUES (?, ?, 'user')",
                                        (r["id"], rule["tag"])).rowcount
        return added

    # -- import
    def _incoming(self, items, skipped=None) -> dict:
        """Imported items by url_key, duplicates merged. Invalid links are skipped and listed in skipped."""
        incoming = {}
        for it in items:
            try:
                url = clean_url(it["url"], strict=False)
            except ValueError:
                if skipped is not None:
                    skipped.append(clean_text(it["title"], 200) or str(it["url"])[:200])
                continue
            k = url_key(url)
            e = incoming.setdefault(k, {"url": url, "title": clean_text(it["title"], 500),
                                        "folders": set(), "order": len(incoming),
                                        "add_date": it.get("add_date")})
            if it.get("folder"):
                e["folders"].add(it["folder"])
        return incoming

    @staticmethod
    def _as_safari(incoming) -> dict:
        for e in incoming.values():
            e["folders"] = {SAFARI + "/" + f for f in e["folders"]} or {SAFARI}
        return incoming

    def plan_import(self, items) -> dict:
        """Preview a Safari import: what would be added, updated, flagged or kept. Changes nothing."""
        skipped = []
        incoming = self._as_safari(self._incoming(items, skipped))
        with self.lock:
            rows = {r["url_key"]: r for r in self.db.execute("SELECT * FROM bookmarks")}
            folders = {}
            for t in self.db.execute("SELECT bookmark_id, name FROM tags WHERE kind='folder'"):
                if is_safari_tag(t[1]):
                    folders.setdefault(t[0], set()).add(t[1])
        groups = {k: [] for k in ("new", "updated", "kept_edits", "back", "gone", "archived")}
        unchanged = dated = 0
        has_rl = any(RL_TAG in e["folders"] for e in incoming.values())
        for k, e in incoming.items():
            r = rows.get(k)
            if r is None:
                groups["new"].append(e["title"] or e["url"])
                continue
            if e["add_date"] and e["add_date"] < r["created_at"] - 60:
                dated += 1
            label = r["title"] or r["url"]
            if r["archived_at"] is not None:
                groups["archived"].append(label)  # still updated quietly, but stays in the Archive
                continue
            title_changed = e["title"] != r["safari_title"]
            folders_changed = e["folders"] != folders.get(r["id"], set())
            if r["in_safari"] == 0:
                groups["back"].append(label)
            elif title_changed and r["title_edited"] and e["title"] != r["title"]:
                groups["kept_edits"].append(label)
            elif (title_changed and not r["title_edited"]) or folders_changed:
                groups["updated"].append(label)
            else:
                unchanged += 1
        for k, r in rows.items():
            if r["in_safari"] == 1 and k not in incoming and \
                    (has_rl or RL_TAG not in folders.get(r["id"], set())):
                groups["gone"].append(r["title"] or r["url"])
        groups["skipped"] = skipped
        counts = {k: len(v) for k, v in groups.items()}
        counts["unchanged"] = unchanged
        counts["dated"] = dated
        counts["total"] = len(incoming)
        return {"source": "safari", "counts": counts, "examples": {k: v[:50] for k, v in groups.items()}}

    def apply_import(self, items, make_room: bool = False) -> dict:
        """Apply a Safari import, after a backup. Safari decides its own titles, folders and order;
        your tags, notes and edited titles are kept. Bookmarks missing from Safari are flagged, never deleted."""
        summary = self.plan_import(items)
        incoming = self._as_safari(self._incoming(items))
        self._room_for_import(make_room)
        backup = self.backup()
        now = time.time()
        with self.tx() as db:
            new_ids = []
            for k, e in incoming.items():
                r = db.execute("SELECT * FROM bookmarks WHERE url_key=?", (k,)).fetchone()
                if r is None:
                    cur = db.execute(
                        "INSERT INTO bookmarks (url_key, url, title, safari_title, source, in_safari,"
                        " safari_order, created_at, updated_at) VALUES (?, ?, ?, ?, 'safari', 1, ?, ?, ?)",
                        (k, e["url"], e["title"], e["title"], e["order"], e["add_date"] or now, now))
                    bid = cur.lastrowid
                    new_ids.append(bid)
                else:
                    bid = r["id"]
                    if e["add_date"] and e["add_date"] < r["created_at"] - 60:
                        db.execute("UPDATE bookmarks SET created_at=? WHERE id=?", (e["add_date"], bid))
                    title = r["title"] if r["title_edited"] else e["title"]
                    changed = title != r["title"]
                    db.execute("UPDATE bookmarks SET title=?, safari_title=?, in_safari=1, safari_order=?,"
                               " updated_at=? WHERE id=?",
                               (title, e["title"], e["order"], now if changed else r["updated_at"], bid))
                db.execute(f"DELETE FROM tags WHERE bookmark_id=? AND kind='folder' AND {SAFARI_TAGS}", (bid,))
                db.executemany("INSERT OR IGNORE INTO tags VALUES (?, ?, 'folder')",
                               [(bid, f) for f in sorted(e["folders"])])
            has_rl = any(RL_TAG in e["folders"] for e in incoming.values())
            in_rl = {r[0] for r in db.execute("SELECT bookmark_id FROM tags WHERE kind='folder' AND name=?",
                                               (RL_TAG,))}
            for r in db.execute("SELECT id, url_key FROM bookmarks WHERE in_safari=1").fetchall():
                if r["url_key"] not in incoming and (has_rl or r["id"] not in in_rl):
                    db.execute("UPDATE bookmarks SET in_safari=0 WHERE id=?", (r["id"],))
            self._apply_rules(db, new_ids)
        self.set_meta("last_import", str(now))
        summary["backup"] = backup.name if backup else None
        return summary

    def plan_chrome(self, items, browser: str = "Chrome") -> dict:
        """Preview a Chrome or Firefox import. Changes nothing."""
        skipped = []
        incoming = self._incoming(items, skipped)
        with self.lock:
            rows = {r["url_key"]: r for r in self.db.execute("SELECT url_key, url, title, created_at FROM bookmarks")}
        groups = {"new": [], "known": [], "skipped": skipped}
        dated = 0
        for k, e in incoming.items():
            r = rows.get(k)
            if r is None:
                groups["new"].append(e["title"] or e["url"])
            else:
                groups["known"].append(r["title"] or r["url"])
                if e["add_date"] and e["add_date"] < r["created_at"] - 60:
                    dated += 1
        counts = {k: len(v) for k, v in groups.items()}
        counts.update(dated=dated, total=len(incoming))
        return {"source": browser.lower(), "counts": counts, "examples": {k: v[:50] for k, v in groups.items()}}

    def apply_chrome(self, items, browser: str = "Chrome", make_room: bool = False) -> dict:
        """Import from Chrome or Firefox: adds bookmarks, folder tags (under the browser's name)
        and real dates. Never changes Safari tracking, titles you edited, or anything else."""
        summary = self.plan_chrome(items, browser)
        incoming = self._incoming(items)
        self._room_for_import(make_room)
        backup = self.backup()
        now = time.time()
        with self.tx() as db:
            new_ids = []
            for k, e in incoming.items():
                tags = [browser + "/" + f for f in sorted(e["folders"])] or [browser]
                r = db.execute("SELECT id, created_at FROM bookmarks WHERE url_key=?", (k,)).fetchone()
                if r is None:
                    cur = db.execute(
                        "INSERT INTO bookmarks (url_key, url, title, source, in_safari, created_at, updated_at)"
                        " VALUES (?, ?, ?, 'app', NULL, ?, ?)",
                        (k, e["url"], e["title"], e["add_date"] or now, now))
                    bid = cur.lastrowid
                    new_ids.append(bid)
                else:
                    bid = r["id"]
                    if e["add_date"] and e["add_date"] < r["created_at"] - 60:
                        db.execute("UPDATE bookmarks SET created_at=? WHERE id=?", (e["add_date"], bid))
                db.executemany("INSERT OR IGNORE INTO tags VALUES (?, ?, 'folder')", [(bid, t) for t in tags])
            self._apply_rules(db, new_ids)
        self.set_meta(f"last_{browser.lower()}_import", str(now))
        summary["backup"] = backup.name if backup else None
        return summary

    def plan(self, data: bytes, source: str) -> dict:
        if source == "chrome":
            return self.plan_chrome(parse_export(data, "chrome"))
        return self.plan_import(safari_items(data))

    def apply(self, data: bytes, source: str, make_room: bool = False) -> dict:
        if source == "chrome":
            return self.apply_chrome(parse_export(data, "chrome"), make_room=make_room)
        return self.apply_import(safari_items(data), make_room=make_room)

    def _room_for_import(self, make_room: bool):
        """An import needs room for a backup plus its changes: about twice the database. If there
        isn't, raise DiskFull, saying whether deleting the older backups would make room. With
        make_room (only after the user agrees), delete them first, keeping the newest."""
        needed = 2 * self.path.stat().st_size + SPACE_MARGIN
        free = shutil.disk_usage(self.data_dir).free
        if free >= needed:
            return
        older = self._backup_files()[:-1]
        older_bytes = sum(f.stat().st_size for f in older)
        can_make_room = bool(older) and free + older_bytes >= needed
        if make_room and can_make_room:   # never delete them unless that makes enough room
            for f in older:
                f.unlink()
            if shutil.disk_usage(self.data_dir).free >= needed:
                return
            raise DiskFull(f"Bookman deleted {len(older)} older backup(s), as you agreed, but the disk filled up "
                           "further meanwhile, so there still isn't room. The import wasn't done.")
        raise DiskFull("Your disk is too full for this import. Bookman needs about "
                       f"{needed // (1024 * 1024) + 1} MB free. Nothing was changed.",
                       can_make_room=can_make_room, older_backups=len(older), older_bytes=older_bytes)

    # -- deleting what Bookman keeps (Settings › Your data)
    @property
    def log_path(self) -> Path:
        return self.data_dir / "bookman.log"   # written by the server process (see cmd_open)

    def _backup_files(self) -> list:
        bdir = self.data_dir / "backups"
        return sorted(bdir.glob("bookman-*.db")) if bdir.is_dir() else []

    def data_info(self) -> dict:
        """What Bookman is keeping, for the Settings panel."""
        def size(f):
            try:
                return f.stat().st_size
            except OSError:
                return 0
        backups = self._backup_files()
        with self.lock:
            n_icons = self.db.execute("SELECT COUNT(*) FROM icons WHERE data IS NOT NULL").fetchone()[0]
            n_bookmarks = self.db.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0]
        free = shutil.disk_usage(self.data_dir).free
        return {"data_dir": str(self.data_dir), "db_bytes": size(self.path), "bookmarks": n_bookmarks,
                "backups": len(backups), "backup_bytes": sum(size(f) for f in backups),
                "backup_list": [self._describe_backup(f) for f in reversed(backups)],   # newest first
                "log_bytes": size(self.log_path), "icons": n_icons,
                "free_bytes": free, "low_space": free < LOW_SPACE}

    def _vacuum(self) -> bool:
        """Shrink the database file after deleting. It needs free space for a temporary copy, so
        on a full disk it's skipped (False): deleted data is already overwritten (secure_delete)."""
        with self.lock:
            try:
                self.db.execute("VACUUM")
                return True
            except sqlite3.Error as e:
                if is_disk_full(e, self.data_dir):
                    return False
                raise

    @staticmethod
    def _open_backup(path: Path):
        """A backup, opened read-only: looking at or restoring it never changes it."""
        return sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True)

    def _describe_backup(self, path: Path) -> dict:
        """A backup for the Settings list: its file name, when it was saved, and what it holds."""
        try:
            saved = datetime.strptime(path.name, "bookman-%Y%m%d-%H%M%S-%f.db").timestamp()
        except ValueError:
            saved = path.stat().st_mtime
        try:
            con = self._open_backup(path)
            try:
                n = con.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0]
            finally:
                con.close()
        except sqlite3.Error:
            n = None   # unreadable: shown as such, and restoring it is refused
        return {"name": path.name, "saved_at": saved, "bookmarks": n, "bytes": path.stat().st_size}

    def restore_backup(self, name: str) -> dict:
        """Replace ALL current data (bookmarks, tags, notes, rules, settings) with a backup's.
        Destructive, so the page asks the user to type "restore" first, and the current data is
        backed up before anything changes: restoring that backup undoes this."""
        chosen = {f.name: f for f in self._backup_files()}.get(name)
        if chosen is None:
            raise NotFound("That backup no longer exists. Nothing was changed.")
        # Read the backup into memory first: saving the current data as a new backup below
        # may delete the oldest backup, which could be this one.
        copy = sqlite3.connect(":memory:")
        try:
            try:
                src = self._open_backup(chosen)
                try:
                    if src.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        raise ValueError("That backup is damaged, so it can't be restored. Nothing was changed.")
                    if src.execute("PRAGMA user_version").fetchone()[0] > SCHEMA_VERSION:
                        raise ValueError("That backup was made by a newer version of Bookman. Nothing was changed.")
                    src.backup(copy)
                finally:
                    src.close()
            except sqlite3.OperationalError:
                raise
            except sqlite3.DatabaseError:
                raise ValueError("That backup is damaged, so it can't be restored. Nothing was changed.")
            with self.lock:
                ensure_space(self.data_dir, self.path.stat().st_size + chosen.stat().st_size)
                before = self.backup()      # the current data, so this can be undone
                copy.backup(self.db)        # replaces the database's contents in one step
                self.db.executescript(SCHEMA)   # a backup from an older Bookman: bring it up to date
                self._migrate()
                self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                n = self.db.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0]
        finally:
            copy.close()
        return {"restored": name, "bookmarks": n, "undo_backup": before.name if before else None}

    def delete_backups(self) -> int:
        """Delete the automatic backups. They hold copies of bookmarks you may have deleted since."""
        files = self._backup_files()
        for f in files:
            f.unlink()
        return len(files)

    def clear_log(self):
        """Empty bookman.log. Truncated, not removed: a running server keeps writing to it."""
        if self.log_path.exists():
            os.truncate(self.log_path, 0)

    def delete_icons(self) -> int:
        """Delete stored site icons (they show which sites you bookmarked). Not re-fetched unless icons are on."""
        with self.tx() as db:
            n = db.execute("DELETE FROM icons").rowcount
        self.shrunk = self._vacuum()
        return n

    def delete_all(self):
        """Delete every bookmark, tag, note, rule, icon and setting, plus backups and the log.
        No backup is taken first: the point is to leave nothing behind. Backups and the log go
        first, which frees space if the disk is full."""
        self.delete_backups()
        self.clear_log()
        with self.tx() as db:
            for table in ("tags", "bookmarks", "rules", "icons", "meta"):
                db.execute(f"DELETE FROM {table}")
        self._migrate()   # mark the (now empty) database as up to date again
        self.shrunk = self._vacuum()

    def backup(self):
        """Copy the database into backups/, keeping the newest KEEP_BACKUPS. None if it's empty."""
        with self.lock:
            if self.db.execute("SELECT 1 FROM bookmarks LIMIT 1").fetchone() is None:
                return None
            bdir = self.data_dir / "backups"
            bdir.mkdir(mode=0o700, exist_ok=True)
            for leftover in bdir.glob("*.partial"):
                leftover.unlink()
            dest = bdir / f"bookman-{datetime.now():%Y%m%d-%H%M%S-%f}.db"
            # Written under another name and renamed when complete, so a backup cut short (a full
            # disk) is never mistaken for a good one, or kept in place of one.
            partial = dest.with_name(dest.name + ".partial")
            try:
                out = sqlite3.connect(str(partial))
                try:
                    self.db.backup(out)
                finally:
                    out.close()
                os.chmod(partial, 0o600)
                os.replace(partial, dest)
            except BaseException:
                partial.unlink(missing_ok=True)
                raise
        for old in sorted(bdir.glob("bookman-*.db"))[:-KEEP_BACKUPS]:
            old.unlink()
        return dest

    # -- export / restore
    def _note_export(self):
        """Remember when you last exported, for the backup reminder. Best effort: on a full
        disk the export itself (made in memory, saved by Safari) must still work."""
        try:
            self.set_meta("last_export", str(time.time()))
        except sqlite3.Error:
            pass

    def export_json(self) -> bytes:
        """Everything, for `bookman restore`."""
        keys = ("url", "title", "notes", "user_tags", "folder_tags", "source", "in_safari",
                "safari_order", "created_at", "updated_at", "archived_at")
        data = {"format": "bookman", "version": 1,
                "exported_at": datetime.now().isoformat(timespec="seconds"),
                "bookmarks": [{k: b[k] for k in keys} for b in self.bookmarks()],
                "rules": [{"domain": r["domain"], "tag": r["tag"]} for r in self.rules()]}
        self._note_export()
        return json.dumps(data, indent=1, ensure_ascii=False).encode("utf-8")

    def export_html(self) -> bytes:
        """A Netscape bookmarks file Safari can import. Each bookmark goes in its Safari folder (else its
        browser folder, else 'Bookman'). Archived bookmarks, tags and notes are left out."""
        tree = {"folders": {}, "items": []}
        bms = sorted((b for b in self.bookmarks() if b["archived_at"] is None), key=lambda b: (b["safari_order"] is None, b["safari_order"] or 0,
                                                       b["created_at"]))
        for b in bms:
            ft = sorted(b["folder_tags"], key=lambda t: not is_safari_tag(t))  # Safari's own folder first
            if not ft:
                path = ["Bookman"]
            elif is_safari_tag(ft[0]):
                path = ft[0].split("/")[1:]  # back to Safari's own folder; bare "Safari" is the top level
            else:
                path = ft[0].split("/")
            node = tree
            for part in path:
                node = node["folders"].setdefault(part, {"folders": {}, "items": []})
            node["items"].append(b)
        esc = html.escape
        lines = ["<!DOCTYPE NETSCAPE-Bookmark-file-1>", BOOKMAN_MARK,
                 '<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">',
                 "<TITLE>Bookmarks</TITLE>", "<H1>Bookmarks</H1>", "<DL><p>"]

        def walk(node, depth):
            ind = "    " * depth
            for name, child in node["folders"].items():
                lines.append(f"{ind}<DT><H3>{esc(name)}</H3>")
                lines.append(f"{ind}<DL><p>")
                walk(child, depth + 1)
                lines.append(f"{ind}</DL><p>")
            for b in node["items"]:
                tags = ",".join(b["user_tags"])
                extra = f' TAGS="{esc(tags)}"' if tags else ""
                lines.append(f'{ind}<DT><A HREF="{esc(b["url"])}" ADD_DATE="{int(b["created_at"])}"{extra}>'
                             f'{esc(b["title"] or b["url"])}</A>')
                if b["notes"]:
                    lines.append(f"{ind}<DD>{esc(b['notes'])}")

        walk(tree, 1)
        lines.append("</DL><p>")
        self._note_export()
        return ("\n".join(lines) + "\n").encode("utf-8")

    def restore_json(self, raw: bytes) -> int:
        """Load a Bookman JSON export into an empty database. All or nothing: if any part of the
        file is damaged, nothing is restored and the error says which bookmark or rule."""
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:  # also covers text that isn't UTF-8
            raise ValueError("That file isn't a Bookman backup: it can't be read as JSON.")
        if not isinstance(data, dict) or data.get("format") != "bookman":
            raise ValueError("That file isn't a Bookman backup (.json from Export › Full backup).")
        bookmarks, rules = data.get("bookmarks"), data.get("rules", [])
        if not isinstance(bookmarks, list) or not isinstance(rules, list):
            raise ValueError("That backup is damaged: its list of bookmarks or rules is missing.")
        ensure_space(self.data_dir, 2 * len(raw))
        with self.tx() as db:
            if db.execute("SELECT 1 FROM bookmarks LIMIT 1").fetchone():
                raise Conflict("Restore only works into an empty database, so it can't mix with your bookmarks. "
                               "Use Settings › Delete all data first, or choose another data folder.")
            for n, b in enumerate(bookmarks, 1):
                try:
                    self._restore_bookmark(db, b)
                except (ValueError, TypeError, KeyError, AttributeError) as e:
                    detail = _lower_first(str(e).rstrip(".")) if isinstance(e, ValueError) else "a field is missing or has the wrong type"
                    raise ValueError(f"That backup is damaged at bookmark {n}: {detail}. Nothing was restored.")
            for n, r in enumerate(rules, 1):
                try:
                    db.execute("INSERT OR IGNORE INTO rules (domain, tag) VALUES (?, ?)",
                               (clean_domain(r["domain"]), clean_tag(r["tag"])))
                except (ValueError, TypeError, KeyError) as e:
                    detail = _lower_first(str(e).rstrip(".")) if isinstance(e, ValueError) else "a field is missing or has the wrong type"
                    raise ValueError(f"That backup is damaged at rule {n}: {detail}. Nothing was restored.")
            return db.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0]

    @staticmethod
    def _restore_bookmark(db, b):
        """One bookmark from a JSON export. Raises ValueError/TypeError/KeyError if it's damaged."""
        def when(key, default):
            v = b.get(key)
            return float(v) if v else default
        url = clean_url(b["url"], strict=False)
        in_safari = b.get("in_safari") if b.get("in_safari") in (0, 1) else None
        order = b.get("safari_order")
        cur = db.execute(
            "INSERT OR IGNORE INTO bookmarks (url_key, url, title, safari_title, title_edited, notes,"
            " source, in_safari, safari_order, created_at, updated_at, archived_at)"
            " VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)",
            (url_key(url), url, clean_text(b.get("title"), 500), clean_text(b.get("title"), 500),
             clean_text(b.get("notes"), 5000, True), "app" if b.get("source") == "app" else "safari",
             in_safari, int(order) if order is not None else None,
             when("created_at", time.time()), when("updated_at", time.time()), when("archived_at", None)))
        if cur.rowcount:  # a link listed twice is restored once
            bid = cur.lastrowid
            folders = b.get("folder_tags", [])
            if not isinstance(folders, list):
                raise TypeError("folder_tags")
            db.executemany("INSERT OR IGNORE INTO tags VALUES (?, ?, 'user')",
                           [(bid, t) for t in clean_tags(b.get("user_tags", []))])
            db.executemany("INSERT OR IGNORE INTO tags VALUES (?, ?, 'folder')",
                           [(bid, clean_text(t, 600)) for t in folders if t])


# ---------------------------------------------------------------- web server

CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
       "connect-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'")
STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/app.css": ("app.css", "text/css; charset=utf-8"),
          "/help": ("help.html", "text/html; charset=utf-8")}


class App(ThreadingHTTPServer):
    """The local web server for one account, on 127.0.0.1. Holds the token every API request must
    carry, and stops itself when no Bookman tab has been visible for `idle` seconds."""
    daemon_threads = True

    def __init__(self, store: Store, port: int = PORT, idle: int = IDLE_SECONDS, fetch_icons: bool = False):
        super().__init__((HOST, port), Handler)
        self.store = store
        self.icons = IconFetcher(store, enabled=fetch_icons)
        self.port = self.server_address[1]
        self.token = secrets.token_urlsafe(32)
        self.allowed_hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        self.allowed_origins = {f"http://{h}" for h in self.allowed_hosts}
        self.idle = idle
        self.last_seen = time.monotonic()
        # The page's files, read once at start: the page always matches this server's code, even
        # if the files change (an update) while it runs. A restart picks up the new ones.
        self.static = {path: ((STATIC_DIR / name).read_bytes(), ctype) for path, (name, ctype) in STATIC.items()}

    def handle_error(self, request, client_address):
        log(error=True)   # the default prints to stderr, which fails on a full disk

    def watch_idle(self):
        while True:
            time.sleep(min(15, self.idle))
            if time.monotonic() - self.last_seen > self.idle:
                self.shutdown()
                return


class Handler(BaseHTTPRequestHandler):
    """Serves the page and its API. Every request goes through _guard first. Nothing is logged."""
    server_version = "Bookman"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass  # never log requests: URLs and titles stay out of log files

    # -- responses
    def _raw(self, code, body: bytes, ctype: str, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code, obj):
        self._raw(code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

    def _guard(self, api: bool) -> bool:
        """Refuse anything not from Bookman's own page: a wrong Host (DNS rebinding), another site's
        Origin or Sec-Fetch-Site, or for the API a missing or wrong token."""
        srv = self.server
        if self.headers.get("Host", "") not in srv.allowed_hosts:
            self._json(421, {"error": "Wrong host."})
            return False
        origin = self.headers.get("Origin")
        site = self.headers.get("Sec-Fetch-Site")
        if (origin is not None and origin not in srv.allowed_origins) or \
                (site is not None and site not in ("same-origin", "none")):
            self._json(403, {"error": "Requests from other sites are not allowed."})
            return False
        if api and not secrets.compare_digest(self.headers.get("X-Bookman-Token", "").encode(),
                                              srv.token.encode()):
            self._json(403, {"error": "This page is out of date. Reload it."})
            return False
        srv.last_seen = time.monotonic()
        return True

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("Bad request.")
        if n < 0:  # read(-1) would wait until the sender hangs up
            raise ValueError("Bad request.")
        if n > MAX_BODY:
            raise ValueError("That request is too large.")
        data = json.loads(self.rfile.read(n) or b"{}")
        if not isinstance(data, dict):
            raise ValueError("Bad request.")
        return data

    def _run(self, fn):
        """Run an API action and answer in JSON. ValueError is 400, NotFound 404, Conflict 409;
        anything else is 500, with details only in the log."""
        try:
            result = fn()
            self._json(200, result if result is not None else {"ok": True})
        except (ValueError, KeyError, TypeError) as e:
            self._json(400, {"error": str(e) if isinstance(e, ValueError) else "Bad request."})
        except NotFound as e:
            self._json(404, {"error": str(e)})
        except Conflict as e:
            self._json(409, dict(e.data, error=str(e)))
        except CannotOpen as e:
            self._json(503, {"error": str(e)})
        except Exception as e:
            if is_busy(e):
                self._json(503, {"error": BUSY})
                return
            if is_disk_full(e, self.server.store.data_dir):
                self._json(507, dict(e.data, error=str(e)) if isinstance(e, DiskFull) else {"error": DISK_FULL})
                return
            log(error=True)
            self._json(500, {"error": f"Something went wrong. See {self.server.store.data_dir / 'bookman.log'}"})

    # -- routes
    def do_GET(self):
        """The page and its files, site icons, and the read-only API (state, data, export)."""
        path, _, query = self.path.partition("?")
        store = self.server.store
        if path == "/favicon.ico":
            self._raw(204, b"", "text/plain")
        elif path == "/ping":
            if self._guard(False):
                # With ?challenge=, prove this server belongs to the asking account: only that
                # account can read the token from SERVER_KEY in its private data folder.
                challenge = parse_qs(query).get("challenge", [""])[0]
                reply = {"app": "bookman"}
                if re.fullmatch(r"[0-9a-f]{32,64}", challenge):
                    reply["proof"] = _proof(self.server.token, challenge)
                self._json(200, reply)
        elif path in STATIC:
            if self._guard(False):
                body, ctype = self.server.static[path]
                if path == "/":
                    body = body.replace(b"{{TOKEN}}", self.server.token.encode())
                self._raw(200, body, ctype)
        elif path == "/icon":
            if self._guard(False):
                found = store.icon(parse_qs(query).get("h", [""])[0])
                if found:
                    # sandbox: an SVG icon opened directly can't run anything
                    self._raw(200, found[0], found[1], {"Content-Security-Policy": "sandbox"})
                else:
                    self._json(404, {"error": "No icon."})
        elif path == "/api/state":
            if self._guard(True):
                self._run(lambda: dict(store.state(), icons_fetching=self.server.icons.busy))
        elif path == "/api/data":
            if self._guard(True):
                self._run(store.data_info)
        elif path == "/api/export":
            if self._guard(True):
                fmt = parse_qs(query).get("format", ["json"])[0]
                try:
                    if fmt == "html":
                        body, ctype = store.export_html(), "text/html; charset=utf-8"
                    else:
                        body, ctype = store.export_json(), "application/json; charset=utf-8"
                except Exception:
                    log(error=True)
                    self._json(500, {"error": "Export failed."})
                    return
                self._raw(200, body, ctype, {"Content-Disposition": "attachment"})
        else:
            self._json(404, {"error": "Not found."})

    def do_POST(self):
        """API changes. Each answers with the bookmarks it changed, so the page needn't reload."""
        path = self.path.partition("?")[0]
        if not self._guard(True):
            return
        s = self.server.store
        m = re.fullmatch(r"/api/bookmarks/(\d+)", path)
        routes = {
            "/api/ping": lambda b: None,
            "/api/bookmarks": lambda b: _changed(s, [s.add(b.get("url"), b.get("title"), b.get("notes"),
                                                           b.get("tags", []))]),
            "/api/bookmarks/delete": lambda b: _deleted(s, b["ids"]),
            "/api/bookmarks/archive": lambda b: (s.archive(b["ids"], bool(b.get("archived", True))), _changed(s, b["ids"]))[1],
            "/api/tags/bulk": lambda b: (s.bulk_tags(b["ids"], b.get("add", []), b.get("remove", [])), _changed(s, b["ids"]))[1],
            "/api/tags/rename": lambda b: s.rename_tag(b["old"], b["new"]),
            "/api/tags/delete": lambda b: s.delete_tag(b["name"]),
            "/api/rules": lambda b: s.add_rule(b["domain"], b["tag"]),
            "/api/rules/delete": lambda b: s.delete_rule(b["id"]),
            "/api/rules/apply": lambda b: {"added": s.apply_rules()},
            "/api/settings/icons": lambda b: _set_icons(s, b),
            "/api/data/delete": lambda b: _delete_data(s, b),
            "/api/backups/restore": lambda b: _restore_backup(s, b),
            "/api/import/preview": lambda b: s.plan(_b64(b["data"]), _source(b)),
            "/api/import/apply": lambda b: s.apply(_b64(b["data"]), _source(b), b.get("make_room") is True),
        }
        if m:
            handler = lambda b: (s.update(int(m.group(1)), b), _changed(s, [int(m.group(1))]))[1]  # noqa: E731
        elif path in routes:
            handler = routes[path]
        else:
            self._json(404, {"error": "Not found."})
            return
        self._run(lambda: handler(self._body()))
        if path not in ("/api/ping", "/api/data/delete"):  # deleting icons mustn't re-fetch them
            self.server.icons.start()  # fetch icons for any new sites (only if the user turned icons on)


def _changed(store, ids) -> dict:
    """Mutations answer with just the bookmarks they changed, so the page needn't reload everything."""
    if not isinstance(ids, list):
        raise ValueError("ids must be a list.")
    return {"bookmarks": store.bookmarks(ids), "id": ids[0] if len(ids) == 1 else None}


def _deleted(store, ids) -> dict:
    if not isinstance(ids, list):
        raise ValueError("ids must be a list.")
    store.delete(ids)
    remaining = {b["id"] for b in store.bookmarks(ids)}  # only archived bookmarks can be deleted
    return {"deleted": sorted({int(i) for i in ids} - remaining)}


def _set_icons(store, body) -> dict:
    """The user's choice from the "fetch site icons?" prompt or Settings."""
    on = body.get("enabled")
    if not isinstance(on, bool):
        raise ValueError("enabled must be true or false.")
    store.set_icons_choice(on)
    return {"fetch_icons": store.icons_choice()}  # do_POST then starts fetching if it's on


def _delete_data(store, body) -> dict:
    """Settings › Your data. Answers with what's left, for the panel to show."""
    what = body.get("what")
    actions = {"backups": store.delete_backups, "log": store.clear_log,
               "icons": store.delete_icons, "all": store.delete_all}
    if what not in actions:
        raise ValueError("Unknown kind of data.")
    store.shrunk = True
    actions[what]()
    return dict(store.data_info(), shrunk=store.shrunk)


def _restore_backup(store, body) -> dict:
    """Settings › Backups › Restore. The page sends confirm="restore" only after the user typed it:
    checked here too, so nothing else can trigger this by accident."""
    if body.get("confirm") != "restore":
        raise ValueError("Restoring a backup needs your confirmation. Nothing was changed.")
    name = body.get("name")
    if not isinstance(name, str):
        raise ValueError("Choose a backup to restore.")
    return dict(store.restore_backup(name), data=store.data_info())


def _source(body) -> str:
    src = body.get("source", "safari")
    if src not in ("safari", "chrome"):
        raise ValueError("Unknown import source.")
    return src


def _b64(s) -> bytes:
    try:
        return base64.b64decode(s, validate=True)
    except Exception:
        raise ValueError("That file could not be read.")


# ---------------------------------------------------------------- command line

def base_url(port: int = PORT) -> str:
    return f"http://127.0.0.1:{port}/"


SERVER_KEY = "server-key"   # in the data folder (private to this account): the running server's token


def _proof(token: str, challenge: str) -> str:
    return hmac.new(token.encode(), challenge.encode(), hashlib.sha256).hexdigest()


def write_server_key(data_dir: Path, token: str):
    path = Path(data_dir) / SERVER_KEY
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token)
    os.chmod(path, 0o600)


def remove_server_key(data_dir: Path, token: str):
    """Only if it's still ours: a newer server may have replaced it."""
    path = Path(data_dir) / SERVER_KEY
    try:
        if path.read_text() == token:
            path.unlink()
    except OSError:
        pass


def server_status(port: int = PORT, data_dir: Path = None) -> str:
    """"mine": this account's Bookman is running on the port. "none": nothing is listening.
    "other": something else is: another account's Bookman, or another program."""
    data_dir = Path(data_dir or DATA_DIR)
    challenge = secrets.token_hex(16)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never use a proxy
    try:
        with opener.open(f"{base_url(port)}ping?challenge={challenge}", timeout=1) as r:
            proof = json.loads(r.read()).get("proof", "")
    except urllib.error.URLError as e:
        refused = isinstance(e.reason, ConnectionRefusedError)
        return "none" if refused else "other"
    except Exception:
        return "other"
    try:
        token = (data_dir / SERVER_KEY).read_text()
    except OSError:
        return "other"
    return "mine" if hmac.compare_digest(str(proof), _proof(token, challenge)) else "other"


def is_running(port: int = PORT) -> bool:
    return server_status(port) == "mine"


PORT_TAKEN = ("Port {port} is in use by something else: another account's Bookman, or another program. "
              "To use a different port, set BOOKMAN_PORT, for example: BOOKMAN_PORT=48123 bookman")


def cmd_open() -> int:
    """Start this account's server if it isn't running, then open it in Safari."""
    status = server_status()
    if status == "other":
        print("bookman: " + PORT_TAKEN.format(port=PORT), file=sys.stderr)
        return 1
    if status == "none":
        Store(DATA_DIR).close()   # a damaged or too-new database: say so here, not just in the log
        log_path = DATA_DIR / "bookman.log"
        with open(log_path, "ab") as log:
            os.chmod(log_path, 0o600)
            # -I (isolated): ignore PYTHON* variables, user site-packages and modules planted
            # beside bookman.py, as the launcher does.
            subprocess.Popen([sys.executable, "-I", str(Path(__file__).resolve()), "serve"],
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                             start_new_session=True, close_fds=True)
        for _ in range(50):
            time.sleep(0.1)
            if server_status() == "mine":  # "other" may just mean it hasn't written its key yet
                break
        else:
            if shutil.disk_usage(DATA_DIR).free < SPACE_MARGIN:
                print("bookman: Bookman couldn't start because your disk is full. "
                      "Free up some space and try again.", file=sys.stderr)
            else:
                print(f"Bookman did not start. Details: {log_path}", file=sys.stderr)
            return 1
    subprocess.run(["open", "-a", "Safari", base_url()], check=False)
    return 0


def cmd_serve() -> int:
    """Run the server in this process until it's idle. cmd_open starts it in the background."""
    os.umask(0o077)
    store = Store(DATA_DIR)
    try:
        srv = App(store, PORT, fetch_icons=True)
    except OSError as e:
        log(PORT_TAKEN.format(port=PORT) + f" ({e})")
        return 1
    write_server_key(DATA_DIR, srv.token)  # lets this account's `bookman` recognise it
    threading.Thread(target=srv.watch_idle, daemon=True).start()
    srv.icons.start()
    log(f"Bookman running at {base_url(srv.port)}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        remove_server_key(DATA_DIR, srv.token)
        store.close()
    log("Bookman stopped")
    return 0


def _print_summary(s: dict):
    """Print an import preview or result in Terminal."""
    c = s["counts"]
    if s.get("source") in [b.lower() for b in BROWSERS]:
        name = s["source"].capitalize()
        print(f"{c['total']} bookmarks from {name} (duplicate links count once):")
        for key, label in (("new", "new"), ("known", f"already in Bookman ({name} folders added as tags)"),
                           ("dated", f"get their real date from {name}"), ("skipped", "skipped: link not valid")):
            print(f"  {c[key]:5d}  {label}")
        return
    print(f"{c['total']} bookmarks in the export (duplicate links count once):")
    for key, label in (("new", "new"), ("updated", "updated from Safari"),
                       ("kept_edits", "kept your edited title"), ("back", "back in Safari"),
                       ("gone", "no longer in Safari (kept, flagged)"), ("unchanged", "unchanged"),
                       ("dated", "get an earlier, real date"), ("archived", "already archived (stay in the Archive)"),
                       ("skipped", "skipped: link not valid")):
        print(f"  {c[key]:5d}  {label}")


def cmd_import(args) -> int:
    """bookman import FILE [--chrome] [--yes]: preview, or apply, an import from a file."""
    if not args:
        print("Usage: bookman import FILE [--chrome] [--yes]", file=sys.stderr)
        return 2
    os.umask(0o077)
    store = Store(DATA_DIR)
    data = Path(args[0]).expanduser().read_bytes()
    source = "chrome" if "--chrome" in args else "safari"
    if "--yes" in args:
        s = store.apply(data, source)
        _print_summary(s)
        print("Imported." + (f" Backup: {DATA_DIR / 'backups' / s['backup']}" if s["backup"] else ""))
    else:
        _print_summary(store.plan(data, source))
        print("Preview only. Run again with --yes to apply.")
    return 0


FDA_HELP = ("To allow it, open System Settings › Privacy & Security › Full Disk Access and turn on the app "
            "you ran this from (Terminal, or Bookman Ingest). Full Disk Access is broad: see Security in the "
            "README. Or skip it: copy or export the bookmarks file yourself and use bookman import FILE.")


def _brief(s: dict) -> str:
    """One line per browser, for the Bookman Ingest dialog."""
    c = s["counts"]
    keys = (("new", "new"), ("updated", "updated"), ("gone", "no longer in Safari"), ("dated", "re-dated"),
            ("skipped", "skipped")) if s.get("source") == "safari" else (("new", "new"), ("dated", "re-dated"),
                                                                          ("skipped", "skipped"))
    parts = [f"{c[k]} {label}" for k, label in keys if c.get(k)]
    return f"{c['total']} bookmarks: " + (", ".join(parts) if parts else "nothing new")


def cmd_ingest(args) -> int:
    """Exit code 3 means macOS refused to let us read at least one browser (Full Disk Access)."""
    names = [a.lower() for a in args if not a.startswith("-")] or ["all"]
    unknown = set(names) - {"safari", "chrome", "firefox", "all"}
    if unknown:
        print("Usage: bookman ingest [safari|chrome|firefox|all] [--yes]", file=sys.stderr)
        return 2
    browsers = ["safari", "chrome", "firefox"] if "all" in names else names
    apply, app = "--yes" in args, "--app" in args  # --app: short lines for the Bookman Ingest dialog
    os.umask(0o077)
    store = Store(DATA_DIR)
    refused, failed = [], False
    for b in browsers:
        label = "Safari" if b == "safari" else b.capitalize()
        try:
            if not browser_files(b):
                print(f"{label}: not installed." if app else f"{label}: no bookmarks file found.\n")
                continue
            items = read_browser(b)
        except PermissionError:
            refused.append(label)
            print(f"{label}: needs Full Disk Access." if app else
                  f"{label}: macOS didn't allow reading its bookmarks.\n", file=sys.stdout if app else sys.stderr)
            continue
        except Exception as e:
            if not isinstance(e, ValueError) and not is_disk_full(e, DATA_DIR):
                raise
            print(f"{label}: {e if isinstance(e, ValueError) else disk_full_message(e)}" + ("" if app else "\n"),
                  file=sys.stdout if app else sys.stderr)
            failed = True
            continue
        try:
            if b == "safari":
                s = store.apply_import(items) if apply else store.plan_import(items)
            else:
                s = store.apply_chrome(items, label) if apply else store.plan_chrome(items, label)
        except Exception as e:  # a full disk stops this browser, not the others
            if not is_disk_full(e, DATA_DIR):
                raise
            print(f"{label}: {disk_full_message(e)}" + ("" if app else "\n"),
                  file=sys.stdout if app else sys.stderr)
            failed = True
            continue
        if app:
            print(f"{label}: {_brief(s)}")
            continue
        _print_summary(s)
        if apply and s.get("backup"):
            print(f"  Backup: {DATA_DIR / 'backups' / s['backup']}")
        print()
    if refused and not app:
        print(FDA_HELP + "\n", file=sys.stderr)
    if not apply and not app:
        print("Preview only. Run again with --yes to apply.")
    return 3 if refused else 1 if failed else 0


def cmd_help() -> int:
    print(__doc__.strip())
    return 0


def cmd_restore(args) -> int:
    """bookman restore FILE.json: load a full backup into an empty database."""
    if not args:
        print("Usage: bookman restore FILE.json", file=sys.stderr)
        return 2
    os.umask(0o077)
    path = Path(args[0]).expanduser()
    if not path.is_file():
        print(f"bookman: there's no file at {path}", file=sys.stderr)
        return 1
    n = Store(DATA_DIR).restore_json(path.read_bytes())
    print(f"Restored {n} bookmarks.")
    return 0


def cmd_icons(args=()) -> int:
    """bookman icons: fetch now. bookman icons on|off: set the background choice."""
    os.umask(0o077)
    store = Store(DATA_DIR)
    if args:
        if args[0] not in ("on", "off"):
            print("Usage: bookman icons [on|off]", file=sys.stderr)
            return 2
        store.set_icons_choice(args[0] == "on")
        print("Site icons are " + ("on: Bookman will contact each bookmarked site for its icon."
                                   if args[0] == "on" else "off: Bookman won't contact any site."))
        return 0
    due = len(store.icon_hosts_due())
    print("This contacts each bookmarked site directly, so those sites and your network can see"
          " which sites you have bookmarked.")
    print(f"Fetching icons for {due} site(s)…", flush=True)
    r = IconFetcher(store).run()
    print(f"Found {r['found']}, none for {r['missing']} (they'll be retried in {ICON_RETRY_DAYS} days).")
    return 0


APPS_DIR = Path.home() / "Applications"      # the standard place for one account's apps (no admin needed)
INGEST_APP = APPS_DIR / "Bookman Ingest.app"
OLD_APPS = (APP_DIR / "Bookman.app", APP_DIR / "Bookman Ingest.app")   # where older versions built them
APP_MARK = "-- bookman-app: made by `bookman install`"   # first line of each app's script


def _paths():
    return APP_DIR / "bookman", Path.home() / ".local" / "bin" / "bookman", APPS_DIR / "Bookman.app"


def _is_bookman_app(app: Path) -> bool:
    """True only for an app `bookman install` built, so an unrelated app with the same name is
    never replaced or deleted. Recognised by its script: the mark, or (older builds) its commands."""
    script = app / "Contents" / "Resources" / "Scripts" / "main.scpt"
    if not script.is_file():
        return False
    try:
        source = subprocess.run(["osadecompile", str(script)], capture_output=True, text=True,
                                timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return APP_MARK in source or '" open > /dev/null 2>&1"' in source or "ingest all --yes --app" in source


def _remove_app(app: Path) -> bool:
    if app.exists() and _is_bookman_app(app):
        shutil.rmtree(app)
        return True
    return False


# Folders that a sync service copies to its servers. A data folder there would send your
# bookmarks off this Mac, and syncing a database while it's open can corrupt it.
def _synced_by(folder: Path):
    """The service that syncs this folder, or None. Checks the real path (after links)."""
    home = Path.home().resolve()
    real = folder.resolve()
    def under(*parts):
        base = home.joinpath(*parts)
        return real == base or base in real.parents
    if under("Library", "Mobile Documents"):
        return "iCloud Drive"
    if under("Library", "CloudStorage"):     # Dropbox, OneDrive, Google Drive, Box… (macOS 12.3+)
        return "a cloud storage app"
    for name in ("Dropbox", "Google Drive", "OneDrive", "Box", "pCloud Drive"):
        if under(name) or any(under(d.name) for d in home.glob(name + "*") if d.is_dir()):
            return name
    # iCloud's "Desktop & Documents Folders" option syncs these two in place.
    icloud = home / "Library" / "Mobile Documents" / "com~apple~CloudDocs"
    for name in ("Desktop", "Documents"):
        if under(name) and (icloud / name).is_dir():
            return "iCloud Drive (its Desktop & Documents option appears to be on)"
    return None


def _path_note(bin_dir: Path):
    """How to make `bookman` work in Terminal, if bin_dir isn't on PATH yet; else None."""
    dirs = [Path(d).expanduser() for d in os.environ.get("PATH", "").split(":") if d]
    if any(d == bin_dir for d in dirs):
        return None
    shell = Path(os.environ.get("SHELL", "/bin/zsh")).name
    rc = "~/.bash_profile" if shell == "bash" else "~/.zshrc"
    return (f"To use the `bookman` command, add {bin_dir} to your PATH. Run this once, then open a new "
            f"Terminal window:\n    echo 'export PATH=\"$HOME/.local/bin:$PATH\"' >> {rc}\n"
            f"Until then, Bookman works from Spotlight, or run {APP_DIR / 'bookman'} directly.")


def cmd_where() -> int:
    source = ("$BOOKMAN_DATA" if os.environ.get("BOOKMAN_DATA")
              else str(CONFIG_FILE) if DATA_DIR != DEFAULT_DATA_DIR else "default")
    print(f"{DATA_DIR}  (from {source})")
    return 0


# AppleScript, shared by both apps: open Bookman, and if it can't start (a full disk, a damaged
# database...), show bookman's own message rather than nothing. Its errors arrive as the error text.
OPEN_HANDLER = '''
on openBookman(cmd)
    try
        do shell script cmd & " open > /dev/null"
    on error m
        if m starts with "bookman: " then set m to text 10 thru -1 of m
        display dialog m with title "Bookman" buttons {"OK"} default button 1 with icon caution
    end try
end openBookman'''


def cmd_install(args=()) -> int:
    """Add the `bookman` command and build the two Spotlight apps with osacompile. Needs no
    administrator password. The Bookman Ingest script below is the only part that may hold Full Disk Access."""
    if "--data" in args:
        i = list(args).index("--data")
        if i + 1 >= len(args):
            print("Usage: bookman install [--data DIR]", file=sys.stderr)
            return 2
        target = Path(args[i + 1]).expanduser().resolve()
        if target == APP_DIR or APP_DIR in target.parents:
            print("Keep the data folder outside the code folder.", file=sys.stderr)
            return 1
        service = _synced_by(target)
        if service and "--allow-synced" not in args:
            print(f"{target} is synced by {service}. Your bookmarks would be copied to its servers, which "
                  "Bookman is designed never to do, and syncing a database while Bookman has it open can "
                  "corrupt it. Choose a folder that isn't synced. (To use it anyway, add --allow-synced.)",
                  file=sys.stderr)
            return 1
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(str(target) + "\n")
        print(f"Data:     {target}  (saved in {CONFIG_FILE})")
    launcher, link, app = _paths()
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink() and link.resolve() == launcher.resolve():
        pass
    elif link.exists() or link.is_symlink():
        print(f"{link} already exists and is not Bookman's; leaving it alone.", file=sys.stderr)
        return 1
    else:
        link.symlink_to(launcher)
    print(f"Command:  {link} -> {launcher}")
    note = _path_note(link.parent)
    if note:
        print(note)
    if '"' in str(launcher) or "\\" in str(launcher):
        print("Skipping Bookman.app: unusual characters in the folder path.", file=sys.stderr)
        return 1
    # The apps go in ~/Applications. Never replace an app there that Bookman didn't build.
    APPS_DIR.mkdir(exist_ok=True)
    for a in (app, INGEST_APP):
        if a.exists() and not _is_bookman_app(a):
            print(f"{a} already exists and isn't Bookman's; leaving it alone. Rename or move it, "
                  "then run bookman install again.", file=sys.stderr)
            return 1
    for old in OLD_APPS:
        if _remove_app(old):
            print(f"Removed {old}  (the apps now live in {APPS_DIR})")
    script = f'{APP_MARK}\nopenBookman(quoted form of "{launcher}")\n{OPEN_HANDLER}'
    subprocess.run(["osacompile", "-o", str(app), "-e", script], check=True)
    print(f"Spotlight: {app}  (type 'Bookman' in Spotlight)")
    # Bookman Ingest: reads every browser, applies, shows the summary, then opens Bookman.
    ingest = f'''{APP_MARK}
set cmd to quoted form of "{launcher}"
set needsAccess to false
try
    set r to do shell script cmd & " ingest all --yes --app 2>&1"
on error m number n
    set r to m
    if n is 3 then set needsAccess to true
end try
if needsAccess then
    set r to r & return & return & "To read these, macOS needs you to give Bookman Ingest Full Disk Access." & return & return & "How it's used: Bookman Ingest reads only your browsers' bookmark files (Safari's Bookmarks.plist, Chrome's Bookmarks, Firefox's places.sqlite). It never changes them, never reads anything else, and sends nothing anywhere. The code is open: see read_browser in bookman.py." & return & return & "Be aware: macOS can't limit this permission to those files. It lets the app read almost everything in your account, so grant it only if you trust the code. You can turn it off again at any time in the same place." & return & return & "Alternative, with no special access: in Finder press Shift-Command-G, go to ~/Library/Safari, Option-drag Bookmarks.plist out, then use Import in Bookman. For Chrome or Firefox, export bookmarks from the browser and import the file." & return & return & "To grant it: click Open Settings, drag Bookman Ingest (shown in Finder) into the list and turn it on, then run Bookman Ingest again."
    -- Keep the button in a variable: `result` changes after every statement.
    set choice to button returned of (display dialog r with title "Bookman Ingest" buttons {{"Use Import Instead", "Close", "Open Settings"}} default button 3 with icon caution)
    if choice is "Use Import Instead" then my openBookman(cmd)
    if choice is "Open Settings" then
        do shell script "open 'x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles'"
        do shell script "open -R " & quoted form of POSIX path of (path to me)
    end if
else
    set choice to button returned of (display dialog r with title "Bookman Ingest" buttons {{"Close", "Open Bookman"}} default button 2)
    if choice is "Open Bookman" then my openBookman(cmd)
end if
{OPEN_HANDLER}'''
    subprocess.run(["osacompile", "-o", str(INGEST_APP), "-e", ingest], check=True)
    print(f"Spotlight: {INGEST_APP}  (type 'Bookman Ingest')")
    return 0


def cmd_uninstall() -> int:
    """Remove the command and the apps Bookman built. Data is never touched."""
    launcher, link, app = _paths()
    if link.is_symlink() and link.resolve() == launcher.resolve():
        link.unlink()
        print(f"Removed {link}")
    for a in (app, INGEST_APP, *OLD_APPS):
        if _remove_app(a):
            print(f"Removed {a}")
        elif a.exists():
            print(f"Left {a} alone: it isn't an app Bookman built.", file=sys.stderr)
    print(f"Your data in {DATA_DIR} was not touched.")
    return 0


def main(argv) -> int:
    """Run one command. Expected errors print as one line, with exit status 1."""
    cmd, args = (argv[0], argv[1:]) if argv else ("open", [])
    commands = {"open": lambda: cmd_open(), "serve": lambda: cmd_serve(),
                "import": lambda: cmd_import(args), "restore": lambda: cmd_restore(args),
                "icons": lambda: cmd_icons(args), "ingest": lambda: cmd_ingest(args),
                "help": lambda: cmd_help(), "-h": lambda: cmd_help(), "--help": lambda: cmd_help(),
                "install": lambda: cmd_install(args), "uninstall": lambda: cmd_uninstall(),
                "where": lambda: cmd_where()}
    if cmd not in commands:
        print(f"bookman: unknown command '{cmd}'\n", file=sys.stderr)
        print(__doc__.strip(), file=sys.stderr)
        return 2
    try:
        return commands[cmd]()
    except Exception as e:
        if is_disk_full(e, DATA_DIR):
            print(f"bookman: {disk_full_message(e)}", file=sys.stderr)
            return 1
        if is_busy(e):
            print(f"bookman: {BUSY}", file=sys.stderr)
            return 1
        if isinstance(e, (ValueError, Conflict, NotFound, OSError, CannotOpen)):
            print(f"bookman: {e}", file=sys.stderr)
            return 1
        raise


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
