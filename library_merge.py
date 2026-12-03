"""Shared by the download stage, the yt-dlp -> Soulseek upgrade stage and
tools/dedupe_library.py: merging two ledger entries of one song, and which files in
the Soulseek folder belong to the upgrade stage. No config; only small JSON reads."""
import json
import re
from pathlib import Path

from dj_paths import to_key

MERGE_FIELDS = ("_spotify_id", "spotify_track_id", "spot", "last_sync", "sp_popularity",
                "sp_popularity_at")


def merge_entry(keeper: dict, loser: dict, loser_path: str) -> dict:
    """The keeper's ledger entry, completed with what only the loser had."""
    out = dict(keeper)
    took_id = False
    for f in MERGE_FIELDS:
        if not out.get(f) and loser.get(f):
            out[f] = loser[f]
            took_id = took_id or f == "_spotify_id"
    if took_id:                    # the Spotify-linked entry has the proper names
        for f in ("artist", "title"):
            if loser.get(f):
                out[f] = loser[f]
    pl = list(dict.fromkeys((out.get("spotify_playlists") or []) + (loser.get("spotify_playlists") or [])))
    if pl:
        out["spotify_playlists"] = pl
    out["merged_from"] = list(dict.fromkeys((out.get("merged_from") or []) + [loser_path]))
    if out.get("flag") == "needs_review" and out.get("_spotify_id"):
        out.pop("flag")                # now linked to its Spotify track: reviewed
    return out


def in_folder(entry: dict, key: str, root) -> bool:
    """The entry's file sits directly in `root`. The upgrade stage swaps, bins and
    rewrites entries only in its own audio folder: on 1 Dec its harvest matched an
    E:\\Music Library entry of the same name, moved that library's file into the bin
    and wrote the old entry over the upgraded one."""
    p = (entry or {}).get("path") or key
    return to_key(str(p)).rsplit("/", 1)[0] == to_key(str(root)).rstrip("/")


def holder_of(ledger: dict, slsk_file) -> str | None:
    """Key of the ledger entry that already holds this Soulseek file (its slsk_file),
    or None. Such a file is in use and must not be swapped in a second time."""
    want = to_key(str(slsk_file))
    return next((k for k, v in ledger.items()
                 if v.get("slsk_file") and to_key(str(v["slsk_file"])) == want), None)


def rekey_ok(ledger: dict, old_key: str, new_key: str) -> bool:
    """Moving an entry to new_key must never overwrite another entry."""
    return new_key == old_key or new_key not in ledger


# ── Soulseek files STACKS downloaded itself ───────────────────────────────────
# The download stage's source-folder import (Cell 3.5) is for files the USER fetched by
# hand in slskd. A file STACKS fetched for a track and then didn't use (rejected, binned
# as a duplicate, reverted as the wrong song) must not come back as a new "no Spotify
# match" track -- on 1-2 Dec nine did (Rick Springfield, a DJ Jeff mashup, ...).
DOWNLOADS_FILE = "slsk_downloads.json"
_LOG_NAME_PATTERNS = (
    re.compile(r"slskd trying '(.+?)' \("),
    re.compile(r"slskd downloaded \+ validated: (.+?) from \S+\s*$"),
    re.compile(r"slskd queued \(pos \d+\): (.+?) — "),
    re.compile(r"✓\s+harvested: (.+?)\s*$"),
    re.compile(r"^\s+✓\s+\((.+?)\)\s*$"),
    re.compile(r"SLSK blacklisted: \S+?/(.+?) -- "),
)


def _base(name) -> str:
    return re.split(r"[\\/]", str(name))[-1].strip().lower()


def download_names_from_log(text: str) -> set:
    """File names the Soulseek stages asked slskd for, from their log text."""
    out = set()
    for line in text.splitlines():
        for rx in _LOG_NAME_PATTERNS:
            m = rx.search(line)
            if m:
                out.add(_base(m.group(1)))
    out.discard("")
    return out


def stacks_downloads(db_dir) -> set:
    data = _read(Path(db_dir) / DOWNLOADS_FILE)
    return set((data or {}).get("names", [])) if isinstance(data, dict) else set()


def record_download(db_dir, name) -> None:
    """Remember a file name STACKS asked slskd for (called at enqueue)."""
    from dj_paths import atomic_write_json
    p = Path(db_dir) / DOWNLOADS_FILE
    data = _read(p)
    data = data if isinstance(data, dict) else {"names": []}
    names = set(data.get("names", []))
    n = _base(name)
    if n and n not in names:
        names.add(n)
        data["names"] = sorted(names)
        atomic_write_json(p, data)


def seed_downloads(db_dir, log_dir) -> int:
    """First run: rebuild the list from the stages' own records and logs."""
    from dj_paths import atomic_write_json
    db_dir, p = Path(db_dir), Path(db_dir) / DOWNLOADS_FILE
    if p.exists():
        return 0
    names = set(upgrade_stage_files(db_dir))
    q = _read(db_dir / "slsk_queue.json")
    for k, v in (q.items() if isinstance(q, dict) else []):
        names.add(_base((v or {}).get("filename") or k))
    for f in sorted(Path(log_dir).glob("*.log")) if Path(log_dir).exists() else []:
        try:
            names |= download_names_from_log(f.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            pass
    names.discard("")
    atomic_write_json(p, {"names": sorted(names), "seeded": True})
    return len(names)


def cache_still_valid(seen: dict, entry: dict | None) -> bool:
    """A cached 'already in the library / same audio as X' decision holds only while X
    still has the audio it had then: on 1 Dec 'CucaRafa - Reservado' was cached as the
    same audio as Raf's YouTube copy (which WAS CucaRafa); Raf got the real Raf, the
    cache kept CucaRafa out of the library."""
    if not entry:
        return False
    fp = (seen or {}).get("fp")
    return fp is None or fp == entry.get("fingerprint")


def _read(path: Path):
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def upgrade_stage_files(db_dir) -> dict:
    """{file name (lower case): 'hold' | 'rejected'} for Soulseek-folder files that are the
    upgrade stage's business: downloads it queued and swaps in itself (db/slsk_hold.json),
    and files rejected as the wrong file/version (db/slsk_blacklist.json, '<user>/<remote
    path>'). The download stage must not import these as new tracks."""
    db_dir = Path(db_dir)
    out = {}
    bl = _read(db_dir / "slsk_blacklist.json")
    for item in (bl if isinstance(bl, list) else (bl or {}).keys() if isinstance(bl, dict) else []):
        name = re.split(r"[\\/]", str(item))[-1].strip().lower()
        if name:
            out[name] = "rejected"
    hold = _read(db_dir / "slsk_hold.json")
    for v in (hold or {}).values() if isinstance(hold, dict) else []:
        name = str((v or {}).get("slsk_filename") or "").strip().lower()
        if name:
            out[name] = "hold"
    return out
