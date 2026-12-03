#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
rb_safety.py
============
Every STACKS write to the Rekordbox library goes through this module. Pipeline venv
only (needs pyrekordbox 0.4.4 + sqlcipher3); the web server reaches it through
rb_tool.py in a subprocess.

Why it exists: Rekordbox flagged its library as corrupt on the day of an earlier
STACKS tag pass, and the old code wrote straight into the live master.db (over 9P,
in WAL mode, with RB possibly open), bypassed RB's update counter and "self-healed"
open errors by copying a backup over the live file. The rules now:

  * Write only when Rekordbox is provably closed (tasklist.exe must SUCCEED and not
    list rekordbox.exe) and no master.db-wal exists (RB open or crashed).
  * Snapshot first (master.db + playlist XMLs + the paired ledger/music.db), verified
    by opening it read-only and running integrity checks, not just by size.
  * Edit a COPY on WSL ext4 in one transaction, stamp USNs the way RB itself does,
    checkpoint, integrity-check, run invariants, then swap the files in with
    os.replace. A failure anywhere before the swap leaves the live files untouched.
  * Never restore anything silently: restore() needs a typed confirmation.

Public API
----------
  rb_status(cfg) -> dict                      read-only, never writes anything
  check_writable(cfg) -> status dict          raises RbNotWritable(code, message)
  snapshot(cfg, reason, pin=False, ...)       -> manifest dict
  pin_baseline(cfg)                           -> manifest (taken once, kept forever)
  list_snapshots(cfg) / verify_snapshot(dir) / pin_snapshot / unpin_snapshot
  append_spotify_ops(cfg, snapshot_id, ops)   log Spotify adds/removes of a run
  restore(cfg, snapshot_id, *, confirm, restore_ledger=True, restore_music_db=True)
  staged_write(cfg, reason, ...)              context manager -> Rekordbox6Database
  open_readonly(path)                         context manager -> Rekordbox6Database (copy)
  resync_hold(cfg) / set_resync_hold / clear_resync_hold
  signed_int32(id) / unsigned(id)             smart-list ValueLeft <-> MyTag ID

The RB-native write recipe (staged_write)
-----------------------------------------
Measured on a scratch copy of the user's template, where rekordbox 6.8 itself created
95 MyTag rows on 2026-11-30: only djmdMyTag (insert) and agentRegistry changed;
localUpdateCount went 113478 -> 113573 (+95, one per row); each row's rb_local_usn is
the counter value right after its own increment (113479..113573, contiguous, in
creation order); usn stays NULL; created_at == updated_at.
pyrekordbox's own autoincrement_local_update_count() counts every attribute *set*
(a new row with 8 kwargs = 8+ bumps) and its commit() also rewrites unrelated
masterPlaylists6.xml timestamps, so staged_write does its own bookkeeping: a
before_flush hook gives every inserted / really-changed / deleted row of a table with
rb_local_usn exactly one increment, stamps rb_local_usn on inserted/changed rows, and
the counter is written once at commit. Only the XML nodes of playlists that changed
are touched. Write through ORM objects (attribute sets, db.add, db.delete, pyrekordbox
helpers) -- raw SQL UPDATE/DELETE and query.delete() bypass the stamping (the
invariants still catch lost assignments). db.commit() is blocked inside the block;
db.session.commit()/flush() are harmless (only the staged copy is written until exit).
pyrekordbox's create_playlist() deliberately records create+rename (2 bumps); here a
new playlist row gets one, like the MyTag rows RB wrote.

Inside staged_write the yielded db carries `db.stacks` (a StagedWrite) so callers can
declare what is expected once they know it:
    db.stacks.allow_remove_tags(ids)    assignments of these MyTag IDs may be removed
    db.stacks.allow_new_tags(ids)       these new djmdMyTag IDs are planned inserts
    db.stacks.add_invariant(fn)         fn(conn) -> None | str | [str]; conn is a
                                        read-only DB-API connection to the staged DB
    db.stacks.abort()                   leave without writing (no error)
    db.stacks.snapshot_id / .report     the pre-write snapshot / result after exit

Tests / synthetic databases
---------------------------
ENCRYPTED (module flag, default True) selects SQLCipher with pyrekordbox's built-in
key or plain SQLite. Set `rb_safety.ENCRYPTED = False` to work on unencrypted test
DBs. create_synthetic_db(path) builds an empty RB-schema DB (DBVersion 6000,
localUpdateCount) for tests in either mode. STAGE_ROOT (or $STACKS_RB_STAGE_DIR)
overrides where staging copies go (default: the system temp dir = WSL ext4).
_list_windows_processes() is the single process probe; tests replace it.
"""
from __future__ import annotations

import contextlib
import copy
import csv
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from dj_paths import atomic_write_json, to_path

# ── module settings (tests override) ─────────────────────────────────────────
ENCRYPTED = True                    # False = plain-SQLite synthetic test DBs
STAGE_ROOT = None                   # None = $STACKS_RB_STAGE_DIR or tempfile.gettempdir()

RB_FILES = ("masterPlaylists6.xml", "automixPlaylist6.xml", "master.db")   # master.db LAST on swap
SUPPORTED_DB_VERSION = "6000"
DEFAULT_RETENTION = 20
SNAP_DIRNAME = "rb_snapshots"
HOLD_FILENAME = "rb_resync_hold.json"
SPOTIFY_OPS = "spotify_ops.jsonl"
LINKS_NAME = "tag_links.json"
LEDGER_NAME = "sync_ledger.json"
MUSIC_DB_NAME = "music.db"


# ══════════════════════════════════════════════════════════════════════════════
# errors
# ══════════════════════════════════════════════════════════════════════════════
class RbSafetyError(Exception):
    """Base class: `code` is a stable machine-readable string, `message` is for people."""
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def to_dict(self) -> dict:
        return {"error": self.code, "message": self.message}


class RbNotWritable(RbSafetyError):
    """Refused before anything was written. Codes: missing_db, rb_running, check_failed,
    wal_present, version_unsupported, busy, live_changed, confirm_mismatch,
    snapshot_missing, snapshot_invalid, snapshot_failed, no_backup_dir."""


class RbInvariantError(RbSafetyError):
    """The staged copy failed integrity/invariant checks; live files untouched."""
    def __init__(self, problems: list):
        self.problems = list(problems)
        super().__init__("invariant_failed",
                         "STACKS stopped before changing Rekordbox: " + "; ".join(self.problems[:5])
                         + (f" (+{len(self.problems) - 5} more)" if len(self.problems) > 5 else ""))


class RbWriteError(RbSafetyError):
    """The swap itself failed part-way. The live library MAY be mixed; the message names
    the snapshot to restore. Never auto-restored."""


# ══════════════════════════════════════════════════════════════════════════════
# small helpers
# ══════════════════════════════════════════════════════════════════════════════
def signed_int32(id_) -> str:
    """MyTag ID -> the signed 32-bit form RB smart lists store in ValueLeft
    ('3764656634' -> '-530310662'). Idempotent."""
    v = int(id_) & 0xFFFFFFFF
    return str(v - (1 << 32) if v >= (1 << 31) else v)


def unsigned(id_) -> str:
    """Smart-list ValueLeft (signed or not) -> the djmdMyTag.ID string. Idempotent."""
    return str(int(id_) & 0xFFFFFFFF)


def _get(obj, dotted: str, default=None):
    """cfg lookup that works for config.Config, plain dicts and SimpleNamespace fakes."""
    cur = obj
    for part in dotted.split("."):
        if cur is None:
            return default
        if isinstance(cur, dict):
            cur = cur.get(part)
            continue
        try:
            cur = getattr(cur, part)
        except (AttributeError, KeyError):
            return default
    return default if cur is None else cur


def _master_db(cfg):
    fn = getattr(cfg, "rb_master_posix", None)
    if callable(fn):
        p = fn()
        return Path(p) if p else None
    m = _get(cfg, "rekordbox.master_db", "")
    return to_path(m) if m else None


def _cfg_path(cfg, key):
    p = _get(cfg, f"paths.{key}")
    return Path(p) if p else None


def _snap_root(cfg) -> Path:
    b = _cfg_path(cfg, "backups")
    if not b:
        raise RbNotWritable("no_backup_dir", "No backups folder is configured (set the library folder first).")
    return b / SNAP_DIRNAME


def _retention(cfg) -> int:
    try:
        return max(1, int(_get(cfg, "backup.retention", DEFAULT_RETENTION)))
    except (TypeError, ValueError):
        return DEFAULT_RETENTION


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _sha256(path, *, bufsize=1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(bufsize), b""):
            h.update(chunk)
    return h.hexdigest()


def _copy_hashed(src, dst) -> tuple:
    """Copy src -> dst in one pass, fsync, return (sha256, size) of what was read.
    The caller re-hashes dst when it needs proof of what landed on disk."""
    h = hashlib.sha256()
    size = 0
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        for chunk in iter(lambda: fi.read(1 << 20), b""):
            h.update(chunk)
            fo.write(chunk)
            size += len(chunk)
        fo.flush()
        os.fsync(fo.fileno())
    try:
        shutil.copystat(src, dst)
    except OSError:
        pass
    return h.hexdigest(), size


def _slug(reason: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(reason or "").lower()).strip("-")
    return s[:40] or "manual"


def _stage_root() -> str:
    root = STAGE_ROOT or os.environ.get("STACKS_RB_STAGE_DIR") or tempfile.gettempdir()
    os.makedirs(root, exist_ok=True)          # an override folder may not exist yet
    return root


# ══════════════════════════════════════════════════════════════════════════════
# database access (SQLCipher or plain SQLite)
# ══════════════════════════════════════════════════════════════════════════════
def _db_key() -> str:
    """The SQLCipher key pyrekordbox carries. Never logged or stored."""
    try:
        from pyrekordbox.db6.database import BLOB
    except ImportError:                                  # pyrekordbox >= 0.5 layout
        from pyrekordbox.masterdb.database import BLOB   # type: ignore
    from pyrekordbox.utils import deobfuscate
    return deobfuscate(BLOB)


def _rb_db_class():
    try:
        from pyrekordbox.db6 import Rekordbox6Database
    except ImportError:                                  # pyrekordbox >= 0.5 renamed it
        from pyrekordbox.masterdb import MasterDatabase as Rekordbox6Database  # type: ignore
    return Rekordbox6Database


def _tables():
    try:
        from pyrekordbox.db6 import tables
    except ImportError:
        from pyrekordbox.masterdb import tables  # type: ignore
    return tables


def _registry_cls():
    try:
        from pyrekordbox.db6.registry import RekordboxAgentRegistry
    except ImportError:
        from pyrekordbox.masterdb.registry import RekordboxAgentRegistry  # type: ignore
    return RekordboxAgentRegistry


def _connect_raw(path, *, readonly=True):
    """DB-API connection. readonly uses immutable=1: SQLite then takes no locks and
    creates no -wal/-shm/-journal files next to the target (safe on the live file)."""
    if ENCRYPTED:
        from sqlcipher3 import dbapi2 as mod
    else:
        mod = sqlite3
    uri = "file:" + urllib.parse.quote(str(path)) + ("?mode=ro&immutable=1" if readonly else "")
    con = mod.connect(uri, uri=True)
    if ENCRYPTED:
        con.execute(f"PRAGMA key='{_db_key()}'")
    return con


def _open_rekordbox(path, db_dir=None):
    import logging
    cls = _rb_db_class()
    # With an explicit path pyrekordbox's install-dir autodetect is irrelevant, but under
    # WSL it still logs "OS linux not supported!" on every open -- noise in stage logs.
    lg = logging.getLogger("pyrekordbox.config")
    old = lg.level
    lg.setLevel(logging.ERROR)
    try:
        return cls(path=str(path), db_dir=str(db_dir or Path(path).parent), unlock=ENCRYPTED)
    finally:
        lg.setLevel(old)


def create_synthetic_db(path, *, db_version=SUPPORTED_DB_VERSION, local_update_count=1000,
                        wal=True, encrypted=None) -> Path:
    """Empty Rekordbox-6 schema (pyrekordbox's table definitions) + djmdProperty +
    agentRegistry.localUpdateCount. For tests only. Encrypted with pyrekordbox's key
    unless ENCRYPTED/encrypted is False. Also writes an empty masterPlaylists6.xml next
    to it when none exists."""
    global ENCRYPTED
    path = Path(path)
    saved = ENCRYPTED
    if encrypted is not None:
        ENCRYPTED = bool(encrypted)
    try:
        from sqlalchemy import MetaData, create_engine
        tables = _tables()
        if ENCRYPTED:
            from sqlcipher3 import dbapi2 as mod
            engine = create_engine(f"sqlite+pysqlcipher://:{_db_key()}@/{path}?", module=mod)
        else:
            engine = create_engine(f"sqlite:///{path}")
        # pyrekordbox's models mark non-Optional columns NOT NULL; RB's real schema has
        # DEFAULT NULL everywhere except the timestamps. Build a relaxed copy.
        meta = MetaData()
        for t in tables.Base.metadata.sorted_tables:
            t2 = t.to_metadata(meta)
            for c in t2.columns:
                if not c.primary_key and c.name not in ("created_at", "updated_at"):
                    c.nullable = True
        meta.create_all(engine)
        engine.dispose()
        ts = "2026-01-01 00:00:00.000 +00:00"
        con = _connect_raw(path, readonly=False)
        try:
            if wal:
                con.execute("PRAGMA journal_mode=WAL")     # like a live RB library
            con.execute("INSERT INTO djmdProperty (DBID, DBVersion, created_at, updated_at) VALUES (?,?,?,?)",
                        ("1234567890", db_version, ts, ts))
            con.execute("INSERT INTO agentRegistry (registry_id, int_1, created_at, updated_at) VALUES (?,?,?,?)",
                        ("localUpdateCount", int(local_update_count), ts, ts))
            con.commit()
        finally:
            con.close()
    finally:
        ENCRYPTED = saved
    xml = path.parent / "masterPlaylists6.xml"
    if not xml.exists():
        xml.write_text('<?xml version="1.0" encoding="UTF-8"?>\n\n<MASTER_PLAYLIST Version="3.0.0" '
                       'AutomaticSync="0">\n  <PRODUCT Name="rekordbox" Version="6.8.6" Company="Pioneer DJ"/>\n'
                       '  <PLAYLISTS>\n  </PLAYLISTS>\n</MASTER_PLAYLIST>\n', encoding="utf-8")
    return path


# ── state reads ──────────────────────────────────────────────────────────────
_MYTAG_RE = re.compile(r"<CONDITION\b[^>]*>", re.I)


def _attr(tag: str, name: str):
    m = re.search(r'\b' + name + r'="([^"]*)"', tag)
    return m.group(1) if m else None


def smart_list_tag_refs(xml: str) -> list:
    """MyTag IDs (unsigned strings) a smart-list XML references via myTag conditions."""
    out = []
    for cond in _MYTAG_RE.findall(xml or ""):
        if (_attr(cond, "PropertyName") or "").lower() == "mytag":
            v = _attr(cond, "ValueLeft")
            if v not in (None, "") and re.fullmatch(r"-?\d+", v.strip()):
                out.append(unsigned(v.strip()))
    return out


def _alive(col="rb_local_deleted"):
    return f"COALESCE({col}, 0) = 0"


def _db_state(path) -> dict:
    """Everything the invariants compare, read with a fresh read-only connection."""
    con = _connect_raw(path, readonly=True)
    try:
        q = lambda s, *a: con.execute(s, a).fetchall()           # noqa: E731
        st = {}
        r = q("SELECT int_1 FROM agentRegistry WHERE registry_id='localUpdateCount'")
        st["luc"] = int(r[0][0]) if r and r[0][0] is not None else None
        st["mytag_ids"] = {row[0] for row in q(f"SELECT ID FROM djmdMyTag WHERE {_alive()}")}
        st["mytag_count"] = len(st["mytag_ids"])
        st["pairs"] = {(c, t) for c, t in q(f"SELECT ContentID, MyTagID FROM djmdSongMyTag WHERE {_alive()}")}
        st["songmytag_count"] = len(st["pairs"])
        refs = {}
        for pid, name, sl in q(f"SELECT ID, Name, SmartList FROM djmdPlaylist WHERE SmartList IS NOT NULL "
                               f"AND SmartList != '' AND {_alive()}"):
            for ref in smart_list_tag_refs(sl):
                refs.setdefault(ref, []).append(name)
        st["smart_refs"] = refs
        st["unresolved"] = {ref for ref in refs if ref not in st["mytag_ids"]}
        best = 0
        for (t,) in q("SELECT name FROM sqlite_master WHERE type='table'"):
            cols = {c[1] for c in q(f'PRAGMA table_info("{t}")')}
            if "rb_local_usn" in cols:
                m = q(f'SELECT MAX(rb_local_usn) FROM "{t}"')[0][0]
                best = max(best, int(m or 0))
        st["max_row_usn"] = best
        return st
    finally:
        con.close()


def _integrity(path) -> tuple:
    """(integrity_check result, cipher_integrity_check result or None)."""
    con = _connect_raw(path, readonly=True)
    try:
        rows = con.execute("PRAGMA integrity_check").fetchall()
        integ = "ok" if rows == [("ok",)] else "; ".join(str(r[0]) for r in rows[:5])
        cipher = None
        if ENCRYPTED:
            try:
                # Returns one row per bad page; no rows = every page's HMAC verified.
                bad = con.execute("PRAGMA cipher_integrity_check").fetchall()
                cipher = "ok" if not bad else "; ".join(str(r[0]) for r in bad[:5])
            except Exception as e:                      # older SQLCipher: not available
                cipher = f"unavailable ({type(e).__name__})"
        return integ, cipher
    finally:
        con.close()


def _db_meta(path) -> dict:
    """DBVersion, LangPath version, cloud sign-in hint, counts -- read-only, no secrets.
    agentCredentials is only tested for being filled; its values never leave here."""
    out = {"db_version": None, "dbid": None, "lang_version": None, "cloud_signed_in": False,
           "local_update_count": None, "mytag_count": None, "songmytag_count": None}
    con = _connect_raw(path, readonly=True)
    try:
        q = lambda s, *a: con.execute(s, a).fetchall()           # noqa: E731
        r = q("SELECT DBVersion, DBID FROM djmdProperty")
        out["db_version"] = str(r[0][0]) if r and r[0][0] is not None else None
        out["dbid"] = str(r[0][1]) if r and r[0][1] is not None else None     # which library this is
        r = q("SELECT str_1 FROM agentRegistry WHERE registry_id='LangPath'")
        if r and r[0][0]:
            m = re.search(r"rekordbox\s*(\d+(?:\.\d+)+)", str(r[0][0]), re.I)
            out["lang_version"] = m.group(1) if m else None
        r = q("SELECT id_1, str_1, text_1 FROM agentRegistry WHERE registry_id='agentCredentials'")
        out["cloud_signed_in"] = bool(r and any(v not in (None, "") for v in r[0]))
        r = q("SELECT int_1 FROM agentRegistry WHERE registry_id='localUpdateCount'")
        out["local_update_count"] = int(r[0][0]) if r and r[0][0] is not None else None
        out["mytag_count"] = q(f"SELECT COUNT(*) FROM djmdMyTag WHERE {_alive()}")[0][0]
        out["songmytag_count"] = q(f"SELECT COUNT(*) FROM djmdSongMyTag WHERE {_alive()}")[0][0]
    finally:
        con.close()
    return out


def _options_version(master: Path):
    """rekordbox app version from %APPDATA%/Pioneer/rekordboxAgent/storage/options.json
    (app dir = master.db's folder; Pioneer = its parent). Only 'app_ver' is read."""
    opt = master.parent.parent / "rekordboxAgent" / "storage" / "options.json"
    try:
        data = json.loads(opt.read_text(encoding="utf-8"))
        for pair in data.get("options", []):
            if isinstance(pair, (list, tuple)) and len(pair) == 2 and pair[0] == "app_ver":
                return str(pair[1]) or None
    except (OSError, ValueError, AttributeError):
        pass
    return None


# ══════════════════════════════════════════════════════════════════════════════
# status / gate
# ══════════════════════════════════════════════════════════════════════════════
def _list_windows_processes():
    """Lower-cased image names of running Windows processes, or None when the check
    itself failed (then nothing may be written). From WSL psutil only sees Linux
    processes, so this asks tasklist.exe."""
    if os.name == "nt":
        exe = "tasklist"
    else:
        exe = shutil.which("tasklist.exe") or "/mnt/c/Windows/System32/tasklist.exe"
        if not os.path.exists(exe) and not shutil.which("tasklist.exe"):
            return None
    try:
        r = subprocess.run([exe, "/FO", "CSV", "/NH"], capture_output=True, timeout=20,
                           cwd="/mnt/c" if os.path.isdir("/mnt/c") else None)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    text = r.stdout.decode("utf-8", errors="replace")
    names = set()
    for row in csv.reader(io.StringIO(text)):
        if row and row[0].strip():
            names.add(row[0].strip().lower())
    return names or None                    # an empty list means the probe misbehaved


def _rb_processes():
    names = _list_windows_processes()
    if names is None:
        return None, None
    return ("rekordbox.exe" in names), ("rekordboxagent.exe" in names)


def _version_gate(rb_version, db_version) -> tuple:
    """-> (refusal code or None, message, warnings)."""
    warnings = []
    if db_version != SUPPORTED_DB_VERSION:
        return ("version_unsupported",
                f"This Rekordbox library has database version {db_version or 'unknown'}; STACKS only "
                f"writes to Rekordbox 6/7 libraries (version {SUPPORTED_DB_VERSION}).", warnings)
    if not rb_version:
        warnings.append("rb_version_unknown")
        return None, "", warnings
    try:
        major = int(str(rb_version).split(".")[0])
    except ValueError:
        warnings.append("rb_version_unknown")
        return None, "", warnings
    if major < 6:
        return ("version_unsupported",
                f"Rekordbox {rb_version} is too old: STACKS needs Rekordbox 6 or newer.", warnings)
    if major == 7:
        warnings.append("rb7_untested")
    elif major > 7:
        return ("version_unsupported",
                f"Rekordbox {rb_version} is newer than STACKS supports (6 and 7).", warnings)
    return None, "", warnings


_MESSAGES = {
    "missing_db": "Rekordbox library not found at {path}. Check Settings > Rekordbox.",
    "rb_running": "Rekordbox is open. Close it and try again.",
    "check_failed": "STACKS couldn't check whether Rekordbox is running, so it won't write to it.",
    "wal_present": ("Rekordbox didn't close cleanly (master.db-wal is still there). Open Rekordbox, "
                    "close it again, then try again."),
}


def rb_status(cfg) -> dict:
    """Read-only status for the UI. Never creates files next to master.db."""
    master = _master_db(cfg)
    st = {"master_db": str(master) if master else None, "exists": False, "running": None,
          "agent_running": None, "wal_present": False, "rb_version": None, "db_version": None,
          "cloud_signed_in": False, "writable": False, "reason": None, "message": None,
          "warnings": []}
    running, agent = _rb_processes()
    st["running"], st["agent_running"] = running, agent
    if agent:
        st["warnings"].append("agent_running")
    if not master or not master.is_file():
        st["reason"] = "missing_db"
        st["message"] = _MESSAGES["missing_db"].format(path=master or "(not set)")
        return st
    st["exists"] = True
    st["wal_present"] = Path(str(master) + "-wal").exists()
    st["rb_version"] = _options_version(master)
    meta = {}
    try:
        meta = _db_meta(master)
    except Exception as e:
        st["warnings"].append(f"read_failed:{type(e).__name__}")
    st["db_version"] = meta.get("db_version")
    st["cloud_signed_in"] = bool(meta.get("cloud_signed_in"))
    if not st["rb_version"]:
        st["rb_version"] = meta.get("lang_version")
    code, msg, warns = _version_gate(st["rb_version"], st["db_version"])
    st["warnings"] += warns
    if running is None:
        st["reason"] = "check_failed"
    elif running:
        st["reason"] = "rb_running"
    elif st["wal_present"]:
        st["reason"] = "wal_present"
    elif code:
        st["reason"] = code
    if st["reason"]:
        st["message"] = msg if st["reason"] == code else _MESSAGES[st["reason"]]
    st["writable"] = st["reason"] is None
    return st


def check_writable(cfg) -> dict:
    """Raise RbNotWritable unless STACKS may write now; returns the status dict (look at
    its "warnings", e.g. rb7_untested / agent_running) when it may."""
    st = rb_status(cfg)
    if not st["writable"]:
        raise RbNotWritable(st["reason"], st["message"] or st["reason"])
    return st


def _check_closed(cfg, *, need_db=True) -> dict:
    """Restore gate: RB closed + no -wal (the version gate does not apply to going back)."""
    st = rb_status(cfg)
    if need_db and not st["exists"]:
        raise RbNotWritable("missing_db", st["message"])
    for code in ("check_failed", "rb_running", "wal_present"):
        if (code == "check_failed" and st["running"] is None) or \
           (code == "rb_running" and st["running"]) or \
           (code == "wal_present" and st["wal_present"]):
            raise RbNotWritable(code, _MESSAGES[code])
    return st


# ══════════════════════════════════════════════════════════════════════════════
# process lock (one RB write/restore at a time)
# ══════════════════════════════════════════════════════════════════════════════
_LOCK_DEPTH = 0          # re-entrant within this process: snapshot() runs inside restore/staged_write


@contextlib.contextmanager
def _write_lock():
    global _LOCK_DEPTH
    if _LOCK_DEPTH:                              # already held by this process (flock would self-block)
        _LOCK_DEPTH += 1
        try:
            yield
        finally:
            _LOCK_DEPTH -= 1
        return
    path = Path(_stage_root()) / "stacks-rb-write.lock"
    f = open(path, "a+")
    try:
        try:
            import fcntl
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise RbNotWritable("busy", "Another STACKS Rekordbox write is still running.")
        except ImportError:                      # native Windows: best effort, no lock
            pass
        _LOCK_DEPTH = 1
        try:
            yield
        finally:
            _LOCK_DEPTH = 0
    finally:
        f.close()


# ══════════════════════════════════════════════════════════════════════════════
# snapshots
# ══════════════════════════════════════════════════════════════════════════════
def _read_manifest(d: Path):
    try:
        m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
        return m if isinstance(m, dict) else None
    except (OSError, ValueError):
        return None


def _new_snapshot_dir(root: Path, reason: str) -> tuple:
    root.mkdir(parents=True, exist_ok=True)
    base = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}_{_slug(reason)}"
    sid, n = base, 1
    while (root / sid).exists() or (root / (sid + ".partial")).exists():
        n += 1
        sid = f"{base}-{n}"
    tmp = root / (sid + ".partial")
    tmp.mkdir()
    return sid, tmp


def _copy_music_db(src: Path, dst: Path):
    """Consistent copy of the (plain SQLite) music.db via the backup API, even if the
    server has it open."""
    s = sqlite3.connect(f"file:{urllib.parse.quote(str(src))}?mode=ro", uri=True)
    d = sqlite3.connect(str(dst))
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()


def snapshot(cfg, reason, pin=False, ledger=True, music_db=True, spotify_ops=None, *,
             require_ok=True, protect=()) -> dict:
    """Copy the RB library files (+ the paired ledger, tag links and music.db) into
    backups/rb_snapshots/<YYYYmmdd-HHMMSS>_<reason>/, verify, write manifest.json, prune.
    Refuses while RB is running or master.db-wal exists (a copy would miss data).
    require_ok=False (pre-restore) keeps a snapshot even of a damaged/missing library.
    Holds the write lock, so a "Back up now" can't run beside a restore or a swap (it
    could copy a half-swapped library, or prune the backup being restored)."""
    with _write_lock():
        return _snapshot(cfg, reason, pin, ledger, music_db, spotify_ops, require_ok, protect)


def _snapshot(cfg, reason, pin, ledger, music_db, spotify_ops, require_ok, protect) -> dict:
    master = _master_db(cfg)
    have_master = bool(master and master.is_file())
    if require_ok and not have_master:
        raise RbNotWritable("missing_db", _MESSAGES["missing_db"].format(path=master or "(not set)"))
    if have_master and Path(str(master) + "-wal").exists():
        raise RbNotWritable("wal_present", _MESSAGES["wal_present"])
    running, _agent = _rb_processes()
    if running:
        raise RbNotWritable("rb_running", _MESSAGES["rb_running"])

    root = _snap_root(cfg)
    sid, tmp = _new_snapshot_dir(root, reason)
    try:
        files = {}
        if have_master:
            live_dir = master.parent
            for name in RB_FILES:
                src = live_dir / name
                if not src.is_file():
                    continue
                before = src.stat()
                sha, size = _copy_hashed(src, tmp / name)
                after = src.stat()
                if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    raise RbNotWritable("snapshot_failed", f"{name} changed while it was being copied. "
                                        "Close Rekordbox and try again.")
                files[name] = {"sha256": sha, "size": size}
        if ledger:
            lp = _cfg_path(cfg, "ledger")
            if lp and lp.is_file():
                sha, size = _copy_hashed(lp, tmp / LEDGER_NAME)
                files[LEDGER_NAME] = {"sha256": sha, "size": size}
            # Which catalog tag is which RB tag belongs to this library state: without it a
            # restore leaves links pointing at tags the restore gave back to the user.
            dbp = _cfg_path(cfg, "db")
            if dbp and (dbp / LINKS_NAME).is_file():
                sha, size = _copy_hashed(dbp / LINKS_NAME, tmp / LINKS_NAME)
                files[LINKS_NAME] = {"sha256": sha, "size": size}
        if music_db:
            mp = _cfg_path(cfg, "music_db")
            if mp and mp.is_file():
                _copy_music_db(mp, tmp / MUSIC_DB_NAME)
                files[MUSIC_DB_NAME] = {"sha256": _sha256(tmp / MUSIC_DB_NAME),
                                        "size": (tmp / MUSIC_DB_NAME).stat().st_size}
        with open(tmp / SPOTIFY_OPS, "w", encoding="utf-8") as f:
            for op in spotify_ops or []:
                f.write(json.dumps(op, ensure_ascii=False) + "\n")

        manifest = {"id": sid, "reason": str(reason), "created": _now_utc_iso(),
                    "created_ns": time.time_ns(), "pinned": bool(pin),
                    "master_db": str(master) if master else None, "files": files,
                    "rb_version": None, "db_version": None, "local_update_count": None,
                    "mytag_count": None, "songmytag_count": None, "integrity": None,
                    "cipher_integrity": None, "encrypted": ENCRYPTED}
        if "master.db" in files:
            manifest["rb_version"] = _options_version(master)
            try:
                integ, cipher = _integrity(tmp / "master.db")
                meta = _db_meta(tmp / "master.db")
            except Exception as e:
                integ, cipher, meta = f"open failed: {type(e).__name__}: {e}", None, {}
            manifest["integrity"], manifest["cipher_integrity"] = integ, cipher
            manifest["rb_version"] = manifest["rb_version"] or meta.get("lang_version")
            for k in ("db_version", "local_update_count", "mytag_count", "songmytag_count", "dbid"):
                manifest[k] = meta.get(k)
            # Re-hash what is on disk now: proves the copy, not just what was read.
            if _sha256(tmp / "master.db") != files["master.db"]["sha256"]:
                manifest["integrity"] = "sha256 mismatch after copy"
            if require_ok and (manifest["integrity"] != "ok" or
                               (cipher not in (None, "ok") and not str(cipher).startswith("unavailable"))):
                raise RbNotWritable("snapshot_failed",
                                    f"The Rekordbox library failed its check ({manifest['integrity']}); "
                                    "STACKS won't write to it. Nothing was changed.")
        manifest["verified"] = manifest["integrity"] in (None, "ok")
        atomic_write_json(tmp / "manifest.json", manifest)
        final = root / sid
        os.replace(tmp, final)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    _prune(cfg, keep={sid, *protect})
    return manifest


def _all_snapshot_dirs(root: Path) -> list:
    if not root.is_dir():
        return []
    return [d for d in root.iterdir() if d.is_dir() and not d.name.endswith(".partial")
            and (d / "manifest.json").is_file()]


def list_snapshots(cfg) -> list:
    """Manifests, newest first (each has "id", "reason", "created", "pinned", ...)."""
    try:
        root = _snap_root(cfg)
    except RbNotWritable:
        return []
    out = []
    for d in _all_snapshot_dirs(root):
        m = _read_manifest(d)
        if m:
            m["id"] = d.name
            m["size_total"] = sum(int(f.get("size") or 0) for f in m.get("files", {}).values())
            out.append(m)
    # created_ns orders snapshots taken within the same second correctly.
    out.sort(key=lambda m: (m.get("created") or "", m.get("created_ns") or 0, m["id"]), reverse=True)
    return out


def _prune(cfg, keep=None) -> list:
    """Delete the oldest unpinned snapshots beyond backup.retention. Pinned: never;
    `keep` (an id or a set of ids, e.g. the backup being restored): never."""
    keep = {keep} if isinstance(keep, str) else set(keep or ())
    removed = []
    unpinned = [m for m in list_snapshots(cfg) if not m.get("pinned")]
    for m in unpinned[_retention(cfg):]:
        if m["id"] in keep:
            continue
        shutil.rmtree(_snap_root(cfg) / m["id"], ignore_errors=True)
        removed.append(m["id"])
    return removed


_SNAP_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def _snap_dir(cfg, snapshot_id) -> Path:
    """The folder of one snapshot; ids come from the UI, so no path tricks."""
    sid = str(snapshot_id or "")
    if not _SNAP_ID_RE.fullmatch(sid) or ".." in sid or sid.endswith(".partial"):
        raise RbNotWritable("snapshot_missing", f"Backup {sid or '(none)'} not found.")
    return _snap_root(cfg) / sid


def _set_pinned(cfg, snapshot_id, pinned: bool) -> dict:
    d = _snap_dir(cfg, snapshot_id)
    m = _read_manifest(d)
    if not m:
        raise RbNotWritable("snapshot_missing", f"Backup {snapshot_id} not found.")
    m["pinned"] = bool(pinned)
    atomic_write_json(d / "manifest.json", m)
    return m


def pin_snapshot(cfg, snapshot_id) -> dict:
    return _set_pinned(cfg, snapshot_id, True)


def unpin_snapshot(cfg, snapshot_id) -> dict:
    """E.g. once the user confirmed a restore went fine, the pre-restore copy may rotate out."""
    return _set_pinned(cfg, snapshot_id, False)


def pin_baseline(cfg) -> dict:
    """The pinned 'baseline' snapshot, taken the first time RB sync is enabled and kept
    forever. Returns the existing one when there already is one."""
    for m in list_snapshots(cfg):
        if m.get("reason") == "baseline" and m.get("pinned"):
            return m
    return snapshot(cfg, "baseline", pin=True)


def verify_snapshot(snap_dir) -> tuple:
    """(ok, problems): manifest present, every file's size + sha256 match, master.db opens
    read-only, integrity_check (and cipher_integrity_check) ok, counts match."""
    d = Path(snap_dir)
    problems = []
    m = _read_manifest(d)
    if not m:
        return False, ["manifest.json missing or unreadable"]
    files = m.get("files") or {}
    for name, info in files.items():
        p = d / name
        if not p.is_file():
            problems.append(f"{name} missing")
            continue
        if p.stat().st_size != info.get("size"):
            problems.append(f"{name} size differs")
            continue
        if _sha256(p) != info.get("sha256"):
            problems.append(f"{name} checksum differs")
    if "master.db" in files and (d / "master.db").is_file() and not problems:
        try:
            integ, cipher = _integrity(d / "master.db")
            if integ != "ok":
                problems.append(f"master.db integrity: {integ}")
            if cipher not in (None, "ok") and not str(cipher).startswith("unavailable"):
                problems.append(f"master.db cipher integrity: {cipher}")
            meta = _db_meta(d / "master.db")
            for k in ("local_update_count", "mytag_count", "songmytag_count", "db_version"):
                if m.get(k) is not None and meta.get(k) != m.get(k):
                    problems.append(f"master.db {k} {meta.get(k)} != manifest {m.get(k)}")
        except Exception as e:
            problems.append(f"master.db can't be opened: {type(e).__name__}: {e}")
    elif "master.db" not in files:
        problems.append("snapshot has no master.db")
    return (not problems), problems


def append_spotify_ops(cfg, snapshot_id, ops) -> int:
    """Append Spotify adds/removes (dicts) of the run that took this snapshot to its
    spotify_ops.jsonl (not part of the checksummed files; it grows during the run)."""
    p = _snap_dir(cfg, snapshot_id) / SPOTIFY_OPS
    if not p.parent.is_dir():
        raise RbNotWritable("snapshot_missing", f"Backup {snapshot_id} not found.")
    n = 0
    with open(p, "a", encoding="utf-8") as f:
        for op in ops:
            f.write(json.dumps(op, ensure_ascii=False) + "\n")
            n += 1
        f.flush()
        os.fsync(f.fileno())
    return n


# ── resync hold (after a restore the next p03 run must preview + be confirmed) ──
def _hold_path(cfg):
    d = _cfg_path(cfg, "db")
    return d / HOLD_FILENAME if d else None


def resync_hold(cfg):
    p = _hold_path(cfg)
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p and p.is_file() else None
    except (OSError, ValueError):
        return {"created": None, "snapshot_id": None, "note": "unreadable hold file"}


def set_resync_hold(cfg, snapshot_id, pre_restore_id=None) -> dict:
    hold = {"created": _now_utc_iso(), "snapshot_id": snapshot_id, "pre_restore_id": pre_restore_id,
            "note": "Rekordbox was restored from a backup. Preview the next tag run before applying it."}
    p = _hold_path(cfg)
    if p:
        atomic_write_json(p, hold)
    return hold


def clear_resync_hold(cfg) -> bool:
    p = _hold_path(cfg)
    if p and p.is_file():
        p.unlink()
        return True
    return False


# ══════════════════════════════════════════════════════════════════════════════
# restore
# ══════════════════════════════════════════════════════════════════════════════
def _replace_from(src: Path, dst: Path, suffix: str) -> str:
    """Copy src next to dst as dst+suffix, check its sha256, then os.replace (atomic on
    one filesystem). Returns the sha."""
    tmp = dst.parent / (dst.name + suffix)
    sha, _ = _copy_hashed(src, tmp)
    if _sha256(tmp) != sha:
        tmp.unlink(missing_ok=True)
        raise RbWriteError("copy_failed", f"Copying {dst.name} produced a different file; nothing replaced.")
    return sha


def restore(cfg, snapshot_id, *, confirm: str, restore_ledger=True, restore_music_db=True) -> dict:
    """Put a snapshot back. Needs confirm == snapshot_id, RB closed and no -wal. Takes a
    pinned 'pre-restore' snapshot first, swaps the files via temp copies in the same
    folder + os.replace, re-verifies, and sets db/rb_resync_hold.json."""
    if confirm != snapshot_id:
        raise RbNotWritable("confirm_mismatch", "Type the backup name exactly to confirm the restore.")
    snap = _snap_dir(cfg, snapshot_id)
    if not _read_manifest(snap):
        raise RbNotWritable("snapshot_missing", f"Backup {snapshot_id} not found.")
    master = _master_db(cfg)
    if not master:
        raise RbNotWritable("missing_db", _MESSAGES["missing_db"].format(path="(not set)"))
    report = {"restored": snapshot_id, "pre_restore_snapshot": None, "files": [], "ledger_restored": False,
              "music_db_restored": False, "warnings": [], "cloud_signed_in": False}
    with _write_lock():
        st = _check_closed(cfg, need_db=False)
        report["cloud_signed_in"] = bool(st.get("cloud_signed_in"))
        ok, problems = verify_snapshot(snap)
        if not ok:
            raise RbNotWritable("snapshot_invalid", "This backup failed its check: " + "; ".join(problems))
        man = _read_manifest(snap)
        # A backup of another Rekordbox library (e.g. made on the other PC that shares the
        # library drive) must never replace this PC's library.
        if man.get("dbid") and master.is_file():
            try:
                live_id = _db_meta(master).get("dbid")
            except Exception:                            # noqa: BLE001 -- damaged live DB: allow
                live_id = None
            if live_id and live_id != man["dbid"]:
                raise RbNotWritable("snapshot_other_library",
                                    "This backup belongs to a different Rekordbox library (another PC?). "
                                    "STACKS won't put it over this one.")
        pre = snapshot(cfg, "pre-restore", pin=True, ledger=restore_ledger, music_db=restore_music_db,
                       require_ok=False, protect={snapshot_id})
        report["pre_restore_snapshot"] = pre["id"]

        live_dir = master.parent
        live_dir.mkdir(parents=True, exist_ok=True)
        names = [n for n in RB_FILES if n in man["files"]]
        staged = []
        try:
            for n in names:
                _replace_from(snap / n, live_dir / n, ".stacks-restore")
                staged.append(n)
            _check_closed(cfg, need_db=False)                # RB not reopened meanwhile
        except BaseException:
            for n in staged:
                (live_dir / (n + ".stacks-restore")).unlink(missing_ok=True)
            raise
        done = []
        try:
            for n in names:                                  # master.db last
                os.replace(live_dir / (n + ".stacks-restore"), live_dir / n)
                done.append(n)
        except OSError as e:
            raise RbWriteError("restore_partial",
                               f"Restore stopped part-way ({e}); replaced: {', '.join(done) or 'nothing'}. "
                               f"Your previous state is in backup {pre['id']}.")
        report["files"] = done
        problems = [f"{n} differs from the backup after restoring" for n in done
                    if _sha256(live_dir / n) != man["files"][n]["sha256"]]
        try:
            integ, _cipher = _integrity(master)
        except Exception as e:
            integ = f"can't open: {type(e).__name__}"
        if integ != "ok":
            problems.append(f"master.db integrity after restore: {integ}")
        report["verified"] = not problems
        report["warnings"] += problems

        if restore_ledger and LEDGER_NAME in man["files"]:
            lp = _cfg_path(cfg, "ledger")
            if lp:
                _replace_from(snap / LEDGER_NAME, lp, ".stacks-restore")
                os.replace(lp.parent / (lp.name + ".stacks-restore"), lp)
                report["ledger_restored"] = True
        if LINKS_NAME in man["files"]:
            # The Rekordbox side of the tag links goes back with the library (which RB tag
            # is which catalog tag); the Spotify side stays -- Spotify isn't restored.
            dbp = _cfg_path(cfg, "db")
            if dbp:
                try:
                    import tag_links as _tl
                    old = json.loads((snap / LINKS_NAME).read_text(encoding="utf-8"))

                    def _merge(cur, old=old):
                        for tid, ent in (old.get("tags") or {}).items():
                            e = _tl.tag_entry(cur, tid)
                            for f in ("rb_mytag_id", "rb_name", "rb_smart_id", "rb_smart_name"):
                                e[f] = (ent or {}).get(f)
                        for tid, e in (cur.get("tags") or {}).items():
                            if tid not in (old.get("tags") or {}):      # linked after that backup
                                for f in ("rb_mytag_id", "rb_name", "rb_smart_id", "rb_smart_name"):
                                    e[f] = None
                        for k in ("groups", "rb_folders", "rb_extra_lists"):
                            cur[k] = copy.deepcopy(old.get(k) or {})
                        return cur
                    _tl.update_links(dbp / LINKS_NAME, _merge)
                    report["links_restored"] = True
                except (OSError, ValueError) as e:
                    report["warnings"].append(f"links_not_restored: {e}")
        if restore_music_db and MUSIC_DB_NAME in man["files"]:
            mp = _cfg_path(cfg, "music_db")
            if mp:
                # The backup API writes through SQLite's own locking/journal, so a server
                # holding music.db open can't see a half-swapped file.
                s = sqlite3.connect(f"file:{urllib.parse.quote(str(snap / MUSIC_DB_NAME))}?mode=ro", uri=True)
                d = sqlite3.connect(str(mp), timeout=30)
                try:
                    s.backup(d)
                    report["music_db_restored"] = True
                except sqlite3.Error as e:
                    # Rekordbox is already restored; say so instead of failing the whole restore.
                    report["warnings"].append(f"music_db_not_restored: {e}")
                finally:
                    d.close()
                    s.close()
        try:
            with open(snap / SPOTIFY_OPS, encoding="utf-8") as f:
                report["spotify_ops"] = sum(1 for line in f if line.strip())
        except OSError:
            report["spotify_ops"] = 0
        set_resync_hold(cfg, snapshot_id, pre["id"])
        if report["cloud_signed_in"]:
            report["warnings"].append("cloud_signed_in")
    return report


# ══════════════════════════════════════════════════════════════════════════════
# read-only open (previews, import checks)
# ══════════════════════════════════════════════════════════════════════════════
@contextlib.contextmanager
def open_readonly(path):
    """Open a COPY of master.db (+ -wal if RB is open, + playlist XMLs) with pyrekordbox.
    Nothing done to the yielded db can reach the original."""
    src = Path(path)
    if not src.is_file():
        raise RbNotWritable("missing_db", _MESSAGES["missing_db"].format(path=src))
    tmpd = Path(tempfile.mkdtemp(prefix="stacks-rb-ro-", dir=_stage_root()))
    db = None
    try:
        shutil.copyfile(src, tmpd / "master.db")
        wal = Path(str(src) + "-wal")
        if wal.is_file():                    # RB open: include its pending pages (best effort)
            shutil.copyfile(wal, tmpd / "master.db-wal")
        for name in RB_FILES[:2]:
            if (src.parent / name).is_file():
                shutil.copyfile(src.parent / name, tmpd / name)
        db = _open_rekordbox(tmpd / "master.db", db_dir=tmpd)
        yield db
    finally:
        if db is not None:
            try:
                db.session.rollback()
                db.close()
                db.engine.dispose()
            except Exception:
                pass
        shutil.rmtree(tmpd, ignore_errors=True)


# ══════════════════════════════════════════════════════════════════════════════
# staged write
# ══════════════════════════════════════════════════════════════════════════════
class StagedWrite:
    """Bookkeeping for one staged_write (available as db.stacks)."""

    def __init__(self, db, cfg, manifest, status, stage: Path, before: dict,
                 allowed_remove_tag_ids=(), new_tag_ids=(), invariants=()):
        self.db = db
        self.cfg = cfg
        self.snapshot = manifest
        self.snapshot_id = manifest["id"]
        self.status = status
        self.stage = stage
        self.before = before
        self.allowed_remove = {unsigned(i) for i in allowed_remove_tag_ids}
        self.new_tags = {str(i) for i in new_tag_ids}
        self.invariants = list(invariants)
        self.report = None
        self._aborted = False
        self._counter = 0                 # localUpdateCount increments so far
        self._seen = {}                   # id(obj) -> [obj, usn]
        self._deleted = {}                # id(obj) -> obj
        self._listener = None

    # caller API ---------------------------------------------------------------
    def allow_remove_tags(self, ids):
        self.allowed_remove |= {unsigned(i) for i in ids}

    def allow_new_tags(self, ids):
        self.new_tags |= {str(i) for i in ids}

    def add_invariant(self, fn):
        self.invariants.append(fn)

    def abort(self):
        self._aborted = True

    @property
    def usn_before(self):
        return self.before["luc"]

    # USN stamping ---------------------------------------------------------------
    def _install(self):
        from sqlalchemy import event
        reg_cls = _registry_cls()

        def before_flush(session, flush_context, instances):
            # pyrekordbox's update buffer records the order rows were touched in.
            order = {}
            for i, item in enumerate(list(reg_cls.__update_sequence__)):
                inst = item[0]
                for x in (inst if isinstance(inst, list) else [inst]):
                    order.setdefault(id(x), i)
            big = 1 << 60
            batch = []
            for k, obj in enumerate(session.new):
                batch.append((order.get(id(obj), big), k, "new", obj))
            for k, obj in enumerate(session.dirty):
                if session.is_modified(obj, include_collections=False):
                    batch.append((order.get(id(obj), big), k, "dirty", obj))
            for k, obj in enumerate(session.deleted):
                batch.append((order.get(id(obj), big), k, "deleted", obj))
            batch.sort(key=lambda b: (b[0], b[1]))
            with reg_cls.disabled():
                for _o, _k, kind, obj in batch:
                    if not hasattr(type(obj), "rb_local_usn"):
                        continue                    # agentRegistry, djmdProperty, ...
                    key = id(obj)
                    if kind == "deleted":
                        if key not in self._deleted:
                            self._counter += 1
                            self._deleted[key] = obj
                        continue
                    if key not in self._seen:
                        self._counter += 1
                        self._seen[key] = [obj, self.usn_before + self._counter]
                    usn = self._seen[key][1]
                    if getattr(obj, "rb_local_usn", None) != usn:
                        obj.rb_local_usn = usn

        event.listen(self.db.session, "before_flush", before_flush)
        self._listener = before_flush

    def _uninstall(self):
        if self._listener is not None and self.db.session is not None:
            from sqlalchemy import event
            try:
                event.remove(self.db.session, "before_flush", self._listener)
            except Exception:
                pass
        self._listener = None

    def _commit(self) -> bool:
        """One transaction: flush (stamps), bump localUpdateCount once, commit, sync the
        XML nodes of changed playlists. False = nothing to write."""
        tables = _tables()
        s = self.db.session
        s.flush()
        px = getattr(self.db, "playlist_xml", None)
        xml_changed = bool(px is not None and px.modified)
        if self._counter == 0 and not xml_changed:
            s.rollback()
            return False
        reg = s.query(tables.AgentRegistry).filter(tables.AgentRegistry.registry_id == "localUpdateCount").one()
        with _registry_cls().disabled():
            reg.int_1 = self.usn_before + self._counter
        s.commit()
        self.db.registry.clear_buffer()
        if px is not None:
            for obj, _usn in self._seen.values():
                if isinstance(obj, tables.DjmdPlaylist):
                    node = px.get(obj.ID)
                    if node is not None and obj.updated_at is not None and \
                            abs((obj.updated_at - node["Timestamp"]).total_seconds()) > 1:
                        px.update(obj.ID, updated_at=obj.updated_at)
            if px.modified:
                px.save()
        return True

    def _close_db(self):
        from sqlalchemy import text
        self._uninstall()
        db = self.db
        if db.session is not None:
            try:
                db.session.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
                db.session.commit()
            except Exception:
                db.session.rollback()
            db.close()
        db.engine.dispose()

    def _discard(self):
        self._uninstall()
        db = self.db
        try:
            if db.session is not None:
                db.session.rollback()
                db.close()
        except Exception:
            pass
        try:
            db.engine.dispose()
        except Exception:
            pass
        try:
            _registry_cls().clear_buffer()
        except Exception:
            pass

    # checks -----------------------------------------------------------------
    def _check(self) -> tuple:
        path = self.stage / "master.db"
        problems = []
        wal = Path(str(path) + "-wal")
        if wal.exists() and wal.stat().st_size > 0:
            problems.append("staged master.db still has an un-checkpointed -wal")
        integ, cipher = _integrity(path)
        if integ != "ok":
            problems.append(f"integrity_check: {integ}")
        if cipher not in (None, "ok") and not str(cipher).startswith("unavailable"):
            problems.append(f"cipher_integrity_check: {cipher}")
        b, a = self.before, _db_state(path)

        gone = b["mytag_ids"] - a["mytag_ids"]
        if gone:
            problems.append(f"{len(gone)} My Tag(s) would disappear (IDs {sorted(gone)[:5]})")
        new = a["mytag_ids"] - b["mytag_ids"]
        unplanned = new - self.new_tags
        if unplanned:
            problems.append(f"{len(unplanned)} unplanned new My Tag row(s) (IDs {sorted(unplanned)[:5]})")

        removed = b["pairs"] - a["pairs"]
        bad = {}
        for _content, tag in removed:
            if tag not in self.allowed_remove:
                bad[tag] = bad.get(tag, 0) + 1
        if bad:
            desc = ", ".join(f"tag {t}: {n}" for t, n in sorted(bad.items())[:5])
            problems.append(f"{sum(bad.values())} tag assignment(s) outside the allowed set would be removed ({desc})")

        newly_broken = a["unresolved"] - b["unresolved"]
        if newly_broken:
            lists = sorted({n for r in newly_broken for n in a["smart_refs"].get(r, [])})
            problems.append(f"smart playlist(s) {lists[:5]} would point at missing tags {sorted(newly_broken)[:5]}")

        expect = (b["luc"] or 0) + self._counter
        if a["luc"] != expect:
            problems.append(f"localUpdateCount is {a['luc']}, expected {expect}")
        if b["max_row_usn"] <= (b["luc"] or 0) and a["max_row_usn"] > (a["luc"] or 0):
            problems.append(f"a row USN ({a['max_row_usn']}) is above localUpdateCount ({a['luc']})")

        if self.invariants:
            con = _connect_raw(path, readonly=True)
            try:
                for fn in self.invariants:
                    name = getattr(fn, "__name__", "invariant")
                    try:
                        r = fn(con)
                    except Exception as e:
                        problems.append(f"{name}: {type(e).__name__}: {e}")
                        continue
                    if isinstance(r, str) and r:
                        problems.append(f"{name}: {r}")
                    elif isinstance(r, (list, tuple)):
                        problems += [f"{name}: {x}" for x in r if x]
                    elif r is False:
                        problems.append(f"{name} failed")
            finally:
                con.close()
        summary = {"mytags_added": len(new), "assignments_added": len(a["pairs"] - b["pairs"]),
                   "assignments_removed": len(removed), "usn_before": b["luc"], "usn_after": a["luc"],
                   "rows_changed": self._counter}
        return problems, summary

    # swap ---------------------------------------------------------------------
    def _swap(self, master: Path) -> list:
        live_dir = master.parent
        sfiles = self.snapshot["files"]
        # 1. The live files must still be exactly what was snapshotted and staged.
        for n in RB_FILES:
            live = live_dir / n
            if (n in sfiles) != live.is_file() or (live.is_file() and _sha256(live) != sfiles[n]["sha256"]):
                raise RbNotWritable("live_changed", "The Rekordbox library changed while STACKS was working "
                                    f"({n}). Nothing was written; run it again.")
        # 2. Only files that actually changed are copied back.
        changed = []
        for n in RB_FILES:
            p = self.stage / n
            if p.is_file() and (n not in sfiles or _sha256(p) != sfiles[n]["sha256"]):
                changed.append(n)
        if not changed:
            return []
        made = []
        try:
            shas = {}
            for n in changed:
                shas[n] = _replace_from(self.stage / n, live_dir / n, ".stacks-new")
                made.append(n)
            # 3. Re-check right before the swap: RB must still be closed, no -wal.
            check_writable(self.cfg)
        except BaseException:
            for n in made:
                (live_dir / (n + ".stacks-new")).unlink(missing_ok=True)
            raise
        done = []
        try:
            for n in changed:                                 # master.db last (RB_FILES order)
                os.replace(live_dir / (n + ".stacks-new"), live_dir / n)
                done.append(n)
        except OSError as e:
            for n in changed:
                (live_dir / (n + ".stacks-new")).unlink(missing_ok=True)
            raise RbWriteError("swap_partial",
                               f"Writing to Rekordbox stopped part-way ({e}); replaced: "
                               f"{', '.join(done) or 'nothing'}. Restore backup {self.snapshot_id} "
                               "in Settings > Rekordbox > Backups before opening Rekordbox.")
        for n in done:
            if _sha256(live_dir / n) != shas[n]:
                raise RbWriteError("swap_verify",
                                   f"{n} in the Rekordbox folder doesn't match what STACKS wrote. Restore "
                                   f"backup {self.snapshot_id} in Settings > Rekordbox > Backups.")
        return done


@contextlib.contextmanager
def staged_write(cfg, reason, *, allowed_remove_tag_ids=(), new_tag_ids=(), invariants=(),
                 snapshot_ledger=True, snapshot_music_db=True):
    """Context manager: check_writable -> snapshot(reason) -> copy to an ext4 staging
    dir -> yield an open Rekordbox6Database on the copy (db.stacks = StagedWrite).
    Normal exit: one RB-native commit, checkpoint, integrity + invariants, re-check RB
    closed, copy back as *.stacks-new, sha256, os.replace. Exception: the staging copy
    is thrown away and the live files are untouched (the exception propagates).
    The result is in db.stacks.report afterwards."""
    master = _master_db(cfg)
    with _write_lock():
        status = check_writable(cfg)
        manifest = snapshot(cfg, reason, ledger=snapshot_ledger, music_db=snapshot_music_db)
        snap_dir = _snap_root(cfg) / manifest["id"]
        stage = Path(tempfile.mkdtemp(prefix="stacks-rb-stage-", dir=_stage_root()))
        guard = None
        try:
            # Stage from the verified snapshot copy, so staged == snapshot byte for byte.
            for n in RB_FILES:
                if (snap_dir / n).is_file():
                    shutil.copyfile(snap_dir / n, stage / n)
            before = _db_state(stage / "master.db")
            if before["luc"] is None:
                raise RbNotWritable("version_unsupported",
                                    "This Rekordbox library has no update counter; STACKS won't write to it.")
            _registry_cls().clear_buffer()
            db = _open_rekordbox(stage / "master.db", db_dir=stage)
            guard = StagedWrite(db, cfg, manifest, status, stage, before,
                                allowed_remove_tag_ids, new_tag_ids, invariants)
            guard._install()
            db.stacks = guard

            def _no_commit(*_a, **_k):
                # pyrekordbox's commit() bumps localUpdateCount once per attribute set and
                # rewrites unrelated playlist XML timestamps; staged_write commits on exit.
                raise RuntimeError("Don't call db.commit() inside rb_safety.staged_write; "
                                   "leaving the with-block commits (db.session.commit() is fine).")
            db.commit = _no_commit
            yield db
            if guard._aborted:
                guard._discard()
                guard.report = {"snapshot_id": manifest["id"], "written": False, "reason": "aborted",
                                "files": [], "warnings": status.get("warnings", [])}
                return
            wrote = guard._commit()
            guard._close_db()
            if not wrote:
                guard.report = {"snapshot_id": manifest["id"], "written": False, "reason": "no_changes",
                                "files": [], "warnings": status.get("warnings", [])}
                return
            problems, summary = guard._check()
            if problems:
                raise RbInvariantError(problems)
            files = guard._swap(master)
            guard.report = dict(summary, snapshot_id=manifest["id"], written=bool(files), files=files,
                                warnings=status.get("warnings", []))
        except BaseException:
            if guard is not None:
                guard._discard()
            raise
        finally:
            shutil.rmtree(stage, ignore_errors=True)
