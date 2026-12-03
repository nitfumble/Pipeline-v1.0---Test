"""Tag edits made in the STACKS tag editor, waiting for the next Tag & Sync run.

db/tag_edits.json  {track key: {"add": [tag names], "remove": [tag names], "at": iso time}}

An edit is a difference against what STACKS showed for the track (its computed tags plus
the ledger's synced tags) -- not a full tag set, because that view is not Rekordbox's
own state. The Tag stage writes an edit into Rekordbox (and the synced Spotify lists) and
then drops it; an edit for a track Rekordbox hasn't imported/analysed yet stays.

Before Dec 2026 the editor saved full sets in db/tag_overrides.json that never reached
Rekordbox; that file is not read any more. Shared by app.py and pipeline_03_tag.py."""
from __future__ import annotations

import json
from pathlib import Path

from dj_paths import atomic_write_json

EDITS_FILE = "tag_edits.json"
UI_GROUPS = ("Genre", "Set Position", "Vibe", "Extras")


def path(db_dir) -> Path:
    return Path(db_dir) / EDITS_FILE


def _clean(e) -> dict | None:
    # Old tag_overrides.json-style entries ({group: [names]}) have neither list: ignored.
    if not isinstance(e, dict) or not isinstance(e.get("add", []), list) \
            or not isinstance(e.get("remove", []), list):
        return None
    add = [str(n) for n in e.get("add") or [] if n]
    rem = [str(n) for n in e.get("remove") or [] if n]
    if not add and not rem:
        return None
    return {"add": sorted(set(add)), "remove": sorted(set(rem) - set(add)), "at": e.get("at")}


def load(db_dir) -> dict:
    """{key: edit}. Unreadable files and malformed entries count as no edits."""
    try:
        data = json.loads(path(db_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for k, e in data.items():
        c = _clean(e)
        if c:
            out[str(k)] = c
    return out


def save(db_dir, edits: dict) -> None:
    atomic_write_json(path(db_dir), {k: v for k, v in sorted(edits.items()) if _clean(v)})


def _flat(tags) -> set:
    if isinstance(tags, dict):
        return {str(n) for g in tags.values() for n in (g or []) if n}
    return {str(n) for n in tags or [] if n}


def diff(base, new) -> dict:
    """{"add": [...], "remove": [...]} turning `base` into `new` (both {group: [names]}
    or flat lists). Adding a tag back that was removed simply cancels the removal."""
    b, n = _flat(base), _flat(new)
    return {"add": sorted(n - b), "remove": sorted(b - n)}


def set_edit(edits: dict, key: str, d: dict, at: str | None = None) -> dict:
    """Store (or clear, when it changes nothing) the edit for one track."""
    c = _clean({**d, "at": at})
    if c:
        edits[key] = c
    else:
        edits.pop(key, None)
    return edits


def apply_display(tags: dict, edit: dict | None, group_of: dict) -> dict:
    """The track's tags as the editor shows them: STACKS' view with the edit applied.
    `group_of` maps a tag name to its UI group (app._build_tag_classifier)."""
    out = {g: list((tags or {}).get(g) or []) for g in UI_GROUPS}
    if not edit:
        return out
    rem = set(edit.get("remove") or [])
    for g in out:
        out[g] = [n for n in out[g] if n not in rem]
    for n in edit.get("add") or []:
        g = group_of.get(n, "Extras")
        g = g if g in out else "Extras"
        if n not in out[g]:
            out[g].append(n)
    return out


def name_index(catalog_tags) -> dict:
    """tag name -> catalog tag id. Full names ('Flag - Favorite') and, where free, the
    bare ones ('Favorite') -- old ledgers and edits may hold either."""
    idx = {}
    for t in catalog_tags or []:
        if t.get("name") and t.get("id"):
            idx[t["name"]] = t["id"]
    for t in catalog_tags or []:
        name, sec = t.get("name") or "", t.get("section") or ""
        pre = f"{sec} - "
        if name.startswith(pre):
            idx.setdefault(name[len(pre):], t["id"])
    return idx


def resolve(edits: dict, index: dict) -> tuple:
    """-> ({key: {"add": {tag id}, "remove": {tag id}}}, {unknown names})"""
    out, unknown = {}, set()
    for k, e in (edits or {}).items():
        r = {"add": set(), "remove": set()}
        for side in ("add", "remove"):
            for n in e.get(side) or []:
                tid = index.get(n)
                if tid:
                    r[side].add(tid)
                else:
                    unknown.add(n)
        r["remove"] -= r["add"]
        if r["add"] or r["remove"]:
            out[k] = r
    return out, unknown


def drop_applied(db_dir, applied: dict) -> int:
    """Remove the edits a Tag run has written. Only entries still exactly as the run read
    them: an edit made while the run was going stays for the next one."""
    cur = load(db_dir)
    n = 0
    for k, e in (applied or {}).items():
        if cur.get(k) == e:
            cur.pop(k)
            n += 1
    if n:
        save(db_dir, cur)
    return n
