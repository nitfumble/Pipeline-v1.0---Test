#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
rb_tool.py — the web server's way into Rekordbox
================================================
The server venv has no pyrekordbox, so app.py runs this in the pipeline venv as a
subprocess. Every command prints exactly ONE JSON object on stdout (anything else a
library prints goes to stderr) and exits
    0  ok
    2  refused / expected problem: {"error": <code>, "message": <for people>}
    1  crash: {"error": "crash", "message": ...}

    status
    snapshots
    snapshot --reason R [--pin]
    restore --id ID --confirm ID [--no-ledger] [--no-music-db]
    plan [--group-choice JSON]           read-only; also writes db/rb_plan.json
    apply --hash H [--group-choice JSON] re-plans on the staged copy, refuses if the
                                         hash differs, writes via rb_safety.staged_write
    import-check [--since-last-tag]      which library tracks rekordbox has + analysed

Never touches Spotify.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import sqlite3
import sys
import traceback
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

PLAN_FILE = "rb_plan.json"


class ToolError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ToolError("bad_arguments", message)


def _load_cfg():
    """config.load without the setup gate: status and backups must work before setup
    is complete. Tests replace this."""
    import config
    return config.load(require_setup=False)


def _get(cfg, dotted, default=None):
    from rb_safety import _get as g
    return g(cfg, dotted, default)


def _db_dir(cfg) -> Path:
    d = _get(cfg, "paths.db")
    if not d:
        raise ToolError("no_library", "Set the library folder first (Settings).")
    return Path(d)


def _catalog(cfg) -> dict:
    fn = getattr(cfg, "tag_catalog", None)
    if callable(fn):
        return fn()
    import config
    return config.normalize_catalog(_get(cfg, "tags.catalog") or config.default_tag_catalog())


def _links_path(cfg) -> Path:
    import tag_links
    return _db_dir(cfg) / tag_links.LINKS_FILENAME


def _group_choice(arg):
    if not arg:
        return None
    try:
        v = json.loads(arg)
    except ValueError:
        raise ToolError("bad_arguments", "--group-choice must be JSON, e.g. {\"vibe\": \"3\"}")
    if not isinstance(v, dict):
        raise ToolError("bad_arguments", "--group-choice must be a JSON object")
    return v


def _plan_args(cfg):
    return {"smart_playlists": bool(_get(cfg, "rekordbox.smart_playlists", False)),
            "recently_added_days": int(_get(cfg, "rekordbox.recently_added_days", 30) or 30)}


def _master(cfg):
    import rb_safety
    m = rb_safety._master_db(cfg)
    if not m or not m.is_file():
        raise rb_safety.RbNotWritable("missing_db", rb_safety._MESSAGES["missing_db"].format(path=m or "(not set)"))
    return m


# ── commands ──────────────────────────────────────────────────────────────────
def cmd_status(cfg, a):
    import rb_safety
    return rb_safety.rb_status(cfg)


def cmd_snapshots(cfg, a):
    import rb_safety
    snaps = rb_safety.list_snapshots(cfg)
    return {"snapshots": snaps, "resync_hold": rb_safety.resync_hold(cfg)}


def cmd_snapshot(cfg, a):
    import rb_safety
    if a.reason == "baseline" and a.pin:
        return rb_safety.pin_baseline(cfg)          # taken once, kept forever
    return rb_safety.snapshot(cfg, a.reason, pin=a.pin)


def cmd_restore(cfg, a):
    import rb_safety
    return rb_safety.restore(cfg, a.id, confirm=a.confirm, restore_ledger=not a.no_ledger,
                             restore_music_db=not a.no_music_db)


def cmd_plan(cfg, a):
    import rb_safety
    import rb_tags
    import tag_links
    links = tag_links.load_links(_links_path(cfg))
    with rb_safety.open_readonly(_master(cfg)) as db:
        plan = rb_tags.plan_rb_changes(db, _catalog(cfg), links, group_choice=_group_choice(a.group_choice),
                                       **_plan_args(cfg))
    plan["created"] = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    from dj_paths import atomic_write_json
    atomic_write_json(_db_dir(cfg) / PLAN_FILE, plan)
    return plan


def _saved_choice(cfg):
    try:
        return json.loads((_db_dir(cfg) / PLAN_FILE).read_text(encoding="utf-8")).get("group_choice") or None
    except (OSError, ValueError, AttributeError):
        return None


def _remap_ledger(cfg, rb_map) -> int:
    """Rename tags inside the ledger's `spot` lists after RB renames (same tags, new
    names), so the next tag run doesn't see them as removed + added."""
    if not rb_map:
        return 0
    import tag_links
    from dj_paths import atomic_write_json
    lp = _get(cfg, "paths.ledger")
    if not lp or not Path(lp).is_file():
        return 0
    ledger = json.loads(Path(lp).read_text(encoding="utf-8"))
    n = tag_links.remap_ledger_names(ledger, rb_map, {})
    if n:
        atomic_write_json(lp, ledger)
    return n


def cmd_apply(cfg, a):
    import rb_safety
    import rb_tags
    import tag_links
    choice = _group_choice(a.group_choice) if a.group_choice else _saved_choice(cfg)
    links_file = _links_path(cfg)
    links = tag_links.load_links(links_file)
    catalog = _catalog(cfg)
    pargs = _plan_args(cfg)
    result, out = {}, {"hash": a.hash}

    # Plans without any Rekordbox change only record links: no snapshot, no write.
    with rb_safety.open_readonly(_master(cfg)) as db:
        plan = rb_tags.plan_rb_changes(db, catalog, links, group_choice=choice, **pargs)
        if plan["hash"] != a.hash:
            raise rb_tags.RbTagsError("plan_changed", "Rekordbox or the tag list changed since the preview. "
                                      "Look at the new preview and confirm again.")
        if plan["summary"]["changes"] == 0:
            applied = rb_tags.apply_rb_changes(db, plan, links, result=result)
            out["written"] = False
            out["reason"] = "no_changes"

    if plan["summary"]["changes"]:
        rb_safety.pin_baseline(cfg)          # first write ever: keep the untouched library forever
        with rb_safety.staged_write(cfg, "tag setup") as db:
            plan = rb_tags.plan_rb_changes(db, catalog, links, group_choice=choice, **pargs)
            if plan["hash"] != a.hash:
                db.stacks.abort()
            else:
                applied = rb_tags.apply_rb_changes(db, plan, links, result=result)
        rep = db.stacks.report or {}
        if rep.get("reason") == "aborted":
            raise rb_tags.RbTagsError("plan_changed", "Rekordbox changed since the preview. Look at the new "
                                      "preview and confirm again.")
        out.update(rep)
    tag_links.update_links(links_file, lambda cur: rb_tags.merge_rb_links(cur, applied))
    out["ledger_renamed"] = _remap_ledger(cfg, result.get("rb_renames"))
    out["summary"] = plan["summary"]
    out["result"] = {k: v for k, v in result.items() if k != "new_tag_ids"}
    out["new_tags"] = len(result.get("new_tag_ids", []))
    return out


def _library_paths(cfg, since_last_tag: bool) -> list:
    from dj_paths import to_key, to_path
    mp = _get(cfg, "paths.music_db")
    if not mp or not Path(mp).is_file():
        raise ToolError("no_music_db", "The STACKS track database isn't there yet (run Embed first).")
    con = sqlite3.connect(f"file:{urllib.parse.quote(str(mp))}?mode=ro", uri=True)
    try:
        paths = [r[0] for r in con.execute("SELECT path FROM tracks WHERE path IS NOT NULL")]
    finally:
        con.close()
    paths = [p for p in paths if to_path(p).is_file()]
    if since_last_tag:
        # New since the last tag run + never tagged = no last_sync in the ledger yet.
        lp = _get(cfg, "paths.ledger")
        ledger = {}
        if lp and Path(lp).is_file():
            raw = json.loads(Path(lp).read_text(encoding="utf-8"))
            ledger = {to_key(k): v for k, v in raw.items()} if isinstance(raw, dict) else {}
        paths = [p for p in paths if not (ledger.get(to_key(p)) or {}).get("last_sync")]
    return paths


def cmd_import_check(cfg, a):
    import rb_safety
    import rb_tags
    expected = _library_paths(cfg, a.since_last_tag)
    with rb_safety.open_readonly(_master(cfg)) as db:
        rep = rb_tags.import_check(db, expected)
    rep["expected"] = len(expected)
    rep["counts"] = {k: len(rep[k]) for k in ("present_analysed", "missing", "not_analysed")}
    return rep


COMMANDS = {"status": cmd_status, "snapshots": cmd_snapshots, "snapshot": cmd_snapshot,
            "restore": cmd_restore, "plan": cmd_plan, "apply": cmd_apply, "import-check": cmd_import_check}


def _parser():
    p = _Parser(prog="rb_tool.py", description="STACKS Rekordbox helper (JSON on stdout)")
    sub = p.add_subparsers(dest="cmd", required=True, parser_class=_Parser)
    sub.add_parser("status")
    sub.add_parser("snapshots")
    s = sub.add_parser("snapshot")
    s.add_argument("--reason", default="manual")
    s.add_argument("--pin", action="store_true")
    s = sub.add_parser("restore")
    s.add_argument("--id", required=True)
    s.add_argument("--confirm", required=True)
    s.add_argument("--no-ledger", action="store_true")
    s.add_argument("--no-music-db", action="store_true")
    s = sub.add_parser("plan")
    s.add_argument("--group-choice")
    s = sub.add_parser("apply")
    s.add_argument("--hash", required=True)
    s.add_argument("--group-choice")
    s = sub.add_parser("import-check")
    s.add_argument("--since-last-tag", action="store_true")
    return p


def _json_default(o):
    if isinstance(o, (set, tuple)):
        return list(o)
    if isinstance(o, Path):
        return str(o)
    if isinstance(o, datetime):
        return o.isoformat()
    return str(o)


def main(argv=None, stdout=None) -> int:
    out = stdout or sys.stdout
    try:
        from rb_safety import RbSafetyError
    except Exception:                                   # noqa: BLE001 -- report, don't crash silently
        RbSafetyError = ()                              # type: ignore
    code, payload = 0, None
    try:
        with contextlib.redirect_stdout(sys.stderr):    # one JSON object on stdout, nothing else
            a = _parser().parse_args(argv)
            cfg = _load_cfg()
            payload = COMMANDS[a.cmd](cfg, a)
    except ToolError as e:
        code, payload = 2, {"error": e.code, "message": e.message}
    except RbSafetyError as e:                          # type: ignore[misc]
        code, payload = 2, e.to_dict()
        if getattr(e, "problems", None):
            payload["problems"] = list(e.problems)
    except SystemExit as e:                             # config.load's "not set up" exit
        code, payload = 2, {"error": "config", "message": str(e.code if e.code is not None else e)}
    except Exception as e:                              # noqa: BLE001
        traceback.print_exc(file=sys.stderr)
        code, payload = 1, {"error": "crash", "message": f"{type(e).__name__}: {e}"}
    out.write(json.dumps(payload, ensure_ascii=False, default=_json_default) + "\n")
    out.flush()
    return code


if __name__ == "__main__":
    sys.exit(main())
