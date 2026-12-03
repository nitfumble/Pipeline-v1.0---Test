#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pipeline_03_tag.py
==================
Stage 3 -- put STACKS's tags into Rekordbox and keep the user's own tags in step with
their Spotify tag lists. Rekordbox only: with rekordbox.enabled off there is nothing
to do and the stage says so (the old m3u8 export is gone; nothing read it).

Two steps, so nothing reaches Rekordbox that the user hasn't seen:
  --preview      Read-only: works on a temporary copy of master.db. Writes
                 db/rb_preview.json {hash, summary, per-section add/remove counts,
                 skipped_not_in_rb, ...} and prints RB_PREVIEW_HASH=<hash> last.
                 This is also what runs when neither option is given.
  --apply HASH   Recomputes everything and refuses when the hash differs from HASH
                 (Rekordbox, Spotify, the library or the tag list changed since the
                 preview). Refuses while db/rb_resync_hold.json exists (set by a
                 restore) unless the preview was made after the hold; then clears it.
                 Writes through rb_safety.staged_write: snapshot first, edits on a
                 copy, invariants, swap. Then Spotify adds/removes (logged into that
                 snapshot's spotify_ops.jsonl), flag actions, ledger.

Who may change which tag (config tags.catalog, linked to RB by ID via db/tag_links.json):
  * Genre, Vibe, Comp (owner "stacks", kind "auto"): re-assigned from vibe.py's
    classifiers. Only these tag IDs lose assignments (rb_safety checks that). A track
    the classifier can't judge (no scores; Vibe also needs scores of the current
    features_version) keeps what it has.
  * Set Position, Floor, Flag (owner "user"): changed only by the Spotify tag-list sync
    (spotify.tag_lists_enabled), with the ledger authority rules below.
  * Edits from the STACKS tag editor (db/tag_edits.json, tag_edits.py) are the user's own
    changes: written as asked, on any tag; on Spotify-synced tags they count as a
    Rekordbox change. Dropped once written; kept while the track isn't in RB yet.
  * Tags STACKS doesn't know are never touched.
  * Flag roles:
      recently_added  rekordbox.smart_playlists on: taken off every track (the date-based
                      "Recently Added" smart list replaces it). Off: on tracks added in
                      the last rekordbox.recently_added_days, taken off older ones.
      remove          file -> bin, its music.db rows and ledger entry dropped.
      redownload      file -> bin (never deleted), ledger spot reset so pipeline_00
                      fetches it again.
    Flag actions only touch files inside the STACKS audio folder.
  * Only tracks rekordbox has imported AND analysed are tagged; the rest are listed as
    skipped and picked up by a later run.

TAG AUTHORITY for Spotify-synced tags -- ledger["spot"] = what RB and Spotify last agreed on:
  spot=None:        RB has tags -> RB wins, else Spotify seeds
  only RB changed   RB wins (RB empty but spot had tags -> spot re-applied)
  only SP changed   SP wins
  both changed      RB wins
  neither           nothing
  Tracks without a Spotify ID: RB is the only authority. A tag whose Spotify list
  can't be found is left out of the sync (never read as "emptied on Spotify").

Exit codes: 0 ok, 2 refused (nothing written; message says why), 1 crash.
Spotify lists are renamed by pipeline_00, not here.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import logging
import math
import shutil
import sqlite3
import sys
import time
import urllib.parse
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import config
import rb_safety
import rb_tags
import tag_edits
import tag_links
import vibe
from dj_paths import atomic_write_json, db_variants, progress, to_key, to_path, to_win

PREVIEW_FILE = "rb_preview.json"
FLAG_RETRY_FILE = "flag_retry.json"      # Remove/Redownload moves that failed; retried next run
PREVIEW_VERSION = 1
HASH_VERSION = 1
COMP_VOCAL = frozenset({"Vocal", "Instrumental"})      # judged from vocals_prob
COMP_GENRE = frozenset({"Acid Line", "Wobble Bass"})   # also need MAEST genre scores

log = logging.getLogger("pipeline_03")


class StageRefused(Exception):
    """Expected stop (exit 2): nothing was written."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


# ══════════════════════════════════════════════════════════════════════════════
# pure helpers (unit-tested in tests/test_pipe03_logic.py)
# ══════════════════════════════════════════════════════════════════════════════
def auto_label(tag) -> str | None:
    """Classifier label an auto tag answers to. Comp auto_keys may carry the
    "Comp - " prefix (config) while vibe.classify_components returns bare labels."""
    k = tag.get("auto_key")
    if not k:
        return None
    if tag.get("section") == "Comp" and k.startswith(vibe.COMP_PREFIX):
        k = k[len(vibe.COMP_PREFIX):]
    return k


def _finite(v) -> bool:
    try:
        return math.isfinite(float(v))
    except (TypeError, ValueError):
        return False


def judge_track(row, labels, stats) -> dict:
    """{section: (wanted labels, judged labels or None = every label)} for the auto
    sections the classifiers can decide for this track. A section (or label) that isn't
    judged keeps the track's current tags -- missing scores never strip tags."""
    out = {}
    g = vibe.classify_genre(row, labels)
    if g:
        out["Genre"] = (set(g), None)
    if vibe.is_current(row) and stats.get("n", 0) >= vibe.MIN_LIBRARY:
        out["Vibe"] = (set(vibe.vibe_tags(vibe.classify(row, stats))), None)
    # Comp only from re-scored rows: the old scores and the new ones sit on different
    # scales, so judging a mix would flip Vocal/Instrumental back and forth between runs.
    # Old rows keep their Comp tags until Embed has re-scored them.
    if not vibe.is_current(row):
        return out
    judged = set()
    if _finite(row.get("vocals_prob")):
        judged |= COMP_VOCAL
    inst = vibe.decode_blob(row.get("instrument"))
    if inst is not None and len(inst) == len(labels.instrument):
        judged |= set(vibe.COMP_LABELS) - COMP_VOCAL - COMP_GENRE
        gs = vibe.decode_blob(row.get("genre_scores"))
        if gs is not None and labels.maest and len(gs) == len(labels.maest):
            judged |= COMP_GENRE
    if judged:
        out["Comp"] = (set(vibe.classify_components(row, labels, stats)) & judged, judged)
    return out


def resolve_authority(spot, cur_rb: set, cur_sp: set, has_sp_id: bool, synced_names: set):
    """The ledger authority rules. -> (truth set of tag names, or None = no change; reason)."""
    if spot is None:
        if cur_rb:
            return set(cur_rb), "first_run_rb"
        return (set(cur_sp) if has_sp_id else set()), "first_run_sp"
    spot_t = set(spot) & synced_names
    rb_changed = cur_rb != spot_t
    # Without a Spotify ID the SP side is always empty -- that is not "Spotify cleared it".
    sp_changed = has_sp_id and cur_sp != spot_t
    if rb_changed and not sp_changed:
        if not cur_rb and spot_t:
            return spot_t, "reapplied"
        return set(cur_rb), "rb_wins"
    if sp_changed and not rb_changed:
        return set(cur_sp), "sp_wins"
    if rb_changed and sp_changed:
        return set(cur_rb), "rb_wins"
    return None, "no_change"


def plan_tag_ids(plan) -> dict:
    """catalog tag id -> (RB My Tag ID or None when the plan clones it, taken over?)
    for every tag the plan puts into Rekordbox. Skipped tags (no group slot) are absent."""
    out = {}
    for it in plan.get("tags", []):
        if it.get("rb_mytag_id") or it.get("action") == "clone":
            out[it["tag_id"]] = (it.get("rb_mytag_id"), bool(it.get("takeover")))
    return out


def plan_renames(plan) -> dict:
    """{old RB name: new name} for tags the plan renames in place (same tag, new name).
    Take-overs are a different tag under a new name, so they are not renames."""
    return {t["old_name"]: t["new_name"] for t in plan.get("tags", [])
            if t.get("action") == "rename" and not t.get("takeover") and t.get("old_name")
            and t["old_name"] != t["new_name"]}


def _parse_date(v):
    if v in (None, ""):
        return None
    s = str(v).strip().replace("Z", "")
    try:
        d = datetime.fromisoformat(s.split(".")[0])
    except ValueError:
        try:
            d = datetime.strptime(s[:10], "%Y-%m-%d")
        except ValueError:
            return None
    return d.replace(tzinfo=None)


def _under(key: str, root_key: str) -> bool:
    root_key = root_key.rstrip("/")
    return bool(root_key) and key.startswith(root_key + "/")


def compute_changes(*, catalog, plan, content, unanalysed, all_content, assign, rows, labels, stats,
                    ledger, sp_members=None, now=None, smart_playlists=False, recently_added_days=30,
                    audio_root="", sp_fresh=(), overwrite=False, edits=None) -> dict:
    """Everything one tag run would change, without touching anything.

    catalog      config tags.catalog
    plan         rb_tags.plan_rb_changes() result (which catalog tag is which RB tag)
    content      {track key: content ID} of tracks RB has imported AND analysed
    unanalysed   {track key} RB has but hasn't analysed
    all_content  {content ID: FolderPath} of every live RB track (for flag actions)
    assign       {RB My Tag ID: {content ID}} current assignments
    rows         music.db rows (vibe.fetch_rows) of library tracks whose file exists
    ledger       {track key: entry} (only read)
    sp_members   {catalog tag id: {Spotify track id}} of the synced tags whose list was
                 read; None = Spotify tag lists off (no user-tag sync)
    sp_fresh     tag ids whose Spotify list hasn't been through a sync yet (new, newly
                 linked, or empty): its contents say nothing, so RB is the authority for
                 that tag and the list is filled from RB -- never "Spotify removed it"
    overwrite    False (default): Genre/Vibe/Comp are only filled where a track has no tag
                 of that group yet -- tags set by hand (or by an earlier run) are never
                 replaced or removed. True: STACKS' computed tags replace them.
    edits        {track key: {"add": {tag id}, "remove": {tag id}}} from the STACKS tag
                 editor (tag_edits.resolve). They are the user's own changes: they win
                 over STACKS' computed tags, and on synced tags they count as a Rekordbox
                 change (so Spotify follows). An auto tag the user removed there is kept
                 off the track (ledger tags_removed_by_user) unless overwrite.
    Returns add/remove {catalog tag id: [content IDs]}, sp_add/sp_remove {tag id: [sp ids]},
    spot {key: new spot list}, touched [keys tagged], flags, skipped lists, counts."""
    cat = config.normalize_catalog(catalog)
    by_id = {t["id"]: t for t in cat["tags"]}
    in_rb = plan_tag_ids(plan)
    now = now or datetime.now()
    audio_key = to_key(audio_root) if audio_root else ""

    def cur(tid):
        rid, takeover = in_rb.get(tid, (None, False))
        if rid is None or takeover:           # cloned: new row; taken over: apply empties it
            return set()
        return assign.get(str(rid), set())

    add, rem = defaultdict(set), defaultdict(set)
    sp_add, sp_rem = defaultdict(set), defaultdict(set)
    role = {t["role"]: t for t in cat["tags"] if t.get("role")}

    # ── flag actions (roles remove / redownload) ──────────────────────────────
    flags = {"remove": [], "redownload": []}
    flagged = set()
    for r in ("remove", "redownload"):
        t = role.get(r)
        if not t or t["id"] not in in_rb:
            continue
        for cid in sorted(cur(t["id"])):
            fp = all_content.get(cid)
            if not fp or cid in flagged:
                continue
            k = to_key(fp)
            inside = _under(k, audio_key)
            flags[r].append({"content_id": cid, "path": fp, "key": k, "in_library": inside})
            if inside:                        # outside the STACKS library: never touched
                rem[t["id"]].add(cid)
                flagged.add(cid)

    # ── auto tags (STACKS-owned) ──────────────────────────────────────────────
    # Only labels a classifier can actually give: a tag the user added to Genre/Vibe/Comp
    # themselves (e.g. "Bootleg") would otherwise be judged "not wanted" on every track and
    # lose all its hand-made assignments each run. Such tags are left alone, like unknown ones.
    emits = {"Genre": set(vibe.GENRE_LABELS), "Vibe": set(vibe.VIBE_LABELS), "Comp": set(vibe.COMP_LABELS)}
    auto_by_sec = defaultdict(list)
    for t in cat["tags"]:
        if t.get("kind") == "auto" and t.get("owner", "stacks") == "stacks" and t["id"] in in_rb \
                and not t.get("role") and auto_label(t) in emits.get(t.get("section"), ()):
            auto_by_sec[t.get("section")].append((auto_label(t), t["id"]))
    # Every Rekordbox tag of an auto group (also ones the user added there): a track with
    # any of them is "already tagged" in that group and kept as it is unless overwrite.
    sec_all = defaultdict(list)
    for tid in in_rb:
        sec = (by_id.get(tid) or {}).get("section")
        if sec in auto_by_sec:
            sec_all[sec].append(tid)
    kept = defaultdict(set)

    # ── recently added (role) ────────────────────────────────────────────────
    ra = role.get("recently_added")
    ra_id = ra["id"] if ra and ra["id"] in in_rb else None
    cutoff = now - timedelta(days=int(recently_added_days or 30))
    if ra_id and smart_playlists:
        rem[ra_id] |= cur(ra_id) - flagged

    # ── Spotify-synced user tags ─────────────────────────────────────────────
    synced = []
    if sp_members is not None:
        synced = [tid for tid in sp_members if tid in in_rb and tid in by_id and not by_id[tid].get("role")]
    names = {tid: by_id[tid]["name"] for tid in synced}
    synced_names = set(names.values())
    fresh = {t for t in synced if t in set(sp_fresh or ())}
    fresh_names = {names[t] for t in fresh}
    authority = Counter()
    spot_updates = {}

    synced_set = set(synced)
    auto_ids = {tid for pairs_ in auto_by_sec.values() for _l, tid in pairs_}
    edits = edits or {}
    ed_applied, ed_pending = [], []
    user_removed = {}                          # key -> {"add": tag ids, "clear": tag ids}

    missing, not_analysed, touched = [], [], []
    for row in rows:
        k = to_key(row["path"])
        cid = content.get(k)
        ed = edits.get(k) or {}
        if cid is None:
            (not_analysed if k in unanalysed else missing).append(row["path"])
            if ed:
                ed_pending.append(k)
            continue
        if cid in flagged:
            if ed:
                ed_pending.append(k)
            continue
        touched.append(k)
        entry = ledger.get(k)
        ed_add = {t for t in ed.get("add", ()) if t in in_rb}
        ed_rem = {t for t in ed.get("remove", ()) if t in in_rb}
        if ed:
            ed_applied.append(k)
        blocked = set() if overwrite else set((entry or {}).get("tags_removed_by_user") or ())
        blocked -= ed_add
        for sec, (want, judged) in judge_track(row, labels, stats).items():
            pairs = [(label, tid) for label, tid in auto_by_sec.get(sec, ())
                     if judged is None or label in judged]
            if blocked:
                want = want - {label for label, tid in pairs if tid in blocked}
            if not overwrite and any(cid in cur(t) for t in sec_all.get(sec, ())):
                # already tagged in this group: left exactly as it is
                if any((label in want) != (cid in cur(tid)) for label, tid in pairs):
                    kept[sec].add(cid)
                continue
            for label, tid in pairs:
                have = cid in cur(tid)
                if label in want and not have:
                    add[tid].add(cid)
                elif label not in want and have:
                    rem[tid].add(cid)
        if ra_id and not smart_playlists:
            d = _parse_date(row.get("date_added"))
            if d is not None:
                have = cid in cur(ra_id)
                if d >= cutoff and not have:
                    add[ra_id].add(cid)
                elif d < cutoff and have:
                    rem[ra_id].add(cid)
        # The user's editor changes on everything that isn't Spotify-synced: they win.
        for tid in ed_add - synced_set:
            if cid not in cur(tid):
                add[tid].add(cid)
            rem[tid].discard(cid)
        for tid in ed_rem - synced_set:
            if cid in cur(tid):
                rem[tid].add(cid)
            add[tid].discard(cid)
        ur ={"add": sorted(ed_rem & auto_ids), "clear": sorted(ed_add & auto_ids)}
        if ur["add"] or ur["clear"]:
            user_removed[k] = ur
        if not synced:
            continue
        sp_id = (entry or {}).get("_spotify_id")
        cur_rb = {names[t] for t in synced if cid in cur(t)}
        cur_sp = {names[t] for t in synced if sp_id and sp_id in sp_members[t]}   # real membership
        spot = (entry or {}).get("spot")
        # Editor changes count as changes made in Rekordbox: Rekordbox wins, Spotify follows.
        e_add = {names[t] for t in ed_add if t in names}
        e_rem = {names[t] for t in ed_rem if t in names}
        cur_rb_eff = (cur_rb | e_add) - e_rem
        # A list's first sync is a UNION: neither side has an agreed state with the other
        # yet, so nothing is removed -- Rekordbox-only tracks go onto the list, Spotify-only
        # tracks get the tag. (Letting Rekordbox decide took 84 tracks the user had just
        # added off their Spotify lists on 1 Dec.) The other tags follow the usual rules.
        nf_names = synced_names - fresh_names
        truth, why = resolve_authority(spot, cur_rb_eff - fresh_names, cur_sp - fresh_names,
                                       bool(sp_id), nf_names)
        changed = truth is not None or cur_rb_eff != cur_rb
        if truth is None:
            truth = cur_rb_eff - fresh_names
        if e_add or e_rem:
            why = "editor"
        fresh_truth = (((cur_rb | cur_sp) | e_add) - e_rem) & fresh_names
        if fresh_truth != (cur_rb & fresh_names) or (sp_id and fresh_truth != (cur_sp & fresh_names)) \
                or fresh_truth != (set(spot or []) & fresh_names):
            changed = True
            if why == "no_change":
                why = "first_sync_union"
        authority[why] += 1
        if not changed:
            continue
        truth = truth | fresh_truth
        for t in synced:
            n = names[t]
            if n in truth and n not in cur_rb:
                add[t].add(cid)
            elif n not in truth and n in cur_rb:
                rem[t].add(cid)
            if sp_id:
                if n in truth and n not in cur_sp:
                    sp_add[t].add(sp_id)
                elif n not in truth and n in cur_sp:
                    sp_rem[t].add(sp_id)
        if entry is None and not truth:
            continue
        # Names of tags not synced this run (list missing, sync switched off) stay in spot.
        spot_updates[k] = {"spot": sorted((set(spot or []) - synced_names) | truth), "path": row["path"]}

    counts = {s: {"add": 0, "remove": 0, "tracks_first": 0, "tracks_changed": 0,
                  "tracks_kept": len(kept.get(s, ()))} for s in config.SECTIONS}
    for side, d in (("add", add), ("remove", rem)):
        for tid, cids in d.items():
            sec = (by_id.get(tid) or {}).get("section")
            if sec in counts:
                counts[sec][side] += len(cids)
    # Why tracks get tags: their first tag of that group (never tagged in RB before) vs a
    # track that already had one of the group's tags and gets a different/extra one.
    sec_tids = defaultdict(list)
    for tid in in_rb:
        sec = (by_id.get(tid) or {}).get("section")
        if sec in counts:
            sec_tids[sec].append(tid)
    for sec, tids in sec_tids.items():
        adds = set().union(*(add.get(t, set()) for t in tids))
        if not adds:
            continue
        had = set().union(*(cur(t) for t in tids))
        counts[sec]["tracks_first"] = len(adds - had)
        counts[sec]["tracks_changed"] = len(adds & had)
    clean = lambda d: {k: sorted(v) for k, v in sorted(d.items()) if v}     # noqa: E731
    return {
        "add": clean(add), "remove": clean(rem), "sp_add": clean(sp_add), "sp_remove": clean(sp_rem),
        "spot": spot_updates, "touched": touched, "flags": flags,
        "skipped_not_in_rb": sorted(missing + not_analysed), "not_analysed": sorted(not_analysed),
        "counts": counts, "authority": dict(authority), "tagged": len(touched),
        "recently_added": {"mode": ("smart" if smart_playlists else "tag") if ra_id else "off",
                           "add": len(add.get(ra_id, ())) if ra_id else 0,
                           "remove": len(rem.get(ra_id, ())) if ra_id else 0},
        "synced_tags": sorted(synced), "overwrite": bool(overwrite),
        "edits": {"applied": sorted(ed_applied), "pending": sorted(ed_pending)},
        "user_removed": user_removed,
    }


def changes_hash(plan, ch) -> str:
    """Hash of what applying would DO: the Rekordbox catalog plan plus every assignment,
    Spotify and flag change. Counts and ledger bookkeeping are left out."""
    core = {
        "v": HASH_VERSION, "plan": plan.get("hash"),
        "add": ch["add"], "remove": ch["remove"], "sp_add": ch["sp_add"], "sp_remove": ch["sp_remove"],
        "flags": {r: [[i["content_id"], i["in_library"]] for i in items] for r, items in ch["flags"].items()},
        "overwrite": bool(ch.get("overwrite")),      # preview and apply must use the same mode
    }
    return hashlib.sha256(json.dumps(core, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:20]


def _ts(v):
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def hold_allows(hold, preview, hash_) -> bool:
    """After a restore (resync hold) an apply needs a preview with this hash that was
    made AFTER the hold was set -- i.e. the user has seen what the run does to the
    restored library."""
    if not hold:
        return True
    if not preview or preview.get("hash") != hash_:
        return False
    h, p = _ts(hold.get("created")), _ts(preview.get("created"))
    return bool(h and p and p > h)


def has_changes(plan, ch) -> dict:
    """Which kinds of writes an apply would make."""
    return {
        "rekordbox": bool(plan["summary"].get("changes")) or any(ch["add"].values()) or any(ch["remove"].values()),
        "spotify": any(ch["sp_add"].values()) or any(ch["sp_remove"].values()),
        "flags": any(i["in_library"] for items in ch["flags"].values() for i in items),
    }


def bin_target(bin_dir: Path, name: str) -> Path:
    """Free name in bin/: 'x.mp3', then 'x (2).mp3', ... -- never overwrite."""
    dst = Path(bin_dir) / name
    n = 2
    while dst.exists():
        p = Path(name)
        dst = Path(bin_dir) / f"{p.stem} ({n}){p.suffix}"
        n += 1
    return dst


# ══════════════════════════════════════════════════════════════════════════════
# reading
# ══════════════════════════════════════════════════════════════════════════════
def read_rb_state(db) -> dict:
    """Tracks (imported / analysed) and current assignments from an open master.db.
    Analysed = rekordbox's Analysed flag or an AnalysisDataPath (same rule as
    rb_tags.import_check). Duplicate rows for one file: the first analysed one is used."""
    from sqlalchemy import text
    q = lambda s: db.session.execute(text(s)).fetchall()      # noqa: E731
    alive = "COALESCE(rb_local_deleted, 0) = 0"
    content, unanalysed, all_content, dups = {}, set(), {}, 0
    for cid, fp, analysed, adp in q(f"SELECT ID, FolderPath, Analysed, AnalysisDataPath FROM djmdContent "
                                    f"WHERE {alive} AND FolderPath IS NOT NULL ORDER BY ID"):
        cid = str(cid)
        all_content[cid] = fp
        k = to_key(fp)
        if bool(analysed) or bool((adp or "").strip()):
            if k in content:
                dups += 1
                continue
            content[k] = cid
        else:
            unanalysed.add(k)
    unanalysed -= set(content)
    assign = defaultdict(set)
    for cid, tid in q(f"SELECT ContentID, MyTagID FROM djmdSongMyTag WHERE {alive}"):
        if cid is not None and tid is not None:
            assign[str(tid)].add(str(cid))
    return {"content": content, "unanalysed": unanalysed, "all_content": all_content,
            "assign": assign, "duplicates": dups}


def load_ledger(path: Path) -> dict:
    """Ledger keyed by dj_paths.to_key. An unreadable ledger stops the run: restoring
    an old copy silently would lose newer downloads (Settings > Rekordbox > Backups
    has the paired copies)."""
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise StageRefused("ledger_unreadable", f"The track ledger ({path.name}) can't be read ({e}). "
                           "Nothing was changed. Restore it from a backup first.")
    return {to_key(k): v for k, v in raw.items()} if isinstance(raw, dict) else {}


def _canon_entry(path: str, source: str) -> dict:
    """Canonical ledger entry (mirrors pipe00.make_entry / pipe01._seed_entry). Only for
    a DB+RB track that somehow has no ledger entry; ytdlp keeps it eligible for HQ
    re-download."""
    p = Path(path)
    return {
        "path": str(p), "path_win": to_win(p),
        "artist": "", "title": p.stem, "duration_ms": None, "size_bytes": None,
        "fingerprint": None, "size_suspicious": False,
        "source": source, "original_source": source,
        "spotify_track_id": None, "_spotify_id": None,
        "spotify_playlists": [], "spot": None,
        "validated": None, "validated_at": None, "last_sync": None, "likely_dup_of": None,
    }


def load_library(cfg) -> dict:
    """music.db rows + classifier context. Rows whose file is gone are counted, not tagged."""
    mp = Path(cfg.paths.music_db)
    if not mp.is_file():
        raise StageRefused("no_music_db", "The STACKS track database isn't there yet. Run Embed first.")
    con = sqlite3.connect(f"file:{urllib.parse.quote(mp.as_posix())}?mode=ro", uri=True)
    try:
        all_rows = vibe.fetch_rows(con)
    finally:
        con.close()
    labels = vibe.default_labels(config.resolve_model_dir(cfg.embed.model_dir))
    rows = [r for r in all_rows if r.get("path") and to_path(r["path"]).is_file()]
    # Stats (and the "old scores" count) from the tracks that exist: rows of files that
    # were binned or renamed can never be re-scored and only made the note wrong.
    stats = vibe.library_stats(rows, labels)
    return {"rows": rows, "labels": labels, "stats": stats, "total": len(all_rows),
            "missing_file": len(all_rows) - len(rows)}


# ── Spotify (only with spotify.tag_lists_enabled) ─────────────────────────────
def _sp_client(cfg):
    import spotipy
    from spotipy.cache_handler import CacheFileHandler
    from spotipy.oauth2 import SpotifyOAuth
    sec = (cfg.secrets or {}).get("spotify", {})
    return spotipy.Spotify(auth_manager=SpotifyOAuth(
        client_id=sec.get("client_id"),
        client_secret=sec.get("client_secret"),
        scope=cfg.spotify.scopes,
        redirect_uri=cfg.spotify.redirect_uri,
        cache_handler=CacheFileHandler(cache_path=str(cfg.spotify.token_cache)),
        open_browser=False,
    ))


def _sp_call(fn, *args, retries: int = 5, **kwargs):
    """Spotify call with retries on 429 (honours Retry-After)."""
    import spotipy
    for attempt in range(retries):
        try:
            return fn(*args, **kwargs)
        except spotipy.exceptions.SpotifyException as e:
            if e.http_status == 429:
                wait = int((getattr(e, "headers", None) or {}).get("Retry-After", 5))
                log.warning(f"Spotify rate limit -- waiting {wait}s (attempt {attempt + 1})")
                time.sleep(wait)
            else:
                raise
    raise RuntimeError("Spotify API retries exhausted")


def _sp_all_playlists(client) -> dict:
    out, offset = {}, 0
    while True:
        page = _sp_call(client.current_user_playlists, limit=50, offset=offset)
        for p in page["items"]:
            if p:
                out[p["name"]] = p["id"]
        if not page["next"]:
            break
        offset += 50
    return out


def _sp_all_items(client, playlist_id: str) -> list:
    res = _sp_call(client.playlist_items, playlist_id, fields="items(track(id)),next", limit=100)
    items = []
    while res:
        items.extend(res["items"])
        res = _sp_call(client.next, res) if res.get("next") else None
    return items


def read_sp_lists(cfg, client, catalog, links) -> tuple:
    """({tag id: {Spotify track id}}, {tag id: playlist id}, warnings) for the user tags
    with a Spotify list. Lists are found by the ID pipeline_00 recorded in tag_links,
    else by exact name (warned). A list that can't be found or read is left out."""
    cat = config.normalize_catalog(catalog)
    members, pids, warnings = {}, {}, []
    by_name = None
    for t in cat["tags"]:
        if not t.get("sp_list") or t.get("role") or not config.tag_in_rb(cat, t):
            continue
        pid = ((links.get("tags") or {}).get(t["id"]) or {}).get("sp_playlist_id")
        if not pid:
            if by_name is None:
                by_name = _sp_all_playlists(client)
            pid = by_name.get(cfg.sp_name(t))
            warnings.append(f"sp_list_unlinked:{t['id']}" if pid else f"sp_list_missing:{t['id']}")
        if not pid:
            continue
        try:
            items = _sp_all_items(client, pid)
        except Exception as e:                       # noqa: BLE001 -- deleted/unfollowed list
            log.warning(f"Spotify list for {t['name']} unreadable: {e}")
            warnings.append(f"sp_list_unreadable:{t['id']}")
            continue
        members[t["id"]] = {(it.get("track") or {}).get("id") for it in items} - {None}
        pids[t["id"]] = pid
    return members, pids, warnings


# ══════════════════════════════════════════════════════════════════════════════
# one evaluation (same code for preview and apply)
# ══════════════════════════════════════════════════════════════════════════════
def evaluate(db, cfg, inp) -> dict:
    """Plan + changes + hash on an open master.db (a read-only copy or the staged copy).
    The ledger is a copy with this plan's tag renames applied to its spot names."""
    rb = cfg.rekordbox
    smart = bool(rb.get("smart_playlists", False))
    days = int(rb.get("recently_added_days", 30) or 30)
    plan = rb_tags.plan_rb_changes(db, inp["catalog"], inp["links"], smart_playlists=smart,
                                   recently_added_days=days)
    ledger = copy.deepcopy(inp["ledger"])
    renames = plan_renames(plan)
    # Old spellings in spot ("Bridge - Break" from v1 configs, while the tag is
    # "Bridge / Break"): map them to the catalog name, or that tag never matches spot
    # and both sides always look changed. Saved with the ledger on apply.
    by_key = {rb_tags.match_key(t["name"]): t["name"] for t in inp["catalog"].get("tags", []) if t.get("name")}
    for e in ledger.values():
        for n in (e or {}).get("spot") or []:
            want = by_key.get(rb_tags.match_key(n))
            if want and want != n and n not in renames:
                renames[n] = want
    if renames:
        tag_links.remap_ledger_names(ledger, renames, {})
    st = read_rb_state(db)
    ch = compute_changes(
        catalog=inp["catalog"], plan=plan, content=st["content"], unanalysed=st["unanalysed"],
        all_content=st["all_content"], assign=st["assign"], rows=inp["lib"]["rows"],
        labels=inp["lib"]["labels"], stats=inp["lib"]["stats"], ledger=ledger,
        sp_members=inp["sp_members"], now=inp["now"], smart_playlists=smart,
        recently_added_days=days, audio_root=str(cfg.paths.audio), sp_fresh=inp.get("sp_fresh", ()),
        overwrite=inp.get("overwrite", False), edits=inp.get("edits"))
    return {"plan": plan, "changes": ch, "hash": changes_hash(plan, ch), "ledger": ledger,
            "duplicates": st["duplicates"], "rb_tracks": len(st["all_content"])}


def write_assignments(db, ch, links) -> dict:
    """Assignment adds/removes on the staged db. Removals are declared on db.stacks
    first, so rb_safety's invariant lets exactly these tag IDs lose rows."""
    T = rb_safety._tables()
    tags = links.get("tags") or {}
    rb_id = {}
    for tid in set(ch["add"]) | set(ch["remove"]):
        rid = (tags.get(tid) or {}).get("rb_mytag_id")
        if not rid:
            raise rb_tags.RbTagsError("plan_stale", f"Tag {tid} has no Rekordbox row after the tag setup. "
                                      "Make the preview again.")
        rb_id[tid] = str(rid)
    want = {(rb_id[t], c) for t, cs in ch["remove"].items() for c in cs}
    removed = added = 0
    if want:
        ids = sorted({rb_id[t] for t, cs in ch["remove"].items() if cs})
        db.stacks.allow_remove_tags(ids)
        for r in db.query(T.DjmdSongMyTag).filter(T.DjmdSongMyTag.MyTagID.in_(ids)).all():
            if not (r.rb_local_deleted or 0) and (str(r.MyTagID), str(r.ContentID)) in want:
                db.delete(r)
                removed += 1
    ts = rb_tags._now_ms()
    for t, cs in ch["add"].items():
        for c in cs:
            # Rekordbox's own rows: uuid4 ID and their OWN uuid4 UUID, usn NULL;
            # rb_local_usn is stamped by staged_write.
            db.add(T.DjmdSongMyTag(ID=str(uuid.uuid4()), UUID=str(uuid.uuid4()), ContentID=str(c),
                                   MyTagID=rb_id[t], TrackNo=None, rb_data_status=0,
                                   rb_local_data_status=0, rb_local_deleted=0, rb_local_synced=0,
                                   usn=None, created_at=ts, updated_at=ts))
            added += 1
    db.session.flush()
    return {"assignments_added": added, "assignments_removed": removed}


# ══════════════════════════════════════════════════════════════════════════════
# after the Rekordbox write
# ══════════════════════════════════════════════════════════════════════════════
def flag_actions(cfg, flags, ledger) -> dict:
    """Remove / Redownload for flagged tracks inside the library. Files go to bin/
    (never deleted), so a mistaken flag can be undone by moving the file back."""
    bin_dir = Path(cfg.paths.bin)
    bin_dir.mkdir(parents=True, exist_ok=True)
    rep = {"removed": 0, "redownload": 0, "moved": [], "errors": []}
    mdb = Path(cfg.paths.music_db)
    # The flag is already off in Rekordbox when this runs (removed in the staged write).
    # A move that fails (file in use) is kept in db/flag_retry.json and retried next run,
    # so the user's Remove/Redownload request is never silently lost.
    retry_path = Path(cfg.paths.db) / FLAG_RETRY_FILE
    try:
        retry = json.loads(retry_path.read_text(encoding="utf-8")) if retry_path.is_file() else []
    except (OSError, ValueError):
        retry = []
    todo = {k: list(flags.get(k, [])) for k in ("remove", "redownload")}
    for r in retry if isinstance(retry, list) else []:
        if isinstance(r, dict) and r.get("kind") in todo and r.get("path") \
                and all(x.get("path") != r["path"] for x in todo[r["kind"]]):
            todo[r["kind"]].append({"path": r["path"], "key": r.get("key") or to_key(r["path"]),
                                    "in_library": True})
    still_failing = []
    for kind in ("remove", "redownload"):
        for it in todo[kind]:
            if not it["in_library"]:
                continue
            fp = to_path(it["path"])
            try:
                if fp.exists():
                    dst = bin_target(bin_dir, fp.name)
                    shutil.move(str(fp), str(dst))
                    rep["moved"].append(str(dst))
                    log.info(f"Moved to bin ({kind}): {fp} -> {dst}")
            except OSError as e:
                rep["errors"].append(f"{fp.name}: {e} (retried on the next Tag run)")
                still_failing.append({"kind": kind, "path": it["path"], "key": it["key"]})
                continue
            if kind == "remove":
                if mdb.exists():
                    c = sqlite3.connect(str(mdb), timeout=30)
                    try:
                        v = db_variants(fp)
                        q = ",".join("?" * len(v))
                        c.execute(f"DELETE FROM track_metadata WHERE track_path IN ({q})", v)
                        c.execute(f"DELETE FROM tracks WHERE path IN ({q})", v)
                        c.commit()
                    finally:
                        c.close()
                ledger.pop(it["key"], None)
                rep["removed"] += 1
            else:
                e = ledger.get(it["key"])
                if e is not None:
                    e["spot"] = None
                    e["last_sync"] = None
                rep["redownload"] += 1
    if still_failing or retry:
        try:
            if still_failing:
                atomic_write_json(retry_path, still_failing)
            else:
                retry_path.unlink(missing_ok=True)
        except OSError as e:
            log.warning(f"Couldn't update {retry_path.name}: {e}")
    return rep


def spotify_ops(cfg, client, ch, pids, names, snapshot_id) -> dict:
    """Spotify adds/removes, each batch logged into the snapshot's spotify_ops.jsonl
    right after it succeeded (so a restore can tell what this run did on Spotify)."""
    rep = {"added": 0, "removed": 0}
    for side, key, fn in (("add", "sp_add", "playlist_add_items"),
                          ("remove", "sp_remove", "playlist_remove_all_occurrences_of_items")):
        for tid, ids in ch[key].items():
            pid = pids.get(tid)
            if not pid or not ids:
                continue
            for i in range(0, len(ids), 100):
                batch = ids[i:i + 100]
                _sp_call(getattr(client, fn), pid, batch)
                rb_safety.append_spotify_ops(cfg, snapshot_id, [{
                    "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "op": side,
                    "tag_id": tid, "playlist": cfg.sp_name(names.get(tid, tid)), "playlist_id": pid,
                    "track_ids": batch}])
                rep["added" if side == "add" else "removed"] += len(batch)
            print(f"  SP {'+' if side == 'add' else '-'} {len(ids)} {'->' if side == 'add' else '<-'} "
                  f"{cfg.sp_name(names.get(tid, tid))}")
    return rep


def update_ledger(ledger, ch, *, spot=True, now_str=None) -> int:
    now_str = now_str or datetime.now().isoformat()
    n = 0
    if spot:
        for k, u in ch["spot"].items():
            if k not in ledger:
                log.warning(f"DB+RB track missing from ledger, seeding: {k}")
                ledger[k] = _canon_entry(u["path"], "ytdlp")
            ledger[k]["spot"] = u["spot"]
            n += 1
    for k in ch["touched"]:
        if k in ledger:
            ledger[k]["last_sync"] = now_str
            if ch.get("overwrite"):
                ledger[k].pop("tags_removed_by_user", None)     # overwrite = start fresh
    # Auto tags the user took off in the STACKS editor stay off (unless overwrite).
    for k, u in (ch.get("user_removed") or {}).items():
        if k not in ledger:
            continue
        cur = (set(ledger[k].get("tags_removed_by_user") or ()) | set(u["add"])) - set(u["clear"])
        if cur:
            ledger[k]["tags_removed_by_user"] = sorted(cur)
        else:
            ledger[k].pop("tags_removed_by_user", None)
    return n


# ══════════════════════════════════════════════════════════════════════════════
# output
# ══════════════════════════════════════════════════════════════════════════════
def preview_doc(cfg, inp, ev) -> dict:
    plan, ch = ev["plan"], ev["changes"]
    return {
        "version": PREVIEW_VERSION,
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "hash": ev["hash"],
        "master_db": str(rb_safety._master_db(cfg)),
        "summary": {
            "tracks_in_library": inp["lib"]["total"],
            "tracks_tagged": ch["tagged"],
            "skipped_not_in_rb": len(ch["skipped_not_in_rb"]),
            "skipped_not_analysed": len(ch["not_analysed"]),
            "missing_files": inp["lib"]["missing_file"],
            "assignments_added": sum(len(v) for v in ch["add"].values()),
            "assignments_removed": sum(len(v) for v in ch["remove"].values()),
            "spotify_added": sum(len(v) for v in ch["sp_add"].values()),
            "spotify_removed": sum(len(v) for v in ch["sp_remove"].values()),
            "flag_remove": sum(i["in_library"] for i in ch["flags"]["remove"]),
            "flag_redownload": sum(i["in_library"] for i in ch["flags"]["redownload"]),
            "rb_changes": plan["summary"].get("changes", 0),
            "rb_duplicate_rows": ev["duplicates"],
            "vibe_scored_current": inp["lib"]["stats"].get("n", 0),
            "vibe_scored_outdated": inp["lib"]["stats"].get("excluded", 0),
            "writes": has_changes(plan, ch),
            "edits_applied": len(ch.get("edits", {}).get("applied", ())),
            "edits_pending": len(ch.get("edits", {}).get("pending", ())),
        },
        "sections": ch["counts"],
        "recently_added": ch["recently_added"],
        "spotify": {"enabled": inp["sp_members"] is not None, "synced_tags": ch["synced_tags"],
                    "authority": ch["authority"]},
        "flags": {r: [{"path": i["path"], "in_library": i["in_library"]} for i in items]
                  for r, items in ch["flags"].items()},
        "rb_plan": {"hash": plan["hash"], "summary": plan["summary"], "warnings": plan["warnings"],
                    "smart_unused": plan.get("smart_unused", [])},
        "skipped_not_in_rb": ch["skipped_not_in_rb"],
        "not_analysed": ch["not_analysed"],
        "warnings": sorted(set(inp["warnings"]) | ({"rb_duplicate_tracks"} if ev["duplicates"] else set())),
        "notes": note_lines(sorted(set(inp["warnings"]))),
        "resync_hold": rb_safety.resync_hold(cfg),
    }


_NOTE_TEXT = {
    "sp_list_filled_from_rb": "{n} Spotify {lists} synced for the first time: Rekordbox and Spotify are "
                              "merged, nothing is removed.",
    "sp_list_unlinked":       "{n} Spotify {lists} found by name and linked: {names}.",
    "sp_list_missing":        "{n} {tags} without a Spotify list yet (the next Download run makes it): {names}.",
    "sp_list_unreadable":     "{n} Spotify {lists} couldn't be read (deleted or unfollowed?): {names}.",
    "renamed_in_rb":          "{n} {tags} renamed in Rekordbox by you; STACKS keeps your name: {names}.",
    "tag_link_lost":          "{n} {tags} no longer found in Rekordbox; made again: {names}.",
    "group_full":             "{n} {tags} didn't fit in a full Rekordbox group: {names}.",
    "edit_unknown_tag":       "{n} {tags} from the STACKS tag editor {are} not in your tag list and "
                              "{are} skipped: {raw}.",
}
_NOTE_SILENT = {"rb_duplicate_tracks"}       # shown as a summary row already


def note_lines(codes) -> list:
    """Readable notes from warning codes ('sp_list_filled_from_rb:floor.lounge' x17
    -> one line). Codes without a text go to the log only, never raw to the user."""
    groups = defaultdict(list)
    for c in codes or []:
        k, _, arg = str(c).partition(":")
        if k in _NOTE_SILENT:
            continue
        groups[k].append(arg)
    out = []
    for k, args in groups.items():
        t = _NOTE_TEXT.get(k)
        if not t:
            log.info(f"preview note without a text: {k} {args}")
            continue
        n = len(args)
        names = ", ".join(sorted((a.split(".", 1)[-1].replace("_", " ").title() for a in args if a)))
        out.append(t.format(n=n, names=names, lists="list" if n == 1 else "lists",
                            tags="tag" if n == 1 else "tags", are="is" if n == 1 else "are",
                            raw=", ".join(sorted(a for a in args if a))))
    return out


def print_summary(doc, *, title):
    s = doc["summary"]
    print(f"\n{'=' * 60}\n  {title}\n{'=' * 60}")
    print(f"  Library tracks:            {s['tracks_in_library']}")
    print(f"  In Rekordbox + analysed:   {s['tracks_tagged']}")
    print(f"  Skipped (not in RB yet):   {s['skipped_not_in_rb']}"
          + (f"  ({s['skipped_not_analysed']} imported but not analysed)" if s["skipped_not_analysed"] else ""))
    if s["missing_files"]:
        print(f"  File missing (ignored):    {s['missing_files']}")
    if s["vibe_scored_outdated"]:
        print(f"  Old vibe scores:           {s['vibe_scored_outdated']}  (Embed re-scores them once)")
    print(f"\n  {'Section':<14} {'add':>7} {'remove':>7}   tracks: first tag of the group · changed · kept")
    kept = 0
    for sec, c in doc["sections"].items():
        kept += c.get("tracks_kept", 0)
        if c["add"] or c["remove"] or c.get("tracks_kept"):
            why = []
            if c.get("tracks_first"):
                why.append(f"{c['tracks_first']} first")
            if c.get("tracks_changed"):
                why.append(f"{c['tracks_changed']} changed")
            if c.get("tracks_kept"):
                why.append(f"{c['tracks_kept']} kept")
            print(f"  {sec:<14} {c['add']:>7} {c['remove']:>7}   {' · '.join(why)}")
    print(f"  {'TOTAL':<14} {s['assignments_added']:>7} {s['assignments_removed']:>7}")
    if s.get("edits_applied") or s.get("edits_pending"):
        print(f"\n  Your edits from the STACKS tag editor: {s.get('edits_applied', 0)} tracks included"
              + (f", {s['edits_pending']} wait until Rekordbox has imported and analysed the track"
                 if s.get("edits_pending") else ""))
    if kept:
        print(f"\n  {kept} tracks kept the Genre/Vibe/Comp tags they already have, where STACKS would "
              f"tag them differently (tick 'Overwrite tags' to re-tag them).")
    ra = doc["recently_added"]
    if ra["mode"] == "smart" and ra["remove"]:
        print(f"\n  Recently Added → date-based smart list ({ra['remove']} tracks, one time)")
    rp = doc["rb_plan"]["summary"]
    if rp.get("changes"):
        print(f"\n  Rekordbox tag setup: {rp['tags_cloned']} new tags, {rp['tags_renamed']} renamed, "
              f"{rp['tags_reused']} reused, {rp['groups_overwritten'] + rp['groups_created']} groups changed, "
              f"{rp['smart_created']} smart lists new, {rp['smart_renamed'] + rp['smart_updated']} changed")
        if rp.get("assignments_lost"):
            print(f"  !! {rp['assignments_lost']} assignments of your own tags would be lost: "
                  + ", ".join(f"{u['name']} ({u['count']})" for u in rp.get("user_tags_affected", [])))
    if doc["spotify"]["enabled"]:
        print(f"\n  Spotify tag lists: +{s['spotify_added']} / -{s['spotify_removed']} "
              f"({len(doc['spotify']['synced_tags'])} lists synced)")
    else:
        print("\n  Spotify tag lists: off (your Set Position / Floor / Flag tags change only by your own edits)")
    if s["flag_remove"] or s["flag_redownload"]:
        print(f"  Flags: {s['flag_remove']} to remove, {s['flag_redownload']} to re-download (files go to bin/)")
    outside = sum(not i["in_library"] for items in doc["flags"].values() for i in items)
    if outside:
        print(f"  Flags on {outside} tracks outside the STACKS library are ignored.")
    if s.get("rb_duplicate_rows"):
        print(f"  note: {s['rb_duplicate_rows']} files are in Rekordbox twice; only the first copy gets tags.")
    notes = doc["notes"] if "notes" in doc else note_lines(doc["warnings"])
    for line in notes + note_lines(doc["rb_plan"]["warnings"]):
        print(f"  note: {line}")


# ══════════════════════════════════════════════════════════════════════════════
# main
# ══════════════════════════════════════════════════════════════════════════════
def _parse_args(argv=None):
    p = argparse.ArgumentParser(description="Pipeline 03 -- Rekordbox tags (preview, then apply)")
    m = p.add_mutually_exclusive_group()
    m.add_argument("--preview", action="store_true",
                   help="Show what would change (writes only db/rb_preview.json). The default.")
    m.add_argument("--apply", metavar="HASH", help="Apply the preview with this hash")
    m.add_argument("--dry-run", dest="preview_alias", action="store_true", help=argparse.SUPPRESS)
    # Testing only: run against a scratch copy of master.db instead of the configured one.
    p.add_argument("--master-db", help=argparse.SUPPRESS)
    p.add_argument("--no-interactive", action="store_true", help=argparse.SUPPRESS)   # always non-interactive
    p.add_argument("--overwrite", action="store_true",
                   help="Replace the Genre/Vibe/Comp tags STACKS computes, also on tracks tagged by hand "
                        "(default: only tracks without a tag in that group get one)")
    return p.parse_args(argv)


def _setup_logging(cfg):
    logs = Path(cfg.paths.logs)
    logs.mkdir(parents=True, exist_ok=True)
    if not log.handlers:
        h = logging.FileHandler(logs / "pipeline_03.log", encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s  %(levelname)s  %(message)s"))
        log.addHandler(h)
        log.setLevel(logging.INFO)


def _inputs(cfg, overwrite=False) -> dict:
    catalog = cfg.tag_catalog()
    links = tag_links.load_links(tag_links.links_path(cfg))
    print("  Reading the library (music.db) ...")
    progress(5, "Reading the library")
    lib = load_library(cfg)
    inp = {"catalog": catalog, "links": links, "ledger": load_ledger(Path(cfg.paths.ledger)), "lib": lib,
           "now": datetime.now(), "sp_members": None, "sp_pids": {}, "sp_client": None, "warnings": [],
           "overwrite": bool(overwrite)}
    if overwrite:
        print("  Overwrite tags: on (Genre / Vibe / Comp are re-tagged, also on tracks you tagged)")
    raw = tag_edits.load(cfg.paths.db)
    edits, unknown = tag_edits.resolve(raw, tag_edits.name_index(config.normalize_catalog(catalog)["tags"]))
    inp.update(edits_raw=raw, edits=edits)
    inp["warnings"] += [f"edit_unknown_tag:{n}" for n in sorted(unknown)]
    if raw:
        print(f"  Your edits from the STACKS tag editor: {len(raw)} tracks")
    if cfg.spotify.get("tag_lists_enabled", False):
        print("  Reading Spotify tag lists ...")
        progress(35, "Reading Spotify tag lists")
        client = _sp_client(cfg)
        members, pids, warns = read_sp_lists(cfg, client, catalog, links)
        # Lists not yet through a sync (pipeline_00 marks new/relinked ones sp_synced=false),
        # and any empty list, are filled from Rekordbox instead of emptying the tag there.
        tl = links.get("tags") or {}
        fresh = {tid for tid, m in members.items()
                 if not m or (tl.get(tid) or {}).get("sp_synced") is False}
        inp.update(sp_members=members, sp_pids=pids, sp_client=client, sp_fresh=fresh)
        inp["warnings"] += warns + [f"sp_list_filled_from_rb:{tid}" for tid in sorted(fresh)]
    return inp


def _read_preview(cfg):
    try:
        return json.loads((Path(cfg.paths.db) / PREVIEW_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _hold_with_time(cfg):
    hold = rb_safety.resync_hold(cfg)
    if hold and not _ts(hold.get("created")):
        # Unreadable hold file: its modification time is when the restore happened.
        p = Path(cfg.paths.db) / rb_safety.HOLD_FILENAME
        try:
            hold = dict(hold, created=datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).isoformat())
        except OSError:
            pass
    return hold


def run_preview(cfg, master, overwrite=False) -> int:
    inp = _inputs(cfg, overwrite)
    print("  Reading Rekordbox (a temporary copy; the library itself isn't opened) ...")
    progress(65, "Comparing with Rekordbox")
    with rb_safety.open_readonly(master) as db:
        ev = evaluate(db, cfg, inp)
    doc = preview_doc(cfg, inp, ev)
    atomic_write_json(Path(cfg.paths.db) / PREVIEW_FILE, doc)
    print_summary(doc, title="PREVIEW -- nothing was written")
    if doc["resync_hold"]:
        print("\n  Rekordbox was restored from a backup: check this preview before applying it.")
    print(f"\n  Preview saved: {Path(cfg.paths.db) / PREVIEW_FILE}")
    print(f"RB_PREVIEW_HASH={doc['hash']}")
    return 0


def run_apply(cfg, master, want_hash, overwrite=False) -> int:
    hold = _hold_with_time(cfg)
    if hold and not hold_allows(hold, _read_preview(cfg), want_hash):
        raise StageRefused("resync_hold", "Rekordbox was restored from a backup. Run the Tag preview again "
                           "and confirm it before STACKS writes to the restored library.")
    inp = _inputs(cfg, overwrite)
    print("  Checking the preview against Rekordbox (temporary copy) ...")
    progress(55, "Checking the preview")
    links_applied, res = None, {}
    with rb_safety.open_readonly(master) as db:
        ev = evaluate(db, cfg, inp)
        if ev["hash"] != want_hash:
            raise StageRefused("plan_changed", "Rekordbox, Spotify or your library changed since the preview. "
                               "Run the preview again and confirm the new one.")
        todo = has_changes(ev["plan"], ev["changes"])
        if not todo["rekordbox"] and not todo["spotify"] and not todo["flags"]:
            links_applied = rb_tags.apply_rb_changes(db, ev["plan"], inp["links"], result=res)   # links only
    report = {"written": False, "reason": "no_changes"}
    snapshot_id = None
    if links_applied is None:
        rb_safety.pin_baseline(cfg)          # first write ever: keep the untouched library forever
        print("  Writing to Rekordbox (snapshot first, then a staged copy) ...")
        progress(70, "Writing to Rekordbox")
        counts = {}
        with rb_safety.staged_write(cfg, "tag run") as db:
            ev = evaluate(db, cfg, inp)
            if ev["hash"] != want_hash:
                db.stacks.abort()
            else:
                links_applied = rb_tags.apply_rb_changes(db, ev["plan"], inp["links"], result=res)
                counts = write_assignments(db, ev["changes"], links_applied)
        report = dict(db.stacks.report or {})
        if report.get("reason") == "aborted":
            raise StageRefused("plan_changed", "Rekordbox changed while STACKS was preparing the write. "
                               "Nothing was written. Run the preview again.")
        snapshot_id = report.get("snapshot_id")
        report.update(counts)
        print(f"  Rekordbox: {'written' if report.get('written') else 'nothing to change'}"
              f" (backup {snapshot_id})")
    ch = ev["changes"]
    ledger = ev["ledger"]
    tag_links.update_links(tag_links.links_path(cfg), lambda cur: rb_tags.merge_rb_links(cur, links_applied))

    fl = flag_actions(cfg, ch["flags"], ledger)
    sp_ok, sp_rep = True, {"added": 0, "removed": 0}
    if inp["sp_client"] is not None and has_changes(ev["plan"], ch)["spotify"]:
        names = {t["id"]: t["name"] for t in inp["catalog"]["tags"]}
        try:
            sp_rep = spotify_ops(cfg, inp["sp_client"], ch, inp["sp_pids"], names, snapshot_id)
        except Exception as e:                           # noqa: BLE001 -- RB is done; say so plainly
            sp_ok = False
            log.exception("Spotify update failed")
            print(f"  !! Spotify update failed ({e}). Rekordbox is updated; the next Tag run retries Spotify.")
    # Spot = what RB and Spotify agree on: only recorded when Spotify really got the changes.
    update_ledger(ledger, ch, spot=sp_ok)
    atomic_write_json(Path(cfg.paths.ledger), ledger)
    # Editor changes now in Rekordbox (Spotify follows from Rekordbox if it failed): done.
    # Kept: edits for tracks Rekordbox hasn't imported/analysed yet. Edits of tracks no
    # longer in the library, or naming only unknown tags, go too (noted in the summary).
    waiting = set(ch.get("edits", {}).get("pending", ()))
    applied = {k: e for k, e in (inp.get("edits_raw") or {}).items() if k not in waiting}
    if applied:
        tag_edits.drop_applied(cfg.paths.db, applied)
    if sp_ok and inp["sp_members"]:
        # These lists have now been through a sync: from the next run their contents count.
        def _mark_synced(cur, ids=tuple(inp["sp_members"])):
            for tid in ids:
                tag_links.tag_entry(cur, tid)["sp_synced"] = True
            return True
        tag_links.update_links(tag_links.links_path(cfg), _mark_synced)
    if hold:
        rb_safety.clear_resync_hold(cfg)

    doc = preview_doc(cfg, inp, ev)
    print_summary(doc, title="APPLIED")
    print(f"\n  Rekordbox rows: +{report.get('assignments_added', 0)} / -{report.get('assignments_removed', 0)}"
          f"   Spotify: +{sp_rep['added']} / -{sp_rep['removed']}"
          f"   Flags: {fl['removed']} removed, {fl['redownload']} to re-download")
    for e in fl["errors"]:
        print(f"  !! could not move {e}")
    for w in report.get("warnings") or []:
        print(f"  note: {w}")
    if snapshot_id:
        print(f"  Backup of the state before this run: {snapshot_id} (Settings > Rekordbox > Backups)")
    return 0 if sp_ok and not fl["errors"] else 1


def main(argv=None) -> int:
    a = _parse_args(argv)
    cfg = config.load()
    if a.master_db:
        cfg._d["rekordbox"]["master_db"] = a.master_db      # testing override (scratch copy)
    print("=== Pipeline 03: Rekordbox tags ===")
    if not cfg.rekordbox.enabled:
        print("Rekordbox sync is switched off (Settings > Rekordbox), so the Tag stage has nothing to do.")
        return 2
    _setup_logging(cfg)
    master = rb_safety._master_db(cfg)
    print(f"  Rekordbox library: {master}")
    try:
        if a.apply:
            return run_apply(cfg, master, a.apply.strip(), a.overwrite)
        return run_preview(cfg, master, a.overwrite)
    # RB_REFUSED=<code> is the last line on a refusal: the UI reads it to re-prompt
    # (close Rekordbox) or re-run the preview instead of just showing "exited 2".
    except StageRefused as e:
        log.warning(f"refused ({e.code}): {e.message}")
        print(f"\n  ✗ {e.message}")
        print(f"RB_REFUSED={e.code}")
        return 2
    except rb_safety.RbSafetyError as e:
        log.warning(f"refused ({e.code}): {e.message}")
        print(f"\n  ✗ {e.message}")
        for p in getattr(e, "problems", None) or []:
            print(f"    - {p}")
        print(f"RB_REFUSED={e.code}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
