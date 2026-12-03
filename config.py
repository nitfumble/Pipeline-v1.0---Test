#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
config.py — single source of truth for all pipeline settings (v1.0)
===================================================================
The SCHEMA (defaults, structure) lives here in Python; `config.json` is the
generated, hand-editable instance every stage loads. Secrets (Spotify/slskd
credentials) live separately in `secrets.json` so `config.json` can be shared.

Files (in CONFIG_DIR — the repo dir by default, or $DJ_CONFIG_DIR):
  config.json            ← your live, editable settings           (gitignored)
  secrets.json           ← your credentials                       (gitignored)
  config.template.json   ← committed sample (defaults, no secrets)
  secrets.template.json  ← committed sample (placeholder creds)

Usage:
  python3 config.py --init       # first-run wizard (prompts essentials)
  python3 config.py --show       # print the resolved config
  python3 config.py --validate   # check config.json against the schema
  python3 config.py --reset      # back up current, regenerate factory defaults
  python3 config.py --edit       # open config.json in $EDITOR
  python3 config.py --template    # (re)write the committed template files

From other stages:
  from config import load
  cfg = load()                   # validated Config object (raises if not set up)
  cfg.paths.audio                # derived Path
  cfg.catalog_tags("Flag")       # tag catalog entries (tags.catalog is the source of truth)
  cfg.tag_playlists()            # list of "<tag> [RB]" Spotify playlist names
"""
import copy, os, re, sys, json, shutil, argparse
from pathlib import Path
from datetime import datetime
from typing import NamedTuple

from dj_paths import to_path, to_win, atomic_write_json, windows_music_dir

CONFIG_VERSION = 2

# Where the code lives. The installer also puts the ML models and slskd in
# folders next to it (models/, slskd/) -- see resolve_model_dir().
APP_DIR       = Path(__file__).resolve().parent
CONFIG_DIR    = Path(os.environ.get("DJ_CONFIG_DIR", APP_DIR))
CONFIG_PATH   = CONFIG_DIR / "config.json"
SECRETS_PATH  = CONFIG_DIR / "secrets.json"
CONFIG_TMPL   = CONFIG_DIR / "config.template.json"
SECRETS_TMPL  = CONFIG_DIR / "secrets.template.json"
DEFAULT_CATALOG_PATH = APP_DIR / "assets" / "tag_catalog_default.json"

# ══════════════════════════════════════════════════════════════════════════════
# TAG CATALOG — the tags STACKS knows, grouped the way Rekordbox groups them
# ══════════════════════════════════════════════════════════════════════════════
# Rekordbox has 4 My Tag groups of at most 50 tags each. STACKS uses one group per
# kind of tag; "Extras" holds three sections told apart by name prefix (that is how
# the user's own Rekordbox is laid out). Every tag has a stable `id`, so a rename is a
# rename (same RB row, same Spotify list) rather than delete + create.
#   kind  auto   = filled in by STACKS' classifiers (owner "stacks")
#         manual = set by the user, optionally mirrored to a Spotify list (owner "user")
#   role  marks the flags STACKS acts on (bin a file, re-download it, recently added).

TAG_GROUPS = (                         # (id, default Rekordbox group name), in RB order
    ("genre",        "Genre"),
    ("set_position", "Set Position"),
    ("vibe",         "Vibe"),
    ("extras",       "Extras"),
)
GROUP_IDS = tuple(g for g, _ in TAG_GROUPS)
SECTIONS = ("Genre", "Set Position", "Vibe", "Floor", "Flag", "Comp")
SECTION_GROUP = {"Genre": "genre", "Set Position": "set_position", "Vibe": "vibe",
                 "Floor": "extras", "Flag": "extras", "Comp": "extras"}
SECTION_PREFIX = {"Genre": "", "Set Position": "", "Vibe": "",
                  "Floor": "Floor - ", "Flag": "Flag - ", "Comp": "Comp - "}
AUTO_SECTIONS = frozenset({"Genre", "Vibe", "Comp"})
TAG_ROLES = ("recently_added", "remove", "redownload")
MAX_TAGS_PER_GROUP = 50                # Rekordbox's own limit per My Tag group
MAX_TAG_GROUPS = 4
SP_NAME_MAX = 100                      # Spotify's playlist-name limit
ENERGY_KEYS = ("Chill", "Groovy", "Driving", "Peak")   # Vibe labels that are energy, not mood

# The user's Rekordbox taxonomy (names AND order as in their master.db) -- the default
# catalog. assets/tag_catalog_default.json is generated from this and is what ships;
# tests/test_config_catalog.py keeps the two identical.
_DEFAULT_TAXONOMY = (
    ("Genre", (
        "Techno", "House", "Trance", "Tech House", "Hard Techno", "Electro", "Breakbeat",
        "Hardcore", "Hard Trance", "Acid", "Hard House", "Jungle", "Deep House",
        "Drum N Bass", "Progressive House", "Euro House", "UK Garage", "Tribal",
        "Progressive Trance", "Breaks", "Dubstep", "Bassline", "Electro House", "Minimal",
        "Tech Trance", "Downtempo", "Disco", "Speed Garage", "Garage House", "Synth-Pop",
        "Deep Techno", "Donk", "Experimental", "Acid House", "Psy-Trance", "Dance-Pop",
        "Ambient", "Eurodance", "Hardstyle", "Happy Hardcore", "Schranz", "Tribal House",
        "Nu-Disco", "Grime", "Rock", "Funk / Soul", "Pop", "Hip Hop", "Reggae", "Others")),
    ("Set Position", (
        "Opener", "Warm Up", "Build Up", "Plateau", "Riser", "Peak Time", "Bridge / Break",
        "Build Down", "Closer", "After Hours")),
    ("Vibe", (
        "Chill", "Groovy", "Driving", "Peak", "Dark", "Euphoric", "Aggressive", "Hypnotic",
        "Uplifting", "Melancholic", "Deep", "Dramatic")),
    ("Floor", ("Main Floor", "Second Floor", "Midnight Set", "Lounge", "Morning Set")),
    ("Flag", ("Recently Added", "Needs Review", "Favorite", "Sharing", "Sampler", "Remove",
              "Redownload")),
    ("Comp", (
        "Acid Line", "Arpeggio", "Beat", "Brass", "Instrumental", "Organic", "Percussion Heavy",
        "Piano / Keys", "Strings", "Sub Bass Heavy", "Synth Lead", "Vocal", "Wobble Bass")),
)
_DEFAULT_SP_LIST = {"Set Position": None, "Floor": None, "Flag": {"Favorite", "Sharing"}}  # None = all
_DEFAULT_ROLES = {"Recently Added": "recently_added", "Remove": "remove", "Redownload": "redownload"}


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (s or "").lower()).strip("_") or "tag"


def section_prefix(section: str) -> str:
    return SECTION_PREFIX.get(section, "")


def display_name(tag: dict) -> str:
    """Tag name without its section prefix ('Flag - Favorite' -> 'Favorite') -- the name
    of its smart playlist in Rekordbox."""
    name = tag.get("name") or ""
    pre = section_prefix(tag.get("section", ""))
    return name[len(pre):] if pre and name.startswith(pre) else name


def new_tag_id(catalog: dict, section: str, name: str) -> str:
    """A stable id for a new tag: '<section>.<name>' as a slug, made unique. Assigned once;
    a later rename keeps it."""
    taken = {t.get("id") for t in (catalog or {}).get("tags", [])}
    pre = section_prefix(section)
    bare = name[len(pre):] if pre and name.startswith(pre) else name
    base = f"{_slug(section)}.{_slug(bare)}"
    tid, n = base, 2
    while tid in taken:
        tid, n = f"{base}_{n}", n + 1
    return tid


def make_tag(section: str, name: str, *, tag_id=None, catalog=None, in_rb=True, sp_list=False,
             role=None, auto_key=None, add_prefix=True) -> dict:
    """A catalog tag with the section's defaults. `name` is the full RB name; a bare name
    gets the section prefix ('Favorite' in Flag -> 'Flag - Favorite') unless add_prefix=False."""
    pre = section_prefix(section) if add_prefix else ""
    full = name if (not pre or name.startswith(pre)) else pre + name
    auto = section in AUTO_SECTIONS
    return {
        "id": tag_id or new_tag_id(catalog or {"tags": []}, section, full),
        "group": SECTION_GROUP.get(section, "extras"),
        "section": section,
        "name": full,
        "in_rb": bool(in_rb),
        "sp_list": bool(sp_list),
        "owner": "stacks" if auto else "user",
        "kind": "auto" if auto else "manual",
        "role": role,
        "auto_key": auto_key,
    }


def _builtin_default_catalog() -> dict:
    groups = [{"id": gid, "rb_name": rb, "in_rb": True} for gid, rb in TAG_GROUPS]
    tags = []
    for section, names in _DEFAULT_TAXONOMY:
        sp = _DEFAULT_SP_LIST.get(section, set())
        for n in names:
            full = section_prefix(section) + n
            # auto_key = the label the classifier emits today (pipeline_03 GENRE_TAGS /
            # VIBE_TAGS / COMP_TAGS): bare names for genre and vibe, full names for Comp.
            key = (full if section == "Comp" else n) if section in AUTO_SECTIONS else None
            tags.append(make_tag(section, full, tag_id=f"{_slug(section)}.{_slug(n)}",
                                 sp_list=(sp is None or n in sp),
                                 role=_DEFAULT_ROLES.get(n) if section == "Flag" else None,
                                 auto_key=key))
    return {"groups": groups, "tags": tags}


def _load_default_catalog() -> dict:
    """The shipped default catalog (assets/tag_catalog_default.json); the built-in copy
    if the file is missing or damaged, so a broken install still starts."""
    try:
        with open(DEFAULT_CATALOG_PATH, encoding="utf-8") as f:
            cat = json.load(f)
        if isinstance(cat, dict) and isinstance(cat.get("tags"), list) and cat["tags"]:
            return cat
    except (OSError, ValueError):
        pass
    return _builtin_default_catalog()


_DEFAULT_CATALOG = _load_default_catalog()


def default_tag_catalog() -> dict:
    """A fresh copy of the default catalog (the 'Start from STACKS list' choice)."""
    return copy.deepcopy(_DEFAULT_CATALOG)


def normalize_catalog(catalog) -> dict:
    """Copy of `catalog` with every missing field filled from its section's defaults and
    all four groups present. Unknown extra keys are kept (newer STACKS versions)."""
    cat = copy.deepcopy(catalog) if isinstance(catalog, dict) else {}
    groups = [g for g in (cat.get("groups") or []) if isinstance(g, dict)]
    have = {g.get("id") for g in groups}
    for gid, rb in TAG_GROUPS:
        if gid not in have:
            groups.append({"id": gid, "rb_name": rb, "in_rb": True})
    for g in groups:
        g.setdefault("rb_name", dict(TAG_GROUPS).get(g.get("id"), ""))
        g["in_rb"] = bool(g.get("in_rb", True))
    order = {gid: i for i, gid in enumerate(GROUP_IDS)}
    groups.sort(key=lambda g: order.get(g.get("id"), len(order)))
    tags = []
    for t in (cat.get("tags") or []):
        if not isinstance(t, dict):
            continue
        sec = t.get("section", "")
        auto = sec in AUTO_SECTIONS
        t.setdefault("group", SECTION_GROUP.get(sec, ""))
        t.setdefault("name", "")
        t["in_rb"] = bool(t.get("in_rb", True))
        t["sp_list"] = bool(t.get("sp_list", False))
        t.setdefault("owner", "stacks" if auto else "user")
        t.setdefault("kind", "auto" if auto else "manual")
        t.setdefault("role", None)
        t.setdefault("auto_key", None)
        tags.append(t)
    cat["groups"], cat["tags"] = groups, tags
    return cat


def tag_in_rb(catalog: dict, tag: dict) -> bool:
    """True when the tag really goes to Rekordbox: switched on AND its group is."""
    if not tag.get("in_rb"):
        return False
    g = next((g for g in catalog.get("groups", []) if g.get("id") == tag.get("group")), None)
    return bool(g is None or g.get("in_rb", True))


# ══════════════════════════════════════════════════════════════════════════════
# SCHEMA — factory defaults. Everything tunable lives here; stages reference it.
# ══════════════════════════════════════════════════════════════════════════════

DEFAULTS = {
    # ── meta ──────────────────────────────────────────────────────────────────
    "config_version": CONFIG_VERSION,
    "setup_complete": False,            # pipeline refuses to run until True

    # ── paths ─────────────────────────────────────────────────────────────────
    # Only `library_root` is essential; the rest derive from it unless overridden.
    "paths": {
        "library_root": "",             # PROMPTED — defaults to the Windows Music folder (C:\Users\<name>\Music)
        "audio":     "{root}/audio",
        "db":        "{root}/db",
        "bin":       "{root}/bin",
        "soulseek":  "{root}/source/soulseek",
        "slskd":     "{root}/slskd",
        "playlists": "{root}/playlists",
        "logs":      "{root}/logs",
        "tmp":       "{root}/tmp",
        "backups":   "{root}/backups",
        "ledger":    "{root}/db/sync_ledger.json",
        "music_db":  "{root}/db/music.db",
    },

    # ── rekordbox ───────────────────────────────────────────────────────────────
    "rekordbox": {
        "enabled":   True,              # PROMPTED — off = download/embed/cluster only
        # PROMPTED — tip: C:/Users/<name>/AppData/Roaming/Pioneer/rekordbox/master.db
        "master_db": "",
        "playlist_suffix": " [RB]",     # marker appended to managed Spotify playlists
        "recently_added_days": 30,
        "overwrite": True,              # clear+reapply auto tags each run
        "commit_every": 500,
        # Opt-in: build a "STACKS Tag Playlists" folder of smart playlists (one per tag).
        "smart_playlists": False,
    },

    # ── sources registry ────────────────────────────────────────────────────────
    # name → {folder under library_root, upgradeable}. Only ytdlp is upgradeable
    # (low quality → slsk HQ). Purchased/HQ sources are final.
    "sources": {
        "ytdlp":    {"folder": "audio",          "upgradeable": True},
        "soulseek": {"folder": "source/soulseek", "upgradeable": False},
        "manual":   {"folder": "source/manual",  "upgradeable": False},
        "bandcamp": {"folder": "source/bandcamp", "upgradeable": False},
        "beatport": {"folder": "source/beatport", "upgradeable": False},
    },

    # ── spotify (settings only — creds in secrets.json) ──────────────────────────
    "spotify": {
        # Spotify no longer accepts "localhost" redirect URIs; a loopback IP literal is allowed.
        "redirect_uri": "http://127.0.0.1:8888/callback",
        "scopes": "playlist-read-private playlist-modify-private playlist-modify-public",
        "token_cache": "{db}/.spotify_cache",
        # Opt-in: mirror the tags marked "Spotify list" to "<tag> [RB]" playlists (created,
        # renamed, read and synced). Off = those lists are neither created nor read.
        "tag_lists_enabled": False,
        # Display only: the Spotify API can't make folders, so the user drags the lists
        # into a folder of this name themselves.
        "tag_folder": "Rekordbox Tags",
        # The [RB] tag playlists double as the download-source playlists.
        # This list is auto-materialized from the catalog's Spotify-list tags on save;
        # shown here for cross-file reference and user visibility.
        "tag_playlists": [],
    },

    # ── slskd (settings only — creds in secrets.json) ────────────────────────────
    "slskd": {
        "url": "http://127.0.0.1:5030",
        "download_dir": "",             # unused -- superseded by paths.soulseek (Settings → Soulseek download folder)
        "search_wait": 120,
        "dl_timeout": 600,
        "title_thresh": 85,
        "ext_thresh": 85,
        "queue_ttl_days": 7,
        "queue_retry_hours": 24,
        "max_attempts": 10,
        "max_queue": 10,
        "queue_pos_max": 100,           # if PlaceInQueue > this when Queued Remotely, don't wait
        "free_slot_only": True,
        "config_file": "",              # Phase D: templated path to slskd.yml
        "share_dirs": [],               # PROMPTED in Phase D
        "share_library": False,         # Settings: also share the library audio folder
    },

    # ── download / quality gates (pipe00) ────────────────────────────────────────
    "download": {
        "enabled": True,
        "accepted_formats": ["mp3", "wav", "flac"],   # active ingest extensions
        "min_bitrate_mp3": 320,
        "min_bitrate_m4a": 256,
        "min_duration_s": 60,
        # ext -> [warn_MB, reject_MB]: warn flags size_suspicious, reject bins.
        "size_limits_mb": {"mp3": [20, 50], "m4a": [20, 50], "aac": [20, 50],
                           "flac": [None, 150], "wav": [None, 250], "aiff": [None, 250]},
        "fingerprint_len": 0,        # 0 = whole file (windowed false-matches Original/Extended)
        "ytdlp_sleep": 5,            # seconds between yt-dlp downloads
        "cookie_file": "",          # optional yt-dlp cookies.txt path
        "dur_tol_abs_ms": 10000,
        "dur_tol_pct": 0.35,
        "fuzzy_dur_tol_ms": 15000,
        "fuzzy_match_thresh": 92,
        "title_only_floor": 55,
        "manual_dur_tol": 8,
    },

    # ── embed (pipe01) ────────────────────────────────────────────────────────────
    "embed": {
        "model_dir": "{root}/models",
        "workers": 0,                   # 0 = auto (cpu_count - 1)
        "emb_dim": 1280,
        "maest_n": 44,                  # genre-score vector length
    },

    # ── cluster (pipe02) ──────────────────────────────────────────────────────────
    "cluster": {
        # feature weights (≈ sum 1.0)
        "w_embed": 0.60, "w_genre": 0.30, "w_bpm": 0.10,
        # UMAP — clustering space
        "umap_n_neighbors": 15, "umap_min_dist": 0.0, "umap_n_components": 20,
        "umap_metric": "cosine", "umap_random_state": 42,
        # HDBSCAN parameter sweep
        "sweep_cluster_selection": ["leaf"],
        "sweep_min_cluster_size": [10, 15, 20, 30, 40, 50, 75, 100],
        "sweep_min_samples": [2, 3, 4, 5, 10, 15],
        # manual params (used with --manual-params / --skip-sweep)
        "manual_min_cluster_size": 75, "manual_min_samples": 20,
        "manual_cluster_selection": "leaf",
        # quality-score weights (sum 1.0)
        "score_w": {"noise": 0.30, "target_range": 0.25, "genre_purity": 0.25,
                    "bpm_cohesion": 0.10, "silhouette": 0.10},
        # playlist sizing, genre gate, round-2 re-cluster trigger
        "target_min": 50, "target_max": 200,
        "genre_threshold": 0.15,
        "round2_noise_threshold": 50,    # re-cluster noise if >= this many
        "playlist_name_pattern": "Cluster {id} - {genre}",
    },

    # ── tags ────────────────────────────────────────────────────────────────────
    # `catalog` is the source of truth: {"groups": [...4 RB groups...], "tags": [...]}
    # (see TAG CATALOG above). The old views tags.manual_groups / auto_groups /
    # auto_tags are rebuilt from it in memory for older callers and never saved.
    "tags": {
        "use_defaults": True,           # PROMPTED — N = define your own manual tags
        "catalog": _DEFAULT_CATALOG,
    },

    # ── backup / logging ──────────────────────────────────────────────────────────
    # retention = how many automatic backups to keep (also Rekordbox snapshots; pinned
    # snapshots are never pruned).
    "backup":  {"retention": 20},
    "logging": {"level": "INFO"},

    # Asks GitHub (once every few hours, in the web UI only) whether a newer STACKS
    # release exists. Sends nothing but the IP address and "STACKS/<version>".
    "updates": {"check_enabled": True},

    # Path to the Python interpreter for pipeline subprocesses (pipe00–03).
    # The web server runs in a lightweight venv (fastapi only); pipeline scripts
    # need essentia, requests, spotipy, etc. Leave empty to auto-detect:
    # tries ~/music_env, then ~/.local/share/stacks-venvs/pipeline.
    "pipeline_python": "",
}

# Credentials — never written to config.json.
SECRETS_DEFAULTS = {
    "spotify": {"client_id": "", "client_secret": ""},
    "slskd":   {"username": "", "password": ""},
}

# Which leaf keys the --init wizard prompts for (everything else = edit the file).
WIZARD_STEPS = [
    "paths.library_root", "rekordbox.enabled", "rekordbox.master_db",
    "tags.use_defaults",
    "secrets.spotify.client_id", "secrets.spotify.client_secret",
    "secrets.slskd.username", "secrets.slskd.password",
]


# ══════════════════════════════════════════════════════════════════════════════
# Helpers: deep merge, dotted get/set
# ══════════════════════════════════════════════════════════════════════════════

# Dict subtrees the user fully OWNS — replaced wholesale, not merged (so custom
# manual tags / source registries don't get factory entries re-added under them).
REPLACE_PATHS = {"tags.manual_groups", "tags.catalog", "sources"}

# Views rebuilt from tags.catalog on every load (_materialize) for older callers; they
# are not written to config.json, so nobody edits a copy that would be ignored.
DERIVED_TAG_KEYS = ("manual_groups", "auto_groups", "auto_tags")

def _deep_merge(base: dict, over: dict, _path: str = "") -> dict:
    """Recursively overlay `over` onto a copy of `base` (fills missing defaults).
    Subtrees listed in REPLACE_PATHS are taken verbatim from `over` when present."""
    out = copy.deepcopy(base)       # a shallow copy would share nested dicts with DEFAULTS, and editing
                                    # the merged result (e.g. the setup form) would then rewrite DEFAULTS itself
    for k, v in (over or {}).items():
        path = f"{_path}.{k}" if _path else k
        if path in REPLACE_PATHS:
            out[k] = v
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v, path)
        else:
            out[k] = v
    return out

def _dget(d: dict, dotted: str, default=None):
    cur = d
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur

def _dset(d: dict, dotted: str, value):
    parts = dotted.split("."); cur = d
    for p in parts[:-1]:
        cur = cur.setdefault(p, {})
    cur[parts[-1]] = value


# ══════════════════════════════════════════════════════════════════════════════
# Config object — typed-ish accessors over the resolved dict
# ══════════════════════════════════════════════════════════════════════════════

MODEL_PROBE = "discogs-effnet-bs64-1.pb"     # present in every complete model set


def resolve_model_dir(configured=None) -> Path:
    """Folder the Essentia models are read from: the configured one if it really
    holds them, else the models/ folder shipped next to the code (the installer
    downloads them there). Checking for a model file -- not just that the folder
    exists -- matters: ensure_dirs() may have created an empty configured folder."""
    cfg_dir = to_path(configured) if configured else None
    bundled = APP_DIR / "models"
    for cand in (cfg_dir, bundled):
        if cand is not None and (cand / MODEL_PROBE).exists():
            return cand
    return cfg_dir if (cfg_dir is not None and cfg_dir.exists()) else bundled


class _Paths:
    def __init__(self, raw: dict):
        root = raw["library_root"]
        self._resolved = {}
        for k, v in raw.items():
            if k == "library_root":
                self._resolved[k] = to_path(root) if root else None
            elif isinstance(v, str) and "{root}" in v:
                self._resolved[k] = to_path(v.replace("{root}", root)) if root else None
            elif isinstance(v, str) and v.strip():
                # An absolute folder chosen in Settings (e.g. the Soulseek download folder
                # "D:\Soulseek"): a Path like the rest, not a bare string.
                self._resolved[k] = to_path(v)
            else:
                self._resolved[k] = v
    def __getattr__(self, name):
        try:
            return self._resolved[name]
        except KeyError:
            raise AttributeError(name)

class Config:
    def __init__(self, data: dict, secrets: dict):
        # `data` stays exactly as given: callers edit it and save it, and saving
        # tokens already expanded ("{root}/models" -> "/mnt/e/Music/models") would pin
        # them to whatever library folder was set at that moment. All lookups go through
        # the expanded working copy `_d`.
        self._raw = data
        self._d = d = json.loads(json.dumps(data))
        self._s = secrets
        root = d["paths"]["library_root"]
        # token expansion → POSIX (these are filesystem paths used on WSL)
        db_posix = str(to_path(d["paths"]["db"].replace("{root}", root))) if root else ""
        tc = d["spotify"].get("token_cache", "")
        if "{db}" in tc and root:
            d["spotify"]["token_cache"] = str(to_path(tc.replace("{db}", db_posix)))
        for sec in ("embed",):
            for kk, vv in d[sec].items():
                if isinstance(vv, str) and "{root}" in vv and root:
                    d[sec][kk] = str(to_path(vv.replace("{root}", root)))
        self.paths = _Paths(d["paths"])

    def __getattr__(self, name):
        if name in self._d:
            v = self._d[name]
            return _Section(v) if isinstance(v, dict) else v
        raise AttributeError(name)

    # convenience -------------------------------------------------------------
    @property
    def raw(self) -> dict:
        """The settings as stored in config.json (tokens like {root} unexpanded) -- edit and save this."""
        return self._raw
    @property
    def resolved(self) -> dict:
        """The same settings with {root}/{db} tokens expanded (what the stages actually use)."""
        return self._d
    @property
    def secrets(self) -> dict: return self._s

    def rb_master_posix(self):
        m = self._d["rekordbox"]["master_db"]
        return to_path(m) if m else None

    def ensure_dirs(self):
        """Create the full library directory structure. Authoritative — called by
        --init. (Each pipeline stage also mkdir's its own subset defensively.)
        Creates the DATA dirs under library_root + model dir + source drop folders.
        NOTE: 'scripts' is the cloned repo (this file's dir) and 'models' ship with
        it via git — neither is created under library_root here."""
        made = []
        for k in ("audio", "db", "bin", "soulseek", "slskd", "playlists", "logs", "tmp", "backups"):
            if k == "slskd" and (APP_DIR / "slskd" / "slskd.exe").exists():
                continue            # installed copy lives next to the code; don't leave an empty twin here
            d = getattr(self.paths, k)
            d.mkdir(parents=True, exist_ok=True); made.append(d)
        if not (APP_DIR / "models" / MODEL_PROBE).exists():
            # No bundled models: make the configured folder so the user has somewhere to put them.
            md = to_path(self._d["embed"]["model_dir"])
            md.mkdir(parents=True, exist_ok=True); made.append(md)
        for d, _upg in self.source_dirs().values():
            d.mkdir(parents=True, exist_ok=True); made.append(d)
        return made

    def source_dirs(self) -> dict:
        """Source name -> (absolute folder, upgradeable). Each source's folder is relative
        to library_root, except soulseek: that one is paths.soulseek, the folder slskd
        downloads into (changeable in Settings) -- one setting, so the pipeline, the
        sweep and slskd.yml can't disagree about where Soulseek files are."""
        root = self.paths.library_root
        out = {name: (root / s["folder"], s["upgradeable"]) for name, s in self._d["sources"].items()}
        if "soulseek" in out and self.paths.soulseek:
            out["soulseek"] = (self.paths.soulseek, out["soulseek"][1])
        return out

    # tag catalog ---------------------------------------------------------------
    def tag_catalog(self) -> dict:
        """The tag catalog ({"groups", "tags"}), normalised. A copy: edit cfg.raw to change it."""
        return copy.deepcopy(self._catalog())

    def _catalog(self) -> dict:
        tags = self._d.setdefault("tags", {})
        if not isinstance(tags.get("catalog"), dict):     # built from an un-materialized dict
            tags["catalog"] = normalize_catalog(default_tag_catalog())
        return tags["catalog"]

    def catalog_tags(self, section=None, in_rb=None) -> list:
        """Catalog tags in catalog order (copies). `section` filters by section name
        ('Flag', 'Genre', ...); `in_rb` True/False filters on whether the tag really goes
        to Rekordbox (tag switched on AND its group switched on)."""
        cat = self._catalog()
        out = []
        for t in cat["tags"]:
            if section is not None and t.get("section") != section:
                continue
            if in_rb is not None and tag_in_rb(cat, t) != bool(in_rb):
                continue
            out.append(copy.deepcopy(t))
        return out

    def tag_by_id(self, tag_id):
        return next((copy.deepcopy(t) for t in self._catalog()["tags"] if t.get("id") == tag_id), None)

    def role_tag(self, role):
        """The tag that plays `role` ('recently_added' | 'remove' | 'redownload'), or None."""
        return next((copy.deepcopy(t) for t in self._catalog()["tags"] if t.get("role") == role), None)

    def sp_name(self, tag) -> str:
        """Spotify list name of a tag (dict or RB name): '/' made safe + the suffix,
        e.g. 'Flag - Favorite' -> 'Flag - Favorite [RB]'."""
        name = tag.get("name", "") if isinstance(tag, dict) else str(tag)
        return f"{_sp_safe(name)}{self._d['rekordbox']['playlist_suffix']}"

    def tag_playlists(self) -> list:
        """[RB] Spotify playlist names of the tags marked "Spotify list" (download + sync).
        Playlist name = the full RB tag name + suffix (e.g. 'Floor - Main Floor [RB]').
        Listed whether or not spotify.tag_lists_enabled is on -- callers check that."""
        return list(self.playlist_tag_map().keys())

    def playlist_tag_map(self) -> dict:
        """Spotify playlist name -> RB tag name, for every tag with sp_list. The
        playlist name is just the RB tag name with the suffix appended."""
        return {self.sp_name(t): t["name"] for t in self._catalog()["tags"] if t.get("sp_list")}

    def tag_playlist_map(self) -> dict:
        """RB tag name -> Spotify playlist name (inverse of playlist_tag_map)."""
        return {v: k for k, v in self.playlist_tag_map().items()}

    def all_rb_tag_names(self) -> list:
        """Every tag name that goes to Rekordbox (auto + manual, full names), catalog order."""
        cat = self._catalog()
        return [t["name"] for t in cat["tags"] if tag_in_rb(cat, t)]

class _Section:
    def __init__(self, d): self._d = d
    def __getattr__(self, name):
        if name in self._d:
            v = self._d[name]
            return _Section(v) if isinstance(v, dict) else v
        raise AttributeError(name)
    def __getitem__(self, k): return self._d[k]
    def get(self, k, default=None): return self._d.get(k, default)
    def __iter__(self): return iter(self._d)
    def items(self): return self._d.items()


# ══════════════════════════════════════════════════════════════════════════════
# Validation
# ══════════════════════════════════════════════════════════════════════════════

def parse_version(s: str):
    """'v1.2.3' / '1.2' -> (1, 2, 3) / (1, 2, 0); None for anything else (e.g. the
    'v1.0-assets' release that only carries downloads, or '0.0.0-dev')."""
    m = re.fullmatch(r"v?(\d+)\.(\d+)(?:\.(\d+))?", (s or "").strip())
    return tuple(int(x or 0) for x in m.groups()) if m else None


class Problem(NamedTuple):
    code: str       # stable id -- callers match on this, never on the wording
    field: str      # setup-form field it belongs to ("" = not tied to one)
    message: str    # plain-language text for the person using STACKS


# Problems that stop the setup form from marking setup complete. Rekordbox
# itself is optional; once it is switched on its database file is not.
BLOCKING_CODES = frozenset({
    "library_root_empty", "library_root_invalid", "library_root_location", "library_root_drive",
    "rb_master_empty",
    "spotify_client_id_empty", "spotify_client_secret_empty",
    "slskd_username_empty", "slskd_password_empty",
    "soulseek_dir_invalid", "soulseek_dir_location", "soulseek_dir_drive", "soulseek_dir_in_audio",
})

_PROTECTED_WIN_DIRS = ("c:\\program files", "c:\\program files (x86)", "c:\\windows", "c:\\programdata")


def blocking_problems(problems) -> list:
    return [p for p in problems if p.code in BLOCKING_CODES]


def _library_root_problem(root: str, field: str = "library_root"):
    """Problem for a library folder that cannot work, else None. `field` also prefixes
    the problem codes, so the same checks serve the Soulseek download folder."""
    r = root.strip()
    example = windows_music_dir() or "C:\\Users\\<name>\\Music"
    if r.startswith(("\\\\", "//")):
        return Problem(f"{field}_invalid", field,
                       "Network paths like \\\\server\\share aren't supported. Map the share to a "
                       "drive letter in Windows first, or choose a folder on a local drive.")
    win = to_win(r)
    if not re.match(r"^[A-Za-z]:(\\|$)", win):
        return Problem(f"{field}_invalid", field,
                       f"\"{r}\" isn't a folder on a Windows drive. Use a full path that starts with a "
                       f"drive letter, for example {example}.")
    low = win.lower().rstrip("\\")
    for bad in _PROTECTED_WIN_DIRS:
        if low == bad or low.startswith(bad + "\\"):
            return Problem(f"{field}_location", field,
                           f"Windows protects {win}, so STACKS couldn't save your music there. "
                           f"Choose a folder in your user profile or on another drive, for example {example}.")
    drive = win[0].lower()
    if os.path.isdir("/mnt/c") and not os.path.ismount(f"/mnt/{drive}"):
        return Problem(f"{field}_drive", field,
                       f"Drive {drive.upper()}: isn't available to STACKS (it may be disconnected or not "
                       f"mounted in WSL). Choose a folder on another drive, or reconnect it and try again.")
    return None


def _within(child_win: str, parent_win: str) -> bool:
    c, p = child_win.lower().rstrip("\\"), parent_win.lower().rstrip("\\")
    return c == p or c.startswith(p + "\\")


def _soulseek_dir_problem(data: dict):
    """Problem for the Soulseek download folder (paths.soulseek), else None. Only checked
    when it was set to its own folder; the default "{root}/source/soulseek" follows the
    library folder."""
    v = str(_dget(data, "paths.soulseek") or "").strip()
    root = str(_dget(data, "paths.library_root") or "").strip()
    if not v or "{root}" in v:
        return None
    p = _library_root_problem(v, field="soulseek_dir")
    if p:
        return p
    audio = str(_dget(data, "paths.audio") or "")
    if root and audio:
        audio_win = to_win(audio.replace("{root}", root))
        if _within(to_win(v), audio_win) or _within(audio_win, to_win(v)):
            return Problem("soulseek_dir_in_audio", "soulseek_dir",
                           f"The Soulseek download folder can't be your library's audio folder ({audio_win}) "
                           f"or overlap with it: STACKS moves finished downloads from one into the other. "
                           f"Choose a separate folder.")
    return None


def validate_catalog(catalog, suffix: str = " [RB]") -> list:
    """Problems with a tag catalog ([] = fine). Codes (field "tags"): catalog_invalid,
    tag_group_invalid, tag_group_name_empty, tag_group_name_duplicate, tag_id_empty,
    tag_id_duplicate, tag_section_invalid, tag_name_empty, tag_name_duplicate,
    tag_group_full, tag_sp_name_too_long, tag_sp_name_duplicate, tag_sp_list_auto,
    tag_role_invalid, tag_role_duplicate."""
    P = lambda code, msg: Problem(code, "tags", msg)
    if not isinstance(catalog, dict) or not isinstance(catalog.get("tags"), list) \
            or not isinstance(catalog.get("groups", []), list):
        return [P("catalog_invalid", "The tag list in config.json is damaged. Open the tag editor and "
                                     "choose \"Start from STACKS list\" to set it up again.")]
    cat = normalize_catalog(catalog)
    probs = []
    names = dict(TAG_GROUPS)
    seen_groups, seen_gnames = set(), {}
    for g in cat["groups"]:
        gid, rb = g.get("id"), str(g.get("rb_name") or "").strip()
        if gid not in names or gid in seen_groups:
            probs.append(P("tag_group_invalid", f"The tag list has an unknown or repeated group \"{gid}\". "
                                                f"STACKS uses exactly these groups: "
                                                f"{', '.join(names.values())}."))
        seen_groups.add(gid)
        if not rb:
            probs.append(P("tag_group_name_empty", f"The {names.get(gid, gid)} group needs a Rekordbox name."))
        elif rb.casefold() in seen_gnames:
            probs.append(P("tag_group_name_duplicate", f"Two groups are called \"{rb}\" in Rekordbox. "
                                                       f"Give each group its own name."))
        else:
            seen_gnames[rb.casefold()] = gid
    group_name = {g.get("id"): g.get("rb_name") or g.get("id") for g in cat["groups"]}

    ids, tnames, spnames, roles, per_group = set(), {}, {}, {}, {}
    for t in cat["tags"]:
        name = str(t.get("name") or "").strip()
        sec = t.get("section")
        label = f"\"{name}\"" if name else f"A tag in {sec or 'an unknown section'}"
        tid = t.get("id")
        if not isinstance(tid, str) or not tid.strip():
            probs.append(P("tag_id_empty", f"{label} has no internal id. Remove it and add it again in "
                                           f"the tag editor."))
        elif tid in ids:
            probs.append(P("tag_id_duplicate", f"{label} shares its internal id \"{tid}\" with another tag. "
                                               f"Remove one of them and add it again in the tag editor."))
        else:
            ids.add(tid)
        if sec not in SECTION_GROUP or t.get("group") != SECTION_GROUP[sec]:
            probs.append(P("tag_section_invalid", f"{label} is in an unknown section (\"{sec}\"). Sections "
                                                  f"are: {', '.join(SECTIONS)}."))
        if not name:
            probs.append(P("tag_name_empty", f"{label} has no name. Give it a name or remove it."))
            continue
        if name.casefold() in tnames:
            probs.append(P("tag_name_duplicate", f"\"{name}\" is in your tag list more than once. Each tag "
                                                 f"needs its own name."))
        tnames[name.casefold()] = tid
        if tag_in_rb(cat, t):
            per_group[t.get("group")] = per_group.get(t.get("group"), 0) + 1
        if t.get("sp_list"):
            if t.get("kind") == "auto":
                probs.append(P("tag_sp_list_auto", f"\"{name}\" is filled in by STACKS automatically, so it "
                                                   f"can't have a Spotify list. Switch its Spotify list off."))
            sp = f"{_sp_safe(name)}{suffix}"
            if len(sp) > SP_NAME_MAX:
                probs.append(P("tag_sp_name_too_long", f"The Spotify list for \"{name}\" would be called "
                                                       f"\"{sp}\" ({len(sp)} characters); Spotify allows at "
                                                       f"most {SP_NAME_MAX}. Use a shorter tag name."))
            other = spnames.get(sp.casefold())
            if other is not None and other.casefold() != name.casefold():
                probs.append(P("tag_sp_name_duplicate", f"\"{other}\" and \"{name}\" would both get the "
                                                        f"Spotify list \"{sp}\". Rename one of them."))
            spnames.setdefault(sp.casefold(), name)
        role = t.get("role")
        if role is not None:
            if role not in TAG_ROLES:
                probs.append(P("tag_role_invalid", f"\"{name}\" has an unknown role \"{role}\"."))
            elif role in roles:
                probs.append(P("tag_role_duplicate", f"\"{roles[role]}\" and \"{name}\" both have the "
                                                     f"\"{role}\" role; only one tag can."))
            else:
                roles[role] = name
    for gid, n in per_group.items():
        if n > MAX_TAGS_PER_GROUP:
            probs.append(P("tag_group_full", f"{group_name.get(gid, gid)} has {n} tags switched on for "
                                             f"Rekordbox; Rekordbox allows at most {MAX_TAGS_PER_GROUP} per "
                                             f"group. Switch {n - MAX_TAGS_PER_GROUP} off or remove them."))
    return probs


def validate_detailed(data: dict, secrets: dict, *, require_setup=True, require_credentials=None) -> list:
    """List of Problem ([] = valid). `require_credentials` defaults to `require_setup`:
    the Spotify and Soulseek (slskd) logins are needed by every download/sync stage."""
    if require_credentials is None:
        require_credentials = require_setup
    probs = []
    v = data.get("config_version")
    if v != CONFIG_VERSION:
        if isinstance(v, int) and v > CONFIG_VERSION:
            msg = (f"config.json was saved by a newer version of STACKS (settings version {v}, this "
                   f"version understands {CONFIG_VERSION}). Install that newer version again, or use "
                   f"Factory reset in Settings to start over.")
        else:
            msg = (f"config.json comes from an older STACKS version (settings version {v}) and couldn't be "
                   f"upgraded automatically. Your old file is in the backups folder; use Factory reset in "
                   f"Settings and enter your settings again.")
        probs.append(Problem("config_version", "", msg))
    if require_setup and not data.get("setup_complete"):
        probs.append(Problem("setup_incomplete", "",
                             "Setup hasn't been completed yet. Open STACKS in your browser and finish the "
                             "setup form (or run: python3 config.py --init)."))
    root = _dget(data, "paths.library_root")
    if not root or not str(root).strip():
        probs.append(Problem("library_root_empty", "library_root",
                             "Choose the folder where STACKS should keep your music library "
                             "(downloads, database, playlists)."))
    else:
        p = _library_root_problem(str(root))
        if p:
            probs.append(p)
    sp = _soulseek_dir_problem(data)
    if sp:
        probs.append(sp)
    rb = data.get("rekordbox", {})
    if rb.get("enabled") and not rb.get("master_db"):
        probs.append(Problem("rb_master_empty", "rekordbox_master_db",
                             "Rekordbox is switched on but no database file was chosen. Pick your Rekordbox "
                             "master.db file, or switch Rekordbox off."))
    for name, s in data.get("sources", {}).items():
        if "folder" not in s or "upgradeable" not in s:
            probs.append(Problem("source_invalid", "",
                                 f"The \"{name}\" source in config.json is missing its folder or "
                                 f"upgradeable setting."))
    tags = data.get("tags") or {}
    if "catalog" in tags or data.get("config_version") == CONFIG_VERSION:
        probs += validate_catalog(tags.get("catalog"), (data.get("rekordbox") or {}).get("playlist_suffix", " [RB]"))
    if require_credentials:
        if not _dget(secrets, "spotify.client_id"):
            probs.append(Problem("spotify_client_id_empty", "spotify_client_id",
                                 "Enter your Spotify client ID (from developer.spotify.com/dashboard). "
                                 "STACKS needs it to read your playlists."))
        if not _dget(secrets, "spotify.client_secret"):
            probs.append(Problem("spotify_client_secret_empty", "spotify_client_secret",
                                 "Enter your Spotify client secret (shown next to the client ID in the "
                                 "Spotify dashboard)."))
        if not _dget(secrets, "slskd.username"):
            probs.append(Problem("slskd_username_empty", "slskd_username",
                                 "Choose a Soulseek username. STACKS uses it to download tracks; any name "
                                 "nobody else uses works, Soulseek creates the account on first login."))
        if not _dget(secrets, "slskd.password"):
            probs.append(Problem("slskd_password_empty", "slskd_password",
                                 "Choose a Soulseek password. It's used to log in to Soulseek and is saved "
                                 "only on this PC."))
    return probs


def validate(data: dict, secrets: dict, *, require_setup=True, require_credentials=None) -> list:
    """Return a list of human-readable problems ([] = valid)."""
    return [p.message for p in validate_detailed(
        data, secrets, require_setup=require_setup, require_credentials=require_credentials)]


# ══════════════════════════════════════════════════════════════════════════════
# Load / save / template / reset
# ══════════════════════════════════════════════════════════════════════════════

def _read_json(path: Path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)

def _sp_safe(name: str) -> str:
    """Spotify playlist display name from an RB tag name: '/' -> '-'."""
    return name.replace(" / ", " - ").replace("/", "-")

def _legacy_tag_views(cat: dict) -> dict:
    """tags.manual_groups / auto_groups / auto_tags rebuilt from the catalog, for code
    written against config v1 (app.py's tag classifier, pipeline_03). Every name is the
    FULL RB name with an empty prefix, so prefix+name always gives the real tag name
    even after a user renamed a tag without its section prefix."""
    by_sec = {s: [t for t in cat["tags"] if t.get("section") == s] for s in SECTIONS}
    manual = {s: {"prefix": "", "tags": [{"name": t["name"], "sync": bool(t.get("sp_list"))}
                                         for t in by_sec[s]]}
              for s in ("Set Position", "Floor", "Flag")}
    vibe = by_sec["Vibe"]
    auto_tags = {
        "genre":        [t["name"] for t in by_sec["Genre"]],
        "mood":         [t["name"] for t in vibe if (t.get("auto_key") or t["name"]) not in ENERGY_KEYS],
        "danceability": [t["name"] for t in vibe if (t.get("auto_key") or t["name"]) in ENERGY_KEYS],
        "components":   [t["name"] for t in by_sec["Comp"]],
    }
    auto_groups = {k: {"enabled": True, "prefix": ""} for k in auto_tags}
    return {"manual_groups": manual, "auto_groups": auto_groups, "auto_tags": auto_tags}


def _materialize(data: dict):
    """Fill auto-derived fields before save/use: the normalised catalog, the Spotify
    tag_playlists list and the in-memory v1 tag views (see _legacy_tag_views).
    Playlist name = the full RB tag name + suffix — one name."""
    tags = data.setdefault("tags", {})
    cat = normalize_catalog(tags.get("catalog") if "catalog" in tags else default_tag_catalog())
    tags["catalog"] = cat
    tags.update(_legacy_tag_views(cat))
    suffix = data["rekordbox"]["playlist_suffix"]
    data["spotify"]["tag_playlists"] = [f"{_sp_safe(t['name'])}{suffix}" for t in cat["tags"] if t.get("sp_list")]
    return data


def _for_disk(data: dict) -> dict:
    """What config.json holds: the settings without the in-memory derived tag views."""
    out = copy.deepcopy(data)
    for k in DERIVED_TAG_KEYS:
        (out.get("tags") or {}).pop(k, None)
    return out


# ── v1 -> v2: the tag catalog ──────────────────────────────────────────────────
# v1 kept manual tags as {group: {"prefix", "tags": [{"name", "sync"}]}} and the auto
# tags hard-coded in pipeline_03. v2 has one catalog with stable ids. Manual tags are
# named WITH their section prefix ('Flag - Favorite') even where the v1 prefix was ""
# -- the user's decision: RB tag name == Spotify list name minus " [RB]"; the old
# unprefixed lists become legacy lists STACKS ignores.
_V1_DEFAULT_MANUAL_GROUPS = {      # what a v1 config without its own manual_groups used
    "Floor": {"prefix": "Floor - ", "tags": [{"name": n, "sync": True} for n in
              ("Main Floor", "Second Floor", "Lounge", "Midnight Set", "Morning Set")]},
    "Set Position": {"prefix": "", "tags": [{"name": n, "sync": True} for n in
                     ("Opener", "Warm Up", "Build Up", "Plateau", "Riser", "Peak Time",
                      "Bridge - Break", "Build Down", "Closer", "After Hours")]},
    "Flag": {"prefix": "Flag - ", "tags": [
        {"name": "Favorite", "sync": True}, {"name": "Sharing", "sync": True},
        {"name": "Recently Added", "sync": False}, {"name": "Needs Review", "sync": False},
        {"name": "Sampler", "sync": False}, {"name": "Remove", "sync": False},
        {"name": "Redownload", "sync": False}]},
}
_V1_GROUP_SECTION = {"floor": "Floor", "set position": "Set Position", "situation": "Set Position",
                     "flag": "Flag", "flags": "Flag"}


def _norm_tag_name(s: str) -> str:
    """Name used to match a v1 tag to a default tag: case and ' / ' vs ' - ' ignored."""
    return re.sub(r"\s+", " ", _sp_safe(s or "").strip()).casefold()


def _v1_to_v2(d: dict) -> dict:
    tags = d.setdefault("tags", {})
    mg = tags.get("manual_groups")
    if not isinstance(mg, dict):
        mg = _V1_DEFAULT_MANUAL_GROUPS
    default = default_tag_catalog()
    cat = {"groups": default["groups"], "tags": []}
    dflt_by_sec = {s: [t for t in default["tags"] if t["section"] == s] for s in SECTIONS}

    # Which v1 tags land in which section. Unknown v1 groups go to Flag (Extras), keeping
    # their own prefix -- v1 put every non-Set-Position manual group in Extras too.
    picked = {s: [] for s in SECTIONS}           # section -> [(full name, sync, add section prefix)]
    synced_any = False
    for gname, grp in mg.items():
        if not isinstance(grp, dict):
            continue
        sec = _V1_GROUP_SECTION.get(str(gname).strip().lower())
        v1_prefix = grp.get("prefix", "") or ""
        for t in grp.get("tags") or []:
            if not isinstance(t, dict) or not str(t.get("name") or "").strip():
                continue
            bare, sync = str(t["name"]).strip(), bool(t.get("sync"))
            synced_any = synced_any or sync
            if sec is None:
                picked["Flag"].append((v1_prefix + bare, sync, False))
            else:
                pre = section_prefix(sec) if sec in ("Floor", "Flag") else v1_prefix
                full = bare if (pre and bare.startswith(pre)) else pre + bare
                picked[sec].append((full, sync, True))

    for sec in SECTIONS:
        if sec in AUTO_SECTIONS:
            cat["tags"] += dflt_by_sec[sec]
            continue
        dflt = {_norm_tag_name(t["name"]): t for t in dflt_by_sec[sec]}
        mine = {}
        extra = []
        for full, sync, add_prefix in picked[sec]:
            key = _norm_tag_name(full)
            if key in mine or any(_norm_tag_name(x[0]) == key for x in extra):
                continue                          # v1 allowed the same tag twice; keep one
            if key in dflt:
                t = copy.deepcopy(dflt[key])      # default id, RB spelling ('Bridge / Break')
                t["sp_list"] = sync
                mine[key] = t
            else:
                extra.append((full, sync, add_prefix))
        # Tags the user kept: in the default (= their Rekordbox) order, then their own.
        sec_tags = [mine[k] for k in (_norm_tag_name(t["name"]) for t in dflt_by_sec[sec]) if k in mine]
        # v1 pipeline_03 always used these flags (hard-coded names), so keep them.
        if sec == "Flag":
            for t in dflt_by_sec[sec]:
                if t.get("role") and _norm_tag_name(t["name"]) not in mine:
                    sec_tags.append(copy.deepcopy(t))
        for full, sync, add_prefix in extra:
            t = make_tag(sec, full, catalog={"tags": cat["tags"] + sec_tags}, sp_list=sync,
                         add_prefix=add_prefix)
            # One name per tag across the catalog (the ledger and Spotify go by name): a
            # v1 tag that repeats one from another group was the same tag twice.
            if _norm_tag_name(t["name"]) in {_norm_tag_name(x["name"]) for x in cat["tags"] + sec_tags}:
                continue
            sec_tags.append(t)
        cat["tags"] += sec_tags

    # Keep the config valid: past the 50-per-group Rekordbox limit, the last tags of a
    # group stay in the catalog (and on Spotify) but are switched off for Rekordbox.
    count = {}
    for t in cat["tags"]:
        count[t["group"]] = count.get(t["group"], 0) + 1
        if count[t["group"]] > MAX_TAGS_PER_GROUP:
            t["in_rb"] = False

    tags["catalog"] = cat
    for k in DERIVED_TAG_KEYS:
        tags.pop(k, None)

    # v1 always created and downloaded the synced tag lists (rekordbox on or off), so an
    # existing install keeps them; a new install starts with them off.
    sp = d.setdefault("spotify", {})
    sp.setdefault("tag_lists_enabled", synced_any)
    if isinstance(d.get("backup"), dict) and d["backup"].get("retention") == 10:
        d["backup"]["retention"] = 20             # untouched old default -> the new default
    return d


# ── config.json migrations ─────────────────────────────────────────────────────
# When a release changes the config.json structure: bump CONFIG_VERSION and add a
# step here keyed by the version it upgrades FROM, e.g.
#     def _v1_to_v2(d): d["paths"]["new_thing"] = d["paths"].pop("old_thing", ""); return d
#     MIGRATIONS = {1: _v1_to_v2}
# Each step gets a copy of the raw config.json dict (as stored, before defaults are
# merged in) and returns it changed. load() runs the missing steps once, after copying
# the old file to backups/pre-migration_v<old>_<time>.json, and saves the result -- so
# an update never strands someone's settings behind a version check.
MIGRATIONS: dict = {1: _v1_to_v2}


def migrate_config(raw: dict, *, path: Path = None, migrations: dict = None,
                   target: int = None, log=lambda m: print(m, file=sys.stderr),
                   write: bool = True) -> dict:
    """Bring a raw config.json dict up to `target` (default CONFIG_VERSION).

    Older -> backed up, upgraded step by step, written back to `path` (write=False:
    upgraded in memory only). Equal, newer (a downgrade: left alone, validation explains
    it) or unversioned -> returned as is. If a step is missing or fails, the original is
    returned untouched (and validation reports the version mismatch) rather than
    half-migrated."""
    path       = CONFIG_PATH if path is None else Path(path)
    migrations = MIGRATIONS if migrations is None else migrations
    target     = CONFIG_VERSION if target is None else target
    v = raw.get("config_version") if raw else None
    if not isinstance(v, int) or v >= target:
        return raw
    out = copy.deepcopy(raw)
    try:
        for step in range(v, target):
            fn = migrations.get(step)
            if fn is None:
                raise RuntimeError(f"no migration from config_version {step} to {step + 1}")
            out = fn(out)
            out["config_version"] = step + 1
    except Exception as e:
        log(f"  !! couldn't upgrade config.json from version {v}: {e}")
        return raw
    if not write:
        return out
    try:
        if path.exists():
            bdir = path.parent / "backups"
            bdir.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            # Not named config_*.json, so save()'s keep-the-last-10 rotation never deletes it.
            shutil.copy2(str(path), str(bdir / f"pre-migration_v{v}_{ts}.json"))
        atomic_write_json(path, out)
        log(f"  config.json upgraded from version {v} to {target} (old copy kept in backups/)")
    except OSError as e:
        log(f"  !! upgraded config.json in memory but couldn't save it ({e}); will retry next start")
    return out


def load(*, require_setup=True) -> Config:
    """Load + validate config.json (+ secrets.json), filling defaults. Self-heals
    a corrupt config.json by falling back to the newest backup, then defaults.
    Upgrades a config.json written by an older STACKS (see MIGRATIONS)."""
    raw = {}
    if CONFIG_PATH.exists():
        try:
            raw = _read_json(CONFIG_PATH)
        except (json.JSONDecodeError, OSError) as e:
            print(f"  !! config.json unreadable ({e}); attempting recovery", file=sys.stderr)
            raw = _recover_config()
    raw = migrate_config(raw)
    data = _materialize(_deep_merge(DEFAULTS, raw))

    secrets = {}
    if SECRETS_PATH.exists():
        try:
            secrets = _read_json(SECRETS_PATH)
        except (json.JSONDecodeError, OSError):
            secrets = {}
    secrets = _deep_merge(SECRETS_DEFAULTS, secrets)

    problems = validate(data, secrets, require_setup=require_setup)
    if problems and require_setup:
        msg = ("STACKS isn't fully set up yet:\n  - " + "\n  - ".join(problems) +
               "\n\nOpen STACKS in your browser and fill these in under Settings (the gear icon), "
               "then run this stage again.")
        raise SystemExit(msg)
    return Config(data, secrets)

def _recover_config() -> dict:
    """Best-effort: newest backups/config_*.json, else {} (defaults)."""
    try:
        bdir = CONFIG_DIR / "backups"
        cands = sorted(bdir.glob("config_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for c in cands:
            try:
                return _read_json(c)
            except Exception:
                continue
    except Exception:
        pass
    return {}

def save(data: dict):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    # back up the existing config first
    if CONFIG_PATH.exists():
        bdir = CONFIG_DIR / "backups"; bdir.mkdir(exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        shutil.copy2(str(CONFIG_PATH), str(bdir / f"config_{ts}.json"))
        for old in sorted(bdir.glob("config_*.json"), key=lambda p: p.stat().st_mtime)[:-10]:
            old.unlink()
    atomic_write_json(CONFIG_PATH, _for_disk(_materialize(data)))

def save_secrets(secrets: dict):
    atomic_write_json(SECRETS_PATH, secrets)
    try:
        os.chmod(SECRETS_PATH, 0o600)   # tighten perms on the credential file
    except OSError:
        pass

def write_default_catalog(path: Path = None):
    """(Re)write assets/tag_catalog_default.json from _DEFAULT_TAXONOMY."""
    atomic_write_json(path or DEFAULT_CATALOG_PATH, _builtin_default_catalog())

def write_templates():
    """(Re)write the committed sample files — defaults, no real secrets/paths."""
    tmpl = _for_disk(_materialize(_deep_merge(DEFAULTS, {})))
    atomic_write_json(CONFIG_TMPL, tmpl)
    atomic_write_json(SECRETS_TMPL, SECRETS_DEFAULTS)
    print(f"  Wrote {CONFIG_TMPL.name} and {SECRETS_TMPL.name}")

def reset():
    if CONFIG_PATH.exists():
        bdir = CONFIG_DIR / "backups"; bdir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        shutil.copy2(str(CONFIG_PATH), str(bdir / f"config_{ts}.json"))
        print(f"  Backed up current config → backups/config_{ts}.json")
    atomic_write_json(CONFIG_PATH, _for_disk(_materialize(_deep_merge(DEFAULTS, {}))))
    print(f"  Reset {CONFIG_PATH.name} to factory defaults (setup_complete=False).")


# ══════════════════════════════════════════════════════════════════════════════
# Wizard (--init)
# ══════════════════════════════════════════════════════════════════════════════

def run_init(input_fn=input, print_fn=print):
    """Staged first-run setup. Prompts essentials; everything else stays default
    (edit config.json afterward). Writes config.json + secrets.json."""
    data    = migrate_config(_read_json(CONFIG_PATH)) if CONFIG_PATH.exists() else _deep_merge(DEFAULTS, {})
    data    = _deep_merge(DEFAULTS, data)
    secrets = _deep_merge(SECRETS_DEFAULTS,
                          _read_json(SECRETS_PATH) if SECRETS_PATH.exists() else {})

    def ask(prompt, default=""):
        suffix = f" [{default}]" if default else ""
        ans = input_fn(f"{prompt}{suffix}: ").strip()
        return ans or default

    def ask_yn(prompt, default=True):
        d = "Y/n" if default else "y/N"
        ans = input_fn(f"{prompt} [{d}]: ").strip().lower()
        return default if not ans else ans.startswith("y")

    print_fn("\n=== DJ Pipeline setup ===\n(Press Enter to accept the [default]. Edit config.json later for advanced settings.)\n")

    # Stage 1 — library location
    print_fn("── 1/4 · Library ──")
    print_fn("  Everything STACKS manages is kept in this folder: downloads (in 'audio'), the library")
    print_fn("  database, playlists and logs. Use a Windows path, e.g. C:\\Users\\<name>\\Music")
    data["paths"]["library_root"] = ask("Music library folder",
                                        data["paths"]["library_root"] or windows_music_dir())

    # Stage 2 — Rekordbox
    print_fn("\n── 2/4 · Rekordbox ──")
    data["rekordbox"]["enabled"] = ask_yn("Use Rekordbox tag sync?", data["rekordbox"]["enabled"])
    if data["rekordbox"]["enabled"]:
        print_fn("  tip: C:/Users/<name>/AppData/Roaming/Pioneer/rekordbox/master.db")
        data["rekordbox"]["master_db"] = ask("Rekordbox master.db path", data["rekordbox"]["master_db"])

    # Stage 3 — tags
    print_fn("\n── 3/4 · Tags ──")
    data["tags"]["use_defaults"] = ask_yn("Use the default manual tag set (Set Position / Floor / Flag)?",
                                          data["tags"]["use_defaults"])
    if not data["tags"]["use_defaults"]:
        # Auto tags (Genre / Vibe / Comp) and the flags STACKS acts on stay; the user
        # names their own Set Position / Floor / Flag tags. (The web tag editor does more.)
        dflt = default_tag_catalog()
        cat = {"groups": dflt["groups"],
               "tags": [t for t in dflt["tags"] if t["kind"] == "auto" or t.get("role")]}
        sfx = data['rekordbox']['playlist_suffix'].strip()
        for sec in ("Set Position", "Floor", "Flag"):
            pre = section_prefix(sec)
            print_fn(f"  Tags for '{sec}'{f' (named {pre}<tag>)' if pre else ''}, blank to finish:")
            while True:
                tname = ask("      tag")
                if not tname:
                    break
                sync = ask_yn(f"      sync '{tname}' to a Spotify {sfx} playlist?", True)
                cat["tags"].append(make_tag(sec, tname, catalog=cat, sp_list=sync))
        order = {s: i for i, s in enumerate(SECTIONS)}
        cat["tags"].sort(key=lambda t: order.get(t["section"], len(order)))   # stable: keeps entry order
        data["tags"]["catalog"] = cat

    # Stage 4 — credentials
    print_fn("\n── 4/4 · Spotify & Soulseek accounts (required; stored in secrets.json) ──")
    print_fn("  Spotify: create an app at https://developer.spotify.com/dashboard")
    print_fn("  Soulseek: choose any username/password; the account is created on first login")
    secrets["spotify"]["client_id"]     = ask("  Spotify client ID", secrets["spotify"]["client_id"])
    secrets["spotify"]["client_secret"] = ask("  Spotify client secret", secrets["spotify"]["client_secret"])
    secrets["slskd"]["username"]        = ask("  Soulseek username", secrets["slskd"]["username"])
    secrets["slskd"]["password"]        = ask("  Soulseek password", secrets["slskd"]["password"])

    # Finalize
    data = _materialize(data)
    blocking = [p.message for p in blocking_problems(
        validate_detailed(data, secrets, require_setup=False, require_credentials=True))]
    if blocking:
        print_fn("\n  ⚠ Still missing:\n   - " + "\n   - ".join(blocking))
        print_fn("  Re-run --init or edit config.json. Not marking setup complete.")
        data["setup_complete"] = False
    else:
        print_fn("\n  Review:")
        print_fn(f"    library_root : {data['paths']['library_root']}")
        print_fn(f"    rekordbox    : {'on' if data['rekordbox']['enabled'] else 'off'}  {data['rekordbox']['master_db']}")
        print_fn(f"    tag playlists: {len(data['spotify']['tag_playlists'])}  (download sources + sync targets)")
        print_fn(f"    RB tags total: {len(Config(data, secrets).all_rb_tag_names())}")
        data["setup_complete"] = ask_yn("\n  Looks right — mark setup complete?", True)

    save(data)
    save_secrets(secrets)
    print_fn(f"\n  Saved {CONFIG_PATH.name} + {SECRETS_PATH.name}  (setup_complete={data['setup_complete']})")
    if data["setup_complete"]:
        made = Config(data, secrets).ensure_dirs()
        print_fn(f"  Created {len(made)} directories under {data['paths']['library_root']}")
    return data


# ══════════════════════════════════════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════════════════════════════════════

def _main(argv=None):
    ap = argparse.ArgumentParser(description="DJ pipeline configuration")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--init",     action="store_true", help="first-run setup wizard")
    g.add_argument("--show",     action="store_true", help="print resolved config")
    g.add_argument("--validate", action="store_true", help="validate config.json")
    g.add_argument("--reset",    action="store_true", help="back up + restore factory defaults")
    g.add_argument("--edit",     action="store_true", help="open config.json in $EDITOR")
    g.add_argument("--template", action="store_true", help="(re)write committed template files")
    args = ap.parse_args(argv)

    if args.template:
        write_default_catalog()
        write_templates()
    elif args.reset:
        reset()
    elif args.init:
        run_init()
    elif args.edit:
        if not CONFIG_PATH.exists():
            reset()
        os.system(f'{os.environ.get("EDITOR", "nano")} "{CONFIG_PATH}"')
    elif args.validate:
        raw = migrate_config(_read_json(CONFIG_PATH), write=False) if CONFIG_PATH.exists() else {}
        data = _materialize(_deep_merge(DEFAULTS, raw))
        secrets = _deep_merge(SECRETS_DEFAULTS, _read_json(SECRETS_PATH)) if SECRETS_PATH.exists() else {}
        probs = validate(data, secrets)
        if probs:
            print("INVALID:\n  - " + "\n  - ".join(probs)); sys.exit(1)
        print("config.json is valid.")
    elif args.show:
        cfg = load(require_setup=False)
        shown = dict(cfg.resolved)
        print(json.dumps(shown, indent=2, ensure_ascii=False))
        print(f"\n  tag playlists ({len(cfg.tag_playlists())}): {cfg.tag_playlists()}")
        print(f"  total RB tags: {len(cfg.all_rb_tag_names())}")
    else:
        ap.print_help()

if __name__ == "__main__":
    _main()
