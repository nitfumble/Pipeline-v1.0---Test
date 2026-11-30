"""db_relink_track: re-pointing music.db rows when a track's file changes path.
Run:  python tests/test_db_relink.py   (or pytest)
"""
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dj_paths import db_relink_track   # noqa: E402


def _db(tmp: Path):
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE tracks (path TEXT PRIMARY KEY, filename TEXT, extension TEXT, size REAL);
        CREATE TABLE track_metadata (track_path TEXT PRIMARY KEY, embeddings BLOB,
                                     FOREIGN KEY(track_path) REFERENCES tracks(path));
    """)
    con.execute("PRAGMA foreign_keys = ON")
    return con


def _add(con, path, blob=b"emb"):
    con.execute("INSERT INTO tracks VALUES (?,?,?,?)", (path, Path(path).name, Path(path).suffix, 1.0))
    con.execute("INSERT INTO track_metadata VALUES (?,?)", (path, blob))


def test_mp3_row_moves_to_flac_and_keeps_embedding():
    with tempfile.TemporaryDirectory() as d:
        new = Path(d) / "A - B.flac"
        new.write_bytes(b"x" * 2 * 1024 * 1024)
        old = str(Path(d) / "A - B.mp3")
        con = _db(Path(d)); _add(con, old, b"EMB")
        assert db_relink_track(con, old, new) == "moved"
        row = con.execute("SELECT path, filename, extension, size FROM tracks").fetchone()
        assert row[0].endswith("A - B.flac") and row[1] == "A - B.flac" and row[2] == ".flac"
        assert abs(row[3] - 2.0) < 0.01                       # size re-read, in MB
        assert con.execute("SELECT embeddings FROM track_metadata").fetchone()[0] == b"EMB"
        assert con.execute("SELECT COUNT(*) FROM tracks WHERE path=?", (old,)).fetchone()[0] == 0


def test_stale_duplicate_row_is_dropped_not_duplicated():
    with tempfile.TemporaryDirectory() as d:
        old, new = str(Path(d) / "x.mp3"), str(Path(d) / "x.flac")
        Path(new).write_bytes(b"y")
        con = _db(Path(d)); _add(con, old, b"OLD"); _add(con, new, b"NEW")
        assert db_relink_track(con, old, new) == "merged"
        assert con.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 1
        assert con.execute("SELECT embeddings FROM track_metadata").fetchone()[0] == b"NEW"


def test_absent_and_same_are_noops():
    with tempfile.TemporaryDirectory() as d:
        con = _db(Path(d))
        assert db_relink_track(con, str(Path(d) / "nope.mp3"), str(Path(d) / "nope.flac")) == "absent"
        p = str(Path(d) / "k.mp3"); _add(con, p)
        assert db_relink_track(con, p, p) == "same"


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn(); print(f"  ok    {name}")
            except Exception as e:
                failed += 1; print(f"  FAIL  {name}  {type(e).__name__}: {e}")
    print("\nFAILED" if failed else "\nall passed")
    sys.exit(1 if failed else 0)
