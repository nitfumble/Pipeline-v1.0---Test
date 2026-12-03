#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
app.py — Stacks web GUI backend
=================================
Part 1 (Tracks, read-only) + Part 1.5 (setup wizard).

The server now ALWAYS starts, even on a totally fresh install with no
config.json. /api/setup tells the frontend whether it needs to show the
wizard; every other /api/* route checks the same thing and returns a clear
409 (not a crash) if the library isn't configured yet.

Run from the repo root (same dir as config.py / dj.py) — start.sh now manages
its own venv automatically (creates it on first run, installs requirements.txt,
reuses it after that). You shouldn't need to pip install anything by hand:
    ./start.sh
or just double-click start_stacks.bat on Windows, which calls this for you.

KNOWN GAPS (unchanged from Part 1 — see chat, not re-explaining here):
  - tags (Genre/Set Position/Vibe/Extras) are stubbed to genre-only
  - preference_score/sim_keep/sim_delete are unpopulated columns

WIZARD SCOPE — deliberately smaller than config.py's CLI `--init`:
  - covers: library_root, rekordbox enabled+master_db, spotify creds, slskd
    creds — the same fields run_init() calls "essentials" — plus the Spotify
    tag lists / STACKS smart playlists switches.
  - the tag list (tags.catalog) has its own editor: GET/POST /api/config/tags.

REKORDBOX: this server's venv has no pyrekordbox, on purpose. Everything that reads or
writes master.db goes through rb_tool.py in the pipeline venv (see _rb_tool), which
prints one JSON object; exit 2 = refused (shown as a 409 with its message).
"""
import asyncio
import base64
import json
import os
import re
import shutil
import sqlite3
import sys
import subprocess as _subproc
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import List, Optional

try:
    import numpy as np
    _NUMPY_OK = True
except ImportError:
    _NUMPY_OK = False

from fastapi import FastAPI, HTTPException
from fastapi.responses import (FileResponse, JSONResponse, PlainTextResponse, StreamingResponse,
                               RedirectResponse)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import config as cfgmod
from config import (load, save, save_secrets, validate, validate_detailed, blocking_problems,
                    Config, Problem, reset as cfg_reset)
from dj_paths import (to_win, to_path, to_key, to_posix, is_wsl, windows_known_folders, windows_music_dir,
                      atomic_write_json, reachable_service_url)
from cluster_naming import name_clusters
import tag_links                    # pure (no pyrekordbox): safe in the server venv
import tag_edits                    # pure: the tag editor's pending edits

WEB_DIR = Path(__file__).resolve().parent / "web"


def _read_version() -> str:
    """Installed STACKS version (the VERSION file ships with the code)."""
    try:
        return (Path(__file__).resolve().parent / "VERSION").read_text(encoding="utf-8").strip() or "0.0.0"
    except OSError:
        return "0.0.0-dev"


APP_VERSION = _read_version()
app = FastAPI(title="Stacks API", version=APP_VERSION)

CLUSTER_PALETTE = [
    "#4DD9C9", "#5B9FE8", "#E8B84D", "#D98C3D", "#9D7FE8",
    "#6FCB9F", "#E87FA0", "#E8E04D", "#7FD4E8", "#C97FE8",
    "#8FD45A", "#E8A0D4",
]
NOISE_COLOR = "#5A5D63"

# ── Module-level caches (mtime-keyed, invalidate when file changes) ───────────
_clusters_cache   = {"mtime": None, "by_path": {}, "clusters": []}
_methods_cache    = {"mtime": None, "data": None}
_ledger_cache     = {"mtime": None, "data": {}}
_tags_cache       = {"mtime": None, "data": {}}
_embeddings_cache = {"loaded": False, "matrix": None, "paths": [], "path_idx": {}}


def _load_ledger(cfg: Config) -> dict:
    """Load sync_ledger.json with mtime caching. Returns {key_path: entry}."""
    ledger_path = cfg.paths.ledger
    if not ledger_path or not ledger_path.exists():
        return {}
    mtime = ledger_path.stat().st_mtime
    if _ledger_cache["mtime"] == mtime:
        return _ledger_cache["data"]
    try:
        data = json.loads(ledger_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    _ledger_cache.update({"mtime": mtime, "data": data})
    return data


def _load_tags_json(cfg: Config) -> dict:
    """Load tags.json with mtime caching. Returns {posix_path: {genre, mood, danceability, components}}."""
    if not cfg.paths.playlists:
        return {}
    tags_path = cfg.paths.playlists / "tags.json"
    if not tags_path.exists():
        return {}
    mtime = tags_path.stat().st_mtime
    if _tags_cache["mtime"] == mtime:
        return _tags_cache["data"]
    try:
        data = json.loads(tags_path.read_text(encoding="utf-8")).get("tracks", {})
    except Exception:
        return {}
    _tags_cache.update({"mtime": mtime, "data": data})
    return data


_SECTION_UI_GROUP = {"Genre": "Genre", "Set Position": "Set Position", "Vibe": "Vibe",
                     "Floor": "Extras", "Flag": "Extras", "Comp": "Extras"}


def _build_tag_classifier(cfg) -> dict:
    """Map a full RB spot-tag string → frontend group key (Genre|Set Position|Vibe|Extras),
    from the tag catalog. Takes a Config (or a raw config dict)."""
    if isinstance(cfg, Config):
        tags = cfg.catalog_tags()
    else:
        tags = cfgmod.normalize_catalog(((cfg or {}).get("tags") or {}).get("catalog")
                                        or cfgmod.default_tag_catalog())["tags"]
    lookup = {}
    for t in tags:
        dest = _SECTION_UI_GROUP.get(t.get("section"), "Extras")
        lookup[t["name"]] = dest
        # Ledgers written before tags carried their section prefix hold 'Favorite',
        # not 'Flag - Favorite': same tag, same group.
        lookup.setdefault(cfgmod.display_name(t), dest)
    return lookup


def _spot_to_tags(spot: list, classifier: dict) -> dict:
    result = {"Genre": [], "Set Position": [], "Vibe": [], "Extras": []}
    for tag in (spot or []):
        group = classifier.get(tag)
        if group in result:
            result[group].append(tag)
        else:
            result["Extras"].append(tag)
    return result


def _cfg() -> Config:
    """Fresh load on every call (cheap — it's a small JSON read) so a wizard
    submission is visible immediately, no server restart needed."""
    return load(require_setup=False)


def _no_library_msg(music_db) -> str:
    return ("Your library hasn't been analysed yet. Run \"Embed & Register\" on the Run Pipeline page first "
            f"(STACKS looked for {to_win(music_db) if music_db else 'the library database'}).")


@app.on_event("startup")
def _ensure_dirs_on_boot() -> None:
    """Make sure the library's directory structure exists on every server
    boot, not just when the setup wizard is submitted. Covers the case where
    library_root was changed by hand-editing config.json (e.g. pointing at a
    test path) without re-running the wizard -- ensure_dirs() never ran for
    the new root otherwise."""
    try:
        cfg = _cfg()
        if cfg.raw.get("setup_complete"):
            cfg.ensure_dirs()
    except Exception as e:
        print(f"[startup] couldn't ensure library directories: {e}")
    # Ask Windows for the user's folders now (PowerShell takes a moment to start),
    # so the setup form's default library folder appears instantly.
    threading.Thread(target=windows_known_folders, daemon=True).start()
    # Pre-populate Spotify playlist cache in background if no cache exists
    threading.Thread(target=_startup_precompute_spotify, daemon=True).start()


def _startup_precompute_spotify():
    """Silently pre-fetch Spotify playlists on startup if cache is missing and token exists."""
    try:
        cache = _REPO / ".cache" / "spotify_playlists.json"
        if cache.exists():
            return
        cfg = _cfg()
        if not cfg.secrets.get("spotify", {}).get("client_id"):
            return
        if _sp_read_token(cfg):
            _spotify_fetch_live_bg()
    except Exception:
        pass


def _setup_problems(raw: dict, secrets: dict) -> list:
    """What still blocks setup: library folder, Rekordbox database (only if switched
    on) and the Spotify + Soulseek logins every download/sync stage needs."""
    return validate_detailed(raw, secrets, require_setup=False, require_credentials=True)


def _require_configured(cfg: Config) -> None:
    if not cfg.raw.get("setup_complete") or blocking_problems(_setup_problems(cfg.raw, cfg.secrets)):
        raise HTTPException(409, "STACKS isn't set up yet — finish the setup form first (Settings ⚙).")


def _rekordbox_db_guess() -> str:
    """Windows path of Rekordbox's master.db if it sits in the default place, else ''."""
    prof = windows_known_folders().get("profile")
    if not prof:
        return ""
    guess = prof + "\\AppData\\Roaming\\Pioneer\\rekordbox\\master.db"
    try:
        return guess if to_path(guess).exists() else ""
    except OSError:
        return ""


# ══════════════════════════════════════════════════════════════════════════
# Setup wizard
# ══════════════════════════════════════════════════════════════════════════
class SetupPayload(BaseModel):
    library_root: str = ""
    # None = leave as it is. It used to default to True, so any client that left the
    # field out switched Rekordbox writing on without asking.
    rekordbox_enabled: Optional[bool] = None
    rekordbox_master_db: str = ""                  # "" with rekordbox_enabled None = leave as it is
    sp_tag_lists_enabled: Optional[bool] = None    # spotify.tag_lists_enabled
    rb_smart_playlists: Optional[bool] = None      # rekordbox.smart_playlists
    spotify_client_id: str = ""
    spotify_client_secret: str = ""
    slskd_username: str = ""
    slskd_password: str = ""
    updates_check_enabled: Optional[bool] = None   # None = leave as it is
    soulseek_dir: Optional[str] = None             # None = leave as it is; "" = back to the default
    slskd_share_library: Optional[bool] = None     # slskd.share_library (None = leave as it is)


def _setup_status(cfg: Config, extra_problems=()) -> dict:
    problems = _setup_problems(cfg.raw, cfg.secrets) + list(extra_problems)
    blocking = blocking_problems(problems)
    field_errors = {}
    for p in problems:
        if p.field and p.field not in field_errors:
            field_errors[p.field] = p.message
    root = cfg.raw["paths"]["library_root"]
    return {
        "setup_complete": bool(cfg.raw.get("setup_complete")) and not blocking,
        "problems": [p.message for p in problems],
        "field_errors": field_errors,
        "values": {
            "library_root": to_win(root) if root else "",
            # Windows Music folder (C:\Users\<name>\Music): the suggested library folder
            "default_library_root": windows_music_dir(),
            "rekordbox_enabled": cfg.raw["rekordbox"]["enabled"],
            "download_enabled": cfg.raw.get("download", {}).get("enabled", True),
            "rekordbox_master_db": cfg.raw["rekordbox"]["master_db"],
            "rb_smart_playlists": bool(cfg.raw["rekordbox"].get("smart_playlists", False)),
            "sp_tag_lists_enabled": bool(cfg.raw["spotify"].get("tag_lists_enabled", False)),
            "sp_tag_folder": cfg.raw["spotify"].get("tag_folder", "") or "",
            "rekordbox_detected": _rekordbox_db_guess(),
            # secrets are never echoed back — just whether they're already set,
            # so the form can show "already set, leave blank to keep" instead
            # of a round-tripped plaintext credential.
            "spotify_client_id_set": bool(cfg.secrets.get("spotify", {}).get("client_id")),
            "spotify_client_secret_set": bool(cfg.secrets.get("spotify", {}).get("client_secret")),
            "slskd_username_set": bool(cfg.secrets.get("slskd", {}).get("username")),
            "slskd_password_set": bool(cfg.secrets.get("slskd", {}).get("password")),
            "spotify_redirect_uri": cfg.raw.get("spotify", {}).get("redirect_uri", ""),
            "updates_check_enabled": bool((cfg.raw.get("updates") or {}).get("check_enabled", True)),
            "soulseek_dir": to_win(cfg.paths.soulseek) if cfg.paths.soulseek else "",
            "soulseek_dir_default": _default_soulseek_win(cfg.raw),
            "slskd_share_library": bool((cfg.raw.get("slskd") or {}).get("share_library", False)),
            "version": APP_VERSION,
        },
    }


def _default_soulseek_win(raw: dict) -> str:
    """The Soulseek download folder you get when none is chosen: inside the library folder."""
    root = raw["paths"].get("library_root") or ""
    tmpl = cfgmod.DEFAULTS["paths"]["soulseek"]
    return to_win(to_path(tmpl.replace("{root}", root))) if root else ""


def _folder_stats(p: Optional[Path]):
    """(file count, total bytes) under a folder; (0, 0) if it's missing."""
    n = b = 0
    try:
        if p and p.exists():
            for f in p.rglob("*"):
                if f.is_file():
                    n += 1
                    try:
                        b += f.stat().st_size
                    except OSError:
                        pass
    except OSError:
        pass
    return n, b


@app.get("/api/setup")
def get_setup():
    return _setup_status(_cfg())


@app.post("/api/setup")
def post_setup(payload: SetupPayload):
    cfg = _cfg()
    data = cfg.raw
    secrets = cfg.secrets
    old_slsk = cfg.paths.soulseek if data["paths"].get("library_root") else None

    data["paths"]["library_root"] = payload.library_root.strip()
    if payload.rekordbox_enabled is not None:
        data["rekordbox"]["enabled"] = payload.rekordbox_enabled
    if payload.rekordbox_enabled or (payload.rekordbox_enabled is None and payload.rekordbox_master_db.strip()):
        data["rekordbox"]["master_db"] = payload.rekordbox_master_db.strip()
    if payload.rb_smart_playlists is not None:
        data["rekordbox"]["smart_playlists"] = payload.rb_smart_playlists
    if payload.sp_tag_lists_enabled is not None:
        data["spotify"]["tag_lists_enabled"] = payload.sp_tag_lists_enabled
    if payload.updates_check_enabled is not None:
        data.setdefault("updates", {})["check_enabled"] = payload.updates_check_enabled
    if payload.slskd_share_library is not None:
        data.setdefault("slskd", {})["share_library"] = payload.slskd_share_library
    extra = []
    if payload.soulseek_dir is not None:
        new = payload.soulseek_dir.strip()
        default_tmpl = cfgmod.DEFAULTS["paths"]["soulseek"]
        # The default location is stored as the {root} template, so it keeps following
        # the library folder; anything else is stored as chosen -- but only if it can
        # work. A bad folder is reported on the field and the current one is kept, so
        # a typo never leaves slskd and the pipeline pointing at nothing.
        if not new or (to_win(new).lower().rstrip("\\") == _default_soulseek_win(data).lower()):
            data["paths"]["soulseek"] = default_tmpl
        else:
            cand = json.loads(json.dumps(data))
            cand["paths"]["soulseek"] = new
            prob = cfgmod._soulseek_dir_problem(cand)
            if prob:
                extra.append(prob)
            else:
                data["paths"]["soulseek"] = new

    # blank field = "leave the existing secret alone", not "erase it"
    if payload.spotify_client_id.strip():
        secrets["spotify"]["client_id"] = payload.spotify_client_id.strip()
    if payload.spotify_client_secret.strip():
        secrets["spotify"]["client_secret"] = payload.spotify_client_secret.strip()
    if payload.slskd_username.strip():
        secrets["slskd"]["username"] = payload.slskd_username.strip()
    if payload.slskd_password.strip():
        secrets["slskd"]["password"] = payload.slskd_password.strip()

    data["setup_complete"] = not blocking_problems(_setup_problems(data, secrets))
    if data["setup_complete"]:
        try:
            Config(data, secrets).ensure_dirs()
        except OSError as e:
            data["setup_complete"] = False
            extra.append(Problem("library_root_create", "library_root",
                                 f"STACKS couldn't create its folders in {to_win(data['paths']['library_root'])} "
                                 f"({e.strerror or e}). Choose a different folder."))

    save(data)
    save_secrets(secrets)
    new_cfg = _cfg()
    out = _setup_status(new_cfg, extra)

    # Soulseek download folder moved: tell the page what's left in the old one (it offers
    # to move it) and whether slskd needs a restart to start using the new one.
    new_slsk = new_cfg.paths.soulseek if new_cfg.paths.library_root else None
    if old_slsk and new_slsk and to_key(str(old_slsk)) != to_key(str(new_slsk)):
        n, b = _folder_stats(old_slsk)
        url = new_cfg.raw.get("slskd", {}).get("url", "http://127.0.0.1:5030")
        out["soulseek_change"] = {
            "from": to_win(old_slsk), "to": to_win(new_slsk), "files": n, "bytes": b,
            "slskd_running": _slskd_running(url),
        }
    return out


class ResetPayload(BaseModel):
    also_clear_secrets: bool = False


@app.post("/api/config/reset")
def post_config_reset(payload: ResetPayload):
    cfg_reset()
    if payload.also_clear_secrets:
        save_secrets({"spotify": {"client_id": "", "client_secret": ""}, "slskd": {"username": "", "password": ""}})
    return get_setup()


def _browse_roots() -> list:
    """Top level of the in-app folder browser: the user's Windows folders, then the
    drives that are really mounted ('/mnt/d' can exist as an empty leftover dir
    after a drive is unplugged -- os.path.ismount tells them apart)."""
    roots = []
    k = windows_known_folders()
    for key, label in (("music", "Music"), ("documents", "Documents"),
                       ("desktop", "Desktop"), ("downloads", "Downloads")):
        win = k.get(key)
        try:
            if win and to_path(win).is_dir():
                roots.append({"name": label, "display_path": win, "path": str(to_path(win)),
                              "is_dir": True, "group": "Quick access"})
        except OSError:
            pass
    mnt = Path("/mnt")
    if mnt.is_dir():
        for d in sorted(mnt.iterdir()):
            if len(d.name) == 1 and d.name.isalpha() and os.path.ismount(d):
                roots.append({"name": f"Drive {d.name.upper()}:", "display_path": d.name.upper() + ":\\",
                              "path": str(d), "is_dir": True, "group": "This PC"})
    return roots


_BROWSE_HIDDEN = {"system volume information", "recovery", "config.msi", "msocache"}


@app.get("/api/browse")
def browse(path: Optional[str] = None, files: bool = False):
    """Lists real directories (and optionally files) on disk. Fallback for the
    Browse buttons when the native Windows dialog (/api/pick-path) isn't
    available. A browser's own file picker can't give us a real filesystem path
    (browsers hide it deliberately) -- but this server already runs locally with
    full filesystem access, so it can just tell the frontend what's there."""
    if not path:
        return {"path": None, "display_path": None, "parent": None, "entries": _browse_roots()}

    p = to_path(path)
    try:
        p = p.resolve()
    except Exception:
        raise HTTPException(400, f"That isn't a valid folder: {path}")
    if not p.exists() or not p.is_dir():
        raise HTTPException(404, f"That folder doesn't exist (any more): {to_win(str(p))}")

    entries = []
    try:
        for child in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            name = child.name
            if name.startswith((".", "$")) or name.lower() in _BROWSE_HIDDEN:
                continue
            try:
                is_dir = child.is_dir()
            except OSError:
                continue        # dangling junction / no access
            if is_dir:
                entries.append({"name": name, "display_path": to_win(str(child)),
                                "path": str(child), "is_dir": True})
            elif files:
                entries.append({"name": name, "display_path": to_win(str(child)),
                                "path": str(child), "is_dir": False})
    except PermissionError:
        pass

    # A drive root ('/mnt/e') goes "up" to the top-level list, not to '/mnt'.
    parent = None if (str(p) == p.anchor or re.fullmatch(r"/mnt/[A-Za-z]", str(p))) else str(p.parent)
    return {"path": str(p), "display_path": to_win(str(p)), "parent": parent, "entries": entries}


class PickPayload(BaseModel):
    kind: str = "dir"          # "dir" | "file"
    start: str = ""            # current value of the field (any path form)
    title: str = ""
    filter: str = ""           # OpenFileDialog filter, e.g. "Rekordbox database|master.db|All files|*.*"
    hint: str = ""             # "rekordbox": start where Rekordbox keeps master.db


# Native Windows folder/file dialog, driven through powershell.exe (WSL interop).
# The invisible TopMost owner form keeps the dialog in front of the browser.
# Inputs arrive as environment variables (no quoting problems); the answer is the
# last stdout line: "OK|<windows path>" or "CANCEL".
_PICK_PS = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.Application]::EnableVisualStyles()
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true; $owner.ShowInTaskbar = $false; $owner.FormBorderStyle = 'None'
$owner.Opacity = 0; $owner.StartPosition = 'CenterScreen'
$owner.Show(); $owner.Activate()
try {
  if ($env:STACKS_PICK_KIND -eq 'file') {
    $d = New-Object System.Windows.Forms.OpenFileDialog
    $d.Title = $env:STACKS_PICK_TITLE
    if ($env:STACKS_PICK_FILTER) { $d.Filter = $env:STACKS_PICK_FILTER }
    if ($env:STACKS_PICK_DIR)    { $d.InitialDirectory = $env:STACKS_PICK_DIR }
    if ($env:STACKS_PICK_NAME)   { $d.FileName = $env:STACKS_PICK_NAME }
    $d.CheckFileExists = $true
    $res = $d.ShowDialog($owner); $picked = $d.FileName
  } else {
    $d = New-Object System.Windows.Forms.FolderBrowserDialog
    $d.Description = $env:STACKS_PICK_TITLE
    $d.ShowNewFolderButton = $true
    if ($env:STACKS_PICK_DIR) { $d.SelectedPath = $env:STACKS_PICK_DIR }
    $res = $d.ShowDialog($owner); $picked = $d.SelectedPath
  }
} finally { $owner.Close() }
if ($res -eq [System.Windows.Forms.DialogResult]::OK) { 'OK|' + $picked } else { 'CANCEL' }
"""


def _pick_start(start: str, hint: str):
    """(Windows folder, file name) the native dialog should open at: the nearest
    existing folder of what's already typed in the field, else a sensible default."""
    name = ""
    if start.strip():
        try:
            p = to_path(start.strip())
            if p.is_file():
                name, p = p.name, p.parent
            while p != p.parent and not p.is_dir():
                p = p.parent
            win = to_win(str(p))
            if p.is_dir() and re.match(r"^[A-Za-z]:\\", win):
                return win, name
        except OSError:
            pass
    if hint == "rekordbox":
        guess = _rekordbox_db_guess()
        if guess:
            return guess.rsplit("\\", 1)[0], "master.db"
    return windows_known_folders().get("music", ""), ""


@app.post("/api/pick-path")
def pick_path(payload: PickPayload):
    """Opens the real Windows folder/file dialog and returns the chosen Windows
    path ({"path": ...}) or {"cancelled": true}. 501 when that isn't possible
    (not WSL, interop switched off) -- the page then falls back to /api/browse."""
    if not is_wsl() or not shutil.which("powershell.exe"):
        raise HTTPException(501, "The Windows file dialog isn't available here.")
    kind = "file" if payload.kind == "file" else "dir"
    start_dir, start_name = _pick_start(payload.start, payload.hint)
    vals = {
        "STACKS_PICK_KIND": kind,
        "STACKS_PICK_TITLE": payload.title or ("Choose a file" if kind == "file" else "Choose a folder"),
        "STACKS_PICK_FILTER": payload.filter,
        "STACKS_PICK_DIR": start_dir,
        "STACKS_PICK_NAME": start_name,
    }
    env = dict(os.environ)
    env.update(vals)
    env["WSLENV"] = ":".join(list(vals) + ([env["WSLENV"]] if env.get("WSLENV") else []))
    encoded = base64.b64encode(_PICK_PS.encode("utf-16-le")).decode("ascii")
    try:
        r = _subproc.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-STA", "-EncodedCommand", encoded],
            capture_output=True, timeout=900, env=env, cwd="/mnt/c")
    except _subproc.TimeoutExpired:
        return {"cancelled": True}
    except OSError:
        raise HTTPException(501, "The Windows file dialog couldn't be started.")
    for line in reversed(r.stdout.decode("utf-8", errors="replace").replace("\ufeff", "").splitlines()):
        line = line.strip()
        if line.startswith("OK|"):
            return {"path": line[3:]}
        if line == "CANCEL":
            return {"cancelled": True}
    raise HTTPException(501, "The Windows file dialog didn't answer.")


# ══════════════════════════════════════════════════════════════════════════
# Version / update check
# ══════════════════════════════════════════════════════════════════════════
_UPDATE_REPO   = "nitfumble/Pipeline-v1.0---Test"
_UPDATE_TTL_S  = 6 * 3600
_update_lock   = threading.Lock()


_parse_version = cfgmod.parse_version


# Test hook: STACKS_UPDATE_FEED=/path/to/releases.json makes the update check read that
# file (same shape as GitHub's /releases response) instead of asking GitHub, so the
# update flow can be exercised without publishing a release. Never set in normal use.
_UPDATE_FEED = os.environ.get("STACKS_UPDATE_FEED", "")
_RELEASE_CACHE_SCHEMA = 2       # bump when the cached release dict gains fields


def _latest_release() -> Optional[dict]:
    """Newest published STACKS release on GitHub, or None. Cached on disk for a few
    hours (GitHub allows 60 anonymous requests/hour)."""
    cache = _REPO / ".cache" / "update_check.json"
    if not _UPDATE_FEED:
        try:
            c = json.loads(cache.read_text(encoding="utf-8"))
            if (time.time() - float(c.get("ts", 0)) < _UPDATE_TTL_S and c.get("release")
                    and c.get("schema") == _RELEASE_CACHE_SCHEMA):
                return c["release"]
        except (OSError, ValueError):
            pass
    if _UPDATE_FEED:
        releases = json.loads(Path(_UPDATE_FEED).read_text(encoding="utf-8"))
    else:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{_UPDATE_REPO}/releases?per_page=20",
            headers={"User-Agent": f"STACKS/{APP_VERSION}", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            releases = json.load(resp)
    best, best_v = None, None
    for rel in releases:
        v = _parse_version(rel.get("tag_name", ""))
        if rel.get("draft") or rel.get("prerelease") or v is None:
            continue
        if best_v is None or v > best_v:
            best, best_v = rel, v
    if best is None:
        return None
    asset = next((a for a in best.get("assets", [])
                  if re.fullmatch(r"STACKS-Setup.*\.exe", a.get("name", ""), re.I)), {})
    release = {
        "tag": best["tag_name"], "release_url": best.get("html_url", ""),
        "installer_url": asset.get("browser_download_url", ""),
        "installer_name": asset.get("name", ""),
        "installer_size": asset.get("size") or 0,
        "installer_digest": asset.get("digest") or "",      # "sha256:<hex>" (GitHub adds it on upload)
        "notes": (best.get("body") or "")[:4000],
        "published": best.get("published_at", ""),
    }
    if not _UPDATE_FEED:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps({"ts": time.time(), "schema": _RELEASE_CACHE_SCHEMA,
                                         "release": release}), encoding="utf-8")
        except OSError:
            pass
    return release


@app.get("/api/update-check")
def update_check(force: bool = False):
    """Is a newer STACKS release published? Never raises: offline / rate-limited /
    no release yet just means update_available=false. Respects updates.check_enabled
    (the Settings checkbox) unless force=true ('Check now')."""
    cfg = _cfg()
    out = {"current": APP_VERSION, "update_available": False, "enabled": True}
    if not force and not (cfg.raw.get("updates") or {}).get("check_enabled", True):
        out["enabled"] = False
        return out
    if force:
        try:
            (_REPO / ".cache" / "update_check.json").unlink()
        except OSError:
            pass
    try:
        with _update_lock:
            rel = _latest_release()
    except Exception as e:        # offline, DNS, HTTP 403/404, bad JSON ...
        out["error"] = "Couldn't reach GitHub to check for updates."
        out["detail"] = str(e)[:200]
        return out
    if rel:
        out.update(latest=rel["tag"].lstrip("v"), release_url=rel["release_url"],
                   installer_url=rel["installer_url"], notes=rel.get("notes", ""),
                   installer_size=rel.get("installer_size", 0), published=rel.get("published", ""))
        cur, new = _parse_version(APP_VERSION), _parse_version(rel["tag"])
        out["update_available"] = bool(cur and new and new > cur)
    return out


# ── One-click update: download the new installer, check it, start it, step aside ──
_update_state = {"phase": "idle", "done": 0, "total": 0, "error": "", "version": ""}
_update_lock_job = threading.Lock()
_UPDATE_BUSY = ("downloading", "verifying", "launching", "closing")


def _windows_temp_dir() -> Path:
    """%TEMP% of the Windows user, as a WSL path (the installer must run from Windows)."""
    r = _subproc.run(["cmd.exe", "/c", "echo %TEMP%"], capture_output=True, text=True, timeout=10)
    t = r.stdout.strip()
    if not t or t.startswith("%"):
        raise RuntimeError("couldn't find the Windows temp folder")
    w = _subproc.run(["wslpath", t], capture_output=True, text=True, timeout=10).stdout.strip()
    if not w:
        raise RuntimeError("couldn't translate the Windows temp folder")
    return Path(w)


def _update_set(**kw):
    with _update_lock_job:
        _update_state.update(kw)


def _run_update(rel: dict):
    import hashlib
    try:
        name = re.sub(r"[^\w.\-]", "_", rel.get("installer_name") or f"STACKS-Setup-{rel['tag'].lstrip('v')}.exe")
        dest = _windows_temp_dir() / name
        part = dest.with_suffix(dest.suffix + ".part")
        req = urllib.request.Request(rel["installer_url"], headers={"User-Agent": f"STACKS/{APP_VERSION}"})
        h = hashlib.sha256()
        with urllib.request.urlopen(req, timeout=30) as resp, open(part, "wb") as f:
            total = int(resp.headers.get("Content-Length") or rel.get("installer_size") or 0)
            _update_set(total=total)
            done = 0
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                done += len(chunk)
                _update_set(done=done)

        _update_set(phase="verifying")
        digest = (rel.get("installer_digest") or "").lower()
        size = int(rel.get("installer_size") or 0)
        if digest.startswith("sha256:"):
            if h.hexdigest() != digest.split(":", 1)[1]:
                part.unlink(missing_ok=True)
                raise RuntimeError("the downloaded installer doesn't match the release's checksum "
                                   "(download damaged or tampered with). Nothing was changed.")
        elif size and done != size:
            part.unlink(missing_ok=True)
            raise RuntimeError(f"the download is incomplete ({done} of {size} bytes). Nothing was changed.")
        part.replace(dest)

        if _pipeline_state["running"] or _rb_write_lock.locked():
            raise RuntimeError("a pipeline stage or a Rekordbox write started meanwhile. Run the update "
                               f"again when it's done (the installer is saved at {to_win(dest)}).")
        _update_set(phase="launching")
        # Start-Process goes through ShellExecute, so Windows shows its permission (UAC)
        # prompt; it returns once the installer has started -- or fails if the prompt
        # was declined, in which case STACKS keeps running.
        r = _subproc.run(["powershell.exe", "-NoProfile", "-Command",
                          f"Start-Process -FilePath '{to_win(dest)}'"],
                         capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            raise RuntimeError("the installer didn't start (was the Windows permission prompt declined?). "
                               f"You can also run it yourself: {to_win(dest)}")

        # The installer replaces STACKS' files: get out of its way. slskd too (it may
        # update slskd.exe). The console window closes when the server exits, and the
        # installer's "Launch STACKS now" box starts the new version.
        _update_set(phase="closing")
        slskd_stop()
        threading.Timer(3.0, lambda: os._exit(0)).start()
    except Exception as e:
        _update_set(phase="error", error=str(e)[:400])


@app.post("/api/update/install")
def update_install():
    """Download the newest release's installer, verify it, start it and shut STACKS down."""
    if _pipeline_state["running"]:
        raise HTTPException(409, "A pipeline stage is running. Update when it has finished.")
    # Closing STACKS kills a running rb_tool write -- possibly between two file swaps.
    if _rb_write_lock.locked():
        raise HTTPException(409, "STACKS is writing to Rekordbox. Update when that has finished.")
    with _update_lock_job:
        if _update_state["phase"] in _UPDATE_BUSY:
            return dict(_update_state)
    try:
        (_REPO / ".cache" / "update_check.json").unlink()
    except OSError:
        pass
    try:
        rel = _latest_release()
    except Exception:
        raise HTTPException(502, "Couldn't reach GitHub to download the update. Check your internet connection.")
    cur = _parse_version(APP_VERSION)
    new = _parse_version(rel["tag"]) if rel else None
    if not (rel and cur and new and new > cur):
        raise HTTPException(409, "STACKS is already up to date.")
    if not rel.get("installer_url"):
        raise HTTPException(404, "This release has no installer attached yet. Try again later, or use the release page.")
    _update_set(phase="downloading", done=0, total=int(rel.get("installer_size") or 0),
                error="", version=rel["tag"].lstrip("v"))
    threading.Thread(target=_run_update, args=(rel,), daemon=True).start()
    return dict(_update_state)


_BOOT_ID = os.urandom(8).hex()     # new on every server start (restart / update)


@app.get("/api/version")
def version_info():
    """Open pages poll this: a changed boot_id means the server restarted (possibly as a
    new version), so the page they're showing may be out of date."""
    return {"version": APP_VERSION, "boot_id": _BOOT_ID}


@app.get("/api/update/status")
def update_status():
    with _update_lock_job:
        return dict(_update_state)


# ══════════════════════════════════════════════════════════════════════════
# Tracks / Clusters (Part 1)
# ══════════════════════════════════════════════════════════════════════════
def _tags_mtime(cfg: Config):
    p = cfg.paths.playlists / "tags.json" if cfg.paths.playlists else None
    return p.stat().st_mtime if p and p.exists() else None


def _naming_inputs(cfg: Config, paths: list, bpm_by_path: dict):
    """Per-track genre lists, vibe tags and BPMs (in `paths` order) for cluster_naming."""
    tags = _load_tags_json(cfg)
    genres, vibes, bpms = [], [], []
    for p in paths:
        t = tags.get(p) or {}
        g = t.get("genre") or []
        if isinstance(g, str):
            g = [g]
        if not g and bpm_by_path.get(p, {}).get("genre"):
            g = [bpm_by_path[p]["genre"]]        # clusters.json's single top genre
        genres.append([_strip_genre(x) for x in g if x])
        vibes.append(list(t.get("mood") or []) + list(t.get("danceability") or []))
        bpms.append((bpm_by_path.get(p) or {}).get("bpm"))
    return genres, vibes, bpms


def _load_clusters_json(cfg: Config):
    clusters_json = cfg.paths.playlists / "clusters.json" if cfg.paths.playlists else None
    if not clusters_json or not clusters_json.exists():
        return {}, []
    mtime = (clusters_json.stat().st_mtime, _tags_mtime(cfg))
    if _clusters_cache["mtime"] == mtime:
        return _clusters_cache["by_path"], _clusters_cache["clusters"]
    data = json.loads(clusters_json.read_text(encoding="utf-8"))
    rows = data.get("tracks", [])
    by_path = {r["path"]: r for r in rows}

    paths = [r["path"] for r in rows]
    genres, vibes, bpms = _naming_inputs(cfg, paths, by_path)
    named = name_clusters([r["cluster"] for r in rows], genres, bpms, vibes)

    ids = sorted({r["cluster"] for r in rows if r["cluster"] != -1})
    clusters = []
    for idx, cid in enumerate(ids):
        n = named.get(cid, {})
        clusters.append({
            "id": cid,
            "name": n.get("name") or f"Cluster {cid + 1}",
            "color": CLUSTER_PALETTE[idx % len(CLUSTER_PALETTE)],
            "size": n.get("size", 0),
            "top_genres": n.get("genres", []),
            "bpm_median": n.get("bpm_median"),
        })
    noise_n = sum(1 for r in rows if r["cluster"] == -1)
    clusters.append({"id": -1, "name": "Unclassified", "color": NOISE_COLOR, "size": noise_n})
    _clusters_cache.update({"mtime": mtime, "by_path": by_path, "clusters": clusters})
    return by_path, clusters


def _strip_genre(g: str) -> str:
    if not g:
        return g
    if "---" in g:
        return g.split("---", 1)[-1].strip()
    if " - " in g:
        return g.split(" - ", 1)[-1].strip()
    return g


def _row_to_track(row: sqlite3.Row, cluster_lookup: dict,
                  tags_lookup: dict, ledger: dict, classifier: dict,
                  overrides: dict = None) -> dict:
    d    = dict(row)
    path = d["path"]
    c    = cluster_lookup.get(path)
    genre = _strip_genre(d.get("genre"))

    # Auto tags from tags.json (keyed by POSIX path, same format as DB)
    auto       = tags_lookup.get(path, {})
    raw_auto_genre = auto.get("genre") or d.get("genre") or ""
    if isinstance(raw_auto_genre, list):
        auto_genres = [_strip_genre(g) for g in raw_auto_genre if _strip_genre(g)]
    else:
        auto_genres = [_strip_genre(raw_auto_genre)] if _strip_genre(raw_auto_genre) else []
    auto_mood  = list(auto.get("mood", []))
    auto_dance = list(auto.get("danceability", []))
    auto_comp  = list(auto.get("components", []))

    # Manual tags from sync_ledger.json spot[] (look up by KEY-form path)
    entry  = ledger.get(to_key(path), {})
    manual = _spot_to_tags(entry.get("spot", []), classifier)

    def _merge(*lists):
        seen, out = set(), []
        for lst in lists:
            for item in (lst or []):
                if item not in seen:
                    seen.add(item); out.append(item)
        return out

    track = {
        "id": path,
        "title": d.get("title") or d.get("filename") or "Untitled",
        "artist": d.get("artist") or "Unknown",
        "bpm": d.get("bpm"),
        "key": d.get("key"),
        "key_alpha": d.get("key_alpha"),
        "genre": genre,
        "cluster_id": c["cluster"] if c else -1,
        "x": c["x"] if c else 0.0,
        "y": c["y"] if c else 0.0,
        "danceability": round(d["danceability"] * 100, 1) if d.get("danceability") is not None else None,
        "party_score": round(d["party_score"] * 100, 1) if d.get("party_score") is not None else None,
        # Spotify's 0-100 popularity (ledger; pipeline_00 / sp_popularity.py fill it). Not a play count.
        "sp_popularity": entry.get("sp_popularity"),
        "vocals_prob": d.get("vocals_prob"),
        "rating": d.get("rating") or 0,
        "preference_score": round(d["preference_score"] * 100, 1) if d.get("preference_score") is not None else None,
        "mood_aggressive": d.get("mood_aggressive"),
        "mood_happy": d.get("mood_happy"),
        "mood_relaxed": d.get("mood_relaxed"),
        "mood_party": d.get("mood_party"),
        "duration": d.get("duration"),
        "date_added": d.get("date_added"),
        "tags": {
            "Genre":        _merge(auto_genres, manual["Genre"]),
            "Set Position": _merge(manual["Set Position"]),
            "Vibe":         _merge(auto_mood, auto_dance, manual["Vibe"]),
            "Extras":       _merge(auto_comp, manual["Extras"]),
        },
        "spot": entry.get("spot") or [],
    }
    # Snapshot tags before the user's editor changes — what STACKS computed / last synced
    track["tags_base"] = {k: list(v) for k, v in track["tags"].items()}
    # Edits from the tag editor (db/tag_edits.json) waiting for the next Tag & Sync
    ed = (overrides or {}).get(to_key(path))
    if ed:
        track["tags"] = tag_edits.apply_display(track["tags"], ed, classifier)
        track["tags_pending"] = {"add": list(ed.get("add") or []), "remove": list(ed.get("remove") or [])}
    return track


def _fetch_all_tracks(cfg: Config) -> list:
    music_db = cfg.paths.music_db
    if not music_db or not music_db.exists():
        raise HTTPException(503, _no_library_msg(music_db))
    cluster_lookup, _ = _load_clusters_json(cfg)
    tags_lookup = _load_tags_json(cfg)
    ledger = _load_ledger(cfg)
    classifier = _build_tag_classifier(cfg)
    overrides = _load_tag_overrides(cfg)
    conn = sqlite3.connect(str(music_db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM tracks").fetchall()
    finally:
        conn.close()
    return [_row_to_track(r, cluster_lookup, tags_lookup, ledger, classifier, overrides) for r in rows]


@app.get("/api/tracks")
def get_tracks(
    search: Optional[str] = None,
    cluster: Optional[int] = None,
    genre: Optional[str] = None,
    bpm_min: Optional[float] = None,
    bpm_max: Optional[float] = None,
    sort: Optional[str] = None,
    dir: str = "asc",
    page: Optional[int] = None,
    page_size: int = 500,
):
    cfg = _cfg()
    _require_configured(cfg)
    tracks = _fetch_all_tracks(cfg)

    if search:
        s = search.lower()
        tracks = [t for t in tracks if s in t["title"].lower() or s in t["artist"].lower()]
    if cluster is not None:
        tracks = [t for t in tracks if t["cluster_id"] == cluster]
    if genre:
        tracks = [t for t in tracks if (t["genre"] or "").lower() == genre.lower()]
    if bpm_min is not None:
        tracks = [t for t in tracks if (t["bpm"] or 0) >= bpm_min]
    if bpm_max is not None:
        tracks = [t for t in tracks if (t["bpm"] or 0) <= bpm_max]
    if sort:
        reverse = dir == "desc"
        tracks.sort(key=lambda t: (t.get(sort) is None, t.get(sort)), reverse=reverse)

    total = len(tracks)
    if page is not None:
        start = (page - 1) * page_size
        tracks = tracks[start:start + page_size]

    return {"tracks": tracks, "total": total}


_overrides_cache: dict = {}  # {track key: {"add": [names], "remove": [names], "at": ...}}
_overrides_mtime: Optional[float] = None


def _load_tag_overrides(cfg: Config) -> dict:
    """The tag editor's pending edits (tag_edits.py), cached on the file's mtime."""
    global _overrides_cache, _overrides_mtime
    p = tag_edits.path(cfg.paths.db)
    if not p.exists():
        return {}
    mtime = p.stat().st_mtime
    if mtime == _overrides_mtime:
        return _overrides_cache
    _overrides_cache = tag_edits.load(cfg.paths.db)
    _overrides_mtime = mtime
    return _overrides_cache


class TagSavePayload(BaseModel):
    path: str
    tags: dict  # {group: [tag, ...]} -- the track's tags as the editor shows them now


@app.post("/api/tags/save")
def save_tags(payload: TagSavePayload):
    """Store the editor's change as a difference against what STACKS shows for the track;
    the next Tag & Sync writes it to Rekordbox (and the synced Spotify lists)."""
    global _overrides_mtime
    cfg = _cfg()
    if not (cfg.rekordbox or {}).get("enabled"):
        raise HTTPException(409, "Turn on Rekordbox in Settings to edit tags: the Tag & Sync "
                                 "step writes your edits to Rekordbox.")
    music_db = cfg.paths.music_db
    if not music_db or not music_db.exists():
        raise HTTPException(503, _no_library_msg(music_db))
    conn = sqlite3.connect(str(music_db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM tracks WHERE path = ?", (payload.path,)).fetchone()
    finally:
        conn.close()
    if row is None:
        raise HTTPException(404, "Track not found in the library")
    cluster_lookup, _ = _load_clusters_json(cfg)
    base = _row_to_track(row, cluster_lookup, _load_tags_json(cfg), _load_ledger(cfg),
                         _build_tag_classifier(cfg), None)["tags"]
    edits = tag_edits.load(cfg.paths.db)
    key = to_key(payload.path)
    tag_edits.set_edit(edits, key, tag_edits.diff(base, payload.tags),
                       at=datetime.now().isoformat(timespec="seconds"))
    tag_edits.save(cfg.paths.db, edits)
    _overrides_mtime = None  # invalidate cache
    e = edits.get(key) or {}
    return {"ok": True, "pending": {"add": e.get("add", []), "remove": e.get("remove", [])}}


@app.get("/api/tracks/genres")
def get_track_genres():
    cfg = _cfg()
    db_path = cfg.paths.music_db
    if not db_path or not db_path.exists():
        return {"genres": []}
    con = sqlite3.connect(str(db_path))
    try:
        rows = con.execute(
            "SELECT DISTINCT genre FROM tracks WHERE genre IS NOT NULL AND genre != ''"
        ).fetchall()
    finally:
        con.close()
    genres = sorted({_strip_genre(r[0]) for r in rows if r[0]})
    return {"genres": genres}


@app.get("/api/config/sync-tags")
def get_sync_tags():
    """Tag names that have a Spotify list (catalog sp_list), plus the spellings of those
    tags found in the ledger -- ledgers from before tags carried their section prefix
    hold 'Favorite' where the catalog now says 'Flag - Favorite'. `enabled` says whether
    the Spotify tag lists are switched on at all."""
    cfg = _cfg()
    sync = [t for t in cfg.catalog_tags() if t.get("sp_list")]
    actual = {t["name"] for t in sync}
    bare = {cfgmod.display_name(t) for t in sync}
    for entry in _load_ledger(cfg).values():
        for tag_name in (entry.get("spot") or []):
            if tag_name in actual:
                continue
            if any(tag_name == b or tag_name.endswith(f"- {b}") for b in bare):
                actual.add(tag_name)
    return {"sync_tags": sorted(actual),
            "enabled": bool(cfg.raw["spotify"].get("tag_lists_enabled", False))}


# ── Tag catalog editor ─────────────────────────────────────────────────────────
def _tags_info(cfg: Config) -> dict:
    """Everything the tag editor needs: the catalog, the defaults ("Start from STACKS
    list"), the limits, the section layout and the renames still waiting to be applied
    in Rekordbox / Spotify (config name differs from the last applied one)."""
    cat = cfg.tag_catalog()
    suffix = cfg.raw["rekordbox"].get("playlist_suffix", " [RB]")
    links = tag_links.load_links(tag_links.links_path(cfg)) if cfg.paths.db else tag_links.empty_links()
    in_rb_count = {gid: 0 for gid in cfgmod.GROUP_IDS}
    for t in cat["tags"]:
        if cfgmod.tag_in_rb(cat, t) and t.get("group") in in_rb_count:
            in_rb_count[t["group"]] += 1
    return {
        "catalog": cat,
        "defaults": cfgmod.normalize_catalog(cfgmod.default_tag_catalog()),
        "limits": {"max_per_group": cfgmod.MAX_TAGS_PER_GROUP, "groups": cfgmod.MAX_TAG_GROUPS,
                   "sp_name_max": cfgmod.SP_NAME_MAX},
        # The 50-cap counts only tags that really go to Rekordbox (tag AND group switched on).
        "in_rb_count": in_rb_count,
        "sections": [{"name": s, "group": cfgmod.SECTION_GROUP[s], "prefix": cfgmod.section_prefix(s),
                      "auto": s in cfgmod.AUTO_SECTIONS} for s in cfgmod.SECTIONS],
        "roles": list(cfgmod.TAG_ROLES),
        "pending_renames": {
            "rb": tag_links.pending_renames(cat, links, "rb", suffix=suffix),
            "sp": tag_links.pending_renames(cat, links, "sp", suffix=suffix),
            "smart": tag_links.pending_renames(cat, links, "smart", suffix=suffix),
            "groups": tag_links.pending_group_renames(cat, links),
        },
        "sp_suffix": suffix,
        "rekordbox_enabled": bool(cfg.raw["rekordbox"].get("enabled")),
        "smart_playlists": bool(cfg.raw["rekordbox"].get("smart_playlists", False)),
        "tag_lists_enabled": bool(cfg.raw["spotify"].get("tag_lists_enabled", False)),
        "sp_tag_folder": cfg.raw["spotify"].get("tag_folder", "") or "",
    }


@app.get("/api/config/tags")
def get_config_tags():
    return _tags_info(_cfg())


class _TagsPayload(BaseModel):
    catalog: dict
    use_defaults: Optional[bool] = None


def _merge_catalog(incoming: dict, current: dict, taken_ids) -> dict:
    """The catalog to save from what the editor sent. Ids are kept (they are what turns
    a rename into a rename in Rekordbox and Spotify); tags without one get a new id that
    no current, removed or linked tag ever had. For a tag STACKS already knows, the
    fields the editor can't change (owner, kind, classifier key) come from the server.
    A new or renamed Floor/Flag/Comp tag gets its section prefix if it was typed without
    (RB name == Spotify list name minus the suffix); untouched names stay as they are."""
    cur_by_id = {t.get("id"): t for t in current.get("tags", []) if t.get("id")}
    taken = [{"id": i} for i in taken_ids]
    out_tags, seen = [], set()
    for t in incoming.get("tags") or []:
        if not isinstance(t, dict):
            continue
        t = json.loads(json.dumps(t))
        sec = t.get("section")
        name = str(t.get("name") or "").strip()
        pre = cfgmod.section_prefix(sec) if isinstance(sec, str) else ""
        tid = t.get("id") if isinstance(t.get("id"), str) and t.get("id").strip() else None
        old = cur_by_id.get(tid) if tid else None
        if old is not None and tid not in seen:
            if name != old.get("name") and pre and name and not name.startswith(pre):
                name = pre + name
            t["name"] = name
            if sec == old.get("section"):
                for k in ("owner", "kind", "auto_key"):
                    t[k] = old.get(k)
            if sec in cfgmod.SECTION_GROUP:
                t["group"] = cfgmod.SECTION_GROUP[sec]
            t.setdefault("role", old.get("role"))
        else:
            if tid in seen:
                tid = None              # repeated id: the second one is a new tag
            ctx = {"tags": out_tags + list(current.get("tags", [])) + taken}
            base = cfgmod.make_tag(sec if isinstance(sec, str) else "", name, tag_id=tid, catalog=ctx,
                                   in_rb=t.get("in_rb", True), sp_list=t.get("sp_list", False),
                                   role=t.get("role"), auto_key=t.get("auto_key"))
            if not name:
                base["name"] = ""           # not "Flag - ": let validation ask for a name
            if base["auto_key"] is None and sec in cfgmod.AUTO_SECTIONS and base["name"]:
                # The classifier label, same convention as the default catalog
                # (full name for Comp, bare name for Genre/Vibe).
                base["auto_key"] = base["name"] if sec == "Comp" else cfgmod.display_name(base)
            if not isinstance(sec, str) or sec not in cfgmod.SECTION_GROUP:
                base["section"] = sec       # let validation name the bad section
            base.update({k: v for k, v in t.items() if k not in base})
            t = base
        seen.add(t["id"])
        out_tags.append(t)
    groups = []
    for g in incoming.get("groups") or []:
        if isinstance(g, dict):
            g = json.loads(json.dumps(g))
            g["rb_name"] = str(g.get("rb_name") or "").strip()
            groups.append(g)
    out = {k: v for k, v in incoming.items() if k not in ("tags", "groups")}
    out["groups"], out["tags"] = groups, out_tags
    return cfgmod.normalize_catalog(out)


@app.post("/api/config/tags")
def post_config_tags(payload: _TagsPayload):
    """Save the tag catalog. Removing a tag only stops STACKS syncing it -- nothing is
    deleted in Rekordbox or Spotify. Renames are applied by the next Rekordbox tag setup /
    Tag run (pending_renames says which) and by Download for the Spotify lists."""
    cfg = _cfg()
    suffix = cfg.raw["rekordbox"].get("playlist_suffix", " [RB]")
    inc = payload.catalog
    if not isinstance(inc.get("tags"), list) or not isinstance(inc.get("groups", []), list):
        probs = cfgmod.validate_catalog(inc, suffix) or [
            Problem("catalog_invalid", "tags", "The tag list STACKS received is damaged.")]
    else:
        links = tag_links.load_links(tag_links.links_path(cfg)) if cfg.paths.db else tag_links.empty_links()
        cat = _merge_catalog(inc, cfg.tag_catalog(), (links.get("tags") or {}).keys())
        probs = cfgmod.validate_catalog(cat, suffix)
    if probs:
        return JSONResponse(status_code=400, content={
            "detail": "The tag list wasn't saved: " + " ".join(p.message for p in probs[:5])
                      + (f" (and {len(probs) - 5} more)" if len(probs) > 5 else ""),
            "problems": [{"code": p.code, "message": p.message} for p in probs],
        })
    # A rename of a tag that isn't linked yet (no Rekordbox ID / Spotify ID recorded):
    # remember the last name it had, so Download and the tag setup find the existing
    # list / My Tag by that name and rename it -- instead of creating an empty new one.
    old_by_id = {t.get("id"): t for t in cfg.tag_catalog().get("tags", []) if t.get("id")}
    renamed = [(t, old_by_id[t["id"]]) for t in cat.get("tags", [])
               if t.get("id") in old_by_id and t.get("name") != old_by_id[t["id"]].get("name")]
    if renamed and cfg.paths.db:
        def _remember_old_names(cur):
            for new_t, old_t in renamed:
                ent = tag_links.tag_entry(cur, new_t["id"])
                if not ent.get("rb_mytag_id") and not ent.get("rb_name"):
                    ent["rb_name"] = old_t.get("name")
                if not ent.get("sp_playlist_id") and not ent.get("sp_name") and old_t.get("sp_list"):
                    ent["sp_name"] = cfg.sp_name(old_t)
            return True
        tag_links.update_links(tag_links.links_path(cfg), _remember_old_names)
    data = cfg.raw
    data.setdefault("tags", {})["catalog"] = cat
    if payload.use_defaults is not None:
        data["tags"]["use_defaults"] = payload.use_defaults
    save(data)                       # backs up the previous config.json first
    out = _tags_info(_cfg())
    out["saved"] = True
    return out


class _RatingPayload(BaseModel):
    track_id: str
    rating: float


@app.post("/api/tracks/rating")
def set_track_rating(payload: _RatingPayload):
    if not (0 <= payload.rating <= 5):
        raise HTTPException(400, "rating must be 0–5")
    cfg = _cfg()
    _require_configured(cfg)
    music_db = cfg.paths.music_db
    if not music_db or not music_db.exists():
        raise HTTPException(503, _no_library_msg(music_db))
    with sqlite3.connect(str(music_db)) as con:
        con.execute("UPDATE tracks SET rating=? WHERE path=?", (payload.rating, payload.track_id))
    return {"ok": True}


@app.get("/api/tracks/{track_id:path}")
def get_track(track_id: str):
    cfg = _cfg()
    _require_configured(cfg)
    music_db = cfg.paths.music_db
    if not music_db or not music_db.exists():
        raise HTTPException(503, _no_library_msg(music_db))
    cluster_lookup, _ = _load_clusters_json(cfg)
    tags_lookup = _load_tags_json(cfg)
    ledger = _load_ledger(cfg)
    classifier = _build_tag_classifier(cfg)
    conn = sqlite3.connect(str(music_db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM tracks WHERE path = ?", (track_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        raise HTTPException(404, "That track isn't in your library (any more).")
    return _row_to_track(row, cluster_lookup, tags_lookup, ledger, classifier)


@app.get("/api/clusters")
def get_clusters():
    cfg = _cfg()
    _require_configured(cfg)
    _, clusters = _load_clusters_json(cfg)
    return {"clusters": clusters}


@app.get("/api/umap/projections")
def get_umap_projections():
    cfg = _cfg()
    _require_configured(cfg)
    proj_path = Path(cfg.paths.music_db).parent / "umap_projections.json"
    if not proj_path.exists():
        return {"available": False, "projections": {}}
    import json as _json
    data = _json.loads(proj_path.read_text(encoding="utf-8"))
    return {"available": True, **data}


@app.get("/api/umap/3d")
def get_umap_3d():
    """3D layout for the Library Map's 3D view (written by the Cluster stage)."""
    cfg = _cfg()
    _require_configured(cfg)
    p = Path(cfg.paths.music_db).parent / "umap_3d.json"
    if not p.exists():
        return {"available": False}
    try:
        return {"available": True, **json.loads(p.read_text(encoding="utf-8"))}
    except Exception:
        return {"available": False}


def _load_embeddings(cfg: Config) -> dict:
    """Lazy-load all 1280-d track embeddings from track_metadata, L2-normalised for cosine sim."""
    music_db = cfg.paths.music_db
    try:
        mtime = music_db.stat().st_mtime if music_db else None
    except OSError:
        mtime = None
    # Reload after Embed changed music.db (e.g. the vibe re-score replaced the embeddings).
    if _embeddings_cache["loaded"] and _embeddings_cache.get("mtime") == mtime:
        return _embeddings_cache
    if not _NUMPY_OK:
        return _embeddings_cache
    if not music_db or not music_db.exists():
        return _embeddings_cache
    conn = sqlite3.connect(str(music_db))
    conn.row_factory = sqlite3.Row
    try:
        has_fv = any(r[1] == "features_version" for r in conn.execute("PRAGMA table_info(tracks)"))
        rows = conn.execute(
            "SELECT tm.track_path, tm.embeddings, "
            + ("COALESCE(t.features_version, 0) AS fv " if has_fv else "0 AS fv ")
            + "FROM track_metadata tm LEFT JOIN tracks t ON t.path = tm.track_path "
              "WHERE tm.embeddings IS NOT NULL"
        ).fetchall()
    finally:
        conn.close()
    # Embeddings from before and after the Embed re-score live in different spaces: use
    # one version (the one most tracks have) so "similar tracks" compares like with like.
    n_new = sum(1 for r in rows if r["fv"] >= 2)
    use_new = n_new >= len(rows) / 2 if rows else False
    paths, vecs = [], []
    for r in rows:
        blob = r["embeddings"]
        if not blob or (r["fv"] >= 2) != use_new:
            continue
        emb = np.frombuffer(bytes(blob), dtype=np.float32).copy()
        if emb.shape[0] != 1280:
            continue
        paths.append(r["track_path"])
        vecs.append(emb)
    if not vecs:
        return _embeddings_cache
    matrix = np.stack(vecs)
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1
    matrix = matrix / norms
    path_idx = {p: i for i, p in enumerate(paths)}
    _embeddings_cache.update({"loaded": True, "matrix": matrix, "paths": paths, "path_idx": path_idx,
                              "mtime": mtime})
    return _embeddings_cache


@app.get("/api/audio")
def get_audio(track_id: str):
    """Stream an audio file by its DB path (POSIX form). Starlette FileResponse handles Range."""
    cfg = _cfg()
    _require_configured(cfg)
    music_db = cfg.paths.music_db
    if not music_db or not music_db.exists():
        raise HTTPException(503, _no_library_msg(music_db))
    conn = sqlite3.connect(str(music_db))
    try:
        row = conn.execute("SELECT path FROM tracks WHERE path = ?", (track_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(404, "That track isn't in your library (any more).")
    audio_path = to_path(row[0])
    if not audio_path.exists():
        raise HTTPException(404, f"The audio file is missing: {to_win(audio_path)} (moved or deleted?)")
    import mimetypes as _mt
    mime = _mt.guess_type(str(audio_path))[0] or "application/octet-stream"
    return FileResponse(str(audio_path), media_type=mime)


@app.get("/api/audio/waveform")
async def get_waveform(track_id: str):
    """Compute and cache a 400-point RMS waveform for the player bar."""
    if not _NUMPY_OK or not shutil.which("ffmpeg"):
        return {"waveform": []}
    cfg = _cfg()
    _require_configured(cfg)
    music_db = cfg.paths.music_db
    if not music_db or not music_db.exists():
        raise HTTPException(503, _no_library_msg(music_db))
    conn = sqlite3.connect(str(music_db))
    try:
        row = conn.execute("SELECT path FROM tracks WHERE path = ?", (track_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(404, "That track isn't in your library (any more).")
    audio_path = to_path(row[0])
    if not audio_path.exists():
        raise HTTPException(404, "The audio file is missing (moved or deleted?).")
    import hashlib
    cache_dir = cfg.paths.db / "waveforms"
    cache_dir.mkdir(exist_ok=True)
    cache_file = cache_dir / (hashlib.md5(track_id.encode()).hexdigest() + "_400.json")
    if cache_file.exists():
        return json.loads(cache_file.read_text(encoding="utf-8"))

    def _compute():
        try:
            proc = _subproc.run(
                ["ffmpeg", "-i", str(audio_path), "-ac", "1", "-ar", "8000", "-f", "f32le", "-"],
                capture_output=True, timeout=30,
            )
            if proc.returncode != 0 or not proc.stdout:
                return {"waveform": []}
            samples = np.frombuffer(proc.stdout, dtype=np.float32)
            if len(samples) < 400:
                return {"waveform": []}
            chunks = np.array_split(samples, 400)
            rms = [float(np.sqrt(np.mean(c ** 2))) for c in chunks]
            peak = max(rms) or 1.0
            waveform = [round(v / peak, 4) for v in rms]
            return {"waveform": waveform}
        except Exception:
            return {"waveform": []}

    result = await asyncio.to_thread(_compute)
    if result["waveform"]:
        cache_file.write_text(json.dumps(result), encoding="utf-8")
    return result


@app.get("/api/neighbors")
def get_neighbors(track_id: str, k: int = 100):
    """Return the top-k nearest neighbours in 1280-d embedding space (cosine similarity)."""
    cfg = _cfg()
    _require_configured(cfg)
    emb = _load_embeddings(cfg)
    if emb["matrix"] is None:
        return {"neighbors": [], "note": "embeddings not loaded — run pipeline_01 + pipeline_02 first"}
    path_idx = emb["path_idx"]
    if track_id not in path_idx:
        return {"neighbors": [], "note": "track not in embedding index"}
    idx  = path_idx[track_id]
    sims = emb["matrix"] @ emb["matrix"][idx]
    sims[idx] = -1.0
    top_k   = int(min(k, len(sims) - 1))
    top_idx = np.argsort(sims)[::-1][:top_k]

    music_db = cfg.paths.music_db
    cluster_lookup, _ = _load_clusters_json(cfg)
    tags_lookup = _load_tags_json(cfg)
    ledger = _load_ledger(cfg)
    classifier = _build_tag_classifier(cfg)

    top_paths = [emb["paths"][i] for i in top_idx]
    conn = sqlite3.connect(str(music_db))
    conn.row_factory = sqlite3.Row
    try:
        placeholders = ",".join("?" * len(top_paths))
        rows = conn.execute(
            f"SELECT * FROM tracks WHERE path IN ({placeholders})", top_paths
        ).fetchall()
    finally:
        conn.close()

    row_by_path = {dict(r)["path"]: r for r in rows}
    neighbors = []
    for i, path in zip(top_idx, top_paths):
        if path in row_by_path:
            t = _row_to_track(row_by_path[path], cluster_lookup, tags_lookup, ledger, classifier)
            t["similarity"] = round(float(sims[i]), 4)
            neighbors.append(t)
    return {"neighbors": neighbors}


class _SetSimilarPayload(BaseModel):
    track_ids: List[str] = []
    n: int = 25


@app.post("/api/set/similar")
def set_similar(payload: _SetSimilarPayload):
    """Return top-N tracks most similar to the centroid of a set, using 1280-d embeddings."""
    if not payload.track_ids:
        return {"tracks": []}
    cfg = _cfg()
    _require_configured(cfg)
    emb = _load_embeddings(cfg)
    if not _NUMPY_OK or emb["matrix"] is None:
        return {"tracks": [], "note": "embeddings not loaded — run pipeline_01 first"}
    path_idx = emb["path_idx"]
    set_vecs = [emb["matrix"][path_idx[tid]] for tid in payload.track_ids if tid in path_idx]
    if not set_vecs:
        return {"tracks": [], "note": "no embeddings found for set tracks"}
    centroid = np.mean(set_vecs, axis=0)
    norm = float(np.linalg.norm(centroid))
    if norm > 1e-9:
        centroid = centroid / norm
    sims = emb["matrix"] @ centroid
    exclude = set(payload.track_ids)
    top_paths, top_sims = [], []
    for i in np.argsort(sims)[::-1]:
        path = emb["paths"][i]
        if path not in exclude:
            top_paths.append(path)
            top_sims.append(float(sims[i]))
        if len(top_paths) >= payload.n:
            break
    if not top_paths:
        return {"tracks": []}
    music_db = cfg.paths.music_db
    cluster_lookup, _ = _load_clusters_json(cfg)
    tags_lookup = _load_tags_json(cfg)
    ledger = _load_ledger(cfg)
    classifier = _build_tag_classifier(cfg)
    conn = sqlite3.connect(str(music_db))
    conn.row_factory = sqlite3.Row
    try:
        placeholders = ",".join("?" * len(top_paths))
        rows = conn.execute(
            f"SELECT * FROM tracks WHERE path IN ({placeholders})", top_paths
        ).fetchall()
    finally:
        conn.close()
    row_by_path = {dict(r)["path"]: r for r in rows}
    sim_by_path = dict(zip(top_paths, top_sims))
    result = []
    for path in top_paths:
        if path in row_by_path:
            t = _row_to_track(row_by_path[path], cluster_lookup, tags_lookup, ledger, classifier)
            t["similarity"] = round(sim_by_path[path], 4)
            result.append(t)
    return {"tracks": result}


# ── slskd management ─────────────────────────────────────────────────────────

def _slskd_api(url: str) -> Optional[str]:
    """The base URL slskd answers on from here, or None when it's not up. slskd runs on
    Windows: from WSL2 in NAT mode Windows' 127.0.0.1 is unreachable and only the host IP
    works (the pipelines always did this; the web app didn't, so a running slskd looked
    'not running')."""
    return reachable_service_url(url, "/api/v0/application", timeout=3)


def _slskd_running(url: str) -> bool:
    return _slskd_api(url) is not None


def _find_slskd_zip(slskd_dir: Path) -> Optional[Path]:
    matches = sorted(slskd_dir.glob("slskd-*-win-x64.zip"))
    return matches[-1] if matches else None


def _extract_slskd_zip(zip_path: Path, dest_dir: Path):
    import zipfile
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(dest_dir)


def _find_slskd_config_path(cfg) -> Optional[Path]:
    """Locate slskd.yml via explicit config, then %LOCALAPPDATA%, then glob."""
    explicit = cfg.raw.get("slskd", {}).get("config_file", "")
    if explicit:
        p = to_path(explicit)
        if p and p.exists():
            return p

    # Auto-detect via cmd.exe %LOCALAPPDATA%
    try:
        r = _subproc.run(["cmd.exe", "/c", "echo %LOCALAPPDATA%"],
                         capture_output=True, text=True, timeout=5)
        appdata = r.stdout.strip()
        if appdata and not appdata.startswith("%"):
            r2 = _subproc.run(["wslpath", appdata],
                              capture_output=True, text=True, timeout=5)
            wsl = r2.stdout.strip()
            if wsl:
                p = Path(wsl) / "slskd" / "slskd.yml"
                p.parent.mkdir(parents=True, exist_ok=True)
                return p
    except Exception:
        pass

    # Glob fallback
    try:
        matches = list(Path("/mnt/c/Users").glob("*/AppData/Local/slskd/slskd.yml"))
        if matches:
            return matches[0]
    except Exception:
        pass

    return None


def _yaml_str(s) -> str:
    """A YAML single-quoted scalar: everything literal, only ' is doubled."""
    return "'" + str(s).replace("'", "''") + "'"


def _slskd_share_dirs(cfg) -> list:
    """Folders slskd shares: slskd.share_dirs, plus the library audio folder when
    'Share my library on Soulseek' is on (Settings; off by default). Many Soulseek users
    give people who share nothing a low priority or refuse them."""
    sk = cfg.raw.get("slskd", {}) or {}
    dirs = [str(d) for d in (sk.get("share_dirs") or []) if str(d).strip()]
    if sk.get("share_library") and cfg.paths.audio:
        lib = to_win(cfg.paths.audio)
        if lib.lower().rstrip("\\") not in {d.lower().rstrip("\\") for d in dirs}:
            dirs.append(lib)
    return dirs


def _write_slskd_yml(config_path: Path, cfg):
    """Write slskd.yml with pipeline-managed settings. Backs up any existing file."""
    port        = int(cfg.raw.get("slskd", {}).get("port", 5030) or 5030)
    username    = cfg.secrets.get("slskd", {}).get("username", "")
    password    = cfg.secrets.get("slskd", {}).get("password", "")
    downloads_w = to_win(cfg.paths.soulseek)
    share_dirs  = _slskd_share_dirs(cfg)

    # incomplete dir — slskd's own staging area under its AppData folder
    incomplete_w = ""
    try:
        r = _subproc.run(["cmd.exe", "/c", "echo %LOCALAPPDATA%"],
                         capture_output=True, text=True, timeout=5)
        appdata = r.stdout.strip()
        if appdata and not appdata.startswith("%"):
            incomplete_w = appdata.rstrip("\\") + "\\slskd\\incomplete"
    except Exception:
        pass

    lines = ["---", "directories:"]
    lines.append(f"  downloads: {_yaml_str(downloads_w)}")
    if incomplete_w:
        lines.append(f"  incomplete: {_yaml_str(incomplete_w)}")

    if share_dirs:
        lines += ["shares:", "  directories:"]
        for d in share_dirs:
            lines.append(f"    - {_yaml_str(d)}")

    lines += [
        "web:",
        f"  port: {port}",
        "  authentication:",
        "    disabled: true",
        "logger:",
        "  disk: true",
    ]

    if username or password:
        lines.append("soulseek:")
        # Quoted: an unquoted password with '#', ': ', a leading '*', '&', '!' ... is
        # mangled or rejected by the YAML parser and slskd won't log in / start.
        if username:
            lines.append(f"  username: {_yaml_str(username)}")
        if password:
            lines.append(f"  password: {_yaml_str(password)}")

    content = "\n".join(lines) + "\n"

    if config_path.exists():
        shutil.copy2(str(config_path), str(config_path.with_suffix(".yml.bak")))

    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(content, encoding="utf-8")


@app.get("/api/open-slskd-config")
def open_slskd_config():
    cfg = _cfg()
    _require_configured(cfg)
    p = _find_slskd_config_path(cfg)
    if not p:
        raise HTTPException(404, "STACKS couldn't find where slskd keeps its settings. Set "
                                 "\"slskd.config_file\" in config.json to the full path of slskd.yml.")
    if not p.exists():
        # slskd hasn't been launched from STACKS yet -- write the managed settings now so
        # there's something real to look at (the same file Launch would write).
        _write_slskd_yml(p, cfg)
    # notepad.exe is a Windows program: it needs C:\... not /mnt/c/... (a WSL path makes it
    # open a blank "new file" instead).
    win = to_win(p)
    _subproc.Popen(["notepad.exe", win])
    return {"opened": win}


def _slskd_exe(cfg) -> Path:
    """slskd.exe: in the library's slskd/ folder if someone put one there, else the
    copy the installer downloads next to the code."""
    for base in (cfg.paths.slskd, Path(__file__).resolve().parent / "slskd"):
        if base and (base / "slskd.exe").exists():
            return base / "slskd.exe"
    return cfg.paths.slskd / "slskd.exe"


# The last slskd launch STACKS did. Lets /status tell "still starting" from "died", and
# stops the Launch button + the pipeline pre-flight from starting slskd twice.
_slskd_launch = {"pid": None, "ts": 0.0, "log_dir": None}
_SLSKD_START_GRACE = 90          # s: longer than this without answering = failed


def _slskd_pids() -> list:
    """PIDs of running slskd.exe processes ([] when none; None when tasklist failed)."""
    import csv, io
    try:
        r = _subproc.run(["tasklist.exe", "/FI", "IMAGENAME eq slskd.exe", "/NH", "/FO", "CSV"],
                         capture_output=True, timeout=8, cwd="/mnt/c" if is_wsl() else None)
    except Exception:
        return None
    pids = []
    for row in csv.reader(io.StringIO(r.stdout.decode("utf-8", "replace"))):
        if len(row) > 1 and row[0].lower() == "slskd.exe" and row[1].isdigit():
            pids.append(int(row[1]))
    return pids


def _slskd_log_tail(log_dir, since: float, n: int = 12) -> str:
    """What slskd printed since `since`: its console error output, else the last lines of
    its own log -- so a failed start shows the reason instead of a 60 s timeout."""
    if not log_dir:
        return ""
    d = Path(log_dir)
    try:
        err = d / "stacks-console-err.txt"
        if err.exists() and err.stat().st_mtime >= since - 2:
            txt = err.read_text(encoding="utf-8", errors="replace").strip()
            if txt:
                return "\n".join(txt.splitlines()[-n:])
        logs = sorted(d.glob("slskd-*.log"), key=lambda p: p.stat().st_mtime)
        if logs and logs[-1].stat().st_mtime >= since - 2:
            return "\n".join(logs[-1].read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
    except OSError:
        pass
    return ""


def _slskd_launch_state(running: bool) -> tuple:
    """(starting, launch_failed_message) for the last launch STACKS did."""
    pid, ts = _slskd_launch["pid"], _slskd_launch["ts"]
    if running or not pid or time.time() - ts > 600:
        if running:
            _slskd_launch["pid"] = None
        return False, None
    pids = _slskd_pids()
    alive = True if pids is None else pid in pids
    tail = _slskd_log_tail(_slskd_launch["log_dir"], ts)
    if not alive:
        msg = "slskd closed right after starting."
        return False, msg + ("\n\n" + tail if tail else
                             " It wrote nothing to its log, which usually means slskd.yml has an "
                             "error: open the slskd settings and check it.")
    if time.time() - ts > _SLSKD_START_GRACE:
        return False, (f"slskd is running but still doesn't answer after {_SLSKD_START_GRACE} s. "
                       "Press Stop slskd, then Launch slskd again." + ("\n\n" + tail if tail else ""))
    return True, None


@app.get("/api/slskd/status")
def slskd_status():
    cfg = _cfg()
    url = cfg.raw.get("slskd", {}).get("url", "http://127.0.0.1:5030")
    exe = _slskd_exe(cfg)
    api = _slskd_api(url)
    running = api is not None
    ui_ready, soulseek = (_slskd_readiness(api) if running else (False, None))
    starting, launch_failed = _slskd_launch_state(running)
    return {
        "running":       running,
        "ui_ready":      ui_ready,      # web page served: safe to open the tab
        "soulseek":      soulseek,      # e.g. "Connected, LoggedIn" (None = unknown)
        "starting":      starting,      # STACKS launched it, process alive, not answering yet
        "launch_failed": launch_failed, # why the last launch didn't come up (None = fine)
        "url":           url,
        "browser_url":   url.replace("127.0.0.1", "localhost"),
        "exe_present":   exe.exists(),
    }


def _slskd_readiness(url: str) -> tuple:
    """(ui_ready, soulseek_state). The API answers a moment before the web page is
    served, and slskd logs in to the Soulseek network after that; opening the tab
    or starting searches too early gave 'page not found' / no results."""
    import urllib.request, urllib.error
    ui_ready = False
    try:
        with urllib.request.urlopen(url + "/", timeout=3) as r:
            ui_ready = r.status == 200
    except Exception:
        pass
    state = None
    try:
        with urllib.request.urlopen(url + "/api/v0/server", timeout=3) as r:
            state = (json.loads(r.read().decode("utf-8") or "{}") or {}).get("state")
    except Exception:
        pass               # login on (401) or older slskd: unknown, not "down"
    return ui_ready, state


@app.post("/api/slskd/launch")
def slskd_launch():
    cfg  = _cfg()
    url  = cfg.raw.get("slskd", {}).get("url", "http://127.0.0.1:5030")
    exe  = _slskd_exe(cfg)

    if not exe.exists():
        zip_path = _find_slskd_zip(cfg.paths.slskd)
        if zip_path:
            _extract_slskd_zip(zip_path, cfg.paths.slskd)
        if not exe.exists():
            raise HTTPException(404,
                "STACKS can't find slskd (the Soulseek downloader). Run the STACKS installer again to "
                f"repair it, or copy slskd.exe into {to_win(cfg.paths.slskd)}.")

    browser_url = url.replace("127.0.0.1", "localhost")
    with _slskd_launch_lock:
        if _slskd_running(url):
            return {"ok": True, "already_running": True, "url": url, "browser_url": browser_url}

        pids = _slskd_pids() or []
        if pids:
            starting, _ = _slskd_launch_state(False)
            if starting:     # our own launch a moment ago (button + pipeline pre-flight)
                return {"ok": True, "already_launching": True, "url": url, "browser_url": browser_url}
            return {"ok": False, "detail":
                    "slskd.exe is already running but doesn't answer on " + url + ". "
                    "Press Stop slskd (or close it in Task Manager), then Launch slskd again."}

        # Write / update slskd.yml
        cfg_path = _find_slskd_config_path(cfg)
        if cfg_path is None:
            raise HTTPException(500,
                "STACKS couldn't find where slskd keeps its settings. Set \"slskd.config_file\" in "
                "config.json to the full path of slskd.yml.")
        _write_slskd_yml(cfg_path, cfg)

        log_dir = cfg_path.parent / "logs"
        t0 = time.time()
        pid, err = _launch_slskd_process(exe, log_dir)
        if not pid:
            return {"ok": False, "detail": f"slskd couldn't be started: {err}"}
        _slskd_launch.update(pid=pid, ts=t0, log_dir=str(log_dir))

    return {"ok": True, "already_running": False, "url": url, "pid": pid,
            "browser_url": browser_url, "config": str(cfg_path)}


_slskd_launch_lock = threading.Lock()


def _ps_str(s) -> str:
    """A PowerShell single-quoted string literal."""
    return "'" + str(s).replace("'", "''") + "'"


def _launch_slskd_process(exe: Path, log_dir: Path) -> tuple:
    """Start slskd.exe as a detached Windows process: (pid, None) or (None, why_not).

    Hidden window, console output redirected into slskd's log folder: started from WSL
    with its own console window, slskd hung half-way through start-up and never opened
    its port (30 Nov). The PID comes back through a file -- reading PowerShell's stdout
    would wait for EOF, and slskd inherits that pipe, so it never comes."""
    q = _ps_str
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return None, f"can't create {to_win(log_dir)}: {e}"
    pid_file, err_file = log_dir / "stacks-launch.pid", log_dir / "stacks-launch.err"
    for f in (pid_file, err_file):
        try:
            f.unlink()
        except OSError:
            pass
    ps = ("$ErrorActionPreference='Stop'; try { "
          f"$p = Start-Process -FilePath {q(to_win(exe))} -WorkingDirectory {q(to_win(exe.parent))} "
          "-WindowStyle Hidden -PassThru "
          f"-RedirectStandardOutput {q(to_win(log_dir / 'stacks-console.txt'))} "
          f"-RedirectStandardError {q(to_win(log_dir / 'stacks-console-err.txt'))}; "
          f"Set-Content -LiteralPath {q(to_win(pid_file))} -Value $p.Id -Encoding ascii "
          f"}} catch {{ Set-Content -LiteralPath {q(to_win(err_file))} -Value $_.Exception.Message }}")
    # Not waited for: run from WSL, powershell.exe only "exits" once slskd (which inherits
    # its handles) does. The PID / error file tells us how the start went.
    try:
        _subproc.Popen(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
                       stdin=_subproc.DEVNULL, stdout=_subproc.DEVNULL, stderr=_subproc.DEVNULL,
                       cwd="/mnt/c" if is_wsl() else None, start_new_session=True)
    except OSError as e:
        return None, f"couldn't run PowerShell ({e})."
    deadline = time.time() + 25
    while time.time() < deadline:
        try:
            return int(pid_file.read_text(encoding="utf-8-sig").strip()), None
        except (OSError, ValueError):
            pass
        try:
            why = err_file.read_text(encoding="utf-8-sig", errors="replace").strip()
            if why:
                return None, why
        except OSError:
            pass
        time.sleep(0.25)
    return None, "PowerShell didn't report a slskd process within 25 s."


@app.post("/api/slskd/stop")
def slskd_stop():
    try:
        _subproc.run(
            ["taskkill.exe", "/IM", "slskd.exe", "/F"],
            stdout=_subproc.DEVNULL, stderr=_subproc.DEVNULL, timeout=10,
        )
    except Exception:
        pass
    _slskd_launch["pid"] = None
    return {"ok": True}


class _SlskMovePayload(BaseModel):
    from_dir: str          # the old Soulseek download folder (Windows form, as shown)


@app.post("/api/soulseek/move")
def soulseek_move(payload: _SlskMovePayload):
    """Move everything in the old Soulseek download folder into the current one (after the
    folder was changed in Settings), and repoint db/slsk_processed.json -- it lists
    already-handled files by absolute path, and without the rewrite sp2slsk would treat
    every moved file as new. Name clashes are left where they are and reported."""
    cfg = _cfg()
    _require_configured(cfg)
    src = to_path(payload.from_dir.strip()) if payload.from_dir.strip() else None
    dst = cfg.paths.soulseek
    if not src or not dst:
        raise HTTPException(400, "Both the old and the new Soulseek folder are needed.")
    src_w, dst_w = to_win(src), to_win(dst)
    if src_w.lower() == dst_w.lower():
        return {"moved": 0, "skipped": [], "skipped_count": 0, "processed_rewritten": 0}
    if dst_w.lower().startswith(src_w.lower().rstrip("\\") + "\\"):
        raise HTTPException(400, f"The new folder {dst_w} is inside the old one; move the files yourself.")
    url = cfg.raw.get("slskd", {}).get("url", "http://127.0.0.1:5030")
    if _slskd_running(url):
        raise HTTPException(409, "slskd is running and may still be writing into the old folder. Stop it first.")
    if not src.exists():
        return {"moved": 0, "skipped": [], "skipped_count": 0, "processed_rewritten": 0}

    # Hold the pipeline lock for the duration: no stage may start reading either folder mid-move.
    with _pipeline_lock:
        if _pipeline_state["running"]:
            raise HTTPException(409, "A pipeline stage is running. Wait for it to finish, then move the files.")
        _pipeline_state["running"] = True
        _pipeline_state["stage"] = "move soulseek files"
    moved, skipped = 0, []
    try:
        dst.mkdir(parents=True, exist_ok=True)
        for f in sorted(p for p in src.rglob("*") if p.is_file()):
            target = dst / f.relative_to(src)
            if target.exists():
                skipped.append(to_win(f))
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(f), str(target))
            moved += 1

        rewritten = 0
        processed = cfg.paths.db / "slsk_processed.json"
        if processed.exists():
            old_pre, new_pre = str(src).rstrip("/") + "/", str(dst).rstrip("/") + "/"
            items = json.loads(processed.read_text(encoding="utf-8"))
            out = []
            for s in items:
                if isinstance(s, str) and s.startswith(old_pre):
                    s = new_pre + s[len(old_pre):]
                    rewritten += 1
                out.append(s)
            if rewritten:
                atomic_write_json(processed, sorted(set(out)))

        # Tidy up: remove now-empty subfolders, and the old folder itself if nothing is left.
        for d in sorted((p for p in src.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
            try:
                d.rmdir()
            except OSError:
                pass
        try:
            src.rmdir()
        except OSError:
            pass
    finally:
        with _pipeline_lock:
            _pipeline_state["running"] = False
            _pipeline_state["stage"] = None
    return {"moved": moved, "skipped": skipped[:20], "skipped_count": len(skipped),
            "processed_rewritten": rewritten}


def _sp_token_cache_path(cfg) -> Path:
    return Path(cfg.spotify.token_cache)

def _sp_read_token(cfg):
    """Read the cached spotipy token JSON, or None if missing/invalid."""
    import json as _json
    p = _sp_token_cache_path(cfg)
    try:
        return _json.loads(p.read_text()) if p.exists() else None
    except Exception:
        return None

def _sp_write_token(cfg, token_info: dict):
    import json as _json
    p = _sp_token_cache_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(_json.dumps(token_info))

def _spotify_fetch_live():
    import json as _json
    cfg    = _cfg()
    py     = _pipeline_python(cfg)
    script = _REPO / "_sp_list_playlists.py"
    cache  = _REPO / ".cache" / "spotify_playlists.json"
    if not script.exists():
        raise HTTPException(404, "_sp_list_playlists.py not found")
    try:
        r = _subproc.run([py, str(script)], capture_output=True, text=True,
                         timeout=30, cwd=str(_REPO))
        if r.returncode != 0:
            # Script exits 1 with JSON error on stderr when no token
            try:
                err = _json.loads(r.stderr)
                if err.get("error") == "no_token":
                    raise HTTPException(401, "no_token")
            except (ValueError, KeyError):
                pass
            raise HTTPException(500, f"Spotify fetch failed: {r.stderr[:300]}")
        data = _json.loads(r.stdout)
        cache.parent.mkdir(exist_ok=True)
        cache.write_text(_json.dumps(data))
        return {"playlists": data, "cached": False}
    except _subproc.TimeoutExpired:
        raise HTTPException(504, "Spotify fetch timed out (30s)")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))


@app.get("/api/spotify/playlists")
def spotify_playlists():
    import json as _json
    cache = _REPO / ".cache" / "spotify_playlists.json"
    if cache.exists():
        return {"playlists": _json.loads(cache.read_text()), "cached": True}
    return _spotify_fetch_live()


@app.post("/api/spotify/playlists/refresh")
def spotify_playlists_refresh():
    return _spotify_fetch_live()


@app.get("/api/spotify/tag-playlists")
def spotify_tag_playlists():
    """The current Spotify tag list names ("<tag> [RB]"), the suffix (so the page can hide
    legacy "... [RB]" lists that are no tag list any more) and whether the tag lists are
    switched on (only then does Download create, read and download them)."""
    try:
        cfg = _cfg()
        return {"names": cfg.tag_playlists(),
                "suffix": cfg.raw["rekordbox"].get("playlist_suffix", " [RB]"),
                "enabled": bool(cfg.raw["spotify"].get("tag_lists_enabled", False))}
    except Exception:
        return {"names": [], "suffix": " [RB]", "enabled": False}


@app.get("/api/spotify/auth-url")
def spotify_auth_url():
    """Return the Spotify authorization URL — pure stdlib, no spotipy import needed."""
    from urllib.parse import urlencode
    cfg = _cfg()
    try:
        secrets      = cfg.secrets.get("spotify", {})
        client_id    = secrets.get("client_id", "")
        redirect_uri = cfg.spotify.redirect_uri
        scope        = cfg.spotify.scopes
        if not client_id:
            raise HTTPException(400, "Spotify client_id not configured — open Settings first")
        url = "https://accounts.spotify.com/authorize?" + urlencode({
            "client_id":     client_id,
            "response_type": "code",
            "redirect_uri":  redirect_uri,
            "scope":         scope,
        })
        return {"url": url, "redirect_uri": redirect_uri}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))


class _SpExchangePayload(BaseModel):
    url: str  # the full redirect URL the user pastes from their browser

@app.post("/api/spotify/exchange-code")
def spotify_exchange_code(payload: _SpExchangePayload):
    """Extract the OAuth code from a pasted redirect URL and exchange for a token.
    Pure stdlib — spotipy not imported in the server process."""
    import base64, time as _time, json as _json
    import urllib.request, urllib.parse, urllib.error
    from urllib.parse import urlparse, parse_qs

    qs    = parse_qs(urlparse(payload.url).query)
    codes = qs.get("code")
    if not codes:
        raise HTTPException(400, "No 'code' in URL — paste the full redirect URL including ?code=…")

    cfg           = _cfg()
    secrets       = cfg.secrets.get("spotify", {})
    client_id     = secrets.get("client_id", "")
    client_secret = secrets.get("client_secret", "")
    redirect_uri  = cfg.spotify.redirect_uri

    auth_header = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    body = urllib.parse.urlencode({
        "grant_type":   "authorization_code",
        "code":         codes[0],
        "redirect_uri": redirect_uri,
    }).encode()
    req = urllib.request.Request(
        "https://accounts.spotify.com/api/token",
        data=body,
        headers={
            "Authorization": f"Basic {auth_header}",
            "Content-Type":  "application/x-www-form-urlencoded",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            td = _json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raise HTTPException(400, f"Spotify rejected the code: {e.read().decode()[:200]}")
    except Exception as e:
        raise HTTPException(500, f"Token exchange error: {e}")

    # Write token in spotipy's cache format so _sp_list_playlists.py can read it
    token_info = {
        "access_token":  td["access_token"],
        "token_type":    td.get("token_type", "Bearer"),
        "expires_in":    td.get("expires_in", 3600),
        "refresh_token": td.get("refresh_token", ""),
        "scope":         td.get("scope", ""),
        "expires_at":    int(_time.time()) + td.get("expires_in", 3600),
    }
    try:
        _sp_write_token(cfg, token_info)
    except Exception as e:
        raise HTTPException(500, f"Could not save token: {e}")

    # Kick off background playlist cache build
    cache = _REPO / ".cache" / "spotify_playlists.json"
    if not cache.exists():
        threading.Thread(target=_spotify_fetch_live_bg, daemon=True).start()
    return {"ok": True}


def _spotify_fetch_live_bg():
    """Background precompute — called after OAuth completes and on startup."""
    try:
        _spotify_fetch_live()
    except Exception:
        pass


@app.get("/api/spotify/status")
def spotify_status():
    """Check if a Spotify token is cached — reads the token file directly, no spotipy needed."""
    try:
        token = _sp_read_token(_cfg())
        return {"authenticated": bool(token and (token.get("refresh_token") or token.get("access_token")))}
    except Exception:
        return {"authenticated": False}


# ── Pipeline run ─────────────────────────────────────────────────────────────
_REPO = Path(__file__).resolve().parent


_pipeline_python_cache: Optional[str] = None

def _pipeline_python(cfg) -> str:
    """Find the Python that has all pipeline deps (numpy, essentia, etc.).
    The server runs in a lightweight venv (fastapi only); pipeline scripts need
    the heavier pipeline venv. Checks explicit config first, then well-known
    locations. Tests each candidate for numpy before accepting it so we never
    silently use the server venv. Result is cached for the server lifetime."""
    global _pipeline_python_cache
    import subprocess as _sp

    def _has_numpy(exe: str) -> bool:
        try:
            r = _sp.run([exe, "-c", "import numpy"], capture_output=True, timeout=5)
            return r.returncode == 0
        except Exception:
            return False

    explicit = cfg.raw.get("pipeline_python", "")
    if explicit:
        p = Path(explicit)
        if p.exists():
            return str(p)

    if _pipeline_python_cache:
        return _pipeline_python_cache

    candidates = [
        Path.home() / ".local" / "share" / "stacks-venvs" / "pipeline" / "bin" / "python3",
        Path.home() / "music_env" / "bin" / "python3",
        Path.home() / "music_env" / "bin" / "python",
        Path.home() / "miniconda3" / "bin" / "python3",
        Path.home() / "anaconda3" / "bin" / "python3",
        Path.home() / ".pyenv" / "shims" / "python3",
        Path("/usr/bin/python3"),
        Path("/usr/local/bin/python3"),
    ]
    for candidate in candidates:
        if candidate.exists() and _has_numpy(str(candidate)):
            _pipeline_python_cache = str(candidate)
            return _pipeline_python_cache
    return sys.executable

_STAGE_SCRIPTS = {
    "download": "pipeline_00_download.py",
    "embed":    "pipeline_01_embed.py",
    "cluster":  "pipeline_02_cluster.py",
    "tag":      "pipeline_03_tag.py",
    "sp2slsk":  "sp2slsk.py",
    "popularity": "sp_popularity.py",
}
_STAGE_ID_MAP = {
    "p00": "download", "p01": "embed", "p02": "cluster", "p03": "tag",
    "sp2slsk": "sp2slsk", "sp_popularity": "popularity",
}

_pipeline_lock = threading.Lock()
# '  Re-scoring:  12%|█▏        | 310/2608 [19:41<2:31:06,  3.95s/it]' -> ('  Re-scoring', '12')
_TQDM_LINE = re.compile(r"^(\s*[^|:]{1,60}):\s+(\d{1,3})%\|")
_pipeline_state = {
    "running":   False,
    "stage":     None,
    "log":       [],        # list of str, grows per run, cleared on new run start
    "exit_code": None,
    "log_file":  "",
}


class _RunPayload(BaseModel):
    stage: str
    args: List[str] = []


def _append_run_record(stage: str, exit_code: int, log_file: str = ""):
    try:
        cfg = _cfg()
        p = cfg.paths.db / "runs.jsonl"
        rec = {"ts": datetime.now().isoformat(timespec="seconds"),
               "stage": stage, "exit_code": exit_code, "ok": exit_code == 0,
               "log_file": log_file}
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception:
        pass


@app.post("/api/pipeline/run")
def pipeline_run(payload: _RunPayload):
    cfg = _cfg()
    stage_name = _STAGE_ID_MAP.get(payload.stage, payload.stage)
    script = _STAGE_SCRIPTS.get(stage_name)
    if not script:
        raise HTTPException(400, f"STACKS doesn't know a pipeline stage called '{payload.stage}'.")
    if stage_name == "tag" and not cfg.raw["rekordbox"].get("enabled"):
        raise HTTPException(409, "Rekordbox sync is switched off, so the Tag stage has nothing to do. "
                                 "Switch Rekordbox on in Settings first.")
    script_path = _REPO / script
    if not script_path.exists():
        raise HTTPException(404, f"A STACKS file is missing ({script}). Run the STACKS installer again to repair the install.")
    if _update_state["phase"] in _UPDATE_BUSY:
        raise HTTPException(409, "STACKS is installing an update and will close shortly.")
    with _pipeline_lock:
        if _pipeline_state["running"]:
            raise HTTPException(409, "Another pipeline stage is still running. Wait for it to finish, or stop it first.")
        # Checked under _pipeline_lock: an RB write takes _rb_write_lock first and then
        # looks at "running" under this lock, so the two can never start together.
        if _rb_write_lock.locked():
            raise HTTPException(409, "STACKS is writing to Rekordbox or restoring a backup. "
                                     "Wait for it to finish first.")
        _pipeline_state["running"]   = True
        _pipeline_state["stage"]     = stage_name
        _pipeline_state["log"]       = []
        _pipeline_state["exit_code"] = None
        _pipeline_state["log_file"]  = ""
        _pipeline_state["progress"]  = None
        _pipeline_state["phase"]     = ""
        _pipeline_state["rev"]       = 0

    py  = _pipeline_python(cfg)
    cmd = [py, str(script_path), "--no-interactive"] + payload.args

    def _reader():
        # Stream the output to "<start>_<stage>.partial.log" as it arrives. The
        # finished log used to exist only in memory until the process ended, so a
        # server/WSL shutdown mid-run (it happened on 18 Sep) lost the whole log.
        _partial = None
        _partial_path = None
        try:
            _pdir = _cfg().paths.logs
            _pdir.mkdir(parents=True, exist_ok=True)
            _partial_path = _pdir / f"{datetime.now().strftime('%Y%m%dT%H%M%S')}_{stage_name}.partial.log"
            _partial = open(_partial_path, "w", encoding="utf-8", buffering=1)
        except Exception:
            _partial = None
        try:
            proc = _subproc.Popen(
                cmd, cwd=str(_REPO),
                stdout=_subproc.PIPE, stderr=_subproc.STDOUT,
                stdin=_subproc.DEVNULL, text=True, bufsize=1,
                env={**os.environ, "STACKS_PROGRESS": "1"},
            )
            _prev_bar = None
            for line in proc.stdout:
                line = line.rstrip()
                # 'STACKS_PROGRESS 42 Scanning' (dj_paths.progress): the stage's real
                # progress for the UI, not part of the log
                if line.startswith("STACKS_PROGRESS "):
                    _p = line.split(" ", 2)
                    try:
                        with _pipeline_lock:
                            _pipeline_state["progress"] = max(0, min(100, int(float(_p[1]))))
                            _pipeline_state["phase"] = _p[2] if len(_p) > 2 else ""
                    except (ValueError, IndexError):
                        pass
                    continue
                # A tqdm bar redraws with '\r'; the text-mode pipe makes every redraw a
                # new line (2,700 'Re-scoring: 3%|...' lines in one log). Keep only the
                # latest state of a bar: replace the previous line of the same bar.
                _m = _TQDM_LINE.match(line)
                _bar = _m.group(1) if _m else None
                _same_bar = _bar is not None and _bar == _prev_bar
                with _pipeline_lock:
                    _lg = _pipeline_state["log"]
                    if _same_bar and _lg:
                        _lg[-1] = line
                        _pipeline_state["rev"] = _pipeline_state.get("rev", 0) + 1   # SSE resends it
                    else:
                        _lg.append(line)
                _prev_bar = _bar
                # streamed copy: first and last state of each bar only
                if _partial and (not _same_bar or _m.group(2) == "100"):
                    try: _partial.write(line + "\n")
                    except Exception: _partial = None
            proc.wait()
            rc = proc.returncode
        except Exception as e:
            with _pipeline_lock:
                _pipeline_state["log"].append(f"[server] error launching stage: {e}")
            rc = -1
        log_fname = ""
        try:
            _log_dir = _cfg().paths.logs
            _log_dir.mkdir(parents=True, exist_ok=True)
            safe_ts = datetime.now().strftime("%Y%m%dT%H%M%S")
            log_fname = f"{safe_ts}_{stage_name}.log"
            with _pipeline_lock:
                _lines = list(_pipeline_state["log"])
            (_log_dir / log_fname).write_text("\n".join(_lines), encoding="utf-8")
            if _partial:
                _partial.close()
                _partial = None
            if _partial_path is not None:      # the finished log supersedes the streamed copy
                try: _partial_path.unlink()
                except Exception: pass
            retention = getattr(_cfg().logging, "log_retention_sessions", 10)
            existing = sorted(_log_dir.glob(f"*_{stage_name}.log"), key=lambda p: p.stat().st_mtime)
            for old in existing[:-retention]:
                try: old.unlink()
                except Exception: pass
        except Exception:
            pass
        _append_run_record(stage_name, rc, log_fname)
        # Signal done AFTER log is persisted so SSE carries the correct log_file
        with _pipeline_lock:
            _pipeline_state["log_file"]  = log_fname
            _pipeline_state["running"]   = False
            _pipeline_state["exit_code"] = rc

    threading.Thread(target=_reader, daemon=True).start()
    return {"ok": True, "stage": stage_name}


@app.post("/api/pipeline/stop")
def pipeline_stop():
    with _pipeline_lock:
        if not _pipeline_state["running"]:
            return {"ok": True, "note": "nothing running"}
    return {"ok": False, "note": "stop not yet implemented — kill the server to abort"}


@app.get("/api/pipeline/status")
def pipeline_status():
    cfg = _cfg()
    with _pipeline_lock:
        return {
            "running":         _pipeline_state["running"],
            "stage":           _pipeline_state["stage"],
            "exit_code":       _pipeline_state["exit_code"],
            "log_file":        _pipeline_state.get("log_file", ""),
            "log_lines":       len(_pipeline_state["log"]),
            "pipeline_python": _pipeline_python(cfg),
        }


@app.get("/api/pipeline/events")
def pipeline_events(start: int = 0):
    """Server-sent events for the running stage. `start` = number of log lines the
    client already has, so a reconnect continues instead of replaying the log."""
    def _generate():
        seen = max(0, start)
        idle = 0
        sent_rev, sent_prog = None, None
        while True:
            with _pipeline_lock:
                log      = _pipeline_state["log"]
                running  = _pipeline_state["running"]
                rc       = _pipeline_state["exit_code"]
                log_file = _pipeline_state.get("log_file", "")
                rev      = _pipeline_state.get("rev", 0)
                prog     = (_pipeline_state.get("progress"), _pipeline_state.get("phase", ""))
                last     = log[-1] if log else None
            if sent_rev is None:
                sent_rev = rev
            while seen < len(log):
                yield f"data: {json.dumps({'line': log[seen]})}\n\n"
                seen += 1
                idle = 0
                sent_rev = rev
            if rev != sent_rev and last is not None and seen == len(log):
                # a progress bar redrew its line: the client replaces its last line
                yield f"data: {json.dumps({'line': last, 'replace': True})}\n\n"
                sent_rev = rev
                idle = 0
            if prog != sent_prog and prog[0] is not None:
                yield f"data: {json.dumps({'progress': prog[0], 'phase': prog[1]})}\n\n"
                sent_prog = prog
                idle = 0
            if not running:
                yield f"data: {json.dumps({'done': True, 'exit_code': rc, 'log_file': log_file})}\n\n"
                return
            time.sleep(0.15)
            idle += 1
            if idle >= 100:           # ~15 s of silence: send a comment so proxies / idle
                yield ": keepalive\n\n"   # timers don't drop a long, quiet stage's connection
                idle = 0

    return StreamingResponse(
        _generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ── Rekordbox (rb_tool.py in the pipeline venv) ───────────────────────────────
# The server venv has no pyrekordbox on purpose, so every Rekordbox action runs
# rb_tool.py with the pipeline Python. It prints ONE JSON object and exits 0 (ok),
# 2 (refused: Rekordbox open, -wal present, plan changed, ...) or 1 (crash).
_RB_TOOL = _REPO / "rb_tool.py"
_RB_TIMEOUT = {
    "status": 30, "snapshots": 60,
    # plan / import-check copy master.db (tens of MB) to a temp dir first.
    "plan": 300, "import-check": 300,
    # Writes: snapshot + staged copy + verify + swap; ~20 s on a 27 MB library, much
    # more on a slow disk. They are never killed when this runs out (see _rb_call).
    "snapshot": 900, "restore": 1800, "apply": 1800,
}
_rb_write_lock = threading.Lock()


class _RbStillRunning(Exception):
    """A write outlived its timeout; it keeps running in the background."""


def _rb_call(cfg, args: list, *, write: bool = False, on_late_exit=None):
    """Run `rb_tool.py <args>` and return (exit code, JSON payload).

    Reads are killed when they run out of time. A write is NOT: killing it between
    two file swaps would leave Rekordbox half old / half new. It is left to finish
    in the background, on_late_exit() runs when it does (restore / apply release
    _rb_write_lock there) and _RbStillRunning is raised."""
    if not _RB_TOOL.exists():
        raise HTTPException(404, "A STACKS file is missing (rb_tool.py). Run the STACKS installer again "
                                 "to repair the install.")
    timeout = _RB_TIMEOUT.get(args[0], 300)
    env = dict(os.environ, PYTHONIOENCODING="utf-8")     # rating list names are ★/☆
    try:
        proc = _subproc.Popen([_pipeline_python(cfg), str(_RB_TOOL)] + args, cwd=str(_REPO), env=env,
                              stdin=_subproc.DEVNULL, stdout=_subproc.PIPE, stderr=_subproc.PIPE)
    except OSError as e:
        raise HTTPException(500, f"STACKS couldn't start its Rekordbox helper ({e}).")
    try:
        out, err = proc.communicate(timeout=timeout)
    except _subproc.TimeoutExpired:
        if write:
            def _finish():
                try:
                    o, e = proc.communicate()
                    print(f"[rekordbox] '{args[0]}' finished late (exit {proc.returncode}): "
                          f"{o.decode('utf-8', 'replace').strip()[-500:]}")
                finally:
                    if on_late_exit:
                        on_late_exit()
            threading.Thread(target=_finish, daemon=True).start()
            raise _RbStillRunning()
        proc.kill()
        proc.communicate()
        raise HTTPException(504, "Rekordbox didn't answer in time. Try again in a moment.")
    text = out.decode("utf-8", "replace").strip()
    payload = None
    for line in reversed(text.splitlines()):             # the JSON object is the last line
        line = line.strip()
        if line.startswith("{"):
            try:
                payload = json.loads(line)
                break
            except ValueError:
                pass
    if not isinstance(payload, dict):
        tail = err.decode("utf-8", "replace").strip()[-800:]
        print(f"[rekordbox] rb_tool {args[0]} gave no JSON (exit {proc.returncode}):\n{tail}")
        raise HTTPException(500, "STACKS's Rekordbox helper stopped without an answer. "
                                 "Details are in the STACKS console window.")
    if proc.returncode == 1 or payload.get("error") == "crash":
        tail = err.decode("utf-8", "replace").strip()[-2000:]
        if tail:
            print(f"[rekordbox] rb_tool {args[0]} crashed:\n{tail}")
    return proc.returncode, payload


def _rb_response(code: int, payload: dict):
    """rb_tool's answer as an HTTP reply: 200 with the JSON as is, 409 for a refusal
    (its message becomes `detail`, which the page shows), 500 for a crash."""
    if code == 0:
        return payload
    msg = payload.get("message") or "Rekordbox refused the change."
    if code == 2:
        return JSONResponse(status_code=409, content={**payload, "detail": msg})
    return JSONResponse(status_code=500, content={
        **payload, "detail": f"STACKS's Rekordbox helper ran into a problem: {msg}"})


def _rb_read(args: list):
    cfg = _cfg()
    return _rb_response(*_rb_call(cfg, args))


def _rb_write(args: list):
    """One Rekordbox write (restore / apply) at a time, and never while a pipeline
    stage runs: restore replaces music.db and the sync ledger, apply rewrites the
    ledger and master.db that the stages also write."""
    cfg = _cfg()
    if _update_state["phase"] in _UPDATE_BUSY:
        raise HTTPException(409, "STACKS is installing an update and will close shortly.")
    if not _rb_write_lock.acquire(blocking=False):
        raise HTTPException(409, "STACKS is already writing to Rekordbox or restoring a backup. "
                                 "Wait for it to finish.")
    handed_off = False
    try:
        with _pipeline_lock:
            if _pipeline_state["running"]:
                raise HTTPException(409, "A pipeline stage is running. Wait for it to finish first.")
        try:
            return _rb_response(*_rb_call(cfg, args, write=True, on_late_exit=_rb_write_lock.release))
        except _RbStillRunning:
            handed_off = True                       # the background waiter releases the lock
            raise HTTPException(504, "This is taking longer than expected but is still running. "
                                     "Keep Rekordbox closed; check Settings › Rekordbox › Backups in a few minutes.")
    finally:
        if not handed_off:
            _rb_write_lock.release()


def _rb_arg(flag: str, value) -> str:
    """'--flag=value' in one argument: a value that starts with '-' can't be taken for
    an option (no shell is involved either way)."""
    return f"{flag}={value}"


@app.get("/api/rekordbox/status")
def rekordbox_status():
    """Running / -wal / version / cloud sign-in / writable. Cheap (no copy of the
    library), so the page polls it every 2 s while it asks you to close Rekordbox."""
    out = _rb_read(["status"])
    if isinstance(out, dict):
        out["writing"] = _rb_write_lock.locked()
    return out


@app.get("/api/rekordbox/snapshots")
def rekordbox_snapshots():
    return _rb_read(["snapshots"])


class _RbSnapshotPayload(BaseModel):
    reason: Optional[str] = None
    pin: bool = False


@app.post("/api/rekordbox/snapshot")
def rekordbox_snapshot(payload: _RbSnapshotPayload):
    """A backup now. reason "baseline" + pin takes the first-enable backup (only once).
    Runs beside a stage or another write: rb_safety has its own lock for that."""
    reason = re.sub(r"\s+", " ", (payload.reason or "manual")).strip()[:60] or "manual"
    args = ["snapshot", _rb_arg("--reason", reason)] + (["--pin"] if payload.pin else [])
    cfg = _cfg()
    try:
        return _rb_response(*_rb_call(cfg, args, write=True))
    except _RbStillRunning:
        raise HTTPException(504, "The backup is taking longer than expected but is still running. "
                                 "Keep Rekordbox closed and look at the backup list again in a few minutes.")


class _RbRestorePayload(BaseModel):
    id: str
    confirm: str
    restore_ledger: bool = True
    restore_music_db: bool = True


@app.post("/api/rekordbox/restore")
def rekordbox_restore(payload: _RbRestorePayload):
    """Put a backup back. `confirm` must be the backup's id, typed by hand."""
    if payload.confirm.strip() != payload.id.strip():
        raise HTTPException(409, "Type the backup's name exactly to confirm the restore.")
    args = ["restore", _rb_arg("--id", payload.id.strip()), _rb_arg("--confirm", payload.confirm.strip())]
    if not payload.restore_ledger:
        args.append("--no-ledger")
    if not payload.restore_music_db:
        args.append("--no-music-db")
    return _rb_write(args)


class _RbPlanPayload(BaseModel):
    group_choice: Optional[dict] = None


def _group_choice_arg(choice: Optional[dict]) -> list:
    if not choice:
        return []
    return [_rb_arg("--group-choice", json.dumps({str(k): str(v) for k, v in choice.items()}))]


@app.post("/api/rekordbox/plan")
def rekordbox_plan(payload: Optional[_RbPlanPayload] = None):
    """Preview of the Rekordbox tag setup (read-only; works on a copy of master.db).
    The `hash` it returns is what /api/rekordbox/apply needs."""
    return _rb_read(["plan"] + _group_choice_arg(payload.group_choice if payload else None))


class _RbApplyPayload(BaseModel):
    hash: str
    group_choice: Optional[dict] = None


@app.post("/api/rekordbox/apply")
def rekordbox_apply(payload: _RbApplyPayload):
    """Carry out the previewed tag setup. Refused (409, plan_changed) when Rekordbox or
    the tag list changed since the preview. Without group_choice rb_tool uses the one
    the preview was made with."""
    h = payload.hash.strip()
    if not re.fullmatch(r"[0-9a-fA-F]{6,64}", h):
        raise HTTPException(400, "Make a new preview first (the confirmation code is missing).")
    return _rb_write(["apply", _rb_arg("--hash", h)] + _group_choice_arg(payload.group_choice))


@app.get("/api/rekordbox/preview")
def rekordbox_preview():
    """The last Tag & Sync preview (db/rb_preview.json, written by pipeline_03 --preview),
    so the confirm dialog can show its counts before anything is written."""
    cfg = _cfg()
    p = cfg.paths.db / "rb_preview.json" if cfg.paths.db else None
    if not p or not p.is_file():
        raise HTTPException(404, "No Tag & Sync preview yet. Run the preview first.")
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise HTTPException(500, f"Couldn't read the Tag & Sync preview ({e}). Run the preview again.")


@app.get("/api/rekordbox/import-check")
def rekordbox_import_check(since_last_tag: bool = False):
    """Which library tracks Rekordbox has imported and analysed (read-only)."""
    return _rb_read(["import-check"] + (["--since-last-tag"] if since_last_tag else []))


# ── Embed: vibe re-score estimate ──────────────────────────────────────────────
_RESCORE_S_PER_TRACK = 4.5      # measured: 4.4 s/track over 168 tracks


@app.get("/api/embed/rescore-status")
def embed_rescore_status():
    """How many tracks the next Embed run re-scores for the new vibe tags
    (features_version < 2), read-only. Counts tracks whose file is gone too, so the
    time estimate runs slightly high."""
    cfg = _cfg()
    db = cfg.paths.music_db
    empty = {"total": 0, "outdated": 0, "seconds_per_track": _RESCORE_S_PER_TRACK, "estimate_s": 0}
    if not db or not db.exists():
        return empty
    try:
        con = sqlite3.connect(f"file:{urllib.parse.quote(str(db))}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return empty
    try:
        try:
            import vibe                                 # numpy only; no essentia
            # Only what Embed will really re-score: not tracks whose file is gone, nor
            # ones that failed before -- else the note would never go away.
            counts = vibe.rescore_counts(con, exists=lambda p: to_path(p).exists())
        except ImportError:
            # Same rule as vibe.rescore_counts, for a server venv without numpy.
            cols = {r[1] for r in con.execute("PRAGMA table_info(tracks)")}
            fv = "COALESCE(t.features_version, 0)" if "features_version" in cols else "0"
            rows = con.execute(f"SELECT tm.track_path, {fv} FROM track_metadata tm LEFT JOIN tracks t "
                               "ON t.path = tm.track_path WHERE tm.embeddings IS NOT NULL").fetchall()
            counts = {"total": len(rows), "outdated": sum(1 for p, v in rows
                                                          if 0 <= v < 2 and to_path(p).exists())}
    except sqlite3.Error as e:
        print(f"[embed] rescore-status: {e}")
        return empty
    finally:
        con.close()
    counts["seconds_per_track"] = _RESCORE_S_PER_TRACK
    counts["estimate_s"] = int(counts["outdated"] * _RESCORE_S_PER_TRACK)
    return counts


@app.get("/api/slskd/downloads")
def get_slskd_downloads():
    """Proxy slskd's transfer list. Returns empty list when slskd is offline."""
    cfg = _cfg()
    url = (cfg.raw.get("slskd") or {}).get("url", "http://127.0.0.1:5030")
    import urllib.request as _ur
    import urllib.error as _ue
    try:
        with _ur.urlopen(url + "/api/v0/transfers/downloads", timeout=3) as r:
            data = json.loads(r.read())
        transfers = []
        for user in data:
            for d in user.get("directories", []):
                for f in d.get("files", []):
                    fname = f.get("filename", "")
                    transfers.append({
                        "filename": fname.split("/")[-1].split("\\")[-1],
                        "state": f.get("state", ""),
                        "bytes_transferred": f.get("bytesTransferred", 0),
                        "size": f.get("size", 0),
                        "username": user.get("username", ""),
                    })
        return {"transfers": transfers, "available": True}
    except _ue.HTTPError as e:
        return {"transfers": [], "available": True, "note": f"HTTP {e.code}"}
    except Exception as e:
        return {"transfers": [], "available": False, "note": str(e)}


@app.get("/api/open-playlists-folder")
def open_playlists_folder():
    cfg = _cfg()
    path = cfg.paths.playlists
    if not path or not path.exists():
        return {"ok": False, "error": "playlists directory does not exist"}
    try:
        r = _subproc.run(["wslpath", "-w", str(path)], capture_output=True, text=True, timeout=5)
        win = r.stdout.strip() if r.returncode == 0 else str(path)
        _subproc.Popen(
            ["powershell.exe", "-Command", f"Start-Process -FilePath 'explorer.exe' -ArgumentList '{win}'"],
            stdout=_subproc.DEVNULL, stderr=_subproc.DEVNULL, stdin=_subproc.DEVNULL,
        )
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


class _ExportM3u8Payload(BaseModel):
    name: str
    track_ids: list

@app.post("/api/export-m3u8")
def export_m3u8(payload: _ExportM3u8Payload):
    cfg = _cfg()
    _require_configured(cfg)
    playlist_dir = cfg.paths.playlists / "exports" if cfg.paths.playlists else None
    if not playlist_dir:
        return {"ok": False, "error": "playlists path not configured"}
    playlist_dir.mkdir(parents=True, exist_ok=True)
    music_db = cfg.paths.music_db
    if not music_db or not music_db.exists():
        return {"ok": False, "error": _no_library_msg(music_db)}
    conn = sqlite3.connect(str(music_db))
    conn.row_factory = sqlite3.Row
    try:
        rows = {r["path"]: r for r in conn.execute("SELECT path, artist, title FROM tracks").fetchall()}
    finally:
        conn.close()
    lines = ["#EXTM3U"]
    for tid in payload.track_ids:
        row = rows.get(tid)
        if row:
            label = f"{row['artist'] or ''} - {row['title'] or ''}".strip(" -")
        else:
            label = str(tid)
        lines.append(f"#EXTINF:-1,{label}")
        lines.append(to_win(tid))
    safe = payload.name.replace("/", "-").replace("\\", "-").replace(":", "-").strip()
    dst = playlist_dir / f"{safe}.m3u8"
    tmp = dst.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(dst)
    return {"ok": True, "path": to_win(str(dst))}


class _LedgerUpdatePayload(BaseModel):
    path: str
    tags: list  # flat list of tag names to store as spot[]

@app.post("/api/ledger/update-spot")
def update_ledger_spot(payload: _LedgerUpdatePayload):
    import datetime as _dt
    cfg = _cfg()
    _require_configured(cfg)
    ledger_path = cfg.paths.ledger
    if not ledger_path:
        return {"ok": False, "error": "ledger path not configured"}
    # Read the file itself (not the cached dict, which other requests share) and write it
    # back atomically: a crash mid-write used to be able to truncate the whole ledger.
    try:
        led = json.loads(ledger_path.read_text(encoding="utf-8")) if ledger_path.exists() else {}
    except (OSError, ValueError) as e:
        raise HTTPException(500, f"The sync ledger couldn't be read ({e}); nothing was changed.")
    key = to_key(payload.path)
    if key not in led:
        led[key] = {"path": payload.path}
    led[key]["spot"] = sorted(payload.tags)
    led[key]["last_sync"] = _dt.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    atomic_write_json(ledger_path, led)
    _ledger_cache["mtime"] = None  # invalidate cache
    return {"ok": True}


@app.get("/api/exports")
def list_exports():
    cfg = _cfg()
    exports_dir = (cfg.paths.playlists / "exports") if cfg.paths.playlists else None
    if not exports_dir or not exports_dir.exists():
        return {"files": []}
    files = sorted(exports_dir.glob("*.m3u8"), key=lambda p: p.stat().st_mtime, reverse=True)
    return {"files": [{"name": p.stem, "filename": p.name, "mtime": p.stat().st_mtime} for p in files]}

@app.get("/api/exports/{filename}")
def get_export(filename: str):
    cfg = _cfg()
    exports_dir = (cfg.paths.playlists / "exports") if cfg.paths.playlists else None
    if not exports_dir:
        raise HTTPException(404, "exports dir not configured")
    p = (exports_dir / filename).resolve()
    if exports_dir.resolve() not in p.parents or p.suffix != ".m3u8" or not p.exists():
        raise HTTPException(404, "file not found")
    return PlainTextResponse(p.read_text(encoding="utf-8"))


@app.get("/api/cluster-methods")
def get_cluster_methods():
    cfg = _cfg()
    if not cfg.paths.playlists:
        return {"methods": {}}
    p = cfg.paths.playlists.parent / "db" / "cluster_methods.json"
    if not p.exists():
        return {"methods": {}}
    clusters_json = cfg.paths.playlists / "clusters.json"
    mtime = (p.stat().st_mtime, _tags_mtime(cfg),
             clusters_json.stat().st_mtime if clusters_json.exists() else None)
    if _methods_cache["mtime"] == mtime:
        return _methods_cache["data"]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {"methods": {}}
    # Name every variant's clusters ("House · Disco · 124 BPM") so the map legend and
    # cluster filters say what's in them instead of "K-Means 3".
    try:
        by_path, _ = _load_clusters_json(cfg)
        paths = data.get("paths", [])
        genres, vibes, bpms = _naming_inputs(cfg, paths, by_path)
        for m in data.get("methods", {}).values():
            for v in m.get("variants", []):
                a = v.get("assignments") or []
                if len(a) != len(paths):
                    continue
                named = name_clusters(a, genres, bpms, vibes, fallback_prefix=m.get("label", "Cluster"))
                v["names"] = {str(cid): d["name"] for cid, d in named.items()}
    except Exception as e:                       # names are a nicety; never break the map
        print(f"[cluster-methods] naming failed: {e}", flush=True)
    _methods_cache.update({"mtime": mtime, "data": data})
    return data


@app.get("/api/pipeline/runs")
def get_pipeline_runs(limit: int = 30):
    """Return recent pipeline run records from runs.jsonl."""
    cfg = _cfg()
    if not cfg.paths.db:
        return {"runs": []}
    p = cfg.paths.db / "runs.jsonl"
    if not p.exists():
        return {"runs": []}
    runs = []
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                runs.append(json.loads(line))
    except Exception:
        return {"runs": []}
    return {"runs": runs[-limit:]}


@app.get("/api/pipeline/logs/{log_file:path}")
def get_pipeline_log(log_file: str):
    cfg = _cfg()
    p = cfg.paths.logs / log_file
    if not p.exists() or not p.is_file():
        raise HTTPException(404, "log not found")
    return {"content": p.read_text(encoding="utf-8")}


class _CombinePayload(BaseModel):
    log_files: List[str] = []


@app.post("/api/pipeline/combine-logs")
def combine_pipeline_logs(payload: _CombinePayload):
    """Merge per-stage log files into a single full-pipeline log after a complete run."""
    cfg = _cfg()
    log_dir = cfg.paths.logs
    parts = []
    for lf in payload.log_files:
        p = log_dir / lf
        if not p.exists():
            continue
        # e.g. "20260618T123456_download.log" → "DOWNLOAD"
        label = lf.split("_", 1)[-1].replace(".log", "").upper() if "_" in lf else lf.upper()
        parts.append(f"=== {label} ===\n" + p.read_text(encoding="utf-8", errors="replace").rstrip())
    if not parts:
        raise HTTPException(400, "no valid log files found")
    combined = "\n\n".join(parts)
    safe_ts = datetime.now().strftime("%Y%m%dT%H%M%S")
    out_file = f"{safe_ts}_full_pipeline.log"
    (log_dir / out_file).write_text(combined, encoding="utf-8")
    _append_run_record("Full Pipeline", 0, out_file)
    return {"log_file": out_file}


@app.get("/api/library/stats")
def get_library_stats():
    """Aggregate counts from the music DB."""
    cfg = _cfg()
    _require_configured(cfg)
    music_db = cfg.paths.music_db
    if not music_db or not music_db.exists():
        return {}
    con = sqlite3.connect(str(music_db))
    try:
        total = con.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
        recent = con.execute(
            "SELECT COUNT(*) FROM tracks WHERE date_added >= datetime('now','-7 days')"
        ).fetchone()[0]
        ext_rows = con.execute(
            "SELECT extension, COUNT(*) FROM tracks GROUP BY extension ORDER BY COUNT(*) DESC"
        ).fetchall()
        rated = con.execute(
            "SELECT COUNT(*) FROM tracks WHERE rating > 0"
        ).fetchone()[0]
    finally:
        con.close()
    _, clusters = _load_clusters_json(cfg)
    return {
        "total": total,
        "recent_7d": recent,
        "rated": rated,
        "by_extension": {r[0]: r[1] for r in ext_rows if r[0]},
        "cluster_count": sum(1 for c in clusters if c.get("id") != -1),
    }


# Mounted LAST so it never shadows /api/* routes above. If web/ is missing
# (e.g. a copy of the project that didn't include it), don't let that take
# the whole server down -- /api/* should still work for debugging.
class _UIFiles(StaticFiles):
    """The web UI, with `Cache-Control: no-cache`: the browser re-checks the page on every
    load (a cheap 304 via the ETag when nothing changed). Without it browsers cache
    index.html heuristically, for days, and kept showing the old UI after an update."""
    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


if WEB_DIR.exists() and any(WEB_DIR.iterdir()):
    app.mount("/", _UIFiles(directory=str(WEB_DIR), html=True), name="web")
else:
    @app.get("/")
    def _missing_web():
        return PlainTextResponse(
            f"No frontend found at {WEB_DIR}.\n"
            "Copy index.html into a 'web' folder right next to app.py, then restart.",
            status_code=500,
        )
