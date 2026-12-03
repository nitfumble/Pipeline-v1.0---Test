#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
rb_tags.py
==========
Puts the STACKS tag catalog into Rekordbox's My Tag tree (and, opt-in, a folder of
smart playlists), in two steps: plan (read-only, shown to the user with counts) and
apply (inside rb_safety.staged_write). Pipeline venv; pyrekordbox loads lazily.

Rules, in the order they matter to a DJ's library:
  * Never delete a My Tag row, a playlist or a folder. Tags removed from the catalog
    just stop syncing; smart lists nobody needs any more are reported as "unused".
  * Rename in place. 54 of this user's smart playlists point at My Tag IDs, so a tag
    keeps its row (and ID) for life; a rename is an UPDATE of Name.
  * Adopt what is already there: groups and tags are matched by link (db/tag_links.json),
    then by name (' / ' and ' - ' count as the same). For a library that already holds
    the STACKS taxonomy that means zero changes.
  * Only when a tag has no row: reuse an EMPTY tag STACKS doesn't know (re-checked at
    write time), else add a row with rekordbox's own recipe (assets/rb_mytag_template.json),
    else -- group full -- take over the least-used unknown tag. Taking over a tag with
    assignments removes them; every such tag is counted in summary.user_tags_affected.
  * At most 4 groups x 50 tags (rekordbox's limits).

Public API
----------
  plan_rb_changes(db, catalog, links, *, group_choice=None, smart_playlists=False,
                  recently_added_days=30) -> plan (JSON-serialisable, with "hash")
  apply_rb_changes(db, plan, links, *, result=None) -> new links
        call inside rb_safety.staged_write; it declares its new tag IDs / allowed
        assignment removals on db.stacks itself and fills `result` (if given)
  merge_rb_links(current, applied) -> links    rb/smart fields of `applied` onto `current`
  import_check(db, expected_paths) -> {"present_analysed", "missing", "not_analysed"}
  smart_xml(playlist_id, logical, conds)       the exact XML rekordbox stores for a smart list
  load_template(path=None)                     the My Tag row recipe

Group rows: the 4 groups of the reference library were not provably written by
rekordbox itself, so creating a group (only when a library has fewer than 4) carries the
warning "group_create_experimental". Rekordbox ships every library with 4 groups, so
STACKS normally adopts or overwrites (renames) one instead.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import secrets
import uuid
from datetime import datetime
from pathlib import Path

from config import (GROUP_IDS, MAX_TAG_GROUPS, MAX_TAGS_PER_GROUP, SECTIONS, _sp_safe,
                    display_name, normalize_catalog, tag_in_rb)
from dj_paths import to_key
import tag_links
from rb_safety import RbSafetyError, signed_int32

PLAN_VERSION = 1
TEMPLATE_PATH = Path(__file__).resolve().parent / "assets" / "rb_mytag_template.json"
ROOT_FOLDER = "STACKS Tag Playlists"
RATING_FOLDER = "Rating"
# Like the user's own Rating folder: 0 stars first. Rekordbox stores "no rating" as an
# empty ValueLeft and "n stars" as ValueLeft=n, ValueRight=0 (copied from their lists).
RATING_NAMES = ("☆☆☆☆☆", "★☆☆☆☆", "★★☆☆☆", "★★★☆☆", "★★★★☆", "★★★★★")
DB_ACTIONS_TAG = ("rename", "reuse_empty", "clone")
DB_ACTIONS_GROUP = ("create", "overwrite", "rename")
DB_ACTIONS_SMART = ("create", "rename", "update", "rename_update")


class RbTagsError(RbSafetyError):
    """Refused (nothing written). Codes: plan_changed, plan_stale, bad_group_choice,
    group_full, template_missing, template_unsupported."""


# ══════════════════════════════════════════════════════════════════════════════
# small helpers
# ══════════════════════════════════════════════════════════════════════════════
def match_key(name) -> str:
    """Name used to MATCH a catalog tag to an RB tag: case, extra spaces and ' / ' vs
    ' - ' ignored ('Bridge / Break' == 'bridge - break'). Never used to write names."""
    return re.sub(r"\s+", " ", _sp_safe(str(name or "")).strip()).casefold()


def _now_ms() -> datetime:
    """Local naive now at millisecond precision. pyrekordbox writes it as UTC
    'YYYY-MM-DD HH:MM:SS.mmm +00:00'; a microsecond of exactly 0 would make it drop
    the fraction, so that one case becomes .001."""
    now = datetime.now()
    return now.replace(microsecond=(now.microsecond // 1000) * 1000 or 1000)


def _norm_links(links) -> dict:
    out = copy.deepcopy(links) if isinstance(links, dict) else tag_links.empty_links()
    base = tag_links.empty_links()
    for k, v in base.items():
        if not isinstance(out.get(k), type(v)):
            out[k] = copy.deepcopy(v)
    return out


def _esc(v) -> str:
    return (str(v).replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
            .replace(">", "&gt;"))


def smart_xml(playlist_id, logical, conds, auto_update=0) -> str:
    """The SmartList XML exactly as rekordbox writes it (attribute order, self-closing
    CONDITIONs, NODE Id = the playlist ID as signed int32, AutomaticUpdate 0). conds:
    [(PropertyName, Operator, ValueUnit, ValueLeft, ValueRight)]; for myTag pass the tag
    ID in either form -- it is written signed, like rekordbox does."""
    out = [f'<NODE Id="{signed_int32(playlist_id)}" LogicalOperator="{int(logical)}" '
           f'AutomaticUpdate="{int(auto_update)}">']
    for prop, op, unit, left, right in conds:
        if prop == "myTag" and str(left).lstrip("-").isdigit():
            left = signed_int32(left)
        out.append(f'<CONDITION PropertyName="{_esc(prop)}" Operator="{int(op)}" ValueUnit="{_esc(unit)}" '
                   f'ValueLeft="{_esc(left)}" ValueRight="{_esc(right)}"/>')
    out.append("</NODE>")
    return "".join(out)


def _rule_tag(tid):
    return {"logical": 1, "conds": [["myTag", 8, "", f"tag:{tid}", ""]]}


def _rule_not_tagged(tids):
    return {"logical": 1, "conds": [["myTag", 9, "", f"tag:{t}", ""] for t in tids]}


def _rule_recent(days):
    return {"logical": 1, "conds": [["stockDate", 6, "day", str(int(days)), ""]]}


def _rule_rating(n):
    return {"logical": 1, "conds": [["rating", 1, "", "", ""]] if n == 0 else [["rating", 1, "", str(n), "0"]]}


def _resolve_rule(rule, tag_ids):
    """Rule with 'tag:<catalog id>' replaced by RB My Tag IDs; None if one isn't known yet."""
    conds = []
    for prop, op, unit, left, right in rule["conds"]:
        if isinstance(left, str) and left.startswith("tag:"):
            rid = tag_ids.get(left[4:])
            if not rid:
                return None
            left = rid
        conds.append((prop, op, unit, left, right))
    return rule["logical"], conds


# ══════════════════════════════════════════════════════════════════════════════
# template (the RB-native row recipe)
# ══════════════════════════════════════════════════════════════════════════════
_KNOWN_FORMATS = {
    "ID": {"uint32_decimal_string"}, "Seq": {"append_contiguous_per_parent"}, "Name": {"text"},
    "ParentID": {"group_id"}, "UUID": {"uuid4_lowercase"},
    "rb_local_usn": {"local_update_count_after_increment"}, "created_at": {"utc_ms"},
    "updated_at": {"same_as_created_at"},
}


def load_template(path=None) -> dict:
    p = Path(path) if path else TEMPLATE_PATH
    try:
        tpl = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RbTagsError("template_missing", f"The Rekordbox row recipe ({p.name}) is missing or damaged "
                          f"({type(e).__name__}); STACKS won't add My Tags without it.")
    row = tpl.get("tag_row") or {}
    for col, spec in row.items():
        if "value" in spec:
            continue
        if spec.get("format") not in _KNOWN_FORMATS.get(col, ()):
            raise RbTagsError("template_unsupported", f"The row recipe describes {col} as "
                              f"{spec.get('format')!r}, which this STACKS version can't write.")
    for col in _KNOWN_FORMATS:
        if col not in row:
            raise RbTagsError("template_unsupported", f"The row recipe has no rule for {col}.")
    return tpl


# ══════════════════════════════════════════════════════════════════════════════
# reading the library
# ══════════════════════════════════════════════════════════════════════════════
def _q(db, sql, **kw):
    from sqlalchemy import text
    return db.session.execute(text(sql), kw).fetchall()


def read_rb_tags(db) -> dict:
    """The live (not soft-deleted) My Tag tree with assignment counts and which smart
    playlists reference each tag."""
    from rb_safety import smart_list_tag_refs
    alive = "COALESCE(rb_local_deleted, 0) = 0"
    counts = {str(t): int(n) for t, n in _q(db, f"SELECT MyTagID, COUNT(*) FROM djmdSongMyTag WHERE {alive} "
                                                 "GROUP BY MyTagID")}
    refs = {}
    for _pid, name, sl in _q(db, f"SELECT ID, Name, SmartList FROM djmdPlaylist WHERE Attribute = 4 AND {alive}"):
        for r in smart_list_tag_refs(sl or ""):
            refs.setdefault(r, []).append(name)
    groups, tags = {}, {}
    rows = _q(db, f"SELECT ID, Seq, Name, Attribute, ParentID FROM djmdMyTag WHERE {alive}")
    for tid, seq, name, attr, parent in rows:
        if attr == 1 and parent == "root":
            groups[str(tid)] = {"id": str(tid), "name": name or "", "seq": seq or 0, "tags": []}
    for tid, seq, name, attr, parent in rows:
        if attr == 0 and str(parent) in groups:
            t = {"id": str(tid), "name": name or "", "seq": seq or 0, "group": str(parent),
                 "count": counts.get(str(tid), 0), "smart_refs": sorted(refs.get(str(tid), []))}
            tags[t["id"]] = t
            groups[t["group"]]["tags"].append(t["id"])
    for g in groups.values():
        g["tags"].sort(key=lambda i: tags[i]["seq"])
        g["count"] = sum(tags[i]["count"] for i in g["tags"])
    all_ids = {str(r[0]) for r in _q(db, "SELECT ID FROM djmdMyTag")}
    return {"groups": groups, "tags": tags, "all_ids": all_ids}


def _read_playlists(db) -> dict:
    alive = "COALESCE(rb_local_deleted, 0) = 0"
    return {str(i): {"id": str(i), "name": n or "", "attr": a, "parent": str(p), "smart": s or "",
                     "seq": q or 0}
            for i, n, a, p, s, q in _q(db, f"SELECT ID, Name, Attribute, ParentID, SmartList, Seq "
                                           f"FROM djmdPlaylist WHERE {alive}")}


# ══════════════════════════════════════════════════════════════════════════════
# plan
# ══════════════════════════════════════════════════════════════════════════════
def plan_rb_changes(db, catalog, links, *, group_choice=None, smart_playlists=False,
                    recently_added_days=30) -> dict:
    """Read-only. What applying the catalog to this library would do, with counts.
    group_choice {catalog group id: RB group ID} overrides which existing RB group a
    STACKS group goes into (otherwise: link, then same name, then a free slot, then the
    least-assigned remaining group)."""
    cat = normalize_catalog(catalog)
    links = _norm_links(links)
    st = read_rb_tags(db)
    rbg, rbt = st["groups"], st["tags"]
    warnings = []
    want = {gid: [t for t in cat["tags"] if t.get("group") == gid and tag_in_rb(cat, t)] for gid in GROUP_IDS}
    known_keys = {match_key(t.get("name")) for t in cat["tags"]}
    cat_groups = [g for g in cat["groups"] if g.get("id") in GROUP_IDS]
    order = [g for g in cat_groups if g.get("in_rb") and want.get(g["id"])]

    # ── groups ────────────────────────────────────────────────────────────────
    claimed = {}                              # rb group id -> catalog group id
    how = {}                                  # catalog group id -> (rb group id, how)
    choice = {str(k): (str(v) if v not in (None, "", "auto") else None)
              for k, v in (group_choice or {}).items()}
    for g in order:
        rid = choice.get(g["id"])
        if rid is None:
            continue
        if rid not in rbg or rid in claimed:
            raise RbTagsError("bad_group_choice", f"The Rekordbox group chosen for {g['rb_name']} doesn't "
                              "exist or was chosen twice. Make the plan again.")
        claimed[rid], how[g["id"]] = g["id"], (rid, "choice")
    for g in order:
        if g["id"] in how:
            continue
        rid = (links["groups"].get(g["id"]) or {}).get("rb_group_id")
        if rid and rid in rbg and rid not in claimed:
            claimed[rid], how[g["id"]] = g["id"], (rid, "link")
        elif rid and rid not in rbg:
            warnings.append(f"group_link_lost:{g['id']}")
    for g in order:
        if g["id"] in how:
            continue
        for rid in sorted(rbg, key=lambda i: rbg[i]["seq"]):
            if rid not in claimed and match_key(rbg[rid]["name"]) == match_key(g["rb_name"]):
                claimed[rid], how[g["id"]] = g["id"], (rid, "name")
                break
    n_groups = len(rbg)
    for g in order:
        if g["id"] in how or n_groups >= MAX_TAG_GROUPS:
            continue
        taken = st["all_ids"] | set(claimed)
        rid = next(str(i) for i in range(1, 100) if str(i) not in taken)
        claimed[rid], how[g["id"]] = g["id"], (rid, "create")
        n_groups += 1
        warnings.append("group_create_experimental")
    for g in order:
        if g["id"] in how:
            continue
        free = [rid for rid in rbg if rid not in claimed]
        if not free:
            warnings.append(f"no_group_slot:{g['id']}")
            continue
        # Least-assigned first: the fewest of the user's assignments are at risk there.
        rid = min(free, key=lambda i: (rbg[i]["count"], len(rbg[i]["tags"]), -rbg[i]["seq"]))
        claimed[rid], how[g["id"]] = g["id"], (rid, "overwrite")

    group_items = []
    for g in order:
        if g["id"] not in how:
            continue
        rid, h = how[g["id"]]
        item = {"group_id": g["id"], "rb_group_id": rid, "rb_name": g["rb_name"], "old_name": None,
                "lost_assignments": 0, "kept_user_tags": []}
        if h == "create":
            item["action"] = "create"
        else:
            old = rbg[rid]["name"]
            item["old_name"] = old
            if h == "overwrite" or (h == "choice" and match_key(old) != match_key(g["rb_name"])):
                item["action"] = "overwrite"
                item["overwrite_of"] = old
            else:
                item["action"] = "adopt" if old == g["rb_name"] else "rename"
        group_items.append(item)
    gmap = {it["group_id"]: it for it in group_items}

    # ── tags ──────────────────────────────────────────────────────────────────
    tag_items = []
    used = set()                               # RB tag ids already matched
    lt = links["tags"]
    for g in cat_groups:
        gi = gmap.get(g["id"])
        for t in want.get(g["id"], []):
            if gi is None:
                tag_items.append(_tag_item(t, "none", None, None, reason="no_group"))
        if gi is None:
            continue
        rid = gi["rb_group_id"]
        rows = [rbt[i] for i in rbg[rid]["tags"]] if rid in rbg else []
        pending = []
        for t in want[g["id"]]:
            ent = lt.get(t["id"]) or {}
            lid = ent.get("rb_mytag_id")
            if lid and lid in rbt and lid not in used:
                row = rbt[lid]
                used.add(lid)
                if row["name"] == t["name"]:
                    act = "none" if ent.get("rb_name") == t["name"] else "adopt"
                    tag_items.append(_tag_item(t, act, row, row["group"]))
                elif ent.get("rb_name") and match_key(row["name"]) not in (match_key(ent["rb_name"]),
                                                                          match_key(t["name"])):
                    # The linked row carries a name that is neither STACKS' old nor new name:
                    # renamed in Rekordbox, or the link is stale (e.g. Rekordbox was restored
                    # from a backup made before STACKS took this tag over). Treat it as a
                    # take-over: its tracks are counted and confirmed, never relabelled silently.
                    warnings.append(f"renamed_in_rb:{t['id']}")
                    it = _tag_item(t, "rename", row, row["group"])
                    it["lost_assignments"] = row["count"]
                    it["takeover"] = True
                    tag_items.append(it)
                else:
                    tag_items.append(_tag_item(t, "rename", row, row["group"]))
                continue
            if lid and lid not in rbt:
                warnings.append(f"tag_link_lost:{t['id']}")
            row = None
            if not lid and ent.get("rb_name"):
                # Renamed in the editor before it was ever linked: find it by its old name.
                ko = match_key(ent["rb_name"])
                row = next((r for r in rows if r["id"] not in used and match_key(r["name"]) == ko), None)
            k = match_key(t["name"])
            row = row or next((r for r in rows if r["id"] not in used and match_key(r["name"]) == k), None)
            if row:
                used.add(row["id"])
                tag_items.append(_tag_item(t, "adopt" if row["name"] == t["name"] else "rename", row, rid))
            else:
                pending.append(t)
        n_rows = len(rows)
        for t in pending:
            unknown = [r for r in rows if r["id"] not in used and match_key(r["name"]) not in known_keys]
            empty = sorted((r for r in unknown if r["count"] == 0 and not r["smart_refs"]),
                           key=lambda r: r["seq"])
            if empty:
                row = empty[0]
                used.add(row["id"])
                tag_items.append(_tag_item(t, "reuse_empty", row, rid))
            elif n_rows < MAX_TAGS_PER_GROUP:
                n_rows += 1
                tag_items.append(_tag_item(t, "clone", None, rid))
            elif unknown:
                # Tags the user's own smart playlists use go last: taking one over would
                # silently change what that playlist shows.
                row = min(unknown, key=lambda r: (bool(r["smart_refs"]), r["count"], -r["seq"]))
                used.add(row["id"])
                it = _tag_item(t, "rename", row, rid)
                it["lost_assignments"] = row["count"]
                it["takeover"] = True
                if row["smart_refs"]:
                    warnings.append(f"takeover_smart_ref:{row['name']}")
                tag_items.append(it)
            else:
                warnings.append(f"group_full:{t['id']}")
                tag_items.append(_tag_item(t, "none", None, rid, reason="group_full"))
        gi["lost_assignments"] = sum(i["lost_assignments"] for i in tag_items
                                     if i.get("rb_group_id") == rid and i["group_id"] == g["id"])
        if gi["action"] == "overwrite":
            gi["kept_user_tags"] = [{"name": r["name"], "count": r["count"]} for r in rows
                                    if r["id"] not in used and r["count"]]

    # ── smart playlists ───────────────────────────────────────────────────────
    smart, unused = [], []
    if smart_playlists:
        tag_ids = {i["tag_id"]: i["rb_mytag_id"] for i in tag_items if i["rb_mytag_id"]}
        skipped = {i["tag_id"] for i in tag_items if not i["rb_mytag_id"] and i["action"] != "clone"}
        smart, unused = _plan_smart(db, cat, links, tag_ids, recently_added_days, warnings, skipped)

    # Every take-over the user must confirm: tags with tracks, and tags their own smart
    # playlists use (even when empty).
    smart_used = {w.split(":", 1)[1] for w in warnings if w.startswith("takeover_smart_ref:")}
    affected = [{"name": i["old_name"], "count": i["lost_assignments"],
                 **({"used_by_smart_playlist": True} if i["old_name"] in smart_used else {})}
                for i in tag_items if i.get("takeover") and (i["lost_assignments"] or i["old_name"] in smart_used)]
    summary = {
        "groups_created": sum(i["action"] == "create" for i in group_items),
        "groups_overwritten": sum(i["action"] == "overwrite" for i in group_items),
        "groups_renamed": sum(i["action"] == "rename" for i in group_items),
        "tags_adopted": sum(i["action"] in ("adopt", "none") and bool(i["rb_mytag_id"]) for i in tag_items),
        "tags_cloned": sum(i["action"] == "clone" for i in tag_items),
        "tags_renamed": sum(i["action"] == "rename" for i in tag_items),
        "tags_reused": sum(i["action"] == "reuse_empty" for i in tag_items),
        "tags_skipped": sum(i["action"] == "none" and not i["rb_mytag_id"] for i in tag_items),
        "assignments_lost": sum(i["lost_assignments"] for i in tag_items),
        "user_tags_affected": affected,
        "smart_created": sum(i["action"] == "create" for i in smart),
        "smart_renamed": sum(i["action"] in ("rename", "rename_update") for i in smart),
        "smart_updated": sum(i["action"] in ("update", "rename_update") for i in smart),
        "smart_unused": len(unused),
    }
    summary["changes"] = (sum(i["action"] in DB_ACTIONS_GROUP for i in group_items)
                          + sum(i["action"] in DB_ACTIONS_TAG for i in tag_items)
                          + sum(i["action"] in DB_ACTIONS_SMART for i in smart))
    rb_unknown = [{"rb_mytag_id": r["id"], "name": r["name"], "group": rbg[r["group"]]["name"],
                   "count": r["count"]}
                  for r in sorted(rbt.values(), key=lambda r: (rbg[r["group"]]["seq"], r["seq"]))
                  if r["id"] not in used]
    plan = {"version": PLAN_VERSION, "groups": group_items, "tags": tag_items, "smart": smart,
            "smart_unused": unused, "rb_unknown": rb_unknown, "summary": summary,
            "warnings": sorted(set(warnings)), "group_choice": {k: v for k, v in choice.items() if v},
            "smart_playlists": bool(smart_playlists), "recently_added_days": int(recently_added_days)}
    plan["hash"] = plan_hash(plan)
    return plan


def _tag_item(t, action, row, rb_group_id, reason=None) -> dict:
    return {"tag_id": t["id"], "name": t["name"], "section": t.get("section"), "group_id": t.get("group"),
            "action": action, "rb_mytag_id": row["id"] if row else None, "rb_group_id": rb_group_id,
            "old_name": row["name"] if row else None, "new_name": t["name"],
            "assignments": row["count"] if row else 0, "lost_assignments": 0, "reason": reason}


def plan_hash(plan) -> str:
    """Hash of what a plan would DO (actions, rows, names, lost counts, smart rules) --
    not of informational counts, so tagging runs in between don't invalidate it, but any
    change to what would be written (or lost) does."""
    core = {
        "v": PLAN_VERSION,
        "groups": [[g["group_id"], g["action"], g["rb_group_id"], g["rb_name"], g["old_name"],
                    g["lost_assignments"]] for g in plan.get("groups", [])],
        "tags": [[t["tag_id"], t["action"], t["rb_mytag_id"], t["rb_group_id"], t["old_name"], t["new_name"],
                  t["lost_assignments"]] for t in plan.get("tags", [])],
        "smart": [[s["key"], s["kind"], s["action"], s["rb_playlist_id"], s["old_name"], s["new_name"],
                   s["parent"], s["rule"]] for s in plan.get("smart", [])],
    }
    return hashlib.sha256(json.dumps(core, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:20]


# ── smart playlists plan ──────────────────────────────────────────────────────
def _smart_layout(cat, days, skip=frozenset()) -> list:
    """Wanted folders/lists in order: (key, kind, name, parent key, rule, link ref).
    `skip`: tags that get no My Tag row this time (no slot) -- no list for them."""
    out = [("root", "folder", ROOT_FOLDER, None, None, ("folders", "root"))]
    for sec in SECTIONS:
        lists = []
        tids = []
        for t in cat["tags"]:
            if t.get("section") != sec or not tag_in_rb(cat, t) or t["id"] in skip:
                continue
            if t.get("role") == "recently_added":
                # Date-based instead of the tag: pipe03 stops assigning it when smart
                # playlists are on (it was stuck on 1,429 tracks).
                lists.append(("flag/recently_added", "smart", "Recently Added", f"folder:{sec}",
                              _rule_recent(days), ("extra", "flag/recently_added")))
                continue
            tids.append(t["id"])
            lists.append((f"tag:{t['id']}", "smart", display_name(t), f"folder:{sec}", _rule_tag(t["id"]),
                          ("tag", t["id"])))
        if tids:
            lists.append((f"{sec}/not_tagged", "smart", f"{sec} Not Tagged", f"folder:{sec}",
                          _rule_not_tagged(tids), ("extra", f"{sec}/not_tagged")))
        if lists:
            out.append((f"folder:{sec}", "folder", f"{sec} Tags", "root", None, ("folders", sec)))
            out += lists
    out.append(("folder:rating", "folder", RATING_FOLDER, "root", None, ("folders", "rating")))
    for n, name in enumerate(RATING_NAMES):
        out.append((f"rating/{n}", "smart", name, "folder:rating", _rule_rating(n), ("extra", f"rating/{n}")))
    return out


def _link_get(links, ref):
    kind, k = ref
    if kind == "folders":
        e = links["rb_folders"].get(k) or {}
        return e.get("id"), e.get("name")
    if kind == "extra":
        e = links["rb_extra_lists"].get(k) or {}
        return e.get("id"), e.get("name")
    e = links["tags"].get(k) or {}
    return e.get("rb_smart_id"), e.get("rb_smart_name")


def _link_set(links, ref, pid, name):
    kind, k = ref
    if kind == "folders":
        links["rb_folders"][k] = {"id": str(pid), "name": name}
    elif kind == "extra":
        links["rb_extra_lists"][k] = {"id": str(pid), "name": name}
    else:
        ent = tag_links.tag_entry(links, k)
        ent["rb_smart_id"], ent["rb_smart_name"] = str(pid), name


def _plan_smart(db, cat, links, tag_ids, days, warnings, skip=frozenset()):
    pls = _read_playlists(db)
    layout = _smart_layout(cat, days, skip)
    resolved = {}                     # key -> existing playlist id
    taken = set()
    items = []
    for key, kind, name, parent, rule, ref in layout:
        attr = 1 if kind == "folder" else 4
        lid, _lname = _link_get(links, ref)
        pid = None
        if lid and lid in pls and pls[lid]["attr"] == attr and lid not in taken:
            pid = lid
        else:
            if lid:
                warnings.append(f"smart_link_lost:{key}")
            # Links lost (or first run after a restore): adopt our own folder/list by exact
            # name inside OUR folders only -- never a user's list elsewhere.
            parent_pid = "root" if parent is None else resolved.get(parent)
            if parent_pid:
                pid = next((p["id"] for p in sorted(pls.values(), key=lambda p: p["seq"])
                            if p["parent"] == parent_pid and p["attr"] == attr and p["name"] == name
                            and p["id"] not in taken and (parent is not None or kind == "folder")), None)
        item = {"key": key, "kind": kind, "action": "create", "rb_playlist_id": pid, "old_name": None,
                "new_name": name, "parent": parent, "rule": rule}
        if pid:
            taken.add(pid)
            resolved[key] = pid
            cur = pls[pid]
            item["old_name"] = cur["name"]
            ren = cur["name"] != name
            upd = False
            if rule is not None:
                r = _resolve_rule(rule, tag_ids)
                upd = r is None or smart_xml(pid, r[0], r[1]) != cur["smart"]
            item["action"] = ("rename_update" if ren and upd else "rename" if ren else
                              "update" if upd else "none")
        items.append(item)
    unused = []
    wanted_tags = {k[4:] for k, *_ in layout if k.startswith("tag:")}
    for tid, ent in sorted(links["tags"].items()):
        sid = (ent or {}).get("rb_smart_id")
        if sid and sid in pls and tid not in wanted_tags and sid not in taken:
            unused.append({"key": f"tag:{tid}", "rb_playlist_id": sid, "name": pls[sid]["name"]})
    for k, ent in sorted(links["rb_extra_lists"].items()):
        sid = (ent or {}).get("id")
        if sid and sid in pls and sid not in taken:
            unused.append({"key": k, "rb_playlist_id": sid, "name": pls[sid]["name"]})
    for k, ent in sorted(links["rb_folders"].items()):
        sid = (ent or {}).get("id")
        if sid and sid in pls and sid not in taken:
            unused.append({"key": f"folder:{k}", "rb_playlist_id": sid, "name": pls[sid]["name"]})
    return items, unused


# ══════════════════════════════════════════════════════════════════════════════
# apply
# ══════════════════════════════════════════════════════════════════════════════
def _tables():
    from rb_safety import _tables as t
    return t()


def _stale(msg):
    return RbTagsError("plan_stale", f"Rekordbox changed since the preview ({msg}). Make the preview again.")


def _new_tag_id(taken: set) -> str:
    while True:
        v = str(secrets.randbelow((1 << 32) - 1000) + 1000)       # random uint32, like RB's own
        if v not in taken:
            taken.add(v)
            return v


def _tag_row(T, tpl, *, tid, seq, name, parent, ts):
    spec = tpl["tag_row"]
    vals = {c: s["value"] for c, s in spec.items() if "value" in s}
    vals.update(ID=tid, Seq=seq, Name=name, ParentID=parent, UUID=str(uuid.uuid4()),
                created_at=ts, updated_at=ts)        # rb_local_usn: stamped by staged_write
    vals.pop("rb_local_usn", None)
    return T.DjmdMyTag(**vals)


def _group_row(T, tpl, *, gid, name, ts):
    spec = tpl.get("group_row") or {}
    fm = {c: (spec.get(c) or {}).get("format") for c in ("ID", "UUID", "Seq")}
    if fm != {"ID": "small_int_string", "UUID": "same_as_ID", "Seq": "same_as_ID"}:
        raise RbTagsError("template_unsupported", "The row recipe has no usable rule for new My Tag groups.")
    vals = {c: s["value"] for c, s in spec.items() if isinstance(s, dict) and "value" in s}
    vals.update(ID=gid, UUID=gid, Seq=int(gid), Name=name, created_at=ts, updated_at=ts)
    return T.DjmdMyTag(**vals)


def _limits_invariant(con):
    """Rekordbox's own limits still hold after the write: <= 4 groups, <= 50 per group."""
    alive = "COALESCE(rb_local_deleted, 0) = 0"
    n = con.execute(f"SELECT COUNT(*) FROM djmdMyTag WHERE Attribute = 1 AND ParentID = 'root' AND {alive}").fetchone()[0]
    out = []
    if n > MAX_TAG_GROUPS:
        out.append(f"{n} My Tag groups (max {MAX_TAG_GROUPS})")
    for gid, c in con.execute(f"SELECT ParentID, COUNT(*) FROM djmdMyTag WHERE Attribute = 0 AND {alive} "
                              "GROUP BY ParentID").fetchall():
        if c > MAX_TAGS_PER_GROUP:
            out.append(f"group {gid} has {c} tags (max {MAX_TAGS_PER_GROUP})")
    return out


def _keep_xml_layout(db):
    """Make db.playlist_xml.save() write masterPlaylists6.xml the way rekordbox does
    (its header, blank line, 2-space indent, CRLF, attribute order) instead of
    pyrekordbox's re-indented LF version, so a STACKS write changes only the nodes that
    changed. Falls back to pyrekordbox's writer for a layout it doesn't recognise."""
    px = getattr(db, "playlist_xml", None)
    if px is None or getattr(px, "_stacks_layout", False):
        return
    try:
        orig = Path(px.path).read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return
    if [c.tag for c in px.root] != ["PRODUCT", "PLAYLISTS"]:
        return
    nl = "\r\n" if "\r\n" in orig else "\n"
    lines = orig.split(nl)
    header = lines[0] if lines and lines[0].startswith("<?xml") else '<?xml version="1.0" encoding="UTF-8"?>'
    blank = len(lines) > 1 and lines[1] == ""
    trailing = orig.endswith(nl)
    plain_save = px.save

    def tag_xml(el):
        import xml.etree.ElementTree as ET
        s = ET.tostring(el, encoding="unicode", short_empty_elements=True).strip()
        return s.replace(" />", "/>")

    def save(path=None, indent=None):
        try:
            root_attrs = "".join(f' {k}="{_esc(v)}"' for k, v in px.root.attrib.items())
            out = [header] + ([""] if blank else []) + [f"<MASTER_PLAYLIST{root_attrs}>",
                                                        "  " + tag_xml(px.product), "  <PLAYLISTS>"]
            out += ["    " + tag_xml(n) for n in px.playlists]
            out += ["  </PLAYLISTS>", "</MASTER_PLAYLIST>"]
            text = nl.join(out) + (nl if trailing else "")
        except Exception:                                   # noqa: BLE001 -- never lose the write
            return plain_save(path, indent)
        with open(str(path or px.path), "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        px._changed = False

    px.save = save
    px._stacks_layout = True


def apply_rb_changes(db, plan, links, *, result=None, template=None) -> dict:
    """Carry out `plan` on `db` (an rb_safety.staged_write database) and return the
    updated links. Every row the plan touches is re-checked first (still there, same
    name, same assignment count; reused tags still empty) -- RbTagsError("plan_stale")
    otherwise, which makes staged_write discard everything. New tag IDs and allowed
    assignment removals are declared on db.stacks; `result` (a dict) receives
    new_tag_ids, removed_from (tag ids), rb_renames {old: new} for same-identity renames,
    and smart counts."""
    T = _tables()
    links = _norm_links(links)
    _keep_xml_layout(db)
    res = {"new_tag_ids": [], "created_groups": [], "removed_from": [], "rb_renames": {},
           "renamed": 0, "cloned": 0, "reused": 0, "smart_created": 0, "smart_renamed": 0,
           "smart_updated": 0}
    stacks = getattr(db, "stacks", None)
    st = read_rb_tags(db)
    rbg, rbt = st["groups"], st["tags"]
    needs_tpl = any(t["action"] == "clone" for t in plan.get("tags", [])) or \
        any(g["action"] == "create" for g in plan.get("groups", []))
    tpl = template or (load_template() if needs_tpl else None)
    ts = _now_ms()

    def row(tid):
        r = db.query(T.DjmdMyTag).filter(T.DjmdMyTag.ID == str(tid)).one_or_none()
        if r is None or (r.rb_local_deleted or 0):
            raise _stale(f"My Tag {tid} is gone")
        return r

    # groups
    for g in plan.get("groups", []):
        gid = g["rb_group_id"]
        if g["action"] == "create":
            if gid in st["all_ids"]:
                raise _stale(f"group slot {gid} is taken")
            db.add(_group_row(T, tpl, gid=gid, name=g["rb_name"], ts=ts))
            res["created_groups"].append(gid)
        else:
            if gid not in rbg or rbg[gid]["name"] != g["old_name"]:
                raise _stale(f"group {g['old_name']!r} changed")
            if g["action"] in ("overwrite", "rename") and g["old_name"] != g["rb_name"]:
                r = row(gid)
                r.Name = g["rb_name"]
                r.updated_at = ts
        e = tag_links.group_entry(links, g["group_id"])
        e["rb_group_id"], e["rb_name"] = gid, g["rb_name"]

    # tags
    taken = set(st["all_ids"]) | set(res["created_groups"])
    next_seq = {}
    tag_ids = {}
    for t in plan.get("tags", []):
        a = t["action"]
        if a == "none" and not t["rb_mytag_id"]:
            continue
        if a == "clone":
            gid = t["rb_group_id"]
            alive = db.query(T.DjmdMyTag).filter(T.DjmdMyTag.ParentID == gid, T.DjmdMyTag.Attribute == 0).all()
            alive = [r for r in alive if not (r.rb_local_deleted or 0)]
            if len(alive) >= MAX_TAGS_PER_GROUP:
                raise RbTagsError("group_full", f"Rekordbox group {gid} already has {MAX_TAGS_PER_GROUP} tags.")
            seq = next_seq.get(gid) or (max([r.Seq or 0 for r in alive] or [0]) + 1)
            next_seq[gid] = seq + 1
            new_id = _new_tag_id(taken)
            db.add(_tag_row(T, tpl, tid=new_id, seq=seq, name=t["new_name"], parent=gid, ts=ts))
            res["new_tag_ids"].append(new_id)
            res["cloned"] += 1
            rid = new_id
        else:
            rid = t["rb_mytag_id"]
            cur = rbt.get(rid)
            if cur is None or cur["name"] != t["old_name"]:
                raise _stale(f"tag {t['old_name']!r} changed")
            if a == "reuse_empty" and cur["count"] != 0:
                raise _stale(f"tag {cur['name']!r} is no longer empty")
            if t.get("takeover") and cur["count"] != t["lost_assignments"]:
                raise _stale(f"tag {cur['name']!r} now has {cur['count']} tracks")
            if a in ("rename", "reuse_empty"):
                r = row(rid)
                if t.get("takeover") and t["lost_assignments"]:
                    # The user agreed (counted in user_tags_affected) that this tag's
                    # tracks lose it: a tag that now means something else must start empty.
                    for s in db.query(T.DjmdSongMyTag).filter(T.DjmdSongMyTag.MyTagID == rid).all():
                        if not (s.rb_local_deleted or 0):
                            db.delete(s)
                    res["removed_from"].append(rid)
                if r.Name != t["new_name"]:
                    r.Name = t["new_name"]
                    r.updated_at = ts
                if a == "reuse_empty":
                    res["reused"] += 1
                else:
                    res["renamed"] += 1
                    if not t.get("takeover"):
                        res["rb_renames"][t["old_name"]] = t["new_name"]
        tag_ids[t["tag_id"]] = rid
        e = tag_links.tag_entry(links, t["tag_id"])
        e["rb_mytag_id"], e["rb_name"] = str(rid), t["new_name"]

    if stacks is not None:
        stacks.allow_new_tags(res["new_tag_ids"] + res["created_groups"])
        stacks.allow_remove_tags(res["removed_from"])
        stacks.add_invariant(_limits_invariant)

    if plan.get("smart"):
        _apply_smart(db, plan["smart"], links, tag_ids, res)
    if result is not None:
        result.update(res)
    return links


def _smart_list_obj(logical, conds):
    """A pyrekordbox SmartList whose XML is rekordbox's own format. pyrekordbox's
    to_xml() always subtracts 2^32 from the NODE Id; rekordbox writes the ID as a
    signed int32 (positive below 2^31), and smart_xml() does the same."""
    from pyrekordbox.db6.smartlist import SmartList

    class _StacksSmartList(SmartList):
        def to_xml(self):
            return smart_xml(self.playlist_id, self.logical_operator, conds, self.auto_update)

    return _StacksSmartList(logical_operator=logical, auto_update=0)


def _apply_smart(db, items, links, tag_ids, res):
    T = _tables()
    layout_ref = {}
    ids = {}
    for it in items:
        key = it["key"]
        if key == "root" or key.startswith("folder:"):
            sec = "root" if key == "root" else key.split(":", 1)[1]
            ref = ("folders", sec)
        elif key.startswith("tag:"):
            ref = ("tag", key[4:])
        else:
            ref = ("extra", key)
        layout_ref[key] = ref
        ts = _now_ms()
        if it["action"] == "create":
            parent = ids.get(it["parent"]) if it["parent"] else None
            if it["parent"] and not parent:
                raise _stale(f"folder for {it['new_name']!r} is missing")
            if it["kind"] == "folder":
                pl = db.create_playlist_folder(it["new_name"], parent=parent)
            else:
                r = _resolve_rule(it["rule"], tag_ids)
                if r is None:
                    raise _stale(f"a tag for smart list {it['new_name']!r} is missing")
                pl = db.create_smart_playlist(it["new_name"], _smart_list_obj(*r), parent=parent)
            pl.created_at = pl.updated_at = ts
            res["smart_created"] += 1
        else:
            pl = db.query(T.DjmdPlaylist).filter(T.DjmdPlaylist.ID == str(it["rb_playlist_id"])).one_or_none()
            if pl is None or pl.Name != it["old_name"]:
                raise _stale(f"playlist {it['old_name']!r} changed")
            if it["action"] in ("rename", "rename_update"):
                db.rename_playlist(pl, it["new_name"])
                pl.updated_at = ts
                res["smart_renamed"] += 1
            if it["action"] in ("update", "rename_update"):
                r = _resolve_rule(it["rule"], tag_ids)
                if r is None:
                    raise _stale(f"a tag for smart list {it['new_name']!r} is missing")
                pl.SmartList = smart_xml(pl.ID, r[0], r[1])
                pl.updated_at = ts
                res["smart_updated"] += 1
        ids[key] = str(pl.ID)
        _link_set(links, ref, pl.ID, it["new_name"])


def merge_rb_links(current, applied) -> dict:
    """`current` (the links file now, which pipe00 may have changed meanwhile) with the
    Rekordbox-side fields of `applied` (what apply_rb_changes returned). Spotify fields
    stay as they are in `current`."""
    out = _norm_links(current)
    ap = _norm_links(applied)
    for tid, ent in ap["tags"].items():
        e = tag_links.tag_entry(out, tid)
        for f in ("rb_mytag_id", "rb_name", "rb_smart_id", "rb_smart_name"):
            if ent.get(f) is not None:
                e[f] = ent[f]
    for gid, ent in ap["groups"].items():
        out["groups"][gid] = dict(tag_links.group_entry(out, gid), **{k: v for k, v in ent.items()
                                                                      if v is not None})
    for k in ("rb_folders", "rb_extra_lists"):
        out[k].update(copy.deepcopy(ap[k]))
    return out


# ══════════════════════════════════════════════════════════════════════════════
# import check
# ══════════════════════════════════════════════════════════════════════════════
def import_check(db, expected_paths) -> dict:
    """Which expected tracks rekordbox has (djmdContent.FolderPath, compared
    case-insensitively in drive-letter form) and has analysed (Analysed set, or an
    AnalysisDataPath). Lists hold the paths as given."""
    have = {}
    for fp, analysed, adp in _q(db, "SELECT FolderPath, Analysed, AnalysisDataPath FROM djmdContent "
                                    "WHERE COALESCE(rb_local_deleted, 0) = 0 AND FolderPath IS NOT NULL"):
        k = to_key(fp)
        ok = bool(analysed) or bool((adp or "").strip())
        have[k] = have.get(k, False) or ok
    out = {"present_analysed": [], "missing": [], "not_analysed": []}
    for p in expected_paths:
        k = to_key(p)
        if k not in have:
            out["missing"].append(p)
        elif have[k]:
            out["present_analysed"].append(p)
        else:
            out["not_analysed"].append(p)
    return out
