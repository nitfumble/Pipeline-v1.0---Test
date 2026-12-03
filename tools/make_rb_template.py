#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tools/make_rb_template.py <master.db> [-o assets/rb_mytag_template.json]
=========================================================================
Turns a Rekordbox library in which rekordbox ITSELF recently created My Tag rows into
assets/rb_mytag_template.json: the row recipe rb_tags.py follows when it has to add a
My Tag (field formats, constant values, USN rule, group layout, slot capacity).

Why: an earlier STACKS tag pass wrote rows that did not follow rekordbox's numbering,
and rekordbox flagged its library as corrupt that day. Rather than guess, STACKS copies
what rekordbox does. The newest rows whose rb_local_usn values run contiguously up to
agentRegistry.localUpdateCount are rows rekordbox wrote in its last session; every
claim in the template is checked against those rows, and the tool refuses when there
are none (a library STACKS wrote last proves nothing).

The output holds NO library data: no tag names, no IDs, no track data, no UUIDs --
only formats ("uint32_decimal_string"), constants (Attribute 0) and counts.

Run it on a COPY of the library (it only reads, with SQLite immutable=1, but a copy is
the habit). Pipeline venv (needs sqlcipher3 + pyrekordbox for the key).
"""
import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import rb_safety  # noqa: E402

TEMPLATE_VERSION = 1
DEFAULT_OUT = ROOT / "assets" / "rb_mytag_template.json"
TS_RE = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3} \+00:00")
UUID4_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
STATUS_COLS = ("rb_data_status", "rb_local_data_status", "rb_local_deleted", "rb_local_synced")


class TemplateError(Exception):
    pass


def _is_plain_sqlite(path) -> bool:
    with open(path, "rb") as f:
        return f.read(16) == b"SQLite format 3\x00"


def _rows(con, sql, *args):
    cur = con.execute(sql, args)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _native_batch(tag_rows, luc):
    """Tag rows whose rb_local_usn run contiguously down from localUpdateCount: the rows
    rekordbox wrote in its newest session (it bumps the counter once per row)."""
    by_usn = {r["rb_local_usn"]: r for r in tag_rows if isinstance(r["rb_local_usn"], int)}
    out, u = [], luc
    while u in by_usn:
        out.append(by_usn[u])
        u -= 1
    return list(reversed(out))                    # creation order


def _const_or_fail(rows, col):
    vals = {r[col] for r in rows}
    if len(vals) != 1:
        raise TemplateError(f"native rows disagree on {col}: {len(vals)} different values")
    return next(iter(vals))


def build_template(con) -> dict:
    cols = [dict(name=c[1], type=c[2], notnull=bool(c[3]), default=c[4], pk=bool(c[5]))
            for c in con.execute("PRAGMA table_info(djmdMyTag)").fetchall()]
    if not cols:
        raise TemplateError("no djmdMyTag table: not a Rekordbox 6/7 library")
    luc = con.execute("SELECT int_1 FROM agentRegistry WHERE registry_id='localUpdateCount'").fetchone()
    if not luc or luc[0] is None:
        raise TemplateError("no localUpdateCount in agentRegistry")
    luc = int(luc[0])
    dbv = con.execute("SELECT DBVersion FROM djmdProperty").fetchone()
    lang = con.execute("SELECT str_1 FROM agentRegistry WHERE registry_id='LangPath'").fetchone()
    rbv = None
    if lang and lang[0]:
        m = re.search(r"rekordbox\s*(\d+(?:\.\d+)+)", str(lang[0]), re.I)
        rbv = m.group(1) if m else None

    alive = "COALESCE(rb_local_deleted, 0) = 0"
    groups = _rows(con, f"SELECT * FROM djmdMyTag WHERE Attribute = 1 AND ParentID = 'root' AND {alive}")
    tags = _rows(con, f"SELECT * FROM djmdMyTag WHERE Attribute = 0 AND {alive}")
    native = _native_batch(tags, luc)
    if not native:
        raise TemplateError("no rows written by rekordbox itself (the newest My Tag rows don't end at "
                            "localUpdateCount). Create a few tags in rekordbox, close it, and run this "
                            "on a copy of that library.")

    # ── tag rows: check every claim against the native rows ──
    tag_row = {}
    for r in native:
        if not re.fullmatch(r"[1-9]\d*", str(r["ID"])) or int(r["ID"]) >= 1 << 32:
            raise TemplateError("a native tag ID is not an unsigned 32-bit decimal string")
    tag_row["ID"] = {"format": "uint32_decimal_string", "random": True, "unique": True,
                     "observed_min_bits": min(int(r["ID"]).bit_length() for r in native),
                     "observed_max_bits": max(int(r["ID"]).bit_length() for r in native)}
    # Seq: each native row continued its group's 1..n run without gaps.
    by_parent = {}
    for r in tags:
        by_parent.setdefault(r["ParentID"], []).append(r["Seq"])
    for p in {r["ParentID"] for r in native}:
        seqs = sorted(s for s in by_parent[p] if s is not None)
        if seqs != list(range(1, len(seqs) + 1)):
            raise TemplateError("Seq numbers of a group are not 1..n without gaps")
        nat = sorted(r["Seq"] for r in native if r["ParentID"] == p)
        if nat != list(range(nat[0], nat[0] + len(nat))) or nat[-1] != len(seqs):
            raise TemplateError("native rows were not appended at the end of their group")
    tag_row["Seq"] = {"format": "append_contiguous_per_parent", "start": 1}
    tag_row["Name"] = {"format": "text"}
    tag_row["Attribute"] = {"value": _const_or_fail(native, "Attribute")}
    group_ids = {g["ID"] for g in groups}
    if not all(r["ParentID"] in group_ids for r in native):
        raise TemplateError("a native tag row's ParentID is not a group row")
    tag_row["ParentID"] = {"format": "group_id"}
    if not all(isinstance(r["UUID"], str) and UUID4_RE.fullmatch(r["UUID"]) for r in native):
        raise TemplateError("a native tag UUID is not a lowercase v4 UUID")
    if len({r["UUID"] for r in native}) != len(native):
        raise TemplateError("native tag UUIDs are not unique")
    tag_row["UUID"] = {"format": "uuid4_lowercase", "unique": True}
    for c in STATUS_COLS + ("usn",):
        tag_row[c] = {"value": _const_or_fail(native, c)}
    usns = [r["rb_local_usn"] for r in native]
    if usns != list(range(luc - len(native) + 1, luc + 1)):
        raise TemplateError("native rb_local_usn values are not contiguous up to localUpdateCount")
    tag_row["rb_local_usn"] = {"format": "local_update_count_after_increment"}
    if not all(isinstance(r["created_at"], str) and TS_RE.fullmatch(r["created_at"]) for r in native):
        raise TemplateError("a native created_at is not 'YYYY-MM-DD HH:MM:SS.mmm +00:00'")
    tag_row["created_at"] = {"format": "utc_ms", "pattern": "YYYY-MM-DD HH:MM:SS.mmm +00:00",
                             "regex": TS_RE.pattern}
    if not all(r["updated_at"] == r["created_at"] for r in native):
        raise TemplateError("native rows have updated_at != created_at")
    tag_row["updated_at"] = {"format": "same_as_created_at"}
    known = set(tag_row)
    extra = [c["name"] for c in cols if c["name"] not in known]
    if extra:
        raise TemplateError(f"djmdMyTag has columns this template doesn't describe: {extra}")

    # ── group rows (layout only; their recipe is NOT proven rekordbox-native) ──
    group_row = {"experimental": True,
                 "note": "Group rows of the source library may not have been written by rekordbox; "
                         "STACKS only creates a group when a library has fewer than max_groups."}
    if groups:
        same = all(str(g["ID"]) == str(g["UUID"]) for g in groups)
        small = all(re.fullmatch(r"[1-9]\d?", str(g["ID"])) for g in groups)
        group_row["ID"] = {"format": "small_int_string" if small else "unknown"}
        group_row["UUID"] = {"format": "same_as_ID" if same else "unknown"}
        group_row["Seq"] = {"format": "same_as_ID" if all(str(g["Seq"]) == str(g["ID"]) for g in groups)
                            else "unknown"}
        group_row["Attribute"] = {"value": _const_or_fail(groups, "Attribute")}
        group_row["ParentID"] = {"value": _const_or_fail(groups, "ParentID")}
        for c in STATUS_COLS + ("usn",):
            group_row[c] = {"value": _const_or_fail(groups, c)}
    counts = sorted(len(v) for k, v in by_parent.items() if k in group_ids)

    # ── song-tag rows rekordbox wrote itself (own UUID, not the tag's) ──
    song_row = None
    snative = _rows(con, "SELECT s.* FROM djmdSongMyTag s JOIN djmdMyTag t ON t.ID = s.MyTagID "
                         "WHERE s.UUID IS NOT NULL AND s.UUID != t.UUID AND COALESCE(s.rb_local_deleted,0)=0")
    if snative:
        song_row = {"observed_rows": len(snative),
                    "ID": {"format": "uuid4_lowercase" if all(UUID4_RE.fullmatch(str(r["ID"])) for r in snative)
                           else "unknown"},
                    "UUID": {"format": "uuid4_lowercase_own" if all(UUID4_RE.fullmatch(str(r["UUID"]))
                                                                    for r in snative) else "unknown"},
                    "TrackNo": {"value": _const_or_fail(snative, "TrackNo")},
                    "created_at": {"format": "utc_ms" if all(TS_RE.fullmatch(str(r["created_at"]))
                                                             for r in snative) else "unknown"},
                    "updated_at": {"format": "same_as_created_at" if all(r["updated_at"] == r["created_at"]
                                                                         for r in snative) else "unknown"}}
        for c in STATUS_COLS + ("usn",):
            song_row[c] = {"value": _const_or_fail(snative, c)}

    return {
        "version": TEMPLATE_VERSION,
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "source": {"db_version": str(dbv[0]) if dbv and dbv[0] is not None else None,
                   "rb_version": rbv, "native_rows": len(native)},
        "table": "djmdMyTag",
        "columns": cols,
        "tag_row": tag_row,
        "group_row": group_row,
        "song_mytag_row": song_row,
        "usn_recipe": {"increment_per_row": 1, "contiguous": True,
                       "row_usn": "counter_after_increment",
                       "tables_changed": ["djmdMyTag", "agentRegistry"]},
        "limits": {"max_groups": 4, "max_tags_per_group": 50,
                   "observed_groups": len(groups), "observed_max_tags_in_a_group": counts[-1] if counts else 0},
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("master_db", help="a COPY of a Rekordbox master.db where rekordbox created tags itself")
    ap.add_argument("-o", "--out", default=str(DEFAULT_OUT))
    a = ap.parse_args(argv)
    src = Path(a.master_db)
    if not src.is_file():
        print(f"not found: {src}", file=sys.stderr)
        return 2
    rb_safety.ENCRYPTED = not _is_plain_sqlite(src)
    con = rb_safety._connect_raw(src, readonly=True)
    try:
        tpl = build_template(con)
    except TemplateError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    finally:
        con.close()
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(tpl, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {out} ({tpl['source']['native_rows']} rekordbox-native rows checked)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
