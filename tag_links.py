#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tag_links.py — what each catalog tag is called and identified by in Rekordbox and Spotify
==========================================================================================
db/tag_links.json remembers, per catalog tag id, the Rekordbox My Tag row, the Spotify
list and the STACKS smart playlist it was last applied to, under the name it had then.
That is what turns a rename in the tag editor into a rename (same RB row, same Spotify
list, same smart playlist) instead of a new tag next to the old one: the config holds
the wanted name, this file the last applied one; pending_renames() is the difference.

Pure: no pyrekordbox, no Spotify. Writers run in both venvs.

    {"version": 1,
     "tags":   {tag_id: {"rb_mytag_id", "rb_name", "sp_playlist_id", "sp_name",
                         "rb_smart_id", "rb_smart_name"}},          (all str or null)
     "groups": {group_id: {"rb_group_id", "rb_name"}},
     "rb_folders":     {"root" | "<section>" | "rating": {"id", "name"}},
     "rb_extra_lists": {"<section>/not_tagged" | "rating/<n>" | "flag/recently_added": {"id", "name"}}}
"""
import copy
import json
import os
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from dj_paths import atomic_write_json, to_path
from config import _sp_safe, display_name, normalize_catalog, tag_in_rb

LINKS_VERSION = 1
LINKS_FILENAME = "tag_links.json"          # in paths.db
TAG_FIELDS = ("rb_mytag_id", "rb_name", "sp_playlist_id", "sp_name", "rb_smart_id", "rb_smart_name")
GROUP_FIELDS = ("rb_group_id", "rb_name")
SIDES = ("rb", "sp", "smart")


def empty_links() -> dict:
    return {"version": LINKS_VERSION, "tags": {}, "groups": {}, "rb_folders": {}, "rb_extra_lists": {}}


def _normalize(links) -> dict:
    out = empty_links()
    if not isinstance(links, dict):
        return out
    for k, v in links.items():                       # keep unknown keys (newer STACKS)
        if k not in out:
            out[k] = copy.deepcopy(v)
    for tid, ent in (links.get("tags") or {}).items():
        if isinstance(ent, dict):
            e = {f: ent.get(f) for f in TAG_FIELDS}
            e.update({k: v for k, v in ent.items() if k not in e})
            out["tags"][str(tid)] = e
    for gid, ent in (links.get("groups") or {}).items():
        if isinstance(ent, dict):
            e = {f: ent.get(f) for f in GROUP_FIELDS}
            e.update({k: v for k, v in ent.items() if k not in e})
            out["groups"][str(gid)] = e
    for key in ("rb_folders", "rb_extra_lists"):
        for name, ent in (links.get(key) or {}).items():
            if isinstance(ent, dict):
                out[key][str(name)] = {"id": ent.get("id"), "name": ent.get("name"),
                                       **{k: v for k, v in ent.items() if k not in ("id", "name")}}
    return out


def links_path(cfg) -> Path:
    """db/tag_links.json of a loaded Config."""
    return Path(cfg.paths.db) / LINKS_FILENAME


def load_links(path) -> dict:
    """The links file, normalised; an empty structure when there is none yet.
    A damaged file is set aside as <name>.corrupt-<time> (never silently overwritten):
    the links can be rebuilt by matching names, the damaged copy is there to inspect."""
    p = to_path(path)
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return empty_links()
    except (ValueError, OSError) as e:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        try:
            os.replace(p, p.with_name(f"{p.name}.corrupt-{ts}"))
        except OSError:
            pass
        print(f"  !! {p.name} was unreadable ({e}); kept as {p.name}.corrupt-{ts}, starting fresh",
              file=sys.stderr)
        return empty_links()
    return _normalize(data)


@contextmanager
def _locked(path):
    """Exclusive lock on <path>.lock for the duration of a read-modify-write, so two
    writers (pipeline stage + web server) can't lose each other's changes. No-op where
    fcntl doesn't exist; atomic_write_json still keeps the file itself whole."""
    p = to_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        import fcntl
    except ImportError:
        yield
        return
    with open(p.with_name(p.name + ".lock"), "a") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def save_links(path, links) -> dict:
    """Write the links atomically (temp file + os.replace) under the file lock. Returns
    what was written. For load-change-save use update_links(), which holds the lock
    across all three steps."""
    data = _normalize(links)
    with _locked(path):
        atomic_write_json(path, data)
    return data


def update_links(path, fn) -> dict:
    """Read-modify-write under the lock: fn(links) changes the dict in place (or returns
    a new one); the result is saved atomically and returned."""
    with _locked(path):
        links = load_links(path)
        res = fn(links)
        data = _normalize(res if isinstance(res, dict) else links)
        atomic_write_json(path, data)
    return data


def tag_entry(links: dict, tag_id: str) -> dict:
    """The (created if missing) link entry of a tag -- edit it in place."""
    ent = links.setdefault("tags", {}).setdefault(str(tag_id), {})
    for f in TAG_FIELDS:
        ent.setdefault(f, None)
    return ent


def group_entry(links: dict, group_id: str) -> dict:
    ent = links.setdefault("groups", {}).setdefault(str(group_id), {})
    for f in GROUP_FIELDS:
        ent.setdefault(f, None)
    return ent


def pending_renames(catalog: dict, links: dict, side: str, *, suffix: str = " [RB]") -> list:
    """[{tag_id, old, new}] for linked tags whose wanted name differs from the name last
    applied on that side:
      "rb"    -> My Tag name        (tags going to Rekordbox, with an rb_mytag_id)
      "sp"    -> Spotify list name  (tags with a Spotify list, with an sp_playlist_id)
      "smart" -> smart playlist name = display name (tags going to RB, with an rb_smart_id)
    Tags that were switched off or removed from the catalog are not renamed: removing a
    tag only stops syncing it."""
    if side not in SIDES:
        raise ValueError(f"side must be one of {SIDES}, not {side!r}")
    cat = normalize_catalog(catalog)
    tl = (links or {}).get("tags") or {}
    out = []
    for t in cat["tags"]:
        ent = tl.get(t.get("id"))
        if not ent:
            continue
        if side == "rb":
            if not tag_in_rb(cat, t) or not ent.get("rb_mytag_id"):
                continue
            old, new = ent.get("rb_name"), t["name"]
        elif side == "sp":
            if not t.get("sp_list") or not ent.get("sp_playlist_id"):
                continue
            old, new = ent.get("sp_name"), f"{_sp_safe(t['name'])}{suffix}"
        else:
            if not tag_in_rb(cat, t) or not ent.get("rb_smart_id"):
                continue
            old, new = ent.get("rb_smart_name"), display_name(t)
        if old and new and old != new:
            out.append({"tag_id": t["id"], "old": old, "new": new})
    return out


def pending_group_renames(catalog: dict, links: dict) -> list:
    """[{group_id, old, new}] for RB groups whose rb_name changed since last applied."""
    cat = normalize_catalog(catalog)
    gl = (links or {}).get("groups") or {}
    out = []
    for g in cat["groups"]:
        ent = gl.get(g.get("id"))
        if not ent or not ent.get("rb_group_id") or not g.get("in_rb"):
            continue
        old, new = ent.get("rb_name"), g.get("rb_name")
        if old and new and old != new:
            out.append({"group_id": g["id"], "old": old, "new": new})
    return out


def _remap_list(names, mapping):
    """(new list, replacements) -- names mapped, duplicates dropped, sortedness kept."""
    if not names or not mapping:
        return names, 0
    n, out, seen = 0, [], set()
    for x in names:
        y = mapping.get(x, x)
        n += (y != x)
        if y not in seen:
            seen.add(y)
            out.append(y)
    if n and list(names) == sorted(names):
        out.sort()
    return out, n


def remap_ledger_names(ledger, rb_map: dict, sp_map: dict) -> int:
    """Rename tags inside the sync ledger, in place: entry["spot"] holds RB tag names
    (rb_map old -> new), entry["spotify_playlists"] Spotify list names (sp_map old -> new).
    Returns the number of names replaced. The caller saves the ledger (atomically)."""
    entries = ledger.values() if isinstance(ledger, dict) else (ledger or [])
    total = 0
    for e in entries:
        if not isinstance(e, dict):
            continue
        for key, mapping in (("spot", rb_map), ("spotify_playlists", sp_map)):
            vals = e.get(key)
            if isinstance(vals, list):
                new, n = _remap_list(vals, mapping or {})
                if n:
                    e[key] = new
                    total += n
    return total


def is_legacy_sp_list(name: str, current_sp_names, suffix: str) -> bool:
    """A Spotify list that looks like a STACKS tag list ("... [RB]") but isn't one of the
    current tag lists -- e.g. 'Favorite [RB]' from before tags carried their prefix.
    STACKS ignores those (not offered as extra playlists, never downloaded or synced)."""
    if not suffix or not name or not name.endswith(suffix):
        return False
    return name not in set(current_sp_names or ())
