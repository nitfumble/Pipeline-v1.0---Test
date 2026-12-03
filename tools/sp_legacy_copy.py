#!/usr/bin/env python3
"""sp_legacy_copy.py -- one-off: copy your old Spotify tag lists into the STACKS ones.

Before config v2, Floor and Flag lists had no section prefix ('Favorite [RB]',
'Main Floor [RB]'). STACKS now syncs 'Flag - Favorite [RB]', 'Floor - Main Floor
[RB]', ... and ignores the old lists. This adds every track of an old list that is
missing from its new list. It only ADDS: nothing is removed from any list, and the
old lists are left as they are (delete them in Spotify when you're happy).

The next Tag run then sees these tracks as "added on Spotify" and gives them their
Rekordbox tag.

Every batch added is logged to db/sp_legacy_copy_ops.jsonl (for undo).

    python tools/sp_legacy_copy.py            # dry run: what would be added
    python tools/sp_legacy_copy.py --apply
"""
import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config                                                   # noqa: E402
import rb_tags                                                  # noqa: E402
import tag_links                                                # noqa: E402
from pipeline_03_tag import (_sp_all_items, _sp_all_playlists, _sp_call,   # noqa: E402
                             _sp_client, read_sp_lists)


def bare(name: str, suffix: str) -> str:
    """'Flag - Favorite [RB]' / 'Favorite [RB]' -> match key of 'Favorite'."""
    n = name[: -len(suffix)] if suffix and name.endswith(suffix) else name
    return rb_tags.match_key(n.split(" - ", 1)[1] if " - " in n else n)


def pair_lists(all_lists: dict, tag_lists: dict, suffix: str) -> list:
    """[(old name, old id, tag id, new name)] for every legacy list with a tag list of
    the same bare name. all_lists {name: id}; tag_lists {tag id: new list name}."""
    new_names = set(tag_lists.values())
    by_bare = {}
    for tid, nm in tag_lists.items():
        by_bare.setdefault(bare(nm, suffix), (tid, nm))
    out = []
    for name, pid in sorted(all_lists.items()):
        if not tag_links.is_legacy_sp_list(name, new_names, suffix):
            continue
        hit = by_bare.get(bare(name, suffix))
        if hit:
            out.append((name, pid, hit[0], hit[1]))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true", help="add the missing tracks on Spotify")
    args = ap.parse_args(argv)

    cfg = config.load()
    suffix = cfg.rekordbox.get("playlist_suffix", " [RB]") or " [RB]"
    catalog = cfg.tag_catalog()
    links = tag_links.load_links(tag_links.links_path(cfg))
    client = _sp_client(cfg)
    members, pids, warns = read_sp_lists(cfg, client, catalog, links)
    by_id = {t["id"]: t for t in config.normalize_catalog(catalog)["tags"]}
    tag_lists = {tid: cfg.sp_name(by_id[tid]) for tid in pids if tid in by_id}
    pairs = pair_lists(_sp_all_playlists(client), tag_lists, suffix)
    if not pairs:
        print("No old tag lists found that pair with a STACKS list. Nothing to do.")
        return 0

    plan = []
    for old, old_id, tid, new in pairs:
        old_ids = [(it.get("track") or {}).get("id") for it in _sp_all_items(client, old_id)]
        old_ids = list(dict.fromkeys(i for i in old_ids if i))
        missing = [i for i in old_ids if i not in members.get(tid, set())]
        plan.append((old, tid, new, len(old_ids), missing))
        print(f"  {old:<32} -> {new:<36} {len(old_ids):>4} tracks, {len(missing):>4} to add")
    total = sum(len(p[4]) for p in plan)
    print(f"\n  {total} tracks to add in total. Nothing is removed anywhere.")
    if not args.apply:
        print("  Dry run: Spotify unchanged. Run with --apply to add them.")
        return 0

    ops = Path(cfg.paths.db) / "sp_legacy_copy_ops.jsonl"
    added = 0
    for old, tid, new, _n, missing in plan:
        for i in range(0, len(missing), 100):
            batch = missing[i:i + 100]
            _sp_call(client.playlist_add_items, pids[tid], batch)
            with open(ops, "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                    "op": "add", "from": old, "playlist": new, "playlist_id": pids[tid],
                                    "tag_id": tid, "track_ids": batch}) + "\n")
            added += len(batch)
    print(f"  Added {added} tracks (log: {ops}). Run Tag & Sync to give them their Rekordbox tags.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
