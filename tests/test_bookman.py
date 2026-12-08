"""Tests for Bookman. Run: /usr/bin/python3 -m unittest discover -s tests"""
import base64
import contextlib
import http.client
import io
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bookman as bm  # noqa: E402


def export(entries):
    """Build a Safari-style export. entries: {folder: [(url, title), ...]}."""
    out = ['<!DOCTYPE NETSCAPE-Bookmark-file-1>', '<HTML>',
           '<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">',
           '<TITLE>Bookmarks</TITLE>', '<H1>Bookmarks</H1>']
    for folder, items in entries.items():
        parts = folder.split("/")
        for p in parts:
            out += [f"<DT><H3>{p}</H3>", "<DL><p>"]
        for url, title in items:
            out.append(f'\t<DT><A HREF="{url}">{title}</A>')
        out += ["</DL><p>"] * len(parts)
    out.append("</HTML>")
    return "\n".join(out).encode()


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = bm.Store(Path(self.tmp.name))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def by_url(self):
        return {b["url"]: b for b in self.store.bookmarks()}

    def imp(self, data):
        return self.store.apply_import(bm.parse_export(data))

    def test_parse_real_shape(self):
        items = bm.parse_export(export({
            "Favorites": [("https://a.com/", "A &amp; B "), ("https://b.com/", "B")],
            "Bookmarks Menu/Work": [("https://c.com/x?y=1", "C")],
        }))
        self.assertEqual([i["url"] for i in items], ["https://a.com/", "https://b.com/", "https://c.com/x?y=1"])
        self.assertEqual(items[0]["title"].strip(), "A & B")
        self.assertEqual(items[0]["folder"], "Favorites")
        self.assertEqual(items[2]["folder"], "Bookmarks Menu/Work")

    def test_parse_zip_skips_macosx(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("__MACOSX/Safari Export/._Bookmarks.html", b"junk")
            z.writestr("Safari Export/Bookmarks.html", export({"Favorites": [("https://a.com/", "A")]}))
            z.writestr("Safari Export/Extensions.json", b"{}")
        self.assertEqual(len(bm.parse_export(buf.getvalue())), 1)

    def test_parse_rejects_other_files(self):
        with self.assertRaises(ValueError):
            bm.parse_export(b"<html><a href='x'>x</a></html>")

    def test_first_import(self):
        s = self.imp(export({"Favorites": [("https://a.com/", "  A  "), ("https://b.com/", "B")]}))
        self.assertEqual(s["counts"]["new"], 2)
        self.assertIsNone(s["backup"])  # nothing to back up yet
        a = self.by_url()["https://a.com/"]
        self.assertEqual(a["title"], "A")
        self.assertEqual(a["folder_tags"], ["Safari/Favorites"])
        self.assertEqual(a["in_safari"], 1)

    def test_reimport_merge(self):
        self.imp(export({
            "Favorites": [("https://a.com/", "A"), ("https://b.com/", "B"), ("https://c.com/", "C"),
                          ("https://d.com/", "D")],
        }))
        bms = self.by_url()
        self.store.update(bms["https://b.com/"]["id"], {"title": "My B", "notes": "note", "tags": ["mine"]})
        app_id = self.store.add("https://app.com/", "App")

        second = export({
            "Favorites": [("https://a.com/", "A renamed"), ("https://b.com/", "B renamed"),
                          ("https://e.com/", "E")],
            "Work": [("https://c.com/", "C"), ("https://E.COM/", "E again")],
        })
        plan = self.store.plan_import(bm.parse_export(second))["counts"]
        self.assertEqual((plan["new"], plan["updated"], plan["kept_edits"], plan["gone"]), (1, 2, 1, 1))
        self.imp(second)
        bms = self.by_url()
        self.assertEqual(bms["https://a.com/"]["title"], "A renamed")
        self.assertEqual(bms["https://b.com/"]["title"], "My B")          # your edit wins
        self.assertEqual(bms["https://b.com/"]["user_tags"], ["mine"])    # your tags kept
        self.assertEqual(bms["https://b.com/"]["notes"], "note")
        self.assertEqual(bms["https://c.com/"]["folder_tags"], ["Safari/Work"])  # moved folder
        self.assertEqual(bms["https://d.com/"]["in_safari"], 0)          # flagged, not deleted
        self.assertEqual(sorted(bms["https://e.com/"]["folder_tags"]), ["Safari/Favorites", "Safari/Work"])  # dupes merged
        self.assertIsNone(bms["https://app.com/"]["in_safari"])          # app-added never flagged
        self.assertEqual(len([b for b in bms if "e.com" in b.lower()]), 1)

        # D comes back
        third = export({"Favorites": [("https://d.com/", "D")]})
        self.assertEqual(self.store.plan_import(bm.parse_export(third))["counts"]["back"], 1)
        self.imp(third)
        self.assertEqual(self.by_url()["https://d.com/"]["in_safari"], 1)
        self.assertTrue(any(b["id"] == app_id for b in self.store.bookmarks()))

    def test_chrome_import(self):
        self.imp(export({"Favorites": [("https://a.com/", "A"), ("https://b.com/", "B")]}))
        chrome = b"""<!DOCTYPE NETSCAPE-Bookmark-file-1>
<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">
<TITLE>Bookmarks</TITLE>
<H1>Bookmarks</H1>
<DL><p>
    <DT><H3 ADD_DATE="1500000000" LAST_MODIFIED="0" PERSONAL_TOOLBAR_FOLDER="true">Bookmarks bar</H3>
    <DL><p>
        <DT><A HREF="https://a.com/" ADD_DATE="1600000000">A from Chrome</A>
        <DT><H3 ADD_DATE="1500000000">Dev</H3>
        <DL><p>
            <DT><A HREF="https://new.com/" ADD_DATE="1550000000">New</A>
        </DL><p>
    </DL><p>
    <DT><A HREF="https://loose.com/" ADD_DATE="1560000000">Loose</A>
</DL><p>
"""
        with self.assertRaises(ValueError):  # Chrome file imported as Safari: refused
            self.store.plan(chrome, "safari")
        with self.assertRaises(ValueError):  # Safari file imported as Chrome: refused
            self.store.plan(export({"Favorites": [("https://a.com/", "A")]}), "chrome")
        plan = self.store.plan(chrome, "chrome")["counts"]
        self.assertEqual((plan["new"], plan["known"], plan["dated"]), (2, 1, 1))
        self.store.apply(chrome, "chrome")
        bms = self.by_url()
        self.assertEqual(bms["https://a.com/"]["created_at"], 1600000000)   # real date
        self.assertEqual(bms["https://a.com/"]["title"], "A")              # title untouched
        self.assertEqual(bms["https://new.com/"]["folder_tags"], ["Chrome/Bookmarks bar/Dev"])
        self.assertEqual(bms["https://loose.com/"]["folder_tags"], ["Chrome"])
        self.assertEqual(bms["https://new.com/"]["user_tags"], [])   # still in the Inbox
        self.assertEqual(bms["https://new.com/"]["created_at"], 1550000000)
        self.assertEqual(bms["https://b.com/"]["in_safari"], 1)            # Safari ones not flagged
        self.assertIsNone(bms["https://new.com/"]["in_safari"])
        # a later Safari import leaves Chrome bookmarks and their folder tags alone
        again = export({"Favorites": [("https://a.com/", "A"), ("https://b.com/", "B")]})
        self.assertEqual(self.store.plan(again, "safari")["counts"]["updated"], 0)
        self.imp(again)
        bms = self.by_url()
        self.assertIsNone(bms["https://new.com/"]["in_safari"])
        self.assertEqual(sorted(bms["https://a.com/"]["folder_tags"]), ["Chrome/Bookmarks bar", "Safari/Favorites"])

    def test_safari_plist_import(self):
        import plistlib
        from datetime import datetime
        A2001 = 978307200
        # iCloud record: archived object with a nested archive holding creation/modification times
        inner = plistlib.dumps({"$objects": [{"NS.time": 700000000.0}, {"NS.time": 780000000.0}]}, fmt=plistlib.FMT_BINARY)
        sync = plistlib.dumps({"$objects": ["$null", inner]}, fmt=plistlib.FMT_BINARY)
        leaf = lambda url, title, **kw: dict({"WebBookmarkType": "WebBookmarkTypeLeaf", "URLString": url,
                                               "URIDictionary": {"title": title}, "Sync": {"Data": sync}}, **kw)
        folder = lambda title, kids: {"WebBookmarkType": "WebBookmarkTypeList", "Title": title, "Children": kids}
        root = {"WebBookmarkType": "WebBookmarkTypeList", "Children": [
            {"WebBookmarkType": "WebBookmarkTypeProxy", "Title": "History"},
            folder("BookmarksBar", [leaf("https://a.com/", "A", dateAdded=datetime(2026, 1, 8, 8, 0, 0)),
                                    leaf("https://b.com/", "B"),
                                    folder("Music/Gear", [leaf("https://c.com/", "C")])]),
            folder("BookmarksMenu", []),
            folder("com.apple.ReadingList", [leaf("https://r.com/", "R", ReadingList={"DateAdded": datetime(2025, 6, 1)})]),
            leaf("https://loose.com/", "Loose"),
        ]}
        data = plistlib.dumps(root, fmt=plistlib.FMT_BINARY)
        items = {i["url"]: i for i in bm.safari_items(data)}
        self.assertEqual(items["https://a.com/"]["folder"], "Favorites")
        self.assertEqual(items["https://c.com/"]["folder"], "Favorites/Music-Gear")
        self.assertEqual(items["https://r.com/"]["folder"], "Reading List")
        self.assertEqual(items["https://loose.com/"]["folder"], "")
        self.assertAlmostEqual(items["https://a.com/"]["add_date"], 1767859200.0)        # Safari's own date
        self.assertAlmostEqual(items["https://b.com/"]["add_date"], 700000000 + A2001)   # iCloud creation (earliest)
        self.assertAlmostEqual(items["https://r.com/"]["add_date"], 1748736000.0)        # Reading List date

        # existing bookmark from the HTML export gets the real date; nothing flagged
        self.imp(export({"Favorites": [("https://a.com/", "A"), ("https://b.com/", "B")]}))
        plan = self.store.plan(data, "safari")["counts"]
        self.assertEqual((plan["new"], plan["dated"], plan["gone"]), (3, 2, 0))
        self.store.apply(data, "safari")
        bms = self.by_url()
        self.assertAlmostEqual(bms["https://a.com/"]["created_at"], 1767859200.0)
        self.assertEqual(bms["https://r.com/"]["folder_tags"], ["Safari/Reading List"])
        self.assertEqual(bms["https://r.com/"]["in_safari"], 1)
        # a later HTML export (which never includes the Reading List) doesn't flag Reading List items
        self.imp(export({"Favorites": [("https://a.com/", "A"), ("https://b.com/", "B"), ("https://c.com/", "C")]}))
        bms = self.by_url()
        self.assertEqual(bms["https://r.com/"]["in_safari"], 1)
        self.assertEqual(bms["https://loose.com/"]["in_safari"], 0)    # genuinely missing: flagged
        self.assertAlmostEqual(bms["https://a.com/"]["created_at"], 1767859200.0)  # date kept
        with self.assertRaises(ValueError):
            bm.safari_items(b"bplist00garbage")

    def test_archive(self):
        self.imp(export({"Favorites": [("https://a.com/", "A"), ("https://b.com/", "B")]}))
        a = self.by_url()["https://a.com/"]["id"]
        self.assertEqual(self.store.delete([a]), 0)              # can't delete without archiving first
        self.assertEqual(self.store.archive([a]), 1)
        self.assertIsNotNone(self.by_url()["https://a.com/"]["archived_at"])
        # re-import: still in Safari, stays archived (and is reported)
        data = export({"Favorites": [("https://a.com/", "A renamed"), ("https://b.com/", "B")]})
        self.assertEqual(self.store.plan(data, "safari")["counts"]["archived"], 1)
        self.store.apply(data, "safari")
        self.assertIsNotNone(self.by_url()["https://a.com/"]["archived_at"])
        # adding it by hand points at the Archive
        with self.assertRaises(bm.Conflict) as cm:
            self.store.add("https://a.com/")
        self.assertEqual(cm.exception.data["archived_id"], a)
        # Safari-format export leaves archived ones out; the JSON backup keeps them archived
        self.assertNotIn(b"a.com", self.store.export_html())
        with tempfile.TemporaryDirectory() as d:
            other = bm.Store(Path(d))
            other.restore_json(self.store.export_json())
            self.assertIsNotNone({b["url"]: b for b in other.bookmarks()}["https://a.com/"]["archived_at"])
            other.close()
        self.store.archive([a], False)
        self.assertIsNone(self.by_url()["https://a.com/"]["archived_at"])
        self.store.archive([a])
        self.assertEqual(self.store.delete([a]), 1)              # permanent delete from the Archive
        self.assertNotIn("https://a.com/", self.by_url())

    def test_upgrade_adds_archive_with_backup(self):
        self.store.add("https://a.com/", "A")
        self.store.close()
        import sqlite3
        raw = sqlite3.connect(str(Path(self.tmp.name) / "bookman.db"))
        raw.execute("ALTER TABLE bookmarks DROP COLUMN archived_at")  # an old database
        raw.commit(); raw.close()
        self.store = bm.Store(Path(self.tmp.name))
        self.assertIsNone(self.by_url()["https://a.com/"]["archived_at"])
        self.assertEqual(len(list((Path(self.tmp.name) / "backups").glob("*.db"))), 1)

    def test_upgrade_moves_chrome_tags_to_folders(self):
        bid = self.store.add("https://a.com/", tags=["mine"])
        with self.store.tx() as db:  # how the first Chrome import stored them
            db.executemany("INSERT INTO tags VALUES (?, ?, 'user')", [(bid, "Chrome/Bookmarks Bar"), (bid, "Chrome")])
        self.store.set_meta("chrome_tags_are_folders", None)
        with self.store.lock:
            self.store.db.execute("DELETE FROM meta WHERE key='chrome_tags_are_folders'")
        self.store.close()
        self.store = bm.Store(Path(self.tmp.name))
        b = self.by_url()["https://a.com/"]
        self.assertEqual(b["user_tags"], ["mine"])
        self.assertEqual(sorted(b["folder_tags"]), ["Chrome", "Chrome/Bookmarks Bar"])

    def test_upgrade_puts_safari_folders_under_safari(self):
        self.imp(export({"Favorites": [("https://a.com/", "A")]}))
        bid = self.by_url()["https://a.com/"]["id"]
        with self.store.tx() as db:  # how older versions stored Safari's folders
            db.execute("DELETE FROM tags WHERE bookmark_id=?", (bid,))
            db.executemany("INSERT INTO tags VALUES (?, ?, 'folder')",
                           [(bid, "Favorites"), (bid, "Reading List"), (bid, "Chrome/Bookmarks Bar")])
            db.execute("INSERT INTO tags VALUES (?, 'mine', 'user')", (bid,))
            db.execute("DELETE FROM meta WHERE key='safari_tags_prefixed'")
        self.store.close()
        self.store = bm.Store(Path(self.tmp.name))
        b = self.by_url()["https://a.com/"]
        self.assertEqual(sorted(b["folder_tags"]), ["Chrome/Bookmarks Bar", "Safari/Favorites", "Safari/Reading List"])
        self.assertEqual(b["user_tags"], ["mine"])
        # a re-import drops the stale Reading List tag, keeps Chrome's, and the export uses Safari's own folders
        self.assertEqual(self.store.plan(export({"Favorites": [("https://a.com/", "A")]}), "safari")["counts"]["updated"], 1)
        self.imp(export({"Favorites": [("https://a.com/", "A")]}))
        self.assertEqual(sorted(self.by_url()["https://a.com/"]["folder_tags"]), ["Chrome/Bookmarks Bar", "Safari/Favorites"])
        html = self.store.export_html().decode()
        self.assertIn("<H3>Favorites</H3>", html)
        self.assertNotIn("<H3>Safari</H3>", html)

    def test_own_export_refused_as_import(self):
        self.imp(export({"Favorites": [("https://a.com/", "A")]}))
        own = self.store.export_html()
        old_style = own.replace(bm.BOOKMAN_MARK.encode(), b"")  # exports made before the mark existed
        for data in (own, old_style):
            for source in ("chrome", "safari"):
                with self.assertRaisesRegex(ValueError, "Bookman's own export"):
                    self.store.plan(data, source)
        self.assertEqual(self.by_url()["https://a.com/"]["user_tags"], [])

    def test_backups_keep_three(self):
        data = export({"Favorites": [("https://a.com/", "A")]})
        for _ in range(6):
            self.imp(data)
        backups = list((Path(self.tmp.name) / "backups").glob("*.db"))
        self.assertEqual(len(backups), 3)

    def test_permissions_private(self):
        self.assertEqual(Path(self.tmp.name).stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)

    def test_add_validation(self):
        self.store.add("example.com/page", "Ex")
        self.assertIn("https://example.com/page", self.by_url())
        for bad in ("javascript:alert(1)", "", "file:///etc/passwd", "https://a.com/ b"):
            with self.assertRaises(ValueError):
                self.store.add(bad)
        with self.assertRaises(bm.Conflict):
            self.store.add("HTTPS://EXAMPLE.com/page")
        with self.assertRaises(ValueError):
            self.store.add("https://x.com/", tags=["a/b"])

    def test_bookmarklets_imported_but_kept_as_text(self):
        self.imp(export({"Favorites": [("javascript:void(0)", "Tool")]}))
        self.assertIn("javascript:void(0)", self.by_url())

    def test_tags_rename_merge_delete(self):
        a = self.store.add("https://a.com/", tags=["recipe"])
        b = self.store.add("https://b.com/", tags=["recipes"])
        self.store.rename_tag("recipe", "recipes")
        bms = self.by_url()
        self.assertEqual(bms["https://a.com/"]["user_tags"], ["recipes"])
        self.store.bulk_tags([a, b], add=["food"], remove=["recipes"])
        self.assertEqual(self.by_url()["https://b.com/"]["user_tags"], ["food"])
        self.store.delete_tag("food")
        self.assertEqual(self.by_url()["https://a.com/"]["user_tags"], [])
        with self.assertRaises(bm.NotFound):
            self.store.rename_tag("Safari/Favorites", "x")

    def test_rules(self):
        self.imp(export({"Favorites": [("https://github.com/x", "X"), ("https://gist.github.com/y", "Y"),
                                       ("https://notgithub.com/", "Z")]}))
        self.store.add_rule("https://www.GitHub.com/", "dev")
        self.assertEqual(self.store.rules()[0]["domain"], "github.com")
        self.assertEqual(self.store.apply_rules(), 2)
        bms = self.by_url()
        self.assertEqual(bms["https://notgithub.com/"]["user_tags"], [])
        self.store.add("https://github.com/new")
        self.assertEqual(self.by_url()["https://github.com/new"]["user_tags"], ["dev"])

    def test_export_html_round_trip_and_json_restore(self):
        self.imp(export({"Favorites/Sub": [("https://a.com/", "A &lt;b&gt;")]}))
        self.store.add("https://b.com/", "B", "my note", ["t1"])
        html_out = self.store.export_html().decode()
        self.assertIn("&lt;b&gt;", html_out)
        items = bm.parse_export(html_out.encode())
        self.assertEqual({i["url"] for i in items}, {"https://a.com/", "https://b.com/"})
        self.assertEqual([i["folder"] for i in items if i["url"] == "https://a.com/"], ["Favorites/Sub"])
        self.assertIsNotNone(self.store.get_meta("last_export"))

        raw = self.store.export_json()
        with tempfile.TemporaryDirectory() as d:
            other = bm.Store(Path(d))
            self.assertEqual(other.restore_json(raw), 2)
            b = {x["url"]: x for x in other.bookmarks()}["https://b.com/"]
            self.assertEqual((b["notes"], b["user_tags"]), ("my note", ["t1"]))
            with self.assertRaises(bm.Conflict):
                other.restore_json(raw)
            other.close()

    def test_case_only_rename_keeps_rules(self):
        self.store.add("https://github.com/x", tags=["dev"])
        self.store.add_rule("github.com", "dev")
        self.store.rename_tag("dev", "Dev")
        self.assertEqual([(r["domain"], r["tag"]) for r in self.store.rules()], [("github.com", "Dev")])
        self.assertEqual(self.store.bookmarks()[0]["user_tags"], ["Dev"])

    def test_deleting_tag_deletes_its_rules(self):
        self.store.add("https://github.com/x", tags=["dev"])
        self.store.add_rule("github.com", "dev")
        self.store.add_rule("github.com", "code")
        self.assertEqual(self.store.delete_tag("dev"), {"bookmarks": 1, "rules": 1})
        self.assertEqual([r["tag"] for r in self.store.rules()], ["code"])
        self.store.apply_rules()
        self.assertEqual(self.store.bookmarks()[0]["user_tags"], ["code"])  # "dev" didn't come back

    def test_restore_damaged_files(self):
        good = {"format": "bookman", "bookmarks": [{"url": "https://a.com/"}], "rules": []}
        cases = {
            b"not json": "can't be read as JSON",
            b"\xff\xfe": "can't be read as JSON",
            b"[]": "isn't a Bookman backup",
            json.dumps({"format": "other"}).encode(): "isn't a Bookman backup",
            json.dumps({"format": "bookman"}).encode(): "list of bookmarks or rules is missing",
            json.dumps(dict(good, bookmarks=[{"url": "https://a.com/"}, {"title": "no url"}])).encode(): "bookmark 2",
            json.dumps(dict(good, bookmarks=["just a string"])).encode(): "bookmark 1",
            json.dumps(dict(good, bookmarks=[{"url": "https://a.com/", "created_at": "soon"}])).encode(): "bookmark 1",
            json.dumps(dict(good, bookmarks=[{"url": "https://a.com/", "user_tags": "x"}])).encode(): "bookmark 1",
            json.dumps(dict(good, rules=[{"domain": "a.com"}])).encode(): "rule 1",
        }
        for raw, message in cases.items():
            with self.subTest(raw=raw[:60]):
                with self.assertRaises(ValueError) as e:
                    self.store.restore_json(raw)
                self.assertIn(message, str(e.exception))
                self.assertEqual(self.store.bookmarks(), [])  # all or nothing
        self.assertEqual(self.store.restore_json(json.dumps(good).encode()), 1)

    def test_reminder(self):
        self.assertFalse(self.store.state()["remind"])  # empty: nothing to back up
        self.store.add("https://a.com/")
        self.assertTrue(self.store.state()["remind"])
        self.store.export_json()
        self.assertFalse(self.store.state()["remind"])


# Just enough bytes to be recognised as a PNG icon.
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40


def chrome_json(bar, other=()):
    """Chrome's Bookmarks file. bar: [(folder or "", url, title)]."""
    def node(folder, url, title):
        leaf = {"type": "url", "url": url, "name": title, "date_added": str(int((1600000000 + 11644473600) * 1e6))}
        return {"type": "folder", "name": folder, "children": [leaf]} if folder else leaf
    return json.dumps({"roots": {"bookmark_bar": {"type": "folder", "children": [node(*b) for b in bar]},
                                 "other": {"type": "folder", "children": [node("", u, t) for u, t in other]}}}).encode()


def firefox_places(path):
    """A minimal places.sqlite: one bookmark in a toolbar subfolder whose name has a "/", plus two
    that must be skipped: one under Firefox's own tags folder, and a saved search (place:)."""
    import sqlite3
    con = sqlite3.connect(str(path))
    con.executescript("""
      CREATE TABLE moz_places (id INTEGER PRIMARY KEY, url TEXT);
      CREATE TABLE moz_bookmarks (id INTEGER PRIMARY KEY, type INT, fk INT, parent INT, title TEXT, dateAdded INT, guid TEXT);
      INSERT INTO moz_places VALUES (1, 'https://mozilla.org/'), (2, 'https://tagged.example/'), (3, 'place:sort=8');
      INSERT INTO moz_bookmarks VALUES
        (1, 2, NULL, 0, '', 0, 'root________'),
        (2, 2, NULL, 1, 'toolbar', 0, 'toolbar_____'),
        (3, 2, NULL, 1, 'tags', 0, 'tags________'),
        (4, 2, NULL, 2, 'Music/Gear', 0, 'f1'),
        (5, 1, 1, 4, 'Mozilla', 1600000000000000, 'b1'),
        (6, 2, NULL, 3, 'sometag', 0, 't1'),
        (7, 1, 2, 6, '', 0, 'b2'),
        (8, 1, 3, 2, 'Recent', 0, 'b3');
    """)
    con.commit()
    con.close()


class IngestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = bm.Store(Path(self.tmp.name) / "data")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_chrome_json(self):
        items = bm.parse_chrome_json(chrome_json([("Coding", "https://a.example/", "A"), ("", "https://b.example/", "B")],
                                                 [("https://c.example/", "C")]))
        by = {i["url"]: i for i in items}
        self.assertEqual(by["https://a.example/"]["folder"], "Bookmarks Bar/Coding")
        self.assertEqual(by["https://b.example/"]["folder"], "Bookmarks Bar")
        self.assertEqual(by["https://c.example/"]["folder"], "")
        self.assertAlmostEqual(by["https://a.example/"]["add_date"], 1600000000, places=0)
        self.store.apply_chrome(items)
        tags = {b["url"]: b["folder_tags"] for b in self.store.bookmarks()}
        self.assertEqual(tags["https://a.example/"], ["Chrome/Bookmarks Bar/Coding"])
        self.assertEqual(tags["https://c.example/"], ["Chrome"])

    def test_firefox_places(self):
        path = Path(self.tmp.name) / "places.sqlite"
        firefox_places(path)
        items = bm.parse_firefox_places(path)
        self.assertEqual([(i["url"], i["folder"]) for i in items],
                         [("https://mozilla.org/", "Bookmarks Toolbar/Music-Gear")])  # tag folders and place: skipped
        self.assertAlmostEqual(items[0]["add_date"], 1600000000, places=0)
        self.store.apply_chrome(items, "Firefox")
        b = self.store.bookmarks()[0]
        self.assertEqual(b["folder_tags"], ["Firefox/Bookmarks Toolbar/Music-Gear"])
        # a later Safari import keeps Firefox's folder tags
        self.store.apply_import(bm.parse_export(export({"Favorites": [("https://mozilla.org/", "Mozilla")]}), "safari"))
        self.assertIn("Firefox/Bookmarks Toolbar/Music-Gear", self.store.bookmarks()[0]["folder_tags"])

    def test_firefox_recent_bookmarks_in_wal_are_read(self):
        # Firefox keeps recent changes in places.sqlite-wal while it runs. The read-only
        # copy must still see them, and the original must not change.
        import sqlite3
        path = Path(self.tmp.name) / "places.sqlite"
        firefox_places(path)
        live = sqlite3.connect(str(path))  # stays open, like a running Firefox
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("PRAGMA wal_autocheckpoint=0")
        live.execute("INSERT INTO moz_places VALUES (9, 'https://new.example/')")
        live.execute("INSERT INTO moz_bookmarks VALUES (9, 1, 9, 2, 'New', 0, 'b9')")
        live.commit()
        before = path.read_bytes(), Path(str(path) + "-wal").read_bytes()
        try:
            urls = {i["url"] for i in bm.parse_firefox_places(path)}
            after = path.read_bytes(), Path(str(path) + "-wal").read_bytes()
        finally:
            live.close()  # (closing writes the -wal back into the file, so compare before this)
        self.assertIn("https://new.example/", urls)
        self.assertEqual(before, after)  # Firefox's own files untouched

    def test_cli_ingest(self):
        home = Path(self.tmp.name) / "home"
        prof = home / "Library/Application Support/Google/Chrome/Default"
        prof.mkdir(parents=True)
        (prof / "Bookmarks").write_bytes(chrome_json([("", "https://a.example/", "A")]))
        ff = home / "Library/Application Support/Firefox/Profiles/x.default"
        ff.mkdir(parents=True)
        firefox_places(ff / "places.sqlite")
        data = Path(self.tmp.name) / "cli-data"
        old_home, old_data = bm.os.environ.get("HOME"), bm.DATA_DIR
        bm.os.environ["HOME"], bm.DATA_DIR = str(home), data
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                self.assertEqual(bm.main(["ingest"]), 0)  # preview: Safari missing, nothing applied
                self.assertEqual(bm.main(["ingest", "all", "--yes"]), 0)
                self.assertEqual(bm.main(["ingest", "chrome", "--app"]), 0)
                self.assertEqual(bm.main(["help"]), 0)
        finally:
            bm.os.environ["HOME"], bm.DATA_DIR = old_home, old_data
        text = out.getvalue()
        self.assertIn("Safari: no bookmarks file found", text)
        self.assertIn("Preview only", text)
        self.assertIn("Chrome: 1 bookmarks: nothing new", text)
        self.assertIn("bookman ingest", text)
        st = bm.Store(data)
        self.assertEqual(sorted(b["url"] for b in st.bookmarks()), ["https://a.example/", "https://mozilla.org/"])
        st.close()

    def test_unknown_command(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(bm.main(["nope"]), 2)
        self.assertIn("unknown command", err.getvalue())


class IconTests(unittest.TestCase):
    """Icons are fetched from a local test web server; no internet needed.
    127.0.0.1 stands in for a public site: every other local address stays refused."""

    def setUp(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        real = bm._is_public_ip
        patcher = mock.patch.object(bm, "_is_public_ip", lambda ip: ip == "127.0.0.1" or real(ip))
        patcher.start()
        self.addCleanup(patcher.stop)

        class Site(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                routes = {
                    "/": (b'<html><head><link rel="icon" href="/static/i.png"></head></html>', "text/html"),
                    "/static/i.png": (PNG, "text/plain"),  # mislabelled on purpose: bytes decide
                }
                body, ctype = routes.get(self.path, (b"<html>not found</html>", "text/html"))
                self.send_response(200 if self.path in routes else 404)
                self.send_header("Content-Type", ctype)
                self.end_headers()
                self.wfile.write(body)

        self.site = HTTPServer(("127.0.0.1", 0), Site)
        threading.Thread(target=self.site.serve_forever, daemon=True).start()
        self.origin = f"http://127.0.0.1:{self.site.server_address[1]}"
        self.tmp = tempfile.TemporaryDirectory()
        self.store = bm.Store(Path(self.tmp.name))

    def tearDown(self):
        self.site.shutdown()
        self.site.server_close()
        self.store.close()
        self.tmp.cleanup()

    def test_finds_icon_from_page_link(self):
        self.assertEqual(bm.fetch_icon(self.origin), (PNG, "image/png"))

    def test_dead_or_iconless_site_returns_none(self):
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        dead = f"http://127.0.0.1:{s.getsockname()[1]}"
        s.close()
        self.assertIsNone(bm.fetch_icon(dead))
        self.assertIsNone(bm.sniff_image(b"<html>not an image</html>"))

    def test_never_reaches_local_network(self):
        # A "home device" on IPv6 loopback; a bookmarked site tries to make Bookman visit it.
        import socket
        from http.server import BaseHTTPRequestHandler, HTTPServer
        hits = []

        class Device(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits.append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                self.wfile.write(PNG)

        class V6(HTTPServer):
            address_family = socket.AF_INET6

        dev = V6(("::1", 0), Device)
        threading.Thread(target=dev.serve_forever, daemon=True).start()
        self.addCleanup(dev.server_close)
        self.addCleanup(dev.shutdown)
        target = f"http://[::1]:{dev.server_address[1]}"

        class Evil(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path == "/":  # icon links pointing into the home network
                    body = (f'<link rel="icon" href="{target}/via-link">'
                            f'<link rel="icon" href="http://localhost:{dev.server_address[1]}/via-name">').encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.end_headers()
                    self.wfile.write(body)
                else:  # /favicon.ico redirects there instead
                    self.send_response(302)
                    self.send_header("Location", target + "/via-redirect")
                    self.end_headers()

        evil = HTTPServer(("127.0.0.1", 0), Evil)
        threading.Thread(target=evil.serve_forever, daemon=True).start()
        self.addCleanup(evil.server_close)
        self.addCleanup(evil.shutdown)
        self.assertIsNone(bm.fetch_icon(f"http://127.0.0.1:{evil.server_address[1]}"))
        # A public-looking name that resolves to a local address is refused before connecting.
        with mock.patch.object(bm.socket, "getaddrinfo",
                               return_value=[(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", dev.server_address[1], 0, 0))]):
            with self.assertRaises(OSError):
                bm._connect_public(("router.example", dev.server_address[1]))
            self.assertIsNone(bm.fetch_icon(f"http://router.example:{dev.server_address[1]}"))
        self.assertEqual(hits, [])
        # Without the stand-in, the test site's own address is refused too.
        with mock.patch.object(bm, "_is_public_ip", lambda ip: False):
            self.assertIsNone(bm.fetch_icon(self.origin))

    def test_due_rules(self):
        self.store.add("https://a.example/x")
        self.store.add("https://a.example/y")       # same site counts once
        self.store.add("https://b.example/")
        self.store.add("http://192.168.1.1/")       # local devices are never contacted
        self.store.add("http://localhost:8080/")
        self.assertEqual(sorted(h for h, _ in self.store.icon_hosts_due()), ["a.example", "b.example"])
        self.store.save_icon("a.example", (PNG, "image/png"))
        self.store.save_icon("b.example", None)
        self.assertEqual(self.store.icon_hosts_due(), [])
        later = bm.time.time() + 8 * 86400
        self.assertEqual([h for h, _ in self.store.icon_hosts_due(later)], ["b.example"])  # retried
        self.store.save_icon("a.example", None)      # a failed fetch never removes an icon
        self.assertEqual(self.store.icon("a.example"), (PNG, "image/png"))
        icons = {b["url"]: b["icon"] for b in self.store.bookmarks()}
        self.assertEqual(icons["https://a.example/x"], "a.example")
        self.assertIsNone(icons["https://b.example/"])


class PortTests(unittest.TestCase):
    def test_port_from_env(self):
        d = bm.DEFAULT_PORT
        self.assertEqual(d, 47000 + bm.os.getuid() % 10000)  # each account gets its own
        cases = {None: d, "8123": 8123, " 8123 ": 8123, "": d, "abc": d, "0": d, "70000": d}
        for raw, want in cases.items():
            env = {} if raw is None else {"BOOKMAN_PORT": raw}
            with self.subTest(raw=raw), mock.patch.dict(bm.os.environ, env, clear=True), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(bm.port_from_env(), want)
                self.assertEqual(bool(err.getvalue()), want == d and raw is not None)


class DatabaseSafetyTests(unittest.TestCase):
    """A damaged, too-new, moved or busy database gives a clear message, and nothing is lost."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "bookman.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_damaged_database_refused(self):
        self.db.write_bytes(b"not a database" * 100)
        with self.assertRaisesRegex(bm.CannotOpen, "(?s)damaged.*backups"):
            bm.Store(self.dir)
        store = bm.Store(self.dir / "good")
        store.add("https://a.example/")
        store.close()
        good = self.dir / "good" / "bookman.db"
        with open(good, "r+b") as f:
            f.truncate(good.stat().st_size // 2)
        with self.assertRaises(bm.CannotOpen):
            bm.Store(self.dir / "good")

    def test_newer_database_refused_and_left_alone(self):
        bm.Store(self.dir).close()
        con = bm.sqlite3.connect(str(self.db))
        con.execute(f"PRAGMA user_version = {bm.SCHEMA_VERSION + 1}")
        con.commit()
        con.close()
        with self.assertRaisesRegex(bm.CannotOpen, "newer version"):
            bm.Store(self.dir)
        con = bm.sqlite3.connect(str(self.db))
        self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], bm.SCHEMA_VERSION + 1)
        con.close()

    def test_version_recorded(self):
        store = bm.Store(self.dir)
        self.addCleanup(store.close)
        self.assertEqual(store.db.execute("PRAGMA user_version").fetchone()[0], bm.SCHEMA_VERSION)

    def test_moved_database_not_written_to(self):
        store = bm.Store(self.dir)
        self.addCleanup(store.close)
        self.db.rename(self.dir / "moved.db")
        with self.assertRaisesRegex(bm.CannotOpen, "moved or deleted"):
            store.add("https://a.example/")

    def test_busy_database(self):
        store = bm.Store(self.dir)
        self.addCleanup(store.close)
        store.db.execute("PRAGMA busy_timeout = 100")   # instead of 5 s, to keep the test quick
        other = bm.sqlite3.connect(str(self.db), isolation_level=None)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")                 # like an import running in Terminal
        with self.assertRaises(bm.sqlite3.OperationalError) as e:
            store.add("https://a.example/")
        self.assertTrue(bm.is_busy(e.exception))
        other.execute("ROLLBACK")
        store.add("https://a.example/")                  # works once the other change is done
        with mock.patch.object(bm, "cmd_where", side_effect=e.exception), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(bm.main(["where"]), 1)
        self.assertEqual(err.getvalue(), f"bookman: {bm.BUSY}\n")


class PageMatchesServerTests(unittest.TestCase):
    def test_page_files_fixed_at_start(self):
        # Updating the code while Bookman runs must not mix a new page with the old server
        # (that broke Settings once). The server keeps serving the files it started with.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        static = Path(tmp.name) / "static"
        shutil.copytree(bm.STATIC_DIR, static)
        with mock.patch.object(bm, "STATIC_DIR", static):
            store = bm.Store(Path(tmp.name) / "data")
            self.addCleanup(store.close)
            srv = bm.App(store, 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        (static / "app.js").write_text("// a newer version")
        c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
        c.request("GET", "/app.js", headers={"Host": f"127.0.0.1:{srv.port}"})
        self.assertEqual(c.getresponse().read(), (bm.STATIC_DIR / "app.js").read_bytes())
        c.close()


class RestoreBackupTests(unittest.TestCase):
    """Settings › Backups › Restore: replaces everything, so it needs "restore" typed, and it can be undone."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = bm.Store(Path(self.tmp.name))
        self.backups = []
        for i in range(3):
            self.store.add(f"https://b{i}.example/", tags=[f"t{i}"])
            self.backups.append(self.store.backup())
            time.sleep(0.002)   # backups are named by time
        self.store.add("https://latest.example/")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def urls(self):
        return sorted(b["url"] for b in self.store.bookmarks())

    def test_restore_oldest_and_undo(self):
        # Saving the current data first rotates out the oldest backup: it must still be restored.
        r = self.store.restore_backup(self.backups[0].name)
        self.assertEqual(self.urls(), ["https://b0.example/"])
        self.assertEqual(self.store.bookmarks()[0]["user_tags"], ["t0"])
        self.assertFalse(self.backups[0].exists())
        self.store.restore_backup(r["undo_backup"])
        self.assertEqual(len(self.urls()), 4)
        self.store.add("https://after.example/")   # still works normally
        self.assertEqual(self.store.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_needs_typed_confirmation(self):
        for body in ({"name": self.backups[1].name}, {"name": self.backups[1].name, "confirm": "yes"},
                     {"name": self.backups[1].name, "confirm": True}):
            with self.assertRaises(ValueError):
                bm._restore_backup(self.store, body)
        self.assertEqual(len(self.urls()), 4)
        self.assertEqual(self.store._backup_files(), self.backups)   # not even the undo backup was made

    def test_only_listed_backups(self):
        for name in ("../bookman.db", "bookman.db", "/etc/hosts", ""):
            with self.assertRaises(bm.NotFound):
                self.store.restore_backup(name)
        self.assertEqual(len(self.urls()), 4)

    def test_damaged_backup_refused(self):
        self.backups[2].write_bytes(b"garbage" * 500)
        self.assertIsNone(self.store.data_info()["backup_list"][0]["bookmarks"])   # listed as unreadable
        with self.assertRaisesRegex(ValueError, "damaged"):
            self.store.restore_backup(self.backups[2].name)
        self.assertEqual(len(self.urls()), 4)

    def test_from_the_page(self):
        srv = bm.App(self.store, 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def post(body):
            c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
            c.request("POST", "/api/backups/restore", body=json.dumps(body),
                      headers={"Host": f"127.0.0.1:{srv.port}", "X-Bookman-Token": srv.token})
            r = c.getresponse()
            out = (r.status, json.loads(r.read()))
            c.close()
            return out

        self.assertEqual(post({"name": self.backups[1].name})[0], 400)
        status, body = post({"name": self.backups[1].name, "confirm": "restore"})
        self.assertEqual((status, body["bookmarks"]), (200, 2))
        self.assertEqual(body["data"]["backup_list"][0]["name"], body["undo_backup"])


class DiskFullTests(unittest.TestCase):
    """A full disk gives a clear message and never leaves a half-done job. These simulate the
    errors a full disk produces; tests/full_disk_check.py runs the same jobs on a real one."""
    FULL = bm.sqlite3.OperationalError("database or disk is full")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = bm.Store(Path(self.tmp.name))
        self.store.add("https://a.example/")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_recognised(self):
        import errno
        self.assertTrue(bm.is_disk_full(self.FULL))
        self.assertTrue(bm.is_disk_full(OSError(errno.ENOSPC, "No space left on device")))
        self.assertTrue(bm.is_disk_full(bm.DiskFull()))
        self.assertFalse(bm.is_disk_full(OSError(errno.EACCES, "Permission denied")))
        vague = bm.sqlite3.OperationalError("unable to open database file")
        self.assertFalse(bm.is_disk_full(vague, self.store.data_dir))   # plenty of space here
        with mock.patch.object(bm.shutil, "disk_usage", return_value=mock.Mock(free=0)):
            self.assertTrue(bm.is_disk_full(vague, self.store.data_dir))

    def test_backup_cut_short_leaves_nothing(self):
        good = self.store.backup()

        def failing_backup(out):  # the disk fills partway: the partial file is really there
            out.execute("CREATE TABLE half_written(x)")
            raise self.FULL

        with mock.patch.object(self.store, "db", wraps=self.store.db) as db:
            db.backup.side_effect = failing_backup
            with self.assertRaises(bm.sqlite3.OperationalError):
                self.store.backup()
        self.assertEqual(self.store._backup_files(), [good])
        self.assertEqual(list((self.store.data_dir / "backups").glob("*.partial")), [])

    def test_imports_refused_up_front(self):
        with mock.patch.object(bm.shutil, "disk_usage", return_value=mock.Mock(free=1024)):
            with self.assertRaises(bm.DiskFull):
                self.store.apply_import([{"url": "https://b.example/", "title": "", "folder": "", "add_date": None}])
        self.assertEqual(len(self.store.bookmarks()), 1)
        self.assertEqual(self.store._backup_files(), [])   # not even a backup was attempted

    def small_disk(self, spare):
        """A pretend disk with `spare` bytes free beside the backups: deleting one frees its size."""
        backups = self.store.data_dir / "backups"
        return mock.patch.object(bm.shutil, "disk_usage", side_effect=lambda _: mock.Mock(
            free=spare + self.backup_bytes - sum(f.stat().st_size for f in backups.glob("*.db"))))

    def make_backups(self, n):
        for _ in range(n):
            self.store.backup()
        self.backup_bytes = sum(f.stat().st_size for f in self.store._backup_files())
        return self.store._backup_files()

    def test_import_offers_to_delete_older_backups(self):
        item = [{"url": "https://b.example/", "title": "", "folder": "", "add_date": None}]
        backups = self.make_backups(3)
        each = backups[0].stat().st_size
        needed = 2 * self.store.path.stat().st_size + bm.SPACE_MARGIN
        with self.small_disk(needed - each):   # two older backups would make room
            with self.assertRaises(bm.DiskFull) as e:
                self.store.apply_import(item)
            self.assertEqual((e.exception.data["can_make_room"], e.exception.data["older_backups"]), (True, 2))
            self.assertEqual(self.store._backup_files(), backups)   # asking deletes nothing
            self.assertIn("Settings › Delete backups", bm.disk_full_message(e.exception))
            self.store.apply_import(item, make_room=True)            # the user agreed
        after = self.store._backup_files()
        self.assertEqual(len(after), 2)                              # the newest kept, plus the import's own
        self.assertEqual(after[0], backups[-1])
        self.assertEqual(len(self.store.bookmarks()), 2)

    def test_older_backups_kept_if_deleting_them_wouldnt_help(self):
        item = [{"url": "https://b.example/", "title": "", "folder": "", "add_date": None}]
        backups = self.make_backups(3)
        with self.small_disk(0):
            with self.assertRaises(bm.DiskFull) as e:
                self.store.apply_import(item, make_room=True)
        self.assertFalse(e.exception.data["can_make_room"])
        self.assertEqual(self.store._backup_files(), backups)
        self.assertNotIn("Settings", bm.disk_full_message(e.exception))

    def test_page_retry_with_consent(self):
        srv = bm.App(self.store, 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        backups = self.make_backups(3)
        needed = 2 * self.store.path.stat().st_size + bm.SPACE_MARGIN
        data = base64.b64encode(export({"Favorites": [("https://b.example/", "B")]})).decode()

        def post(body):
            c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
            c.request("POST", "/api/import/apply", body=json.dumps(body),
                      headers={"Host": f"127.0.0.1:{srv.port}", "X-Bookman-Token": srv.token})
            r = c.getresponse()
            out = (r.status, json.loads(r.read()))
            c.close()
            return out

        with self.small_disk(needed - backups[0].stat().st_size):
            status, body = post({"data": data})
            self.assertEqual((status, body["can_make_room"], body["older_backups"]), (507, True, 2))
            self.assertEqual(post({"data": data, "make_room": "yes"})[0], 507)   # only a real true counts
            self.assertEqual(post({"data": data, "make_room": True})[0], 200)
        self.assertEqual(len(self.store._backup_files()), 2)

    def test_export_works_when_it_cant_be_recorded(self):
        with mock.patch.object(self.store, "set_meta", side_effect=self.FULL):
            self.assertEqual(json.loads(self.store.export_json())["format"], "bookman")
            self.assertIn(b"NETSCAPE", self.store.export_html())

    def test_delete_all_frees_space_first(self):
        self.store.backup()
        self.store.log_path.write_text("x")
        with mock.patch.object(self.store, "_vacuum", return_value=False):
            self.store.delete_all()
        self.assertEqual((self.store._backup_files(), self.store.log_path.read_text()), ([], ""))
        self.assertEqual(self.store.bookmarks(), [])
        self.assertFalse(self.store.shrunk)   # the page says the file will shrink later

    def test_page_and_terminal_get_one_clear_message(self):
        srv = bm.App(self.store, 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        with mock.patch.object(self.store, "add", side_effect=self.FULL):
            c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
            c.request("POST", "/api/bookmarks", body='{"url": "https://b.example/"}',
                      headers={"Host": f"127.0.0.1:{srv.port}", "X-Bookman-Token": srv.token})
            r = c.getresponse()
            self.assertEqual((r.status, json.loads(r.read())["error"]), (507, bm.DISK_FULL))
            c.close()
        with mock.patch.object(bm, "cmd_where", side_effect=self.FULL), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(bm.main(["where"]), 1)
        self.assertEqual(err.getvalue(), f"bookman: {bm.DISK_FULL}\n")

    def test_ingest_carries_on_past_a_full_disk(self):
        import errno
        chrome = [{"url": "https://c.example/", "title": "C", "folder": "", "add_date": None}]

        def read(b):
            if b == "safari":
                raise OSError(errno.ENOSPC, "No space left on device")
            return chrome

        with mock.patch.object(bm, "DATA_DIR", self.store.data_dir), \
                mock.patch.object(bm, "browser_files", return_value=[Path("x")]), \
                mock.patch.object(bm, "read_browser", side_effect=read), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(bm.cmd_ingest(["safari", "chrome", "--app"]), 1)
        self.assertIn("Safari: " + bm.DISK_FULL, out.getvalue())
        self.assertIn("Chrome: 1 bookmarks", out.getvalue())

    def test_logging_never_raises(self):
        broken = mock.Mock(write=mock.Mock(side_effect=OSError(28, "No space left on device")))
        with mock.patch.object(bm.sys, "stderr", broken):
            try:
                raise RuntimeError("x")
            except RuntimeError:
                bm.log("message", error=True)   # must not raise


class ServerStatusTests(unittest.TestCase):
    """`bookman` must only open a Bookman that belongs to this account."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.store = bm.Store(self.data)
        self.srv = bm.App(self.store, 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.store.close()
        self.tmp.cleanup()

    def test_own_server_recognised(self):
        bm.write_server_key(self.data, self.srv.token)
        self.assertEqual(oct((self.data / bm.SERVER_KEY).stat().st_mode & 0o777), "0o600")
        self.assertEqual(bm.server_status(self.srv.port, self.data), "mine")
        bm.remove_server_key(self.data, "someone else's")   # not ours: kept
        self.assertTrue((self.data / bm.SERVER_KEY).exists())
        bm.remove_server_key(self.data, self.srv.token)
        self.assertFalse((self.data / bm.SERVER_KEY).exists())

    def test_someone_elses_server_refused(self):
        # Another account's Bookman: its key is in their data folder, not ours.
        self.assertEqual(bm.server_status(self.srv.port, self.data), "other")
        bm.write_server_key(self.data, "a different token")
        self.assertEqual(bm.server_status(self.srv.port, self.data), "other")

    def test_other_program_or_nothing(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class Faker(BaseHTTPRequestHandler):  # answers like Bookman, but can't prove it
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"app": "bookman", "proof": "0000"}')

        fake = HTTPServer(("127.0.0.1", 0), Faker)
        threading.Thread(target=fake.serve_forever, daemon=True).start()
        self.addCleanup(fake.server_close)
        self.addCleanup(fake.shutdown)
        bm.write_server_key(self.data, self.srv.token)
        self.assertEqual(bm.server_status(fake.server_address[1], self.data), "other")
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        free = s.getsockname()[1]
        s.close()
        self.assertEqual(bm.server_status(free, self.data), "none")


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_synced_folders_detected(self):
        h = self.home
        (h / "Library" / "Mobile Documents" / "com~apple~CloudDocs").mkdir(parents=True)
        for d in ("Library/CloudStorage/Dropbox/x", "Dropbox (Personal)/x", "Documents/x", "Desktop/x", "plain/x"):
            (h / d).mkdir(parents=True)
        with mock.patch.object(bm.Path, "home", return_value=h):
            self.assertEqual(bm._synced_by(h / "Library/Mobile Documents/com~apple~CloudDocs"), "iCloud Drive")
            self.assertEqual(bm._synced_by(h / "Library/CloudStorage/Dropbox/x"), "a cloud storage app")
            self.assertEqual(bm._synced_by(h / "Dropbox (Personal)/x"), "Dropbox")
            self.assertIsNone(bm._synced_by(h / "Documents/x"))   # iCloud Desktop & Documents off
            self.assertIsNone(bm._synced_by(h / "plain/x"))
            (h / "Library/Mobile Documents/com~apple~CloudDocs/Documents").mkdir()
            self.assertIn("Desktop & Documents", bm._synced_by(h / "Documents/x"))
            self.assertIsNone(bm._synced_by(h / "Desktop/x"))      # only Documents is synced here
            (h / "link").symlink_to(h / "Dropbox (Personal)")
            self.assertEqual(bm._synced_by(h / "link" / "x"), "Dropbox")  # links are followed

    def test_path_note(self):
        bin_dir = self.home / ".local" / "bin"
        with mock.patch.dict(bm.os.environ, {"PATH": f"/usr/bin:{bin_dir}", "SHELL": "/bin/zsh"}):
            self.assertIsNone(bm._path_note(bin_dir))
        with mock.patch.dict(bm.os.environ, {"PATH": "/usr/bin:/bin", "SHELL": "/bin/zsh"}):
            self.assertIn("~/.zshrc", bm._path_note(bin_dir))
        with mock.patch.dict(bm.os.environ, {"PATH": "/usr/bin", "SHELL": "/bin/bash"}):
            self.assertIn("~/.bash_profile", bm._path_note(bin_dir))

    def test_app_scripts_keep_the_clicked_button(self):
        # AppleScript's `result` changes after every statement, so testing it twice after a
        # dialog fails ("The variable result is not defined"). The button must be saved first.
        scripts = []

        def fake_run(cmd, **kw):
            if cmd[0] == "osacompile":
                scripts.append(cmd[cmd.index("-e") + 1])
            return subprocess.CompletedProcess(cmd, 0)

        launcher = self.home / "bookman"
        launcher.write_text("")
        with mock.patch.object(bm, "_paths", lambda: (launcher, self.home / "bin" / "bookman", self.home / "A" / "Bookman.app")), \
                mock.patch.object(bm, "APPS_DIR", self.home / "A"), mock.patch.object(bm, "OLD_APPS", ()), \
                mock.patch.object(bm, "INGEST_APP", self.home / "A" / "Bookman Ingest.app"), \
                mock.patch.object(bm.subprocess, "run", fake_run), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(bm.cmd_install(), 0)
        self.assertEqual(len(scripts), 2)
        for script in scripts:
            self.assertNotIn("of result", script)
        self.assertEqual(scripts[1].count("set choice to button returned of (display dialog"), 2)
        # Both apps show why Bookman couldn't start, rather than throwing its message away.
        for script in scripts:
            self.assertNotIn("open > /dev/null 2>&1", script)
            self.assertIn("on openBookman(cmd)", script)

    @unittest.skipUnless(shutil.which("osacompile"), "needs macOS")
    def test_install_never_touches_other_apps(self):
        apps, old = self.home / "Applications", self.home / "code"
        launcher = old / "bookman"
        old.mkdir()
        launcher.write_text("#!/bin/sh\n")
        patches = [mock.patch.object(bm, "APPS_DIR", apps),
                   mock.patch.object(bm, "INGEST_APP", apps / "Bookman Ingest.app"),
                   mock.patch.object(bm, "OLD_APPS", (old / "Bookman.app", old / "Bookman Ingest.app")),
                   mock.patch.object(bm, "_paths", lambda: (launcher, self.home / "bin" / "bookman", apps / "Bookman.app"))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        # An unrelated app that happens to be called Bookman: install refuses, uninstall leaves it.
        apps.mkdir()
        subprocess.run(["osacompile", "-o", str(apps / "Bookman.app"), "-e", 'display dialog "not ours"'], check=True)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(bm.cmd_install(), 1)
            self.assertIn("isn't Bookman's", err.getvalue())
            bm.cmd_uninstall()
        self.assertTrue((apps / "Bookman.app").exists())
        shutil.rmtree(apps / "Bookman.app")
        # Apps an older version built in the code folder are moved to ~/Applications.
        subprocess.run(["osacompile", "-o", str(old / "Bookman.app"), "-e",
                        f'do shell script quoted form of "{launcher}" & " open > /dev/null 2>&1"'], check=True)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(bm.cmd_install(), 0)
        self.assertFalse((old / "Bookman.app").exists())
        self.assertTrue(bm._is_bookman_app(apps / "Bookman.app"))
        self.assertTrue(bm._is_bookman_app(apps / "Bookman Ingest.app"))
        with contextlib.redirect_stdout(io.StringIO()):
            bm.cmd_uninstall()
        self.assertFalse((apps / "Bookman.app").exists())


class IconFetcherTests(unittest.TestCase):
    """One run at a time; a request made during a run is never lost; `busy` never sticks."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = bm.Store(Path(self.tmp.name))
        self.store.set_icons_choice(True)
        self.fetcher = bm.IconFetcher(self.store)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def wait_idle(self):
        for _ in range(500):
            if not self.fetcher.busy:
                return
            bm.time.sleep(0.01)
        self.fail("the fetcher never finished")

    def test_request_during_run_gets_another_round(self):
        rounds = []

        def due():
            rounds.append(1)
            if len(rounds) == 1:
                self.fetcher.start()  # a bookmark added mid-run
                self.assertTrue(self.fetcher.again)
            return []

        self.store.icon_hosts_due = due
        self.fetcher.run()
        self.assertEqual((len(rounds), self.fetcher.busy), (2, False))

    def test_error_doesnt_leave_it_busy(self):
        self.store.icon_hosts_due = mock.Mock(side_effect=RuntimeError("boom"))
        with contextlib.redirect_stderr(io.StringIO()):
            self.fetcher.run()
        self.assertFalse(self.fetcher.busy)

    def test_request_as_run_finishes_is_served(self):
        # The old flaw: a request arriving just as a run decided it was done was lost, and
        # `busy` could stay on. Here a request arrives at exactly that moment: right after
        # the run's final check, before anything else happens.
        rounds = []
        self.store.icon_hosts_due = lambda: rounds.append(1) or []
        real, exits = self.fetcher._state, []

        class Hooked:  # the fetcher's state lock, plus a hook as each use of it ends
            def __enter__(self):
                return real.__enter__()

            def __exit__(inner, *exc):
                result = real.__exit__(*exc)
                exits.append(1)
                if len(exits) == 2:   # 1: run() claims; 2: the round's "am I done?" check
                    self.fetcher.start()
                return result

        self.fetcher._state = Hooked()
        self.fetcher.run()
        self.wait_idle()
        self.assertEqual(len(rounds), 2)          # the late request got its own round
        self.assertFalse(self.fetcher.busy)       # and nothing stayed busy


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = bm.Store(Path(self.tmp.name))
        self.srv = bm.App(self.store, 0)
        self.port = self.srv.port
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.store.close()
        self.tmp.cleanup()

    def req(self, method, path, body=None, token=True, headers=None):
        h = {"Host": f"127.0.0.1:{self.port}"}
        if token:
            h["X-Bookman-Token"] = self.srv.token
        if body is not None:
            h["Content-Type"] = "application/json"
            body = json.dumps(body)
        h.update(headers or {})
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r, data

    def test_page_has_token_and_strict_headers(self):
        r, data = self.req("GET", "/", token=False)
        self.assertEqual(r.status, 200)
        self.assertIn(self.srv.token.encode(), data)
        csp = r.getheader("Content-Security-Policy")
        self.assertIn("default-src 'none'", csp)
        self.assertIn("connect-src 'self'", csp)
        self.assertEqual(r.getheader("Referrer-Policy"), "no-referrer")
        for path in ("/app.js", "/app.css"):
            self.assertEqual(self.req("GET", path, token=False)[0].status, 200)

    def test_wrong_host_rejected(self):  # DNS rebinding
        r, _ = self.req("GET", "/", headers={"Host": "evil.example:%d" % self.port})
        self.assertEqual(r.status, 421)

    def test_missing_or_bad_token_rejected(self):
        self.assertEqual(self.req("GET", "/api/state", token=False)[0].status, 403)
        self.assertEqual(self.req("GET", "/api/state", headers={"X-Bookman-Token": "nope"})[0].status, 403)
        self.assertEqual(self.req("POST", "/api/bookmarks", {"url": "https://a.com"}, token=False)[0].status, 403)

    def test_other_sites_rejected(self):
        r, _ = self.req("POST", "/api/bookmarks", {"url": "https://a.com"}, headers={"Origin": "https://evil.example"})
        self.assertEqual(r.status, 403)
        r, _ = self.req("GET", "/", token=False, headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(r.status, 403)

    def test_api_flow(self):
        origin = {"Origin": f"http://127.0.0.1:{self.port}", "Sec-Fetch-Site": "same-origin"}
        r, data = self.req("POST", "/api/bookmarks", {"url": "https://a.com/", "title": "A", "tags": ["x"]}, headers=origin)
        self.assertEqual(r.status, 200, data)
        bid = json.loads(data)["id"]
        self.assertEqual(self.req("POST", "/api/bookmarks", {"url": "https://a.com/"})[0].status, 409)
        self.assertEqual(self.req("POST", "/api/bookmarks", {"url": "javascript:x"})[0].status, 400)
        self.assertEqual(self.req("POST", f"/api/bookmarks/{bid}", {"title": "A2"})[0].status, 200)
        self.assertEqual(self.req("POST", "/api/bookmarks/999", {"title": "x"})[0].status, 404)
        state = json.loads(self.req("GET", "/api/state")[1])
        self.assertEqual(state["bookmarks"][0]["title"], "A2")

        data = base64.b64encode(export({"Favorites": [("https://b.com/", "B")]})).decode()
        prev = json.loads(self.req("POST", "/api/import/preview", {"data": data})[1])
        self.assertEqual(prev["counts"]["new"], 1)
        self.assertEqual(len(json.loads(self.req("GET", "/api/state")[1])["bookmarks"]), 1)  # preview changes nothing
        self.assertEqual(self.req("POST", "/api/import/apply", {"data": data})[0].status, 200)
        r, body = self.req("GET", "/api/export?format=json")
        self.assertEqual(len(json.loads(body)["bookmarks"]), 2)
        self.assertEqual(self.req("POST", "/api/import/preview", {"data": "!!!"})[0].status, 400)

    def test_icon_served_privately(self):
        self.store.add("https://a.example/")
        self.store.save_icon("a.example", (PNG, "image/png"))
        r, data = self.req("GET", "/icon?h=a.example", token=False)
        self.assertEqual((r.status, data, r.getheader("Content-Type")), (200, PNG, "image/png"))
        self.assertEqual(r.getheader("Cross-Origin-Resource-Policy"), "same-origin")
        self.assertIn("sandbox", r.getheaders().__repr__())
        self.assertEqual(self.req("GET", "/icon?h=nope.example", token=False)[0].status, 404)
        r, _ = self.req("GET", "/icon?h=a.example", token=False, headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(r.status, 403)  # other sites can't probe which sites you bookmarked

    def test_archive_api(self):
        r, data = self.req("POST", "/api/bookmarks", {"url": "https://a.com/"})
        bid = json.loads(data)["id"]
        self.assertEqual(self.req("POST", "/api/bookmarks/archive", {"ids": [bid]})[0].status, 200)
        r, data = self.req("POST", "/api/bookmarks", {"url": "https://a.com/"})
        self.assertEqual((r.status, json.loads(data)["archived_id"]), (409, bid))
        self.assertEqual(self.req("POST", "/api/bookmarks/archive", {"ids": [bid], "archived": False})[0].status, 200)

    def test_changes_return_only_changed_bookmarks(self):
        ids = [json.loads(self.req("POST", "/api/bookmarks", {"url": f"https://s{i}.com/"})[1])["id"] for i in range(3)]
        r = json.loads(self.req("POST", "/api/tags/bulk", {"ids": ids[:2], "add": ["x"]})[1])
        self.assertEqual(sorted(b["id"] for b in r["bookmarks"]), ids[:2])
        self.assertTrue(all(b["user_tags"] == ["x"] for b in r["bookmarks"]))
        r = json.loads(self.req("POST", f"/api/bookmarks/{ids[2]}", {"title": "T"})[1])
        self.assertEqual([b["title"] for b in r["bookmarks"]], ["T"])
        r = json.loads(self.req("POST", "/api/bookmarks/delete", {"ids": ids})[1])
        self.assertEqual(r["deleted"], [])                      # not archived: nothing deleted
        self.req("POST", "/api/bookmarks/archive", {"ids": [ids[0]]})
        r = json.loads(self.req("POST", "/api/bookmarks/delete", {"ids": ids})[1])
        self.assertEqual(r["deleted"], [ids[0]])

    def test_icons_need_consent(self):
        # Nothing may contact a bookmarked site until the user turns icons on.
        fetcher = bm.IconFetcher(self.store, enabled=True)
        started = []
        fetcher._rounds = lambda: started.append(1)
        self.assertIsNone(json.loads(self.req("GET", "/api/state")[1])["fetch_icons"])
        fetcher.start()
        self.store.set_icons_choice(False)
        fetcher.start()
        self.assertEqual(started, [])
        self.assertEqual(self.req("POST", "/api/settings/icons", {"enabled": "yes"})[0].status, 400)
        r = json.loads(self.req("POST", "/api/settings/icons", {"enabled": True})[1])
        self.assertEqual(r["fetch_icons"], "on")
        self.assertEqual(json.loads(self.req("GET", "/api/state")[1])["fetch_icons"], "on")

    def test_delete_data(self):
        s = self.store
        s.add("https://a.example/", tags=["x"], notes="secret note")
        s.add_rule("a.example", "x")
        s.save_icon("a.example", (PNG, "image/png"))
        s.set_icons_choice(True)
        s.backup()
        s.log_path.write_text("started\n")
        info = json.loads(self.req("GET", "/api/data")[1])
        self.assertEqual((info["backups"], info["icons"], info["log_bytes"] > 0), (1, 1, True))
        self.assertEqual(self.req("POST", "/api/data/delete", {"what": "everything"})[0].status, 400)

        self.req("POST", "/api/data/delete", {"what": "icons"})
        self.assertIsNone(s.icon("a.example"))
        self.req("POST", "/api/data/delete", {"what": "backups"})
        self.req("POST", "/api/data/delete", {"what": "log"})
        info = json.loads(self.req("GET", "/api/data")[1])
        self.assertEqual((info["backups"], info["icons"], info["log_bytes"]), (0, 0, 0))
        self.assertEqual(len(s.bookmarks()), 1)  # only what was asked for is deleted

        s.backup()
        r, data = self.req("POST", "/api/data/delete", {"what": "all"})
        self.assertEqual(r.status, 200, data)
        state = json.loads(self.req("GET", "/api/state")[1])
        self.assertEqual((state["bookmarks"], state["rules"], state["fetch_icons"]), ([], [], None))
        self.assertEqual(json.loads(data)["backups"], 0)
        self.assertNotIn(b"secret note", s.path.read_bytes())  # gone from the file, not just hidden
        self.assertEqual(s.get_meta("safari_tags_prefixed"), "1")  # still marked up to date

    def test_help_page(self):
        r, data = self.req("GET", "/help", token=False)
        self.assertEqual(r.status, 200)
        self.assertIn("default-src 'none'", r.getheader("Content-Security-Policy"))
        # Help is a static copy of what `bookman help` prints: every command must be in it,
        # in the same group, so the two can't drift apart unnoticed.
        import html as html_lib
        page = html_lib.unescape(data.decode())
        core = page[page.index("Commands you'll use</h3>"):page.index("Other commands</h3>")]
        other = page[page.index("Other commands</h3>"):page.index('<section id="tech">')]
        doc = bm.__doc__
        core_start = doc.index("\nCommands you'll use:")
        other_start = doc.index("\nOther commands:", core_start)
        groups = {"core": doc[core_start:other_start],
                  "other": doc[other_start:doc.index("\nData folder", other_start)]}
        for name, text in groups.items():
            lines = [line.strip() for line in text.strip().splitlines()[1:] if line.strip()]
            self.assertGreater(len(lines), 3)   # the group was really found
            for line in lines:
                self.assertIn(line, core if name == "core" else other)

    def test_ping_needs_no_token(self):
        r, data = self.req("GET", "/ping", token=False)
        self.assertEqual(json.loads(data), {"app": "bookman"})

    def test_idle_shutdown(self):
        store = bm.Store(Path(self.tmp.name) / "idle")
        srv = bm.App(store, 0, idle=1)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        threading.Thread(target=srv.watch_idle, daemon=True).start()
        t.join(timeout=5)
        self.assertFalse(t.is_alive())
        srv.server_close()
        store.close()


if __name__ == "__main__":
    unittest.main()
