"""Tests for rb_safety.py on SYNTHETIC Rekordbox databases built in a temp dir (never
the user's library). Pipeline venv only (pyrekordbox + sqlcipher3). Run with either:
    python -m pytest tests/test_rb_safety.py
    python tests/test_rb_safety.py

Optional: STACKS_RB_TEMPLATE_DB=<path to a scratch COPY of a real master.db> also runs
test_template_native_recipe, which checks the RB-native USN recipe against rows
rekordbox itself wrote (read-only on that file; edits go to a further temp copy).
"""
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    import pyrekordbox  # noqa: F401
    import sqlcipher3  # noqa: F401
    HAVE_RB = True
except ImportError:
    HAVE_RB = False

if not HAVE_RB and "pytest" in sys.modules:
    import pytest
    pytest.skip("pyrekordbox/sqlcipher3 not installed (pipeline venv only)", allow_module_level=True)

if HAVE_RB:
    import rb_safety as rs
    from pyrekordbox.db6 import tables as T


class Skip(Exception):
    pass


def _skip(msg):
    if "pytest" in sys.modules:
        import pytest
        pytest.skip(msg)
    raise Skip(msg)


# ── synthetic library ────────────────────────────────────────────────────────
TECHNO = "3764656634"          # > 2^31: smart lists store it signed (-530310662)
HOUSE = "970504545"
FAV = "4057315391"             # Flag - Favorite (user-owned)
ACID = "2971372969"            # Comp - Acid Line (STACKS-owned)
TS = "2026-06-11 14:13:50.300 +00:00"
LUC = 500


def _smart_xml(pid, tag_value):
    return (f'<NODE Id="{pid}" LogicalOperator="1" AutomaticUpdate="0"><CONDITION PropertyName="myTag" '
            f'Operator="8" ValueUnit="" ValueLeft="{tag_value}" ValueRight=""/></NODE>')


def _populate(master: Path):
    con = rs._connect_raw(master, readonly=False)
    ins = lambda table, **kw: con.execute(                              # noqa: E731
        f'INSERT INTO {table} ({",".join(kw)}) VALUES ({",".join("?" * len(kw))})', tuple(kw.values()))
    usn = iter(range(100, 200))
    for gid, name, seq in (("1", "Genre", 1), ("4", "Extras", 4)):
        ins("djmdMyTag", ID=gid, Seq=seq, Name=name, Attribute=1, ParentID="root", UUID=gid,
            rb_local_usn=next(usn), created_at=TS, updated_at=TS)
    for tid, name, parent, seq in ((TECHNO, "Techno", "1", 1), (HOUSE, "House", "1", 2),
                                   (FAV, "Flag - Favorite", "4", 1), (ACID, "Comp - Acid Line", "4", 2)):
        ins("djmdMyTag", ID=tid, Seq=seq, Name=name, Attribute=0, ParentID=parent, UUID=str(uuid.uuid4()),
            rb_data_status=0, rb_local_data_status=0, rb_local_deleted=0, rb_local_synced=0,
            rb_local_usn=next(usn), created_at=TS, updated_at=TS)
    for cid in ("101", "102", "103"):
        ins("djmdContent", ID=cid, FolderPath=f"E:/Music/{cid}.mp3", Title=f"Track {cid}",
            rb_local_usn=next(usn), created_at=TS, updated_at=TS)
    for cid, tid in (("101", TECHNO), ("102", TECHNO), ("101", FAV), ("102", ACID), ("103", HOUSE)):
        ins("djmdSongMyTag", ID=str(uuid.uuid4()), MyTagID=tid, ContentID=cid, rb_local_deleted=0,
            rb_local_usn=next(usn), created_at=TS, updated_at=TS)
    ins("djmdPlaylist", ID="5001", Seq=1, Name="Techno", Attribute=4, ParentID="root",
        SmartList=_smart_xml("5001", rs.signed_int32(TECHNO)), rb_local_usn=next(usn),
        created_at=TS, updated_at=TS)
    ins("djmdPlaylist", ID="5002", Seq=2, Name="Favorite", Attribute=4, ParentID="root",
        SmartList=_smart_xml("5002", rs.signed_int32(FAV)), rb_local_usn=next(usn),
        created_at=TS, updated_at=TS)
    ins("agentRegistry", registry_id="LangPath",
        str_1="C:\\Program Files\\Pioneer\\rekordbox 6.8.0\\locale\\english.lang", created_at=TS, updated_at=TS)
    con.commit()
    con.close()
    (master.parent / "masterPlaylists6.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n\n<MASTER_PLAYLIST Version="3.0.0" AutomaticSync="0">\n'
        '  <PRODUCT Name="rekordbox" Version="6.8.6" Company="Pioneer DJ"/>\n  <PLAYLISTS>\n'
        '    <NODE Id="1389" ParentId="0" Attribute="4" Timestamp="1781187230300" Lib_Type="0" CheckType="0"/>\n'
        '    <NODE Id="138A" ParentId="0" Attribute="4" Timestamp="1781187230300" Lib_Type="0" CheckType="0"/>\n'
        '  </PLAYLISTS>\n</MASTER_PLAYLIST>\n', encoding="utf-8")
    (master.parent / "automixPlaylist6.xml").write_text("<AUTOMIX/>\n", encoding="utf-8")


class Env:
    """Temp tree: <tmp>/Pioneer/rekordbox/master.db (+XMLs), <tmp>/Pioneer/rekordboxAgent/
    storage/options.json, <tmp>/lib/{db,backups}. Patches the process probe + staging dir."""

    def __init__(self, encrypted=True, app_ver="6.8.6", db_version="6000", retention=20, options=True):
        self.encrypted, self.app_ver, self.db_version = encrypted, app_ver, db_version
        self.retention, self.options = retention, options
        self.procs = {"explorer.exe", "system"}

    def __enter__(self):
        if not HAVE_RB:
            raise Skip("pyrekordbox not installed")
        self.tmp = Path(tempfile.mkdtemp(prefix="stacks-rbsafety-test-"))
        self._saved = (rs.ENCRYPTED, rs.STAGE_ROOT, rs._list_windows_processes)
        rs.ENCRYPTED = self.encrypted
        rs.STAGE_ROOT = str(self.tmp / "stage")
        (self.tmp / "stage").mkdir()
        rs._list_windows_processes = lambda: (set(self.procs) if self.procs is not None else None)
        rbdir = self.tmp / "Pioneer" / "rekordbox"
        rbdir.mkdir(parents=True)
        self.master = rbdir / "master.db"
        rs.create_synthetic_db(self.master, db_version=self.db_version, local_update_count=LUC)
        _populate(self.master)
        if self.options:
            opt = self.tmp / "Pioneer" / "rekordboxAgent" / "storage" / "options.json"
            opt.parent.mkdir(parents=True)
            opt.write_text(json.dumps({"options": [["db-path", str(self.master)], ["app_ver", self.app_ver]]}))
        lib = self.tmp / "lib"
        (lib / "db").mkdir(parents=True)
        self.ledger = lib / "db" / "sync_ledger.json"
        self.ledger.write_text(json.dumps({"tracks": {"a": {"spot": ["Techno"]}}}))
        self.music_db = lib / "db" / "music.db"
        c = sqlite3.connect(self.music_db)
        c.execute("CREATE TABLE tracks (path TEXT PRIMARY KEY, title TEXT)")
        c.execute("INSERT INTO tracks VALUES ('/mnt/e/a.mp3', 'A')")
        c.commit()
        c.close()
        self.cfg = SimpleNamespace(
            paths=SimpleNamespace(backups=lib / "backups", db=lib / "db", ledger=self.ledger,
                                  music_db=self.music_db),
            backup=SimpleNamespace(retention=self.retention),
            rekordbox=SimpleNamespace(master_db=str(self.master), enabled=True),
            rb_master_posix=lambda: self.master)
        return self

    def __exit__(self, *exc):
        rs.ENCRYPTED, rs.STAGE_ROOT, rs._list_windows_processes = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)
        return False

    # helpers
    def sha(self, name="master.db"):
        return rs._sha256(self.master.parent / name)

    def q(self, sql, *a):
        con = rs._connect_raw(self.master, readonly=True)
        try:
            return con.execute(sql, a).fetchall()
        finally:
            con.close()

    def no_leftovers(self):
        left = [p.name for p in self.master.parent.iterdir() if p.name.endswith((".stacks-new", ".stacks-restore"))]
        stage = [p.name for p in (self.tmp / "stage").iterdir()
                 if p.name.startswith(("stacks-rb-stage-", "stacks-rb-ro-"))]
        return not left and not stage, left + stage


def _raises(code, fn, *a, **kw):
    try:
        fn(*a, **kw)
    except rs.RbSafetyError as e:
        assert e.code == code, f"expected {code}, got {e.code}: {e.message}"
        return e
    raise AssertionError(f"expected RbSafetyError {code}, nothing raised")


def _tag(db, tid):
    return db.query(T.DjmdMyTag).filter(T.DjmdMyTag.ID == tid).one()


def _new_tag(tid, name, parent, seq, when=None):
    when = when or datetime.now().replace(microsecond=123000)
    return T.DjmdMyTag(ID=tid, Seq=seq, Name=name, Attribute=0, ParentID=parent, UUID=str(uuid.uuid4()),
                       rb_data_status=0, rb_local_data_status=0, rb_local_deleted=0, rb_local_synced=0,
                       usn=None, created_at=when, updated_at=when)


# ══════════════════════════════════════════════════════════════════════════════
def test_signed_unsigned():
    if not HAVE_RB:
        raise Skip("pyrekordbox not installed")
    assert rs.signed_int32(TECHNO) == "-530310662"
    assert rs.unsigned("-530310662") == TECHNO
    assert rs.signed_int32("-530310662") == "-530310662"          # idempotent
    assert rs.signed_int32(HOUSE) == HOUSE and rs.unsigned(HOUSE) == HOUSE
    assert rs.smart_list_tag_refs(_smart_xml("1", "-530310662")) == [TECHNO]


def test_status_writable_and_version_sources():
    with Env() as env:
        st = rs.rb_status(env.cfg)
        assert st["writable"] and st["reason"] is None, st
        assert st["running"] is False and st["wal_present"] is False
        assert st["rb_version"] == "6.8.6"                  # options.json wins over LangPath
        assert st["db_version"] == "6000"
        assert st["cloud_signed_in"] is False
        assert rs.check_writable(env.cfg)["writable"]
    with Env(options=False) as env:
        assert rs.rb_status(env.cfg)["rb_version"] == "6.8.0"   # agentRegistry LangPath fallback


def test_status_refusals():
    with Env() as env:
        env.procs = {"rekordbox.exe", "explorer.exe"}
        _raises("rb_running", rs.check_writable, env.cfg)
        env.procs = None                                     # probe failed -> never writable
        st = rs.rb_status(env.cfg)
        assert st["running"] is None and not st["writable"] and st["reason"] == "check_failed"
        _raises("check_failed", rs.check_writable, env.cfg)
        env.procs = {"explorer.exe", "rekordboxagent.exe"}
        st = rs.rb_status(env.cfg)
        assert st["writable"] and st["agent_running"] and "agent_running" in st["warnings"]
        wal = Path(str(env.master) + "-wal")
        wal.write_bytes(b"")
        _raises("wal_present", rs.check_writable, env.cfg)
        wal.unlink()
        env.cfg.rb_master_posix = lambda: env.tmp / "nope" / "master.db"
        _raises("missing_db", rs.check_writable, env.cfg)


def test_version_gate():
    with Env(app_ver="7.0.9") as env:
        st = rs.check_writable(env.cfg)
        assert "rb7_untested" in st["warnings"]
    with Env(app_ver="5.8.6") as env:
        _raises("version_unsupported", rs.check_writable, env.cfg)
    with Env(app_ver="8.0.0") as env:
        _raises("version_unsupported", rs.check_writable, env.cfg)
    with Env(db_version="5000") as env:
        _raises("version_unsupported", rs.check_writable, env.cfg)


def test_cloud_sign_in_hint():
    with Env() as env:
        con = rs._connect_raw(env.master, readonly=False)
        con.execute("INSERT INTO agentRegistry (registry_id, str_1, created_at, updated_at) VALUES (?,?,?,?)",
                    ("agentCredentials", "not-a-real-token", TS, TS))
        con.commit()
        con.close()
        assert rs.rb_status(env.cfg)["cloud_signed_in"] is True


def test_snapshot_verify_contents():
    with Env() as env:
        m = rs.snapshot(env.cfg, "Manual test!")
        d = env.cfg.paths.backups / "rb_snapshots" / m["id"]
        assert m["id"].endswith("_manual-test") and d.is_dir()
        for name in ("master.db", "masterPlaylists6.xml", "automixPlaylist6.xml", "sync_ledger.json",
                     "music.db", "spotify_ops.jsonl", "manifest.json"):
            assert (d / name).is_file(), name
        assert m["files"]["master.db"]["sha256"] == env.sha()
        assert m["integrity"] == "ok" and m["cipher_integrity"] == "ok"
        assert m["local_update_count"] == LUC and m["mytag_count"] == 6 and m["songmytag_count"] == 5
        assert m["db_version"] == "6000" and m["rb_version"] == "6.8.6" and m["pinned"] is False
        ok, problems = rs.verify_snapshot(d)
        assert ok, problems
        # music.db copy is a real, readable SQLite DB
        c = sqlite3.connect(d / "music.db")
        assert c.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 1
        c.close()
        # tampering is detected
        with open(d / "master.db", "ab") as f:
            f.write(b"x")
        ok, problems = rs.verify_snapshot(d)
        assert not ok and any("master.db" in p for p in problems), problems
        # spotify ops are appendable and not checksummed
        rs.append_spotify_ops(env.cfg, m["id"], [{"op": "add", "playlist": "p", "track": "t"}])
        assert (d / "spotify_ops.jsonl").read_text().count("\n") == 1


def test_snapshot_refusals():
    with Env() as env:
        env.procs = {"rekordbox.exe"}
        _raises("rb_running", rs.snapshot, env.cfg, "x")
        env.procs = {"explorer.exe"}
        Path(str(env.master) + "-wal").write_bytes(b"\0" * 32)
        _raises("wal_present", rs.snapshot, env.cfg, "x")
        assert rs.list_snapshots(env.cfg) == []


def test_retention_and_pin():
    with Env(retention=2) as env:
        base = rs.pin_baseline(env.cfg)
        assert base["pinned"] and base["reason"] == "baseline"
        assert rs.pin_baseline(env.cfg)["id"] == base["id"]      # only once
        ids = [rs.snapshot(env.cfg, f"run{i}")["id"] for i in range(4)]
        snaps = rs.list_snapshots(env.cfg)
        got = [s["id"] for s in snaps]
        assert base["id"] in got, got
        unpinned = [s["id"] for s in snaps if not s["pinned"]]
        assert unpinned == [ids[3], ids[2]], (unpinned, ids)     # newest first, oldest pruned
        # same-second snapshots get distinct ids
        assert len(set(ids)) == 4
        rs.unpin_snapshot(env.cfg, base["id"])
        rs.snapshot(env.cfg, "run9")
        assert base["id"] not in [s["id"] for s in rs.list_snapshots(env.cfg)]


def test_staged_write_success_rb_native_usn():
    with Env() as env:
        sha0 = env.sha()
        new_ids = ["17138785", "4105781601", "1874243353"]
        with rs.staged_write(env.cfg, "tag apply", new_tag_ids=new_ids) as db:
            assert isinstance(db.stacks, rs.StagedWrite) and db.stacks.usn_before == LUC
            for i, tid in enumerate(new_ids):
                db.add(_new_tag(tid, f"New {i}", "4", 3 + i))
            _tag(db, HOUSE).Name = "Deep House"                       # query autoflushes the inserts
            for cid in ("101", "103"):
                db.add(T.DjmdSongMyTag(ID=str(uuid.uuid4()), MyTagID=new_ids[0], ContentID=cid,
                                       rb_local_deleted=0))
        rep = db.stacks.report
        assert rep["written"] and rep["files"] == ["master.db"], rep
        assert rep["usn_before"] == LUC and rep["usn_after"] == LUC + 6 and rep["rows_changed"] == 6
        assert env.sha() != sha0
        assert env.q("SELECT int_1 FROM agentRegistry WHERE registry_id='localUpdateCount'")[0][0] == LUC + 6
        rows = env.q("SELECT ID, rb_local_usn, usn, created_at, updated_at FROM djmdMyTag WHERE ID IN (?,?,?)",
                     *new_ids)
        by = {r[0]: r for r in rows}
        # one increment per row, in creation order, row usn = new counter value
        assert [by[t][1] for t in new_ids] == [LUC + 1, LUC + 2, LUC + 3], rows
        for r in rows:
            assert r[2] is None and r[3] == r[4], r                  # usn NULL, created == updated
            assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3} \+00:00", r[3]), r[3]
        assert env.q("SELECT rb_local_usn FROM djmdMyTag WHERE ID=?", HOUSE)[0][0] == LUC + 4
        assert env.q("SELECT updated_at FROM djmdMyTag WHERE ID=?", HOUSE)[0][0] != TS    # rename bumps it
        usns = sorted(r[0] for r in env.q("SELECT rb_local_usn FROM djmdSongMyTag WHERE MyTagID=?", new_ids[0]))
        assert usns == [LUC + 5, LUC + 6], usns
        assert env.sha("masterPlaylists6.xml") == rs._sha256(
            env.cfg.paths.backups / "rb_snapshots" / rep["snapshot_id"] / "masterPlaylists6.xml")
        assert not Path(str(env.master) + "-wal").exists()
        ok, left = env.no_leftovers()
        assert ok, left
        assert rs._integrity(env.master) == ("ok", "ok")


def test_staged_write_no_changes_writes_nothing():
    with Env() as env:
        sha0 = env.sha()
        with rs.staged_write(env.cfg, "noop") as db:
            _tag(db, HOUSE).Name = "House"                           # same value: not a change
        assert db.stacks.report["written"] is False and env.sha() == sha0
        with rs.staged_write(env.cfg, "aborted") as db:
            _tag(db, HOUSE).Name = "Changed"
            db.stacks.abort()
        assert db.stacks.report["reason"] == "aborted" and env.sha() == sha0


def test_staged_write_rollback_on_exception():
    with Env() as env:
        sha0, xml0 = env.sha(), env.sha("masterPlaylists6.xml")
        try:
            with rs.staged_write(env.cfg, "boom") as db:
                _tag(db, HOUSE).Name = "Broken"
                db.add(_new_tag("12345678", "X", "1", 3))
                db.session.flush()
                raise RuntimeError("caller failed")
        except RuntimeError as e:
            assert "caller failed" in str(e)
        else:
            raise AssertionError("exception swallowed")
        assert env.sha() == sha0 and env.sha("masterPlaylists6.xml") == xml0
        assert env.q("SELECT Name FROM djmdMyTag WHERE ID=?", HOUSE)[0][0] == "House"
        ok, left = env.no_leftovers()
        assert ok, left
        assert len(rs.list_snapshots(env.cfg)) == 1                  # the pre-write snapshot stays


def test_invariant_removed_assignments():
    with Env() as env:
        sha0 = env.sha()

        def drop(db, tag):
            for row in db.query(T.DjmdSongMyTag).filter(T.DjmdSongMyTag.MyTagID == tag).all():
                db.delete(row)
        e = _raises("invariant_failed", _run, env, lambda db: drop(db, FAV), allowed_remove_tag_ids=[ACID])
        assert "outside the allowed set" in e.message, e.message
        assert env.sha() == sha0
        # allowed (STACKS-owned) removal goes through; deletes still bump the counter once each
        with rs.staged_write(env.cfg, "ok", allowed_remove_tag_ids=[ACID]) as db:
            drop(db, ACID)
        assert db.stacks.report["assignments_removed"] == 1 and db.stacks.report["usn_after"] == LUC + 1
        assert env.q("SELECT COUNT(*) FROM djmdSongMyTag WHERE MyTagID=?", ACID)[0][0] == 0
        assert env.q("SELECT COUNT(*) FROM djmdSongMyTag WHERE MyTagID=?", FAV)[0][0] == 1


def test_invariant_mytag_ids():
    with Env() as env:
        sha0 = env.sha()
        e = _raises("invariant_failed", _run, env, lambda db: db.delete(_tag(db, HOUSE)),
                    allowed_remove_tag_ids=[HOUSE])
        assert "disappear" in e.message
        e = _raises("invariant_failed", _run, env, lambda db: db.add(_new_tag("22222222", "Surprise", "1", 3)))
        assert "unplanned" in e.message
        assert env.sha() == sha0

        def planned(db):
            db.stacks.allow_new_tags(["22222222"])               # declared after the yield
            db.add(_new_tag("22222222", "Planned", "1", 3))
        _run(env, planned)
        assert env.q("SELECT Name FROM djmdMyTag WHERE ID='22222222'")[0][0] == "Planned"


def test_invariant_smart_playlists_resolve():
    with Env() as env:
        sha0 = env.sha()

        def break_list(db):
            pl = db.query(T.DjmdPlaylist).filter(T.DjmdPlaylist.ID == "5001").one()
            pl.SmartList = _smart_xml("5001", "-12345")
        e = _raises("invariant_failed", _run, env, break_list)
        assert "smart playlist" in e.message and "Techno" in e.message, e.message
        assert env.sha() == sha0

        def retarget(db):                                   # unsigned form of a real tag is fine
            pl = db.query(T.DjmdPlaylist).filter(T.DjmdPlaylist.ID == "5001").one()
            pl.SmartList = _smart_xml("5001", HOUSE)
        _run(env, retarget)
        # the XML node of the changed playlist got its timestamp synced, nothing else
        xml = (env.master.parent / "masterPlaylists6.xml").read_text()
        assert 'Id="138A" ParentId="0" Attribute="4" Timestamp="1781187230300"' in xml
        assert not re.search(r'Id="1389"[^>]*Timestamp="1781187230300"', xml), xml


def test_create_smart_playlist_updates_xml_and_usn():
    """pyrekordbox's create_smart_playlist inside staged_write: one USN bump for the new
    row, its XML node lands in the staged masterPlaylists6.xml, both files swapped in."""
    from pyrekordbox.db6.smartlist import SmartList
    with Env() as env:
        xml0 = env.sha("masterPlaylists6.xml")

        def make(db):
            sl = SmartList(logical_operator=1)
            sl.add_condition("myTag", 8, rs.signed_int32(ACID))
            pl = db.create_smart_playlist("Acid Line", sl)
            db.stacks.created_id = pl.ID
        with rs.staged_write(env.cfg, "smart") as db:
            make(db)
        rep = db.stacks.report
        assert rep["files"] == ["masterPlaylists6.xml", "master.db"], rep
        assert rep["usn_after"] == LUC + 1, rep
        pid = db.stacks.created_id
        row = env.q("SELECT Name, rb_local_usn, SmartList FROM djmdPlaylist WHERE ID=?", pid)[0]
        assert row[0] == "Acid Line" and row[1] == LUC + 1
        assert rs.smart_list_tag_refs(row[2]) == [ACID]
        assert env.sha("masterPlaylists6.xml") != xml0
        assert f'Id="{int(pid):X}"' in (env.master.parent / "masterPlaylists6.xml").read_text()


def test_db_commit_blocked_session_commit_ok():
    with Env() as env:
        def bad(db):
            _tag(db, HOUSE).Name = "Deep House"
            db.commit()
        try:
            _run(env, bad)
        except RuntimeError as e:
            assert "staged_write" in str(e)
        else:
            raise AssertionError("db.commit() not blocked")

        def two_steps(db):                                   # intermediate commits stay staged
            _tag(db, HOUSE).Name = "Deep House"
            db.session.commit()
            _tag(db, TECHNO).Name = "Techno (Peak)"
        rep = _run(env, two_steps)
        assert rep["usn_after"] == LUC + 2, rep
        assert env.q("SELECT int_1 FROM agentRegistry WHERE registry_id='localUpdateCount'")[0][0] == LUC + 2


def test_snapshot_ids_are_validated():
    with Env() as env:
        for bad in ("../db", "..", "", "a/b", ".hidden"):
            _raises("snapshot_missing", rs.restore, env.cfg, bad, confirm=bad)
            _raises("snapshot_missing", rs.pin_snapshot, env.cfg, bad)


def test_extra_invariant():
    with Env() as env:
        sha0 = env.sha()

        def no_renames(con):
            n = con.execute("SELECT COUNT(*) FROM djmdMyTag WHERE Name='Deep House'").fetchone()[0]
            return "rename not allowed" if n else None
        e = _raises("invariant_failed", _run, env, lambda db: setattr(_tag(db, HOUSE), "Name", "Deep House"),
                    invariants=[no_renames])
        assert "no_renames: rename not allowed" in e.message
        assert env.sha() == sha0


def test_rb_started_during_write_aborts_swap():
    with Env() as env:
        sha0 = env.sha()

        def start_rb(db):
            _tag(db, HOUSE).Name = "Deep House"
            env.procs = {"rekordbox.exe"}
        _raises("rb_running", _run, env, start_rb)
        assert env.sha() == sha0
        ok, left = env.no_leftovers()
        assert ok, left


def test_live_changed_during_write_aborts():
    with Env() as env:
        sha0 = env.sha()

        def touch(db):
            _tag(db, HOUSE).Name = "Deep House"
            with open(env.master.parent / "masterPlaylists6.xml", "a") as f:
                f.write("\n")
        _raises("live_changed", _run, env, touch)
        assert env.sha() == sha0


def test_refused_before_staging():
    with Env() as env:
        env.procs = {"rekordbox.exe"}
        _raises("rb_running", _run, env, lambda db: None)
        assert rs.list_snapshots(env.cfg) == []                  # not even a snapshot


def test_restore_refusals_and_success():
    with Env() as env:
        base = rs.pin_baseline(env.cfg)
        sha0 = env.sha()
        _run(env, lambda db: setattr(_tag(db, HOUSE), "Name", "Deep House"))
        sha1 = env.sha()
        assert sha1 != sha0
        env.ledger.write_text(json.dumps({"tracks": {}}))
        c = sqlite3.connect(env.music_db)
        c.execute("DELETE FROM tracks")
        c.commit()
        c.close()

        _raises("confirm_mismatch", rs.restore, env.cfg, base["id"], confirm="yes")
        _raises("snapshot_missing", rs.restore, env.cfg, "nope", confirm="nope")
        env.procs = {"rekordbox.exe"}
        _raises("rb_running", rs.restore, env.cfg, base["id"], confirm=base["id"])
        env.procs = None
        _raises("check_failed", rs.restore, env.cfg, base["id"], confirm=base["id"])
        env.procs = {"explorer.exe"}
        wal = Path(str(env.master) + "-wal")
        wal.write_bytes(b"\0")
        _raises("wal_present", rs.restore, env.cfg, base["id"], confirm=base["id"])
        wal.unlink()
        assert env.sha() == sha1 and rs.resync_hold(env.cfg) is None

        rep = rs.restore(env.cfg, base["id"], confirm=base["id"])
        assert env.sha() == sha0, rep
        assert rep["files"][-1] == "master.db" and not rep["warnings"], rep
        assert rep["ledger_restored"] and rep["music_db_restored"]
        assert json.loads(env.ledger.read_text())["tracks"]["a"]["spot"] == ["Techno"]
        c = sqlite3.connect(env.music_db)
        assert c.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 1
        c.close()
        pre = [s for s in rs.list_snapshots(env.cfg) if s["id"] == rep["pre_restore_snapshot"]][0]
        assert pre["pinned"] and pre["reason"] == "pre-restore" and pre["files"]["master.db"]["sha256"] == sha1
        hold = rs.resync_hold(env.cfg)
        assert hold and hold["snapshot_id"] == base["id"]
        assert rs.clear_resync_hold(env.cfg) and rs.resync_hold(env.cfg) is None
        ok, left = env.no_leftovers()
        assert ok, left


def test_restore_refuses_damaged_snapshot():
    with Env() as env:
        m = rs.snapshot(env.cfg, "x")
        p = env.cfg.paths.backups / "rb_snapshots" / m["id"] / "master.db"
        data = bytearray(p.read_bytes())
        data[5000] ^= 0xFF
        p.write_bytes(bytes(data))
        _raises("snapshot_invalid", rs.restore, env.cfg, m["id"], confirm=m["id"])


def test_open_readonly_is_a_copy():
    with Env() as env:
        sha0 = env.sha()
        with rs.open_readonly(env.master) as db:
            names = sorted(t.Name for t in db.query(T.DjmdMyTag).filter(T.DjmdMyTag.Attribute == 0))
            assert names == ["Comp - Acid Line", "Flag - Favorite", "House", "Techno"]
            _tag(db, HOUSE).Name = "scribble"
            db.session.commit()                    # lands in the temp copy only
        assert env.sha() == sha0
        assert not [p for p in (env.tmp / "stage").iterdir() if p.name.startswith("stacks-rb-ro-")]


def test_plaintext_mode():
    with Env(encrypted=False) as env:
        assert env.master.read_bytes()[:16] == b"SQLite format 3\x00"
        _run(env, lambda db: setattr(_tag(db, HOUSE), "Name", "Deep House"))
        assert env.q("SELECT Name FROM djmdMyTag WHERE ID=?", HOUSE)[0][0] == "Deep House"
        m = rs.list_snapshots(env.cfg)[0]
        assert m["cipher_integrity"] is None and rs.verify_snapshot(
            env.cfg.paths.backups / "rb_snapshots" / m["id"])[0]
    with Env() as env:                             # and the default really is encrypted
        assert env.master.read_bytes()[:16] != b"SQLite format 3\x00"


def test_real_config_object():
    """rb_safety's cfg lookups work on config.Config, not only on the test fake."""
    with Env() as env:
        import copy
        import config
        data = copy.deepcopy(config.DEFAULTS)
        data["paths"]["library_root"] = str(env.tmp / "lib")
        data["rekordbox"]["master_db"] = str(env.master)
        cfg = config.Config(data, {})
        assert rs._master_db(cfg) == env.master
        assert rs._snap_root(cfg) == env.tmp / "lib" / "backups" / "rb_snapshots"
        assert rs.rb_status(cfg)["writable"]
        assert rs._retention(cfg) == int(data["backup"]["retention"])


def test_template_native_recipe():
    """Against a scratch COPY of a real RB library (env STACKS_RB_TEMPLATE_DB): rows RB
    itself created share one counter bump each, contiguous, in creation order; then a
    STACKS clone of N rows into a further copy follows the same recipe."""
    src = os.environ.get("STACKS_RB_TEMPLATE_DB")
    if not HAVE_RB or not src or not Path(src).is_file():
        _skip("set STACKS_RB_TEMPLATE_DB to a scratch copy of a master.db")
    with Env() as env:
        shutil.copyfile(src, env.master)                     # replace the synthetic DB
        native = env.q("SELECT ID, ParentID, Seq, rb_local_usn, usn, UUID, created_at, updated_at FROM djmdMyTag "
                       "WHERE Attribute=0 ORDER BY rb_local_usn DESC LIMIT 95")
        luc0 = env.q("SELECT int_1 FROM agentRegistry WHERE registry_id='localUpdateCount'")[0][0]
        usns = sorted(r[3] for r in native)
        assert usns[-1] == luc0 and usns == list(range(usns[0], usns[0] + len(usns))), usns[:3]
        for r in native:
            assert r[4] is None and r[6] == r[7] and re.fullmatch(r"\d+", r[0]) and r[5] == r[5].lower()
        group = native[0][1]
        seq = env.q("SELECT MAX(Seq) FROM djmdMyTag WHERE ParentID=?", group)[0][0]
        ids = [str(1000000000 + i) for i in range(3)]
        with rs.staged_write(env.cfg, "clone", new_tag_ids=ids, snapshot_ledger=False,
                             snapshot_music_db=False) as db:
            for i, tid in enumerate(ids):
                db.add(_new_tag(tid, f"STACKS test {i}", group, seq + 1 + i))
        got = env.q("SELECT ID, rb_local_usn, usn, created_at, updated_at FROM djmdMyTag WHERE ID IN (?,?,?) "
                    "ORDER BY rb_local_usn", *ids)
        assert [r[1] for r in got] == [luc0 + 1, luc0 + 2, luc0 + 3], got
        assert all(r[2] is None and r[3] == r[4] for r in got)
        fmt = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3} \+00:00"
        assert re.fullmatch(fmt, native[0][6]) and all(re.fullmatch(fmt, r[3]) for r in got)
        assert env.q("SELECT int_1 FROM agentRegistry WHERE registry_id='localUpdateCount'")[0][0] == luc0 + 3


def _run(env, body, **kw):
    with rs.staged_write(env.cfg, "test", **kw) as db:
        body(db)
    return db.stacks.report


if __name__ == "__main__":
    if not HAVE_RB:
        print("skipped: pyrekordbox/sqlcipher3 not installed (run with the pipeline venv)")
        sys.exit(0)
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  ok    {name}")
            except Skip as e:
                print(f"  skip  {name}  ({e})")
            except Exception as e:
                failed += 1
                import traceback
                traceback.print_exc()
                print(f"  FAIL  {name}  {type(e).__name__}: {e}")
    print("\nFAILED" if failed else "\nall passed")
    sys.exit(1 if failed else 0)
