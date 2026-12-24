#!/usr/bin/env python3
"""Copy ebooks from Chaptarr into the Calibre library.

Chaptarr's API says which files exist, nginx in the Chaptarr pod serves them
read-only, and calibredb adds them. Nothing is ever changed in Chaptarr, and a
book is never removed from Calibre because its source is missing.

The first pass is a baseline: files already in Chaptarr are linked to identical
files in Calibre, and the rest are recorded but not imported.

  chaptarr_import.py                      run forever
  chaptarr_import.py --once               run one pass
  chaptarr_import.py --import-book ID...  import baselined Chaptarr book IDs
"""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

API_URL = os.environ.get("CHAPTARR_URL", "http://chaptarr").rstrip("/")
FILES_URL = os.environ.get("CHAPTARR_FILES_URL", "http://chaptarr:8080/books").rstrip("/")
API_KEY = os.environ.get("CHAPTARR_API_KEY", "").strip()
SOURCE_ROOT = os.environ.get("CHAPTARR_BOOKS_ROOT", "/data/media/books").rstrip("/") + "/"
CALIBRE_DB = os.environ.get("CALIBRE_DB", "/config/metadata.db")
LIBRARY = os.environ.get("CALIBRE_LIBRARY", "/books")
STATE_DIR = os.environ.get("STATE_DIR", "/config/chaptarr-import")
INTERVAL = int(os.environ.get("IMPORT_INTERVAL_SECONDS", "300"))
KEEP_REPLACED_DAYS = 30
EXTENSIONS = {"epub", "azw3", "mobi", "pdf"}


class SourceDown(Exception):
    """Chaptarr or its file server is unavailable; try again next pass."""


class SkipFile(Exception):
    """This one file can't be handled now; try it again next pass."""


def log(message):
    print(f"[chaptarr-import] {message}", flush=True)


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def book_format(path):
    name = path.lower()
    return "KEPUB" if name.endswith(".kepub.epub") else name.rpartition(".")[2].upper()


# --- Chaptarr ---------------------------------------------------------------

def request(url):
    return urllib.request.urlopen(
        urllib.request.Request(url, headers={"X-Api-Key": API_KEY}), timeout=60)


def api(path):
    try:
        with request(f"{API_URL}/api/v1/{path}") as response:
            return json.load(response)
    except (OSError, ValueError) as e:
        raise SourceDown(f"Chaptarr API: {e}") from e


def list_ebooks():
    """Every mapped ebook file, by path. Fails as a whole, never partially."""
    found = {}
    for author in api("author"):
        for f in api(f"bookfile?authorId={author['id']}"):
            path = f["path"]
            if (f.get("mediaType") == "ebook" and f.get("bookId")
                    and path.startswith(SOURCE_ROOT)
                    and path.rpartition(".")[2].lower() in EXTENSIONS):
                found[path] = {"book": f["bookId"], "size": f["size"], "added": f["dateAdded"]}
    return found


@contextlib.contextmanager
def downloaded(path, size):
    """Download to a temporary file; yields (local path, sha256)."""
    with tempfile.TemporaryDirectory(prefix="chaptarr-import-") as tmp:
        name = os.path.basename(path)
        if book_format(path) == "KEPUB":
            name = name[:-len(".kepub.epub")] + ".kepub"
        local = os.path.join(tmp, name)
        url = f"{FILES_URL}/{urllib.parse.quote(path[len(SOURCE_ROOT):])}"
        try:
            with request(url) as response, open(local, "wb") as out:
                shutil.copyfileobj(response, out, 1 << 20)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise SkipFile("file server returned 404") from e
            raise SourceDown(f"file server: {e}") from e
        except OSError as e:
            raise SourceDown(f"file server: {e}") from e
        if os.path.getsize(local) != size:
            raise SkipFile(f"got {os.path.getsize(local)} bytes, Chaptarr says {size}")
        yield local, sha256(local)


# --- Calibre ----------------------------------------------------------------

def calibre_query(sql, args=()):
    with contextlib.closing(sqlite3.connect(f"file:{CALIBRE_DB}?mode=ro", uri=True, timeout=30)) as db:
        return db.execute(sql, args).fetchall()


def calibre_files(where, args):
    """(calibre id, format, file path) of matching formats that exist on disk."""
    rows = calibre_query(
        "SELECT b.id, d.format, b.path, d.name FROM data d JOIN books b ON b.id = d.book "
        f"WHERE {where}", args)
    files = [(i, fmt, os.path.join(LIBRARY, path, f"{name}.{fmt.lower()}")) for i, fmt, path, name in rows]
    return [f for f in files if os.path.exists(f[2])]


def calibre_file(calibre_id, fmt):
    files = calibre_files("b.id = ? AND d.format = ?", (calibre_id, fmt))
    return files[0][2] if files else None


def find_identical(size, digest):
    for calibre_id, _, path in calibre_files("d.uncompressed_size = ?", (size,)):
        if sha256(path) == digest:
            return calibre_id
    return None


def calibredb(*args):
    # calibredb upgrades the library's schema on first use, so keep a copy from before.
    backup = os.path.join(STATE_DIR, "metadata-before-first-import.db")
    if not os.path.exists(backup):
        with contextlib.closing(sqlite3.connect(f"file:{CALIBRE_DB}?mode=ro", uri=True)) as src, \
                contextlib.closing(sqlite3.connect(backup + ".tmp")) as dst:
            src.backup(dst)
        os.replace(backup + ".tmp", backup)
        log(f"backed up the Calibre database to {backup}")
    env = {**os.environ, "HOME": STATE_DIR, "LANG": "C.UTF-8",
           "CALIBRE_CONFIG_DIRECTORY": os.path.join(STATE_DIR, "calibre-config"),
           "CALIBRE_OVERRIDE_DATABASE_PATH": CALIBRE_DB}
    env.pop("CHAPTARR_API_KEY", None)
    try:
        result = subprocess.run(["calibredb", "--with-library", LIBRARY, *args], env=env,
                                capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SkipFile(f"calibredb: {e}") from e
    output = result.stdout + result.stderr
    if result.returncode:
        raise SkipFile(f"calibredb {args[0]} failed: {output.strip()[-500:]}")
    return output


def keep_copy(calibre_id, path):
    folder = os.path.join(STATE_DIR, "replaced")
    os.makedirs(folder, exist_ok=True)
    name = f"{time.strftime('%Y%m%d-%H%M%S')}-{calibre_id}-{os.path.basename(path)}"
    shutil.copyfile(path, os.path.join(folder, name))


def prune_copies():
    folder = os.path.join(STATE_DIR, "replaced")
    for entry in os.scandir(folder) if os.path.isdir(folder) else ():
        if entry.stat().st_mtime < time.time() - KEEP_REPLACED_DAYS * 86400:
            os.remove(entry.path)


# --- Importing --------------------------------------------------------------

class Importer:
    def __init__(self):
        os.makedirs(STATE_DIR, exist_ok=True)
        self.db = sqlite3.connect(os.path.join(STATE_DIR, "state.db"), isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS files (
                path TEXT PRIMARY KEY,   -- in Chaptarr
                book INTEGER NOT NULL,   -- Chaptarr book ID
                size INTEGER NOT NULL,
                added TEXT NOT NULL,
                sha256 TEXT,
                calibre_id INTEGER,      -- NULL: not linked to a Calibre book
                status TEXT NOT NULL     -- linked, baseline, imported, skipped, replaced
            );
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
        """)

    def save(self, path, f, digest, calibre_id, status):
        self.db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?)",
                        (path, f["book"], f["size"], f["added"], digest, calibre_id, status))

    def run(self):
        baseline = not self.db.execute("SELECT 1 FROM meta WHERE key='baseline_done'").fetchone()
        current = list_ebooks()
        known = {r["path"]: r for r in self.db.execute("SELECT * FROM files")}
        for path, f in sorted(current.items()):
            row = known.get(path)
            if row and row["status"] != "replaced" and (row["size"], row["added"]) == (f["size"], f["added"]):
                if row["book"] != f["book"]:
                    self.db.execute("UPDATE files SET book=? WHERE path=?", (f["book"], path))
                continue
            try:
                self.baseline(path, f) if baseline else self.handle(path, f, current)
            except SkipFile as e:
                log(f"will retry {path}: {e}")
                if baseline:
                    self.save(path, f, None, None, "baseline")
        if baseline:
            self.db.execute("INSERT INTO meta VALUES ('baseline_done', datetime('now'))")
            counts = dict(self.db.execute("SELECT status, count(*) FROM files GROUP BY status").fetchall())
            log(f"baseline done: {counts.get('linked', 0)} linked to Calibre, "
                f"{counts.get('baseline', 0)} left alone")
        prune_copies()

    def baseline(self, path, f):
        calibre_id = None
        digest = None
        # Only download files that could be identical to one in Calibre.
        if calibre_files("d.uncompressed_size = ?", (f["size"],)):
            with downloaded(path, f["size"]) as (_, digest):
                calibre_id = find_identical(f["size"], digest)
        self.save(path, f, digest, calibre_id, "linked" if calibre_id else "baseline")
        if not calibre_id:
            log(f"baseline: not importing Chaptarr book {f['book']}: {path}")

    def handle(self, path, f, current):
        with downloaded(path, f["size"]) as (local, digest):
            same = self.db.execute(
                "SELECT * FROM files WHERE sha256=? AND status!='replaced' ORDER BY calibre_id IS NULL",
                (digest,)).fetchone()
            if same:  # renamed, or a second copy
                self.save(path, f, digest, same["calibre_id"], same["status"])
                return
            fmt = book_format(path)
            # Files of the same Chaptarr book that went into Calibre earlier.
            related = [r for r in self.db.execute(
                "SELECT * FROM files WHERE (book=? OR path=?) AND calibre_id IS NOT NULL "
                "AND status!='replaced'", (f["book"], path))]
            old = next((r for r in related if book_format(r["path"]) == fmt
                        and (r["path"] == path or r["path"] not in current)), None)
            if old:
                self.replace(path, f, local, digest, fmt, old)
            elif related and not any(book_format(r["path"]) == fmt for r in related):
                self.add_format(path, f, local, digest, fmt, related[0]["calibre_id"])
            else:
                self.add(path, f, local, digest)

    def add(self, path, f, local, digest):
        output = calibredb("add", "--automerge", "ignore", local)
        match = re.search(r"(?:Added|Merged) book ids: (\d+)", output)
        calibre_id = int(match[1]) if match else find_identical(f["size"], digest)
        self.save(path, f, digest, calibre_id, "imported" if calibre_id else "skipped")
        log(f"imported as Calibre book {calibre_id}: {path}" if calibre_id
            else f"skipped, Calibre already has this title and format: {path}")

    def add_format(self, path, f, local, digest, fmt, calibre_id):
        if not calibre_query("SELECT 1 FROM books WHERE id=?", (calibre_id,)):
            return self.skip(path, f, digest, f"Calibre book {calibre_id} was deleted")
        existing = calibre_file(calibre_id, fmt)
        if existing and sha256(existing) != digest:
            return self.skip(path, f, digest, f"Calibre book {calibre_id} already has its own {fmt}")
        if not existing:
            calibredb("add_format", "--dont-replace", str(calibre_id), local)
        self.save(path, f, digest, calibre_id, "imported")
        log(f"added {fmt} to Calibre book {calibre_id}: {path}")

    def replace(self, path, f, local, digest, fmt, old):
        calibre_id = old["calibre_id"]
        existing = calibre_file(calibre_id, fmt)
        if not existing:
            return self.skip(path, f, digest, f"Calibre book {calibre_id} no longer has {fmt}")
        now = sha256(existing)
        if now not in (old["sha256"], digest):
            return self.skip(path, f, digest, f"the {fmt} of Calibre book {calibre_id} was changed by hand")
        if now != digest:
            keep_copy(calibre_id, existing)
            calibredb("add_format", str(calibre_id), local)
        kepub = calibre_file(calibre_id, "KEPUB") if fmt == "EPUB" else None
        if kepub:  # made from the old EPUB; Calibre-Web makes a new one at the next Kobo sync
            keep_copy(calibre_id, kepub)
            calibredb("remove_format", str(calibre_id), "KEPUB")
        if old["path"] != path:
            self.db.execute("UPDATE files SET status='replaced' WHERE path=?", (old["path"],))
        self.save(path, f, digest, calibre_id, "imported")
        log(f"replaced {fmt} of Calibre book {calibre_id}: {path}")

    def skip(self, path, f, digest, reason):
        self.save(path, f, digest, None, "skipped")
        log(f"skipped, {reason}: {path}")

    def import_books(self, ids):
        if not self.db.execute("SELECT 1 FROM meta WHERE key='baseline_done'").fetchone():
            raise SystemExit("the baseline pass has not finished yet")
        for path, f in sorted(list_ebooks().items()):
            row = self.db.execute("SELECT status FROM files WHERE path=?", (path,)).fetchone()
            if f["book"] in ids and row and row["status"] == "baseline":
                try:
                    with downloaded(path, f["size"]) as (local, digest):
                        self.add(path, f, local, digest)
                except SkipFile as e:
                    log(f"failed {path}: {e}")


@contextlib.contextmanager
def lock():
    """Stops a manual run and the service from working at the same time."""
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(os.path.join(STATE_DIR, "lock"), "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--import-book", type=int, nargs="+", metavar="ID")
    args = parser.parse_args()
    if args.import_book:
        with lock():
            Importer().import_books(set(args.import_book))
        return
    last_error = None
    while True:
        try:
            with lock():
                Importer().run()
            if last_error:
                log("Chaptarr is available again")
            last_error = None
        except (SourceDown, sqlite3.Error, OSError) as e:
            if str(e) != last_error:  # don't repeat the same outage every pass
                log(f"pass stopped, will keep retrying: {e}")
            last_error = str(e)
        if args.once:
            return
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
