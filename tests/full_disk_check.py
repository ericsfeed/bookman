"""Bookman on a genuinely full disk: an optional check, separate from the unit tests.

Creates a small (64 MB) disk image in a temporary folder, mounts it hidden from Finder, fills it,
and runs Bookman's jobs against a throwaway data folder on it. Your own data, and your disk,
are never involved. The image is unmounted and deleted at the end.

Run: /usr/bin/python3 tests/full_disk_check.py
"""
import atexit, base64, http.client, io, json, os, shutil, subprocess, sys, tempfile, threading, contextlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import bookman as bm  # noqa: E402

WORK = tempfile.mkdtemp(prefix="bookman-fulldisk-")
MNT = os.path.join(WORK, "mnt")
subprocess.run(["hdiutil", "create", "-size", "64m", "-fs", "HFS+", "-volname", "BookmanFullDisk", "-layout", "NONE",
                "-quiet", os.path.join(WORK, "small.dmg")], check=True)
os.mkdir(MNT)
subprocess.run(["hdiutil", "attach", os.path.join(WORK, "small.dmg"), "-nobrowse", "-mountpoint", MNT, "-quiet"], check=True)


@atexit.register
def cleanup():
    subprocess.run(["hdiutil", "detach", MNT, "-quiet", "-force"], check=False)
    shutil.rmtree(WORK, ignore_errors=True)


FILLER = os.path.join(MNT, "filler")
results = []

def check(name, ok, detail=""):
    results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))

def fill():
    fd = os.open(FILLER, os.O_WRONLY | os.O_CREAT | os.O_APPEND)   # unbuffered: nothing left to flush
    try:
        for size in (65536, 4096, 512):
            try:
                while True:
                    os.write(fd, b"\0" * size)
            except OSError:
                pass
    finally:
        os.close(fd)

def fill_to(free_target):
    """Fill the disk until only free_target bytes are free."""
    unfill()
    fd = os.open(FILLER, os.O_WRONLY | os.O_CREAT)
    try:
        left = shutil.disk_usage(MNT).free - free_target
        while left > 0:
            left -= os.write(fd, b"\0" * min(left, 1 << 20))
    finally:
        os.close(fd)


def unfill():
    if os.path.exists(FILLER): os.remove(FILLER)

def fresh(n=3000):
    unfill()
    d = os.path.join(MNT, "data"); shutil.rmtree(d, ignore_errors=True)
    s = bm.Store(d)
    with s.tx() as db:
        for i in range(n):
            db.execute("INSERT INTO bookmarks (url_key,url,title,source,in_safari,created_at,updated_at) VALUES (?,?,?,'safari',1,0,0)",
                       (f"https://s{i}.example/", f"https://s{i}.example/", "t" * 150))
    s.backup()
    s.save_icon("s1.example", (b"\x89PNG\r\n\x1a\n" + b"\0" * 2000, "image/png"))
    s.log_path.write_text("old log line\n" * 200)
    return s

def count(s): return s.db.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0]

# 1. A failed save: clear error, nothing changed, and later saves still work
s = fresh(); before = count(s); fill()
try: s.add("https://new.example/"); err = None
except Exception as e: err = e
check("adding a bookmark on a full disk is recognised as 'disk full'", err is not None and bm.is_disk_full(err, s.data_dir), repr(err))
check("nothing changed", count(s) == before)
check("database intact", s.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok")
unfill()
try: s.add("https://new.example/"); worked = True
except Exception as e: worked = repr(e)
check("after freeing space, saving works again (no transaction left open)", worked is True, worked)
s.close()

# 2. Backups: never a half-written one
s = fresh(); fill()
n_before = len(s._backup_files())
try: s.backup()
except Exception: pass
check("a backup cut short leaves no partial file",
      not list((s.data_dir / "backups").glob("*.partial")) and len(s._backup_files()) == n_before,
      str(sorted(f.name for f in (s.data_dir / "backups").iterdir())))
s.close()

# 3. Import: refused up front with the space it needs, nothing changed
s = fresh(); before = count(s); fill()
items = [{"url": f"https://imp{i}.example/", "title": "x", "folder": "", "add_date": None} for i in range(50)]
try: s.apply_import(items); err = None
except Exception as e: err = e
check("import refused up front", isinstance(err, bm.DiskFull) and "MB free" in str(err), str(err))
check("import changed nothing", count(s) == before)
s.close()

# 4. Restore: same
d2 = os.path.join(MNT, "empty"); shutil.rmtree(d2, ignore_errors=True); unfill()
s2 = bm.Store(d2); fill()
try: s2.restore_json(json.dumps({"format": "bookman", "bookmarks": [{"url": "https://a.example/"}]}).encode()); err = None
except Exception as e: err = e
check("restore refused with a clear message", bm.is_disk_full(err) if err else False, str(err))
s2.close(); unfill(); shutil.rmtree(d2, ignore_errors=True)

# 5. Logging never raises on a full disk
s = fresh(); fill()
logf = open(s.log_path, "a")
real = sys.stderr; sys.stderr = logf
try:
    try: raise RuntimeError("boom")
    except RuntimeError: bm.log("a message", error=True)
    ok = True
except Exception as e: ok = repr(e)
finally: sys.stderr = real
check("logging on a full disk doesn't raise", ok is True, ok)
s.close()

# 6. Icon fetcher: a failed save never leaves it "busy"
s = fresh(); s.set_icons_choice(True)
s.add("https://icon-site.example/"); fill()
f = bm.IconFetcher(s)
if True:  # pretend a site answered with an icon
    orig = bm.fetch_icon; bm.fetch_icon = lambda origin, opener=None: (b"\x89PNG\r\n\x1a\n" + b"\0" * 9000, "image/png")
    with contextlib.redirect_stderr(io.StringIO()):
        f.run()
    bm.fetch_icon = orig
check("icon fetcher not stuck after a failed save", f.busy is False)
s.close()

# 7. Through the web server: clear 507 answers, exports still work, deleting frees space
s = fresh(); srv = bm.App(s, 0)
threading.Thread(target=srv.serve_forever, daemon=True).start()
def req(method, path, body=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
    h = {"Host": f"127.0.0.1:{srv.port}", "X-Bookman-Token": srv.token}
    if body is not None: h["Content-Type"] = "application/json"; body = json.dumps(body)
    c.request(method, path, body=body, headers=h); r = c.getresponse(); data = r.read(); c.close()
    return r.status, data
fill()
real = sys.stderr; sys.stderr = open(s.log_path, "a")   # like the real server: stderr is the log
try:
    st, data = req("POST", "/api/bookmarks", {"url": "https://web.example/"})
    check("page gets a clear 'disk full' answer, not a dropped connection", st == 507 and b"disk is full" in data, f"{st} {data[:80]!r}")
    st, data = req("POST", "/api/import/apply", {"data": base64.b64encode(b"<!DOCTYPE NETSCAPE-Bookmark-file-1><DL><DT><A HREF='https://x.example/'>x</A></DL>").decode()})
    check("import from the page refused clearly", st == 507 and b"MB free" in data, f"{st} {data[:100]!r}")
    st, data = req("GET", "/api/export?format=json")
    check("full backup export still works on a full disk", st == 200 and json.loads(data)["format"] == "bookman", str(st))
    st, data = req("GET", "/api/data")
    check("Settings warns the disk is nearly full", st == 200 and json.loads(data)["low_space"] is True)
    st, data = req("POST", "/api/data/delete", {"what": "all"})
    info = json.loads(data) if st == 200 else {}
    check("delete all data works on a full disk", st == 200 and info.get("backups") == 0 and info.get("log_bytes") == 0, f"{st} {data[:120]!r}")
    check("...and everything is gone", count(s) == 0)
    print(f"      (database file shrunk: {info.get('shrunk')})")
finally:
    sys.stderr = real
    srv.shutdown(); srv.server_close(); s.close()

# 8. Short of space for an import: offer to delete older backups, and only with consent
s = fresh(6000)
s.backup(); s.backup()                                  # three backups, oldest first
backups = s._backup_files()
needed = 2 * s.path.stat().st_size + bm.SPACE_MARGIN
older = sum(f.stat().st_size for f in backups[:-1])
fill_to(needed - older // 2)                            # deleting the older two would make room
item = [{"url": "https://imported.example/", "title": "", "folder": "", "add_date": None}]
try: s.apply_import(item); err = None
except Exception as e: err = e
check("import short of space offers to delete older backups",
      isinstance(err, bm.DiskFull) and err.data.get("can_make_room") is True and err.data.get("older_backups") == 2, repr(err))
check("...and asking deleted nothing", s._backup_files() == backups)
try: s.apply_import(item, make_room=True); ok = True
except Exception as e: ok = repr(e)
check("with consent: older backups deleted, import done", ok is True and count(s) == 6001, str(ok))
after = s._backup_files()
check("...newest backup kept, plus the import's own", len(after) == 2 and after[0] == backups[-1], str([f.name for f in after]))
s.close(); unfill()

# 9. Terminal: one clear line
unfill(); shutil.rmtree(os.path.join(MNT, "cli"), ignore_errors=True)
bm.Store(os.path.join(MNT, "cli")).close()
bk = os.path.join(WORK, "restore.json")
open(bk, "w").write(json.dumps({"format": "bookman", "bookmarks": [{"url": "https://a.example/"}]}))
fill()
r = subprocess.run([os.path.join(ROOT, "bookman"), "restore", bk], capture_output=True, text=True,
                   env=dict(os.environ, BOOKMAN_DATA=os.path.join(MNT, "cli")))
check("`bookman restore` prints one clear line", r.returncode == 1 and r.stderr.count("\n") == 1 and "disk" in r.stderr, r.stderr.strip())
unfill()
print(f"\n{sum(results)} of {len(results)} passed")
sys.exit(0 if all(results) else 1)
