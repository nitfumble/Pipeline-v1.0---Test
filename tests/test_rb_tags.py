"""Tests for rb_tags.py / rb_tool.py on SYNTHETIC Rekordbox databases built in a temp dir
(never the user's library). Pipeline venv only (pyrekordbox + sqlcipher3). Run with:
    python -m pytest tests/test_rb_tags.py
    python tests/test_rb_tags.py

Optional, read-only against scratch COPIES (each is copied again before opening):
    STACKS_RB_TEMPLATE_DB=<copy of a master.db where rekordbox created tags itself>
        test_clone_matches_template_native_rows: a STACKS clone vs rekordbox's own rows
    STACKS_RB_LIVEDB_COPY=<copy of a live master.db with smart playlists>
        test_smart_xml_matches_user_lists: generated XML == the user's own lists
"""
import copy
import io
import json
import os
import random
import re
import shutil
import sqlite3
import sys
import tempfile
import uuid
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

import config  # noqa: E402

if HAVE_RB:
    import rb_safety as rs
    import rb_tags
    import rb_tool
    import tag_links


class Skip(Exception):
    pass


def _skip(msg):
    if "pytest" in sys.modules:
        import pytest
        pytest.skip(msg)
    raise Skip(msg)


TS = "2026-06-11 14:13:50.300 +00:00"
LUC = 5000
TS_RE = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3} \+00:00")
UUID4_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
GROUP_NAMES = {"genre": "Genre", "set_position": "Set Position", "vibe": "Vibe", "extras": "Extras"}


# ══════════════════════════════════════════════════════════════════════════════
# synthetic library
# ══════════════════════════════════════════════════════════════════════════════
class Lib:
    """Raw-SQL builder for a synthetic RB library (rows look like the user's)."""

    def __init__(self, master: Path):
        self.master = master
        self.con = rs._connect_raw(master, readonly=False)
        self.usn = iter(range(100, LUC))
        self.rng = random.Random(7)
        self.ids = set()
        self.seq = {}

    def ins(self, table, **kw):
        self.con.execute(f'INSERT INTO {table} ({",".join(kw)}) VALUES ({",".join("?" * len(kw))})',
                         tuple(kw.values()))

    def new_id(self):
        while True:
            v = str(self.rng.randrange(1 << 20, 1 << 32))
            if v not in self.ids:
                self.ids.add(v)
                return v

    def group(self, gid, name):
        self.ins("djmdMyTag", ID=gid, Seq=int(gid), Name=name, Attribute=1, ParentID="root", UUID=gid,
                 rb_data_status=0, rb_local_data_status=0, rb_local_deleted=0, rb_local_synced=0,
                 rb_local_usn=next(self.usn), created_at=TS, updated_at=TS)
        self.seq[gid] = 0
        return gid

    def tag(self, gid, name, tid=None):
        tid = tid or self.new_id()
        self.seq[gid] += 1
        self.ins("djmdMyTag", ID=tid, Seq=self.seq[gid], Name=name, Attribute=0, ParentID=gid,
                 UUID=str(uuid.uuid4()), rb_data_status=0, rb_local_data_status=0, rb_local_deleted=0,
                 rb_local_synced=0, rb_local_usn=next(self.usn), created_at=TS, updated_at=TS)
        return tid

    def contents(self, n, *, analysed=True, prefix="E:/Music"):
        out = []
        for i in range(n):
            cid = str(1000 + len(out) + self.rng.randrange(1, 10 ** 6) * 1000)
            self.ins("djmdContent", ID=cid, FolderPath=f"{prefix}/track{i:03d}.mp3", Title=f"T{i}",
                     Analysed=105 if analysed else 0,
                     AnalysisDataPath=f"/PIONEER/USBANLZ/{i:03d}/ANLZ0000.DAT" if analysed else None,
                     rb_local_usn=next(self.usn), created_at=TS, updated_at=TS)
            out.append(cid)
        return out

    def assign(self, cid, tid):
        self.ins("djmdSongMyTag", ID=str(uuid.uuid4()), MyTagID=tid, ContentID=cid, rb_local_deleted=0,
                 rb_local_usn=next(self.usn), created_at=TS, updated_at=TS)

    def smart(self, pid, name, parent, xml, attr=4, seq=1):
        self.ins("djmdPlaylist", ID=pid, Seq=seq, Name=name, Attribute=attr, ParentID=parent, SmartList=xml,
                 UUID=str(uuid.uuid4()), rb_local_usn=next(self.usn), created_at=TS, updated_at=TS)

    def done(self):
        self.con.commit()
        self.con.close()


def default_catalog():
    return config.normalize_catalog(config.default_tag_catalog())


def build_user_like(lib: Lib, catalog, *, spares=8, contents=6):
    """The default catalog laid out like the user's RB: 4 groups, tags in catalog order,
    `spares` empty '_spare_N' tags in Extras, a few assignments, one user smart list."""
    ids = {}
    for gid, (g, name) in enumerate(GROUP_NAMES.items(), start=1):
        lib.group(str(gid), name)
    gnum = {g: str(i) for i, g in enumerate(GROUP_NAMES, start=1)}
    for t in catalog["tags"]:
        ids[t["id"]] = lib.tag(gnum[t["group"]], t["name"])
    for i in range(spares):
        ids[f"spare{i}"] = lib.tag("4", f"_spare_{26 + i}")
    cids = lib.contents(contents)
    for cid in cids[:4]:
        lib.assign(cid, ids["genre.techno"])
    lib.assign(cids[0], ids["flag.favorite"])
    lib.assign(cids[1], ids["vibe.chill"])
    lib.smart("900000001", "Smart Playlists", "root", None, attr=1)
    lib.smart("900000002", "Techno", "900000001",
              rb_tags.smart_xml("900000002", 1, [("myTag", 8, "", ids["genre.techno"], "")]))
    return ids, cids


class Env:
    """Temp tree like test_rb_safety's: <tmp>/Pioneer/rekordbox/master.db (+XMLs),
    options.json, <tmp>/lib/{db,backups}. Patches the process probe + staging dir."""

    def __init__(self, encrypted=False, smart=False, catalog=None):
        self.encrypted, self.smart = encrypted, smart
        self.catalog = catalog or default_catalog()
        self.procs = {"explorer.exe"}

    def __enter__(self):
        if not HAVE_RB:
            raise Skip("pyrekordbox not installed")
        self.tmp = Path(tempfile.mkdtemp(prefix="stacks-rbtags-test-"))
        self._saved = (rs.ENCRYPTED, rs.STAGE_ROOT, rs._list_windows_processes)
        rs.ENCRYPTED = self.encrypted
        rs.STAGE_ROOT = str(self.tmp / "stage")
        (self.tmp / "stage").mkdir()
        rs._list_windows_processes = lambda: (set(self.procs) if self.procs is not None else None)
        rbdir = self.tmp / "Pioneer" / "rekordbox"
        rbdir.mkdir(parents=True)
        self.master = rbdir / "master.db"
        rs.create_synthetic_db(self.master, local_update_count=LUC)
        opt = self.tmp / "Pioneer" / "rekordboxAgent" / "storage" / "options.json"
        opt.parent.mkdir(parents=True)
        opt.write_text(json.dumps({"options": [["app_ver", "6.8.6"]]}))
        lib = self.tmp / "lib"
        (lib / "db").mkdir(parents=True)
        self.ledger = lib / "db" / "sync_ledger.json"
        self.ledger.write_text(json.dumps({"e:/music/track000.mp3": {"spot": ["Techno", "Flag - Favorite"]}}))
        self.music_db = lib / "db" / "music.db"
        c = sqlite3.connect(self.music_db)
        c.execute("CREATE TABLE tracks (path TEXT PRIMARY KEY, date_added TEXT)")
        c.commit()
        c.close()
        env = self
        self.cfg = SimpleNamespace(
            paths=SimpleNamespace(backups=lib / "backups", db=lib / "db", ledger=self.ledger,
                                  music_db=self.music_db),
            backup=SimpleNamespace(retention=20),
            rekordbox=SimpleNamespace(master_db=str(self.master), enabled=True, smart_playlists=self.smart,
                                      recently_added_days=30),
            rb_master_posix=lambda: env.master,
            tag_catalog=lambda: copy.deepcopy(env.catalog))
        return self

    def __exit__(self, *exc):
        rs.ENCRYPTED, rs.STAGE_ROOT, rs._list_windows_processes = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)
        return False

    def lib(self):
        return Lib(self.master)

    def q(self, sql, *a):
        con = rs._connect_raw(self.master, readonly=True)
        try:
            return con.execute(sql, a).fetchall()
        finally:
            con.close()

    def luc(self):
        return self.q("SELECT int_1 FROM agentRegistry WHERE registry_id='localUpdateCount'")[0][0]

    def sha(self, name="master.db"):
        return rs._sha256(self.master.parent / name)

    def plan(self, links=None, **kw):
        kw.setdefault("smart_playlists", self.smart)
        with rs.open_readonly(self.master) as db:
            return rb_tags.plan_rb_changes(db, self.catalog, links or tag_links.empty_links(), **kw)

    def apply(self, plan_hash, links=None, *, expect_written=True, **kw):
        """Re-plan + apply inside staged_write, like rb_tool apply. Returns (links, result, report)."""
        kw.setdefault("smart_playlists", self.smart)
        links = links or tag_links.empty_links()
        result = {}
        with rs.staged_write(self.cfg, "test apply", snapshot_ledger=False, snapshot_music_db=False) as db:
            plan = rb_tags.plan_rb_changes(db, self.catalog, links, **kw)
            assert plan["hash"] == plan_hash, "plan changed between preview and apply"
            new_links = rb_tags.apply_rb_changes(db, plan, links, result=result)
        rep = db.stacks.report
        if expect_written:
            assert rep["written"], rep
        return new_links, result, rep

    def link_only(self, links=None, **kw):
        """Apply a zero-change plan on a read-only copy (records links only)."""
        kw.setdefault("smart_playlists", self.smart)
        with rs.open_readonly(self.master) as db:
            plan = rb_tags.plan_rb_changes(db, self.catalog, links or tag_links.empty_links(), **kw)
            assert plan["summary"]["changes"] == 0, plan["summary"]
            return rb_tags.apply_rb_changes(db, plan, links or tag_links.empty_links()), plan


def _raises(code, fn, *a, **kw):
    try:
        fn(*a, **kw)
    except rs.RbSafetyError as e:
        assert e.code == code, f"expected {code}, got {e.code}: {e.message}"
        return e
    raise AssertionError(f"expected {code}, nothing raised")


def _by(plan, key="tag_id"):
    return {i[key]: i for i in plan["tags" if key == "tag_id" else "smart"]}


def _set_in_rb(cat, group_ids=None, tag_ids=None, value=False):
    for g in cat["groups"]:
        if group_ids and g["id"] in group_ids:
            g["in_rb"] = value
    for t in cat["tags"]:
        if tag_ids and t["id"] in tag_ids:
            t["in_rb"] = value


# ══════════════════════════════════════════════════════════════════════════════
# pure helpers
# ══════════════════════════════════════════════════════════════════════════════
def test_match_key_normalises_separators():
    if not HAVE_RB:
        raise Skip("pyrekordbox not installed")
    assert rb_tags.match_key("Bridge / Break") == rb_tags.match_key("bridge - break")
    assert rb_tags.match_key("Funk / Soul") == rb_tags.match_key("Funk  -  Soul")
    assert rb_tags.match_key("Techno") != rb_tags.match_key("Tech House")


def test_smart_xml_is_rekordbox_format():
    if not HAVE_RB:
        raise Skip("pyrekordbox not installed")
    # ID >= 2^31 -> negative, < 2^31 -> as is (rekordbox's signed int32 for both NODE Id
    # and myTag ValueLeft); attribute order and self-closing CONDITIONs as in RB's XML.
    x = rb_tags.smart_xml("3390677924", 1, [("myTag", 8, "", "3764656634", "")])
    assert x == ('<NODE Id="-904289372" LogicalOperator="1" AutomaticUpdate="0"><CONDITION PropertyName="myTag" '
                 'Operator="8" ValueUnit="" ValueLeft="-530310662" ValueRight=""/></NODE>'), x
    x = rb_tags.smart_xml("12345", 1, [("rating", 1, "", "", "")])
    assert x == ('<NODE Id="12345" LogicalOperator="1" AutomaticUpdate="0"><CONDITION PropertyName="rating" '
                 'Operator="1" ValueUnit="" ValueLeft="" ValueRight=""/></NODE>'), x
    x = rb_tags.smart_xml("12345", 1, [("stockDate", 6, "day", "30", "")])
    assert 'PropertyName="stockDate" Operator="6" ValueUnit="day" ValueLeft="30" ValueRight=""/>' in x


def test_template_asset_is_valid_and_library_free():
    if not HAVE_RB:
        raise Skip("pyrekordbox not installed")
    tpl = rb_tags.load_template()
    raw = rb_tags.TEMPLATE_PATH.read_text(encoding="utf-8")
    assert tpl["tag_row"]["Attribute"] == {"value": 0} and tpl["tag_row"]["usn"] == {"value": None}
    assert tpl["source"]["native_rows"] > 0
    # no names, IDs or UUIDs of the source library in the shipped file
    assert not UUID4_RE.search(raw) and "My Comment" not in raw and not re.search(r"\b\d{7,}\b", raw)


# ══════════════════════════════════════════════════════════════════════════════
# plan: adopt / rename / clone / reuse / overwrite / cap
# ══════════════════════════════════════════════════════════════════════════════
def test_adopt_by_name_zero_changes():
    with Env() as env:
        lib = env.lib()
        ids, _ = build_user_like(lib, env.catalog)
        lib.done()
        p1, p2 = env.plan(), env.plan()
        assert p1["hash"] == p2["hash"]
        s = p1["summary"]
        assert s["changes"] == 0 and s["assignments_lost"] == 0 and s["user_tags_affected"] == [], s
        assert {g["action"] for g in p1["groups"]} == {"adopt"} and len(p1["groups"]) == 4
        in_rb = [t for t in env.catalog["tags"] if config.tag_in_rb(env.catalog, t)]
        assert len(p1["tags"]) == len(in_rb) == s["tags_adopted"] == 97
        assert all(t["action"] == "adopt" and t["rb_mytag_id"] == ids[t["tag_id"]] for t in p1["tags"])
        assert [u["name"] for u in p1["rb_unknown"]] == [f"_spare_{26 + i}" for i in range(8)]
        sha0 = env.sha()
        links, _ = env.link_only()
        assert env.sha() == sha0
        assert links["tags"]["genre.techno"]["rb_mytag_id"] == ids["genre.techno"]
        assert links["groups"]["extras"] == {"rb_group_id": "4", "rb_name": "Extras"}
        p3 = env.plan(links)
        assert {t["action"] for t in p3["tags"]} == {"none"} and p3["summary"]["changes"] == 0


def test_normalised_name_match_is_a_harmless_rename():
    with Env() as env:
        lib = env.lib()
        lib.group("2", "Set Position")
        bb = lib.tag("2", "Bridge - Break")              # RB spelling differs from the catalog's
        cid = lib.contents(1)[0]
        lib.assign(cid, bb)
        lib.done()
        _set_in_rb(env.catalog, group_ids={"genre", "vibe", "extras"})
        p = env.plan()
        it = _by(p)["set_position.bridge_break"]
        assert it["action"] == "rename" and it["rb_mytag_id"] == bb and it["lost_assignments"] == 0
        assert it["old_name"] == "Bridge - Break" and it["new_name"] == "Bridge / Break"
        assert p["summary"]["user_tags_affected"] == []


def test_rename_in_place():
    with Env() as env:
        lib = env.lib()
        ids, _ = build_user_like(lib, env.catalog)
        lib.done()
        links, _ = env.link_only()
        for t in env.catalog["tags"]:
            if t["id"] == "genre.techno":
                t["name"] = "Techno (Peak)"
        p = env.plan(links)
        ren = [t for t in p["tags"] if t["action"] != "none"]
        assert [(t["tag_id"], t["action"], t["old_name"], t["new_name"]) for t in ren] == \
            [("genre.techno", "rename", "Techno", "Techno (Peak)")]
        assert p["summary"]["changes"] == 1 and p["summary"]["assignments_lost"] == 0
        n_tags = env.q("SELECT COUNT(*) FROM djmdMyTag")[0][0]
        new_links, res, rep = env.apply(p["hash"], links)
        assert rep["usn_after"] == LUC + 1 and rep["mytags_added"] == 0, rep
        assert env.q("SELECT Name, rb_local_usn FROM djmdMyTag WHERE ID=?", ids["genre.techno"])[0] == \
            ("Techno (Peak)", LUC + 1)
        assert env.q("SELECT COUNT(*) FROM djmdMyTag")[0][0] == n_tags
        assert env.q("SELECT COUNT(*) FROM djmdSongMyTag WHERE MyTagID=?", ids["genre.techno"])[0][0] == 4
        assert new_links["tags"]["genre.techno"]["rb_name"] == "Techno (Peak)"
        assert res["rb_renames"] == {"Techno": "Techno (Peak)"}
        # the user's smart list still resolves (same ID)
        assert rs._db_state(env.master)["unresolved"] == set()


def _check_clone_row(row, *, parent, tpl):
    """A cloned djmdMyTag row against the recipe, field by field."""
    spec = tpl["tag_row"]
    for col, s in spec.items():
        if "value" in s:
            assert row[col] == s["value"], (col, row[col], s["value"])
    assert re.fullmatch(r"[1-9]\d*", row["ID"]) and int(row["ID"]) < 1 << 32, row["ID"]
    assert UUID4_RE.fullmatch(row["UUID"]), row["UUID"]
    assert row["ParentID"] == parent and row["Attribute"] == 0
    assert TS_RE.fullmatch(row["created_at"]) and row["updated_at"] == row["created_at"], row
    assert row["usn"] is None


def test_clone_rows_follow_rb_native_recipe():
    with Env() as env:
        lib = env.lib()
        lib.group("1", "Genre")
        for n in ("Techno", "House", "Trance"):
            lib.tag("1", n)
        lib.done()
        _set_in_rb(env.catalog, group_ids={"set_position", "vibe", "extras"})
        keep = {"genre.techno", "genre.house", "genre.trance", "genre.acid", "genre.disco", "genre.ambient"}
        env.catalog["tags"] = [t for t in env.catalog["tags"] if t["group"] != "genre" or t["id"] in keep]
        p = env.plan()
        clones = [t for t in p["tags"] if t["action"] == "clone"]
        assert [t["new_name"] for t in clones] == ["Acid", "Disco", "Ambient"]
        assert all(t["rb_mytag_id"] is None and t["rb_group_id"] == "1" for t in clones)
        assert p["summary"]["tags_cloned"] == 3 and p["summary"]["changes"] == 3
        links, res, rep = env.apply(p["hash"])
        assert rep["mytags_added"] == 3 and rep["usn_after"] == LUC + 3, rep
        cols = [c[1] for c in env.q("PRAGMA table_info(djmdMyTag)")]
        rows = [dict(zip(cols, r)) for r in env.q(
            f"SELECT * FROM djmdMyTag WHERE ID IN ({','.join('?' * 3)}) ORDER BY rb_local_usn", *res["new_tag_ids"])]
        tpl = rb_tags.load_template()
        for r in rows:
            _check_clone_row(r, parent="1", tpl=tpl)
        assert [r["Name"] for r in rows] == ["Acid", "Disco", "Ambient"]
        assert [r["Seq"] for r in rows] == [4, 5, 6]                       # contiguous, appended
        assert [r["rb_local_usn"] for r in rows] == [LUC + 1, LUC + 2, LUC + 3]
        assert len({r["UUID"] for r in rows}) == 3 and len({r["ID"] for r in rows}) == 3
        assert env.luc() == LUC + 3
        assert links["tags"]["genre.acid"]["rb_mytag_id"] == rows[0]["ID"]
        assert rs._integrity(env.master)[0] == "ok"


def test_clone_matches_template_native_rows():
    """Field-by-field against rows rekordbox itself created (scratch copy, read-only)."""
    src = os.environ.get("STACKS_RB_TEMPLATE_DB")
    if not HAVE_RB or not src or not Path(src).is_file():
        _skip("set STACKS_RB_TEMPLATE_DB to a scratch copy of a master.db with rekordbox-made tags")
    tmpd = Path(tempfile.mkdtemp(prefix="stacks-rbtags-tpl-"))
    saved = rs.ENCRYPTED
    try:
        shutil.copyfile(src, tmpd / "tpl.db")
        rs.ENCRYPTED = True
        con = rs._connect_raw(tmpd / "tpl.db", readonly=True)
        cols = [c[1] for c in con.execute("PRAGMA table_info(djmdMyTag)").fetchall()]
        luc = con.execute("SELECT int_1 FROM agentRegistry WHERE registry_id='localUpdateCount'").fetchone()[0]
        native = [dict(zip(cols, r)) for r in con.execute(
            "SELECT * FROM djmdMyTag WHERE Attribute=0 AND rb_local_usn > ? ORDER BY rb_local_usn", (luc - 95,))]
        con.close()
    finally:
        rs.ENCRYPTED = saved
    assert native, "no native rows"
    with Env(encrypted=True) as env:
        lib = env.lib()
        lib.group("1", "Genre")
        lib.tag("1", "Techno")
        lib.done()
        _set_in_rb(env.catalog, group_ids={"set_position", "vibe", "extras"})
        env.catalog["tags"] = [t for t in env.catalog["tags"] if t["group"] != "genre"
                               or t["id"] in ("genre.techno", "genre.house", "genre.acid")]
        p = env.plan()
        _links, res, _rep = env.apply(p["hash"])
        clone_cols = [c[1] for c in env.q("PRAGMA table_info(djmdMyTag)")]
        assert set(clone_cols) == set(cols), (clone_cols, cols)
        clones = [dict(zip(clone_cols, r)) for r in env.q(
            "SELECT * FROM djmdMyTag WHERE ID IN (?,?) ORDER BY rb_local_usn", *res["new_tag_ids"])]
        for col in cols:
            nv = {r[col] for r in native}
            if col in ("ID",):
                assert all(re.fullmatch(r"[1-9]\d*", c[col]) and int(c[col]) < 1 << 32 for c in clones)
            elif col == "UUID":
                assert all(UUID4_RE.fullmatch(c[col]) for c in clones + native)
            elif col in ("created_at", "updated_at"):
                assert all(TS_RE.fullmatch(c[col]) for c in clones + native)
                assert all(c["created_at"] == c["updated_at"] for c in clones + native)
            elif col in ("Name", "Seq", "ParentID", "rb_local_usn"):
                assert all(type(c[col]) is type(next(iter(nv))) for c in clones), col
            else:                                            # constants: identical values
                assert len(nv) == 1 and {c[col] for c in clones} == nv, (col, nv, [c[col] for c in clones])
        assert [c["rb_local_usn"] for c in clones] == [LUC + 1, LUC + 2]


def test_reuse_empty_unknown_tag_rechecked_at_write():
    with Env() as env:
        lib = env.lib()
        ids, cids = build_user_like(lib, env.catalog, spares=3)
        lib.done()
        links, _ = env.link_only()
        env.catalog["tags"].append(config.make_tag("Flag", "Warmup Gem", catalog=env.catalog))
        p = env.plan(links)
        it = _by(p)["flag.warmup_gem"]
        assert it["action"] == "reuse_empty" and it["old_name"] == "_spare_26" and it["rb_mytag_id"] == ids["spare0"]
        assert p["summary"]["tags_reused"] == 1 and p["summary"]["tags_cloned"] == 0
        # the spare gets a track between preview and write -> refused, nothing written
        lib = env.lib()
        lib.assign(cids[5], ids["spare0"])
        lib.done()
        sha0 = env.sha()
        e = _raises("plan_changed", _apply_with_plan, env, p, links)
        assert env.sha() == sha0, e
        # a stale plan applied directly is refused too (re-check at write time)
        with rs.open_readonly(env.master) as db:
            _raises("plan_stale", rb_tags.apply_rb_changes, db, p, links)
        p2 = env.plan(links)
        it2 = _by(p2)["flag.warmup_gem"]
        assert it2["action"] == "reuse_empty" and it2["old_name"] == "_spare_27"
        new_links, res, _ = env.apply(p2["hash"], links)
        assert env.q("SELECT Name FROM djmdMyTag WHERE ID=?", ids["spare1"])[0][0] == "Flag - Warmup Gem"
        assert env.q("SELECT Name FROM djmdMyTag WHERE ID=?", ids["spare0"])[0][0] == "_spare_26"
        assert res["reused"] == 1 and res["rb_renames"] == {}


def _apply_with_plan(env, plan, links):
    """rb_tool-style apply: the re-plan on the staged copy must match the preview's hash."""
    with rs.staged_write(env.cfg, "t", snapshot_ledger=False, snapshot_music_db=False) as db:
        p = rb_tags.plan_rb_changes(db, env.catalog, links, smart_playlists=env.smart)
        if p["hash"] != plan["hash"]:
            db.stacks.abort()
            raise rb_tags.RbTagsError("plan_changed", "changed")
        rb_tags.apply_rb_changes(db, p, links)


def test_empty_tag_in_a_user_smart_list_is_not_reused():
    with Env() as env:
        lib = env.lib()
        lib.group("1", "Genre")
        lib.tag("1", "Techno")
        ref = lib.tag("1", "My Picks")                       # empty, but a user list uses it
        free = lib.tag("1", "Unused")
        lib.smart("900000010", "Picks", "root", rb_tags.smart_xml("900000010", 1, [("myTag", 8, "", ref, "")]))
        lib.done()
        _set_in_rb(env.catalog, group_ids={"set_position", "vibe", "extras"})
        env.catalog["tags"] = [t for t in env.catalog["tags"] if t["group"] != "genre"
                               or t["id"] in ("genre.techno", "genre.house")]
        it = _by(env.plan())["genre.house"]
        assert it["action"] == "reuse_empty" and it["rb_mytag_id"] == free


def _four_user_groups(lib, cids):
    """RB with 4 groups of the user's own: assignments Styles 6, Moods 2, Events 4, Misc 0."""
    tags = {}
    for gid, name, spec in (("1", "Styles", [("Rock", 3), ("Jazz", 3)]), ("2", "Moods", [("Happy", 1), ("Sad", 1)]),
                            ("3", "Events", [("Wedding", 4)]), ("4", "Misc", [("a", 0), ("b", 0), ("c", 0)])):
        lib.group(gid, name)
        for tname, n in spec:
            tags[tname] = lib.tag(gid, tname)
            for cid in cids[:n]:
                lib.assign(cid, tags[tname])
    return tags


def test_overwrite_least_assigned_group_and_group_choice():
    with Env() as env:
        lib = env.lib()
        cids = lib.contents(6)
        tags = _four_user_groups(lib, cids)
        lib.done()
        _set_in_rb(env.catalog, group_ids={"genre", "set_position", "extras"})
        env.catalog["tags"] = [t for t in env.catalog["tags"] if t["group"] != "vibe"
                               or t["id"] in ("vibe.chill", "vibe.groovy", "vibe.driving")]
        p = env.plan()
        g = p["groups"][0]
        assert (g["group_id"], g["action"], g["rb_group_id"], g["overwrite_of"]) == ("vibe", "overwrite", "4", "Misc")
        assert [t["action"] for t in p["tags"]] == ["reuse_empty"] * 3 and p["summary"]["assignments_lost"] == 0
        # the user picks "Moods" instead: its 2 tags (with tracks) stay, 3 rows are added
        p2 = env.plan(group_choice={"vibe": "2"})
        g = p2["groups"][0]
        assert (g["action"], g["rb_group_id"], g["overwrite_of"]) == ("overwrite", "2", "Moods")
        assert g["kept_user_tags"] == [{"name": "Happy", "count": 1}, {"name": "Sad", "count": 1}]
        assert [t["action"] for t in p2["tags"]] == ["clone"] * 3 and p2["hash"] != p["hash"]
        _raises("bad_group_choice", env.plan, group_choice={"vibe": "99"})
        links, res, rep = env.apply(p2["hash"], group_choice={"vibe": "2"})
        assert env.q("SELECT Name FROM djmdMyTag WHERE ID='2'")[0][0] == "Vibe"
        assert env.q("SELECT COUNT(*) FROM djmdSongMyTag WHERE MyTagID IN (?,?)", tags["Happy"], tags["Sad"])[0][0] == 2
        assert sorted(r[0] for r in env.q("SELECT Name FROM djmdMyTag WHERE ParentID='2'")) == \
            ["Chill", "Driving", "Groovy", "Happy", "Sad"]
        assert links["groups"]["vibe"] == {"rb_group_id": "2", "rb_name": "Vibe"}


def test_cap_50_and_counted_takeover_of_user_tags():
    with Env() as env:
        lib = env.lib()
        lib.group("1", "Genre")
        cids = lib.contents(5)
        user = []
        for i in range(48):                         # 48 of the user's own tags, 1-5 tracks each
            tid = lib.tag("1", f"Mine {i:02d}")
            user.append(tid)
            for cid in cids[:(i % 5) + 1]:
                lib.assign(cid, tid)
        lib.done()
        _set_in_rb(env.catalog, group_ids={"set_position", "vibe", "extras"})
        want = ["genre.techno", "genre.house", "genre.trance", "genre.acid", "genre.disco"]
        env.catalog["tags"] = [t for t in env.catalog["tags"] if t["group"] != "genre" or t["id"] in want]
        p = env.plan()
        acts = [t["action"] for t in p["tags"]]
        assert acts == ["clone", "clone", "rename", "rename", "rename"], acts
        takes = [t for t in p["tags"] if t.get("takeover")]
        # least-assigned first (1 track each: Mine 45, 40, 35 -- newest first on ties)
        assert [t["old_name"] for t in takes] == ["Mine 45", "Mine 40", "Mine 35"]
        s = p["summary"]
        assert s["assignments_lost"] == 3 and s["user_tags_affected"] == \
            [{"name": "Mine 45", "count": 1}, {"name": "Mine 40", "count": 1}, {"name": "Mine 35", "count": 1}]
        assert p["groups"][0]["lost_assignments"] == 3
        ids_before = {r[0] for r in env.q("SELECT ID FROM djmdMyTag")}
        links, res, rep = env.apply(p["hash"])
        assert env.q("SELECT COUNT(*) FROM djmdMyTag WHERE ParentID='1'")[0][0] == 50
        assert ids_before <= {r[0] for r in env.q("SELECT ID FROM djmdMyTag")}     # nothing deleted
        for t in takes:
            assert env.q("SELECT Name FROM djmdMyTag WHERE ID=?", t["rb_mytag_id"])[0][0] == t["new_name"]
            assert env.q("SELECT COUNT(*) FROM djmdSongMyTag WHERE MyTagID=?", t["rb_mytag_id"])[0][0] == 0
        assert rep["assignments_removed"] == 3 and sorted(res["removed_from"]) == sorted(t["rb_mytag_id"] for t in takes)
        assert res["rb_renames"] == {}                         # take-overs aren't renames of a STACKS tag
        # the group is full now: one more tag can only take over (counted), never a 51st row
        env.catalog["tags"].append(config.make_tag("Genre", "Extra One", catalog=env.catalog))
        p2 = env.plan(links)
        it = _by(p2)[env.catalog["tags"][-1]["id"]]
        assert it["action"] == "rename" and it.get("takeover") and p2["summary"]["tags_cloned"] == 0
        assert it["old_name"] == "Mine 30" and p2["summary"]["user_tags_affected"] == [{"name": "Mine 30", "count": 1}]


def test_full_group_of_known_tags_skips_the_extra_tag():
    with Env(smart=True) as env:
        lib = env.lib()
        lib.group("1", "Genre")
        for t in env.catalog["tags"]:
            if t["group"] == "genre":
                lib.tag("1", t["name"])                      # all 50 slots hold catalog tags
        lib.done()
        _set_in_rb(env.catalog, group_ids={"set_position", "vibe", "extras"})
        extra = config.make_tag("Genre", "Gqom", catalog=env.catalog)
        env.catalog["tags"].append(extra)                    # a 51st (the editor would refuse it)
        p = env.plan()
        it = _by(p)[extra["id"]]
        assert it["action"] == "none" and it["reason"] == "group_full" and f"group_full:{extra['id']}" in p["warnings"]
        assert f"tag:{extra['id']}" not in _by(p, "key") and p["summary"]["tags_skipped"] == 1
        nt = _by(p, "key")["Genre/not_tagged"]["rule"]["conds"]
        assert len(nt) == 50 and all(c[3] != f"tag:{extra['id']}" for c in nt)
        env.apply(p["hash"])
        assert env.q("SELECT COUNT(*) FROM djmdMyTag WHERE ParentID='1'")[0][0] == 50


def test_group_create_when_library_has_fewer_than_four():
    with Env() as env:
        lib = env.lib()
        lib.group("1", "Genre")
        lib.tag("1", "Techno")
        lib.done()
        _set_in_rb(env.catalog, group_ids={"set_position", "extras"})
        env.catalog["tags"] = [t for t in env.catalog["tags"] if t["group"] not in ("genre", "vibe")
                               or t["id"] in ("genre.techno", "vibe.chill", "vibe.peak")]
        p = env.plan()
        g = {x["group_id"]: x for x in p["groups"]}
        assert g["genre"]["action"] == "adopt" and g["vibe"]["action"] == "create" and g["vibe"]["rb_group_id"] == "2"
        assert "group_create_experimental" in p["warnings"]
        links, res, rep = env.apply(p["hash"])
        assert env.q("SELECT ID, UUID, Seq, Name, Attribute, ParentID FROM djmdMyTag WHERE ID='2'")[0] == \
            ("2", "2", 2, "Vibe", 1, "root")
        assert sorted(r[0] for r in env.q("SELECT Name FROM djmdMyTag WHERE ParentID='2'")) == ["Chill", "Peak"]
        assert rep["mytags_added"] == 3 and rep["usn_after"] == LUC + 3


def test_hash_tracks_actions_not_counts():
    with Env() as env:
        lib = env.lib()
        ids, cids = build_user_like(lib, env.catalog)
        lib.done()
        h = env.plan()["hash"]
        lib = env.lib()
        lib.assign(cids[5], ids["genre.house"])               # a tag run in between
        lib.done()
        assert env.plan()["hash"] == h
        env.catalog["tags"][0]["name"] = "Techno 2"
        assert env.plan()["hash"] != h


# ══════════════════════════════════════════════════════════════════════════════
# never delete
# ══════════════════════════════════════════════════════════════════════════════
def test_never_delete_anything():
    with Env(smart=True) as env:
        lib = env.lib()
        ids, _ = build_user_like(lib, env.catalog)
        lib.done()
        links, _r, _rep = env.apply(env.plan()["hash"])
        tag_ids = {r[0] for r in env.q("SELECT ID FROM djmdMyTag")}
        pl_ids = {r[0] for r in env.q("SELECT ID FROM djmdPlaylist")}
        pairs = env.q("SELECT COUNT(*) FROM djmdSongMyTag")[0][0]
        # stop syncing a whole group and some tags, remove one from the catalog entirely
        _set_in_rb(env.catalog, group_ids={"vibe"})
        _set_in_rb(env.catalog, tag_ids={"genre.house", "floor.lounge"})
        env.catalog["tags"] = [t for t in env.catalog["tags"] if t["id"] != "genre.trance"]
        p = env.plan(links)
        acts = {i["action"] for i in p["groups"] + p["tags"] + p["smart"]}
        assert acts <= {"adopt", "none", "rename", "update", "create", "rename_update"}, acts
        unused = {u["name"] for u in p["smart_unused"]}
        assert {"House", "Trance", "Lounge", "Chill", "Vibe Tags", "Vibe Not Tagged"} <= unused, unused
        assert p["summary"]["smart_unused"] == len(p["smart_unused"])
        new_links, _r, _rep = env.apply(p["hash"], links)
        assert tag_ids == {r[0] for r in env.q("SELECT ID FROM djmdMyTag")}
        assert pl_ids <= {r[0] for r in env.q("SELECT ID FROM djmdPlaylist")}
        assert env.q("SELECT COUNT(*) FROM djmdSongMyTag")[0][0] == pairs
        # links of tags that stopped syncing are kept (a later re-enable finds them again)
        assert new_links["tags"]["genre.house"]["rb_mytag_id"] == ids["genre.house"]


# ══════════════════════════════════════════════════════════════════════════════
# smart playlists
# ══════════════════════════════════════════════════════════════════════════════
def _playlists(env):
    cols = ("ID", "Name", "Attribute", "ParentID", "SmartList", "Seq")
    return {r[0]: dict(zip(cols, r)) for r in env.q(f"SELECT {','.join(cols)} FROM djmdPlaylist")}


def test_smart_playlists_plan_apply_rename():
    with Env(smart=True) as env:
        lib = env.lib()
        ids, _ = build_user_like(lib, env.catalog)
        lib.done()
        # rekordbox's own file layout: CRLF, blank line after the header, 2-space indent
        (env.master.parent / "masterPlaylists6.xml").write_bytes((
            '<?xml version="1.0" encoding="UTF-8"?>\r\n\r\n<MASTER_PLAYLIST Version="3.0.0" AutomaticSync="0">\r\n'
            '  <PRODUCT Name="rekordbox" Version="6.8.6" Company="Pioneer DJ"/>\r\n  <PLAYLISTS>\r\n'
            '    <NODE Id="35A4E901" ParentId="0" Attribute="1" Timestamp="1781187230300" Lib_Type="0" CheckType="0"/>\r\n'
            '    <NODE Id="35A4E902" ParentId="35A4E901" Attribute="4" Timestamp="1781187230300" Lib_Type="0" '
            'CheckType="0"/>\r\n  </PLAYLISTS>\r\n</MASTER_PLAYLIST>\r\n').encode())
        p = env.plan()
        sm = _by(p, "key")
        assert sm["root"]["action"] == "create" and sm["root"]["new_name"] == "STACKS Tag Playlists"
        folders = [i["new_name"] for i in p["smart"] if i["kind"] == "folder"]
        assert folders == ["STACKS Tag Playlists", "Genre Tags", "Set Position Tags", "Vibe Tags", "Floor Tags",
                           "Flag Tags", "Comp Tags", "Rating"], folders
        assert sm["tag:flag.favorite"]["new_name"] == "Favorite" and sm["tag:comp.acid_line"]["new_name"] == "Acid Line"
        assert "tag:flag.recently_added" not in sm
        assert sm["flag/recently_added"]["rule"] == {"logical": 1, "conds": [["stockDate", 6, "day", "30", ""]]}
        assert [i["new_name"] for i in p["smart"] if i["parent"] == "folder:rating"] == list(rb_tags.RATING_NAMES)
        assert p["summary"]["changes"] == len(p["smart"]) == p["summary"]["smart_created"]
        xml0 = (env.master.parent / "masterPlaylists6.xml").read_bytes().decode()
        links, res, rep = env.apply(p["hash"])
        assert rep["files"] == ["masterPlaylists6.xml", "master.db"], rep
        assert rep["usn_after"] == LUC + len(p["smart"]), rep               # one bump per new playlist
        pls = _playlists(env)
        root = links["rb_folders"]["root"]["id"]
        assert pls[root]["ParentID"] == "root" and pls[root]["Attribute"] == 1
        genre = links["rb_folders"]["Genre"]["id"]
        assert pls[genre]["ParentID"] == root and pls[genre]["Name"] == "Genre Tags"
        techno = links["tags"]["genre.techno"]["rb_smart_id"]
        x = pls[techno]["SmartList"]
        assert x == (f'<NODE Id="{rs.signed_int32(techno)}" LogicalOperator="1" AutomaticUpdate="0">'
                     f'<CONDITION PropertyName="myTag" Operator="8" ValueUnit="" '
                     f'ValueLeft="{rs.signed_int32(ids["genre.techno"])}" ValueRight=""/></NODE>'), x
        assert pls[techno]["ParentID"] == genre and pls[techno]["Attribute"] == 4
        nt = pls[links["rb_extra_lists"]["Floor/not_tagged"]["id"]]
        floor = [t for t in env.catalog["tags"] if t["section"] == "Floor"]
        assert nt["Name"] == "Floor Not Tagged" and nt["SmartList"] == rb_tags.smart_xml(
            nt["ID"], 1, [("myTag", 9, "", ids[t["id"]], "") for t in floor])
        ra = pls[links["rb_extra_lists"]["flag/recently_added"]["id"]]
        assert 'PropertyName="stockDate" Operator="6" ValueUnit="day" ValueLeft="30" ValueRight=""' in ra["SmartList"]
        r0 = pls[links["rb_extra_lists"]["rating/0"]["id"]]
        r3 = pls[links["rb_extra_lists"]["rating/3"]["id"]]
        assert r0["Name"] == "☆☆☆☆☆" and 'PropertyName="rating" Operator="1" ValueUnit="" ValueLeft="" ValueRight=""' in r0["SmartList"]
        assert 'PropertyName="rating" Operator="1" ValueUnit="" ValueLeft="3" ValueRight="0"' in r3["SmartList"]
        # in each folder: Seq 1..n in plan order
        kids = sorted((p_ for p_ in pls.values() if p_["ParentID"] == genre), key=lambda q: q["Seq"])
        assert [k["Seq"] for k in kids] == list(range(1, len(kids) + 1))
        assert kids[-1]["Name"] == "Genre Not Tagged"
        # masterPlaylists6.xml: one node per new playlist, hex ids, right parents/attributes
        xml = (env.master.parent / "masterPlaylists6.xml").read_text()
        nodes = {m.group(1): (m.group(2), m.group(3)) for m in
                 re.finditer(r'<NODE Id="([0-9A-F]+)" ParentId="([0-9A-F]+)" Attribute="(\d)"', xml)}
        new = set(pls) - {"900000001", "900000002"}
        for pid in new:
            parent = pls[pid]["ParentID"]
            assert nodes[f"{int(pid):X}"] == ("0" if parent == "root" else f"{int(parent):X}",
                                             str(pls[pid]["Attribute"])), pid
        assert len(nodes) == len(re.findall(r"<NODE ", xml0)) + len(new)
        # same layout as rekordbox's file: untouched lines byte-identical, CRLF throughout
        raw = (env.master.parent / "masterPlaylists6.xml").read_bytes().decode()
        assert raw.split("\r\n")[:7] == xml0.split("\r\n")[:7], raw[:400]
        assert "\n" not in raw.replace("\r\n", "") and raw.endswith("  </PLAYLISTS>\r\n</MASTER_PLAYLIST>\r\n")
        assert all(ln.startswith("    <NODE ") and ln.endswith('CheckType="0"/>') for ln in raw.split("\r\n")[5:-3])
        assert rs._integrity(env.master)[0] == "ok" and rs._db_state(env.master)["unresolved"] == set()
        # second plan: nothing to do
        p2 = env.plan(links)
        assert p2["summary"]["changes"] == 0, [i for i in p2["smart"] if i["action"] != "none"]
        # rename a tag: the tag AND its list are renamed in place
        for t in env.catalog["tags"]:
            if t["id"] == "flag.favorite":
                t["name"] = "Flag - Faves"
        p3 = env.plan(links)
        ch = [(i.get("tag_id") or i.get("key"), i["action"]) for i in p3["tags"] + p3["smart"] if i["action"] != "none"]
        assert ch == [("flag.favorite", "rename"), ("tag:flag.favorite", "rename")], ch
        fav = links["tags"]["flag.favorite"]["rb_smart_id"]
        links3, _res, rep3 = env.apply(p3["hash"], links)
        assert _playlists(env)[fav]["Name"] == "Faves" and links3["tags"]["flag.favorite"]["rb_smart_name"] == "Faves"
        assert rep3["usn_after"] == rep["usn_after"] + 2
        # recently_added_days changed -> rule updated, same list
        p4 = env.plan(links3, recently_added_days=14)
        assert [(i["key"], i["action"]) for i in p4["smart"] if i["action"] != "none"] == [("flag/recently_added", "update")]


def test_smart_lists_for_cloned_tags_and_lost_links():
    with Env(smart=True) as env:
        lib = env.lib()
        lib.group("1", "Genre")
        lib.tag("1", "Techno")
        lib.done()
        _set_in_rb(env.catalog, group_ids={"set_position", "vibe", "extras"})
        env.catalog["tags"] = [t for t in env.catalog["tags"] if t["group"] != "genre"
                               or t["id"] in ("genre.techno", "genre.house")]
        p = env.plan()
        assert _by(p)["genre.house"]["action"] == "clone" and _by(p, "key")["tag:genre.house"]["action"] == "create"
        links, res, _ = env.apply(p["hash"])
        house = links["tags"]["genre.house"]
        x = _playlists(env)[house["rb_smart_id"]]["SmartList"]
        assert f'ValueLeft="{rs.signed_int32(house["rb_mytag_id"])}"' in x
        # links file lost: our folder and lists are found again by name inside our folders
        p2 = env.plan()
        assert p2["summary"]["smart_created"] == 0 and p2["summary"]["changes"] == 0, p2["summary"]


def test_smart_xml_matches_user_lists():
    """The XML rb_tags writes == the XML of the user's own smart lists, for every list
    of a form STACKS generates (scratch copy of the live DB, read-only)."""
    src = os.environ.get("STACKS_RB_LIVEDB_COPY")
    if not HAVE_RB or not src or not Path(src).is_file():
        _skip("set STACKS_RB_LIVEDB_COPY to a scratch copy of a live master.db")
    saved = rs.ENCRYPTED
    rs.ENCRYPTED = True
    checked = {"tag": 0, "not_tagged": 0, "rating": 0, "stockDate_cond": 0}
    try:
        with rs.open_readonly(src) as db:
            pls = rb_tags._read_playlists(db)
        for p in pls.values():
            if p["attr"] != 4 or not p["smart"]:
                continue
            m = re.fullmatch(r'<NODE Id="(-?\d+)" LogicalOperator="(\d)" AutomaticUpdate="(\d)">(.*)</NODE>', p["smart"])
            assert m, p["smart"]
            assert m.group(1) == rs.signed_int32(p["id"]), (p["name"], m.group(1))   # NODE Id = signed ID
            conds = re.findall(r'<CONDITION PropertyName="([^"]*)" Operator="(\d+)" ValueUnit="([^"]*)" '
                               r'ValueLeft="([^"]*)" ValueRight="([^"]*)"/>', m.group(4))
            assert "".join(f'<CONDITION PropertyName="{a}" Operator="{b}" ValueUnit="{c}" ValueLeft="{d}" '
                           f'ValueRight="{e}"/>' for a, b, c, d, e in conds) == m.group(4)
            props = {c[0] for c in conds}
            if "stockDate" in props:
                checked["stockDate_cond"] += 1
                sc = [c for c in conds if c[0] == "stockDate"][0]
                ours = rb_tags.smart_xml(p["id"], 1, [("stockDate", 6, sc[2], sc[3], "")])
                assert f'<CONDITION PropertyName="stockDate" Operator="6" ValueUnit="{sc[2]}" ValueLeft="{sc[3]}" ' \
                       f'ValueRight=""/>' in ours and sc[1] == "6" and sc[4] == ""
                continue
            ops = {c[1] for c in conds}
            if props == {"myTag"} and m.group(2) == "1" and (ops == {"8"} and len(conds) == 1 or ops == {"9"}):
                kind = "tag" if ops == {"8"} else "not_tagged"
                ours = rb_tags.smart_xml(p["id"], 1, [("myTag", int(c[1]), "", rs.unsigned(c[3]), "") for c in conds])
            elif props == {"rating"} and len(conds) == 1:
                kind = "rating"
                n = int(conds[0][3] or 0)
                rule = rb_tags._rule_rating(n)
                ours = rb_tags.smart_xml(p["id"], rule["logical"], [tuple(c) for c in rule["conds"]])
            else:
                continue
            assert ours == p["smart"], (p["name"], ours, p["smart"])
            checked[kind] += 1
    finally:
        rs.ENCRYPTED = saved
    assert checked["tag"] and checked["not_tagged"] and checked["rating"] == 6 and checked["stockDate_cond"], checked
    print(f"    compared {checked}")


# ══════════════════════════════════════════════════════════════════════════════
# import check
# ══════════════════════════════════════════════════════════════════════════════
def test_import_check():
    with Env() as env:
        lib = env.lib()
        lib.contents(3, analysed=True, prefix="E:/Music Library")
        lib.ins("djmdContent", ID="77", FolderPath="E:/Music Library/raw.mp3", Analysed=0, AnalysisDataPath="",
                created_at=TS, updated_at=TS)
        lib.ins("djmdContent", ID="78", FolderPath="E:/Music Library/anlz_only.mp3", Analysed=0,
                AnalysisDataPath="/PIONEER/USBANLZ/x/ANLZ0000.DAT", created_at=TS, updated_at=TS)
        lib.ins("djmdContent", ID="79", FolderPath="E:/Music Library/gone.mp3", Analysed=105,
                rb_local_deleted=1, created_at=TS, updated_at=TS)
        lib.done()
        expected = ["/mnt/e/Music Library/track000.mp3", "E:\\MUSIC LIBRARY\\track001.mp3",
                    "/mnt/e/Music Library/raw.mp3", "/mnt/e/Music Library/anlz_only.mp3",
                    "/mnt/e/Music Library/gone.mp3", "/mnt/e/Music Library/new.mp3"]
        with rs.open_readonly(env.master) as db:
            r = rb_tags.import_check(db, expected)
        assert r == {"present_analysed": [expected[0], expected[1], expected[3]],
                     "missing": [expected[4], expected[5]], "not_analysed": [expected[2]]}, r


# ══════════════════════════════════════════════════════════════════════════════
# rb_tool CLI
# ══════════════════════════════════════════════════════════════════════════════
def _tool(env, *argv):
    saved = rb_tool._load_cfg
    rb_tool._load_cfg = lambda: env.cfg
    buf = io.StringIO()
    try:
        code = rb_tool.main(list(argv), stdout=buf)
    finally:
        rb_tool._load_cfg = saved
    out = buf.getvalue()
    assert out.count("\n") == 1, out
    return code, json.loads(out)


def test_rb_tool_plan_apply_and_errors():
    with Env() as env:
        lib = env.lib()
        ids, _ = build_user_like(lib, env.catalog)
        lib.done()
        code, st = _tool(env, "status")
        assert code == 0 and st["writable"], st
        code, err = _tool(env, "frobnicate")
        assert code == 2 and err["error"] == "bad_arguments"
        # zero-change plan: apply only records links, no snapshot, no write
        code, plan = _tool(env, "plan")
        assert code == 0 and plan["summary"]["changes"] == 0
        assert json.loads((env.cfg.paths.db / "rb_plan.json").read_text())["hash"] == plan["hash"]
        sha0 = env.sha()
        code, out = _tool(env, "apply", "--hash", plan["hash"])
        assert code == 0 and out["written"] is False and env.sha() == sha0, out
        links = tag_links.load_links(env.cfg.paths.db / "tag_links.json")
        assert links["tags"]["genre.techno"]["rb_mytag_id"] == ids["genre.techno"]
        assert _tool(env, "snapshots")[1]["snapshots"] == []
        # a rename: refused with a stale hash, then written; ledger 'spot' follows
        for t in env.catalog["tags"]:
            if t["id"] == "genre.techno":
                t["name"] = "Techno (Peak)"
        code, err = _tool(env, "apply", "--hash", plan["hash"])
        assert code == 2 and err["error"] == "plan_changed" and env.sha() == sha0, err
        code, plan = _tool(env, "plan")
        env.procs = {"rekordbox.exe"}
        code, err = _tool(env, "apply", "--hash", plan["hash"])
        assert code == 2 and err["error"] == "rb_running", err
        env.procs = {"explorer.exe"}
        code, out = _tool(env, "apply", "--hash", plan["hash"])
        assert code == 0 and out["written"] and out["files"] == ["master.db"], out
        assert out["ledger_renamed"] == 1
        assert json.loads(env.ledger.read_text())["e:/music/track000.mp3"]["spot"] == ["Techno (Peak)", "Flag - Favorite"]
        assert env.q("SELECT Name FROM djmdMyTag WHERE ID=?", ids["genre.techno"])[0][0] == "Techno (Peak)"
        snaps = _tool(env, "snapshots")[1]["snapshots"]
        assert {s["reason"] for s in snaps} == {"baseline", "tag setup"} and \
            [s for s in snaps if s["reason"] == "baseline"][0]["pinned"]
        links = tag_links.load_links(env.cfg.paths.db / "tag_links.json")
        assert links["tags"]["genre.techno"]["rb_name"] == "Techno (Peak)"


def test_rb_tool_import_check():
    with Env() as env:
        lib = env.lib()
        lib.contents(2, prefix=str(env.tmp / "lib" / "audio").replace("\\", "/"))
        lib.done()
        audio = env.tmp / "lib" / "audio"
        audio.mkdir(parents=True)
        files = [audio / "track000.mp3", audio / "track001.mp3", audio / "new.mp3"]
        for f in files:
            f.write_bytes(b"x")
        c = sqlite3.connect(env.music_db)
        c.executemany("INSERT INTO tracks VALUES (?, '2026-11-01')", [(str(f),) for f in files] +
                      [(str(audio / "deleted.mp3"),)])
        c.commit()
        c.close()
        env.ledger.write_text(json.dumps({str(files[0]): {"spot": [], "last_sync": "2026-11-02"}}))
        code, r = _tool(env, "import-check")
        assert code == 0 and r["counts"] == {"present_analysed": 2, "missing": 1, "not_analysed": 0}, r
        assert r["missing"] == [str(files[2])] and r["expected"] == 3
        code, r = _tool(env, "import-check", "--since-last-tag")
        assert code == 0 and r["expected"] == 2 and r["counts"]["present_analysed"] == 1, r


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
