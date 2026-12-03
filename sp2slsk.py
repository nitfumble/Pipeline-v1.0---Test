#!/usr/bin/env python3
"""
sp2slsk.py — Upgrade yt-dlp-sourced tracks to Soulseek quality.

For each ytdlp entry in the ledger:
  1. Search slskd for the track
  2. If found & downloaded → replace in audio/ (same filename stem; when the extension
     changes, e.g. .mp3 → .flac, the music.db rows are re-pointed to the new file)
  3. Move old file to bin/
  4. Update ledger: source → soulseek, original_source preserved

Usage:
  python3 sp2slsk.py
  python3 sp2slsk.py --dry-run
  python3 sp2slsk.py --limit 10
  python3 sp2slsk.py --search-all      # also tracks that found nothing in the last day
"""

import glob, json, logging, re, shutil, time
import requests
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from mutagen import File as MutagenFile
from rapidfuzz import fuzz

import argparse
_parser = argparse.ArgumentParser(description="Upgrade yt-dlp tracks to Soulseek quality")
_parser.add_argument("--dry-run",        action="store_true", help="Preview only, no changes")
_parser.add_argument("--limit",          type=int, default=None, help="Max tracks to attempt")
_parser.add_argument("--search-all",     action="store_true",
                     help="Also search the tracks that found nothing in the last day")
_parser.add_argument("--no-interactive", action="store_true")  # GUI flag, silently accepted
_args = _parser.parse_args()

import sys
sys.path.insert(0, str(Path(__file__).parent))
from config import load
from dj_paths import (to_path, to_key, to_win, atomic_write_json, db_relink_track, progress,
                      reachable_service_url, windows_service_urls)
from matching import same_version, name_key, soulseek_version_ok, LENGTH_LABEL_WORDS
from fingerprint import fingerprint_file
from library_merge import (merge_entry, in_folder, holder_of, rekey_ok, record_download,
                           seed_downloads)
import slsk_match

cfg = load()
_sk = cfg.slskd

# ── Paths ─────────────────────────────────────────────────────────────────────
DB_DIR              = cfg.paths.db
NEW_AUDIO           = cfg.paths.audio
BIN_DIR             = cfg.paths.bin
LEDGER              = cfg.paths.ledger
SLSK_DIR            = cfg.paths.soulseek
LOG_DIR             = cfg.paths.logs
TMP_DIR             = cfg.paths.tmp
BACKUP_DIR          = cfg.paths.backups
SLSK_QUEUE_FILE     = DB_DIR / "slsk_queue.json"
SLSK_HOLD_FILE      = DB_DIR / "slsk_hold.json"
SLSK_PROCESSED_FILE = DB_DIR / "slsk_processed.json"

for _d in [NEW_AUDIO, BIN_DIR, DB_DIR, TMP_DIR, LOG_DIR, SLSK_DIR, BACKUP_DIR]:
    _d.mkdir(parents=True, exist_ok=True)

# ── slskd connection ──────────────────────────────────────────────────────────
# slskd runs on Windows; from WSL2 (NAT mode) its 127.0.0.1 is only reachable via the
# host IP. Use whichever form answers; if none does yet, the host-IP form (as before).
SLSKD_URL           = (reachable_service_url(_sk.url, "/api/v0/application")
                       or windows_service_urls(_sk.url)[-1])
SLSKD_USER          = cfg.secrets["slskd"].get("api_username") or cfg.secrets["slskd"]["username"]
SLSKD_PASS          = cfg.secrets["slskd"].get("api_password") or cfg.secrets["slskd"]["password"]
SLSK_SEARCH_WAIT    = _sk.search_wait
SLSK_DL_TIMEOUT     = _sk.dl_timeout
SLSK_TITLE_THRESH   = _sk.title_thresh
SLSK_HOLD_TTL       = _sk.queue_ttl_days * 86400
SLSK_QUEUE_POS_MAX  = _sk.get("queue_pos_max", 100)
TITLE_ONLY_FLOOR    = 55
_dl            = cfg.download
# Same formats as pipeline_00/01 (config download.accepted_formats). This used to be a
# hard-coded {mp3,wav,flac,aiff,m4a,ogg}, which produced .aiff/.m4a upgrades that the
# embed scan and the source sweep never see.
AUDIO_EXTS     = {f".{e.lower().lstrip('.')}" for e in _dl.accepted_formats}
CAND_EXTS      = {e.lstrip(".") for e in AUDIO_EXTS} & set(slsk_match.FORMATS)
# What was searched for, when, with which matcher: a track that found nothing is
# searched once a day -- a second run the same evening skips it (≈25-50 s per search).
# Soulseek changes by the hour (peers go Away and come back), so a longer wait
# (7 days until 1 Dec) mostly hid tracks people wanted searched. --search-all ignores
# it; a slsk_match.MATCHER_VERSION change gives every track a new try too.
TRIED_FILE        = DB_DIR / "sp2slsk_tried.json"
TRIED_RETRY_HOURS = 20
SLSK_PEER_FLAGS  = DB_DIR / "slsk_peer_flags.json"     # shared with pipeline_00
MIN_DUR_S      = getattr(_dl, "min_duration_s", 60)
MAX_DUR_S      = getattr(_dl, "max_duration_s", 900)
DUR_TOL_ABS    = _dl.dur_tol_abs_ms
DUR_TOL_PCT    = _dl.dur_tol_pct
FINGERPRINT_LEN = _dl.fingerprint_len
SLSK_BLACKLIST = DB_DIR / "slsk_blacklist.json"
# A peer that timed out this many times in one run is only enqueued (parked for
# harvest), never waited on again: one peer cost ~1.5 h of the 17 Oct run.
SLSK_PEER_MAX_STRIKES = 2
_peer_strikes  = defaultdict(int)
_stats         = {"rejected": 0}

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)s  %(message)s",
    handlers=[
        logging.FileHandler(LOG_DIR / "sp2slsk.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)

# ── IO helpers ────────────────────────────────────────────────────────────────
def load_ledger() -> dict:
    if not LEDGER.exists():
        return {}
    with open(LEDGER, encoding="utf-8-sig") as f:
        return json.load(f)

def save_ledger(ledger: dict):
    atomic_write_json(LEDGER, ledger)

def load_slsk_queue() -> dict:
    if not SLSK_QUEUE_FILE.exists():
        return {}
    with open(SLSK_QUEUE_FILE, encoding="utf-8") as f:
        return json.load(f)

def load_hold() -> dict:
    if not SLSK_HOLD_FILE.exists():
        return {}
    with open(SLSK_HOLD_FILE, encoding="utf-8") as f:
        return json.load(f)

def save_hold(data: dict):
    atomic_write_json(SLSK_HOLD_FILE, data)

def load_processed() -> set:
    if not SLSK_PROCESSED_FILE.exists():
        return set()
    with open(SLSK_PROCESSED_FILE, encoding="utf-8") as f:
        return set(json.load(f))

def save_processed(data: set):
    atomic_write_json(SLSK_PROCESSED_FILE, sorted(data))

# ── Audio / filename helpers ──────────────────────────────────────────────────
def _get_dur_s(path: Path) -> float | None:
    try:
        info = MutagenFile(path)
        if info and info.info:
            return info.info.length
    except Exception:
        pass
    try:
        import soundfile as sf
        with sf.SoundFile(str(path)) as s:
            return s.frames / s.samplerate
    except Exception:
        return None

def _load_blacklist() -> set:
    if not SLSK_BLACKLIST.exists():
        return set()
    try:
        with open(SLSK_BLACKLIST, encoding="utf-8") as f:
            return set(json.load(f))
    except (OSError, ValueError):
        return set()

def _add_blacklist(username: str, filename: str, reason: str):
    """Same file as pipeline_00's slsk blacklist ('<user>/<remote path>')."""
    key = f"{username}/{filename}"
    bl = _load_blacklist()
    bl.add(key)
    atomic_write_json(SLSK_BLACKLIST, sorted(bl))
    logging.warning(f"SLSK blacklisted: {key} -- {reason}")

def _unacceptable(path: Path, title: str, expected_dur_s: float = 0, artist: str = "") -> str | None:
    """Why `path` is NOT the track wanted (None = fine). On 17 Oct sp2slsk swapped a
    plain track for its Anja Schneider / Lauer remix and an Extended Mix because
    nothing looked at the file once it was on disk -- including files pipeline_00 had
    already rejected and blacklisted."""
    # Same rule as the search: another recording (remix, dub, VIP) is rejected, a longer
    # form of the same one (Original / Extended Mix) is welcome.
    if not soulseek_version_ok(artist, title, path.stem)[0]:
        return f"names another version: {path.stem}"
    dur = _get_dur_s(path)
    # Not shorter than Spotify's version, at most 2x (slsk_match.length_fit).
    if expected_dur_s and dur is not None:
        ok, why = slsk_match.file_fits(artist, title, path.stem, dur, expected_dur_s * 1000)
        if not ok:
            return f"duration {dur:.0f}s vs Spotify {expected_dur_s:.0f}s ({why})"
    return None

def _file_facts(path: Path) -> dict:
    """Ledger fields that describe the file itself. A swapped-in file used to keep the
    binned mp3's duration/fingerprint, which blinds the fingerprint dedupe."""
    facts = {"size_bytes": path.stat().st_size, "fingerprint": fingerprint_file(path, FINGERPRINT_LEN)}
    dur = _get_dur_s(path)
    if dur:
        facts["duration_ms"] = int(dur * 1000)
    return facts

def _absorb_raw_copies(ledger: dict, key: str) -> int:
    """After a swap: other library entries holding this very file (same fingerprint,
    or imported from the same Soulseek file) are the same song under a raw name --
    the download stage had imported the Soulseek file before the upgrade reused it
    (1 Dec: 'Unknown - 16.Revenge of the hard drive_…' next to 'Mickey Rae - Revenge
    of the Hard Drive'). Merge them into `key` (the Spotify-linked track) and bin
    their files; music.db rows follow."""
    me = ledger.get(key) or {}
    fp = me.get("fingerprint")
    src = Path(str(me.get("slsk_file") or "")).name.lower()
    audio_root = to_key(str(NEW_AUDIO)).rstrip("/") + "/"
    merged = 0
    for k in [k for k, v in ledger.items()
              if k != key and k.startswith(audio_root)
              and ((fp and v.get("fingerprint") == fp)
                   or (src and Path(str(v.get("slsk_file") or "")).name.lower() == src))]:
        other = ledger[k]
        op = to_path(other.get("path") or k)
        if op.exists():
            BIN_DIR.mkdir(parents=True, exist_ok=True)
            dst = BIN_DIR / op.name
            n = 2
            while dst.exists():
                dst = BIN_DIR / f"{op.stem} ({n}){op.suffix}"
                n += 1
            shutil.move(str(op), str(dst))
        _relink_db(op, to_path(me.get("path") or key))
        ledger[key] = me = merge_entry(me, ledger.pop(k), str(op))
        logging.info(f"same file already in the library as {op.name}: merged into {Path(me['path']).name}")
        print(f"     ⧉  merged the raw copy '{op.name}' into this track")
        merged += 1
    return merged

# ── Spotify length ────────────────────────────────────────────────────────────
_sp_meta_by_id = None


def _expected_ms(entry: dict) -> float:
    """Spotify's length of a ledger track (db/sp_metadata.json). The ledger's own
    duration_ms is the length of the file we HOLD -- the YouTube copy, or for a
    relabelled wrong song the wrong song's length -- so only a fallback."""
    global _sp_meta_by_id
    if _sp_meta_by_id is None:
        try:
            with open(DB_DIR / "sp_metadata.json", encoding="utf-8-sig") as f:
                _sp_meta_by_id = json.load(f).get("by_id") or {}
        except (OSError, ValueError):
            _sp_meta_by_id = {}
    sid = entry.get("_spotify_id") or entry.get("spotify_track_id")
    m = _sp_meta_by_id.get(sid) if sid else None
    return float((m or {}).get("duration_ms") or entry.get("duration_ms") or 0)

# ── music.db ──────────────────────────────────────────────────────────────────
def _relink_db(old_path: Path, new_path: Path) -> None:
    """After a swap that changes the file's path (extension change), re-point the
    track's music.db rows. Without this the DB keeps the binned .mp3 path: the
    embeddings are orphaned and every later run reports a 'missing file'."""
    if old_path == new_path:
        return
    import sqlite3
    db = Path(cfg.paths.music_db)
    if not db.exists():
        return
    try:
        con = sqlite3.connect(str(db))
        try:
            with con:
                status = db_relink_track(con, old_path, new_path)
        finally:
            con.close()
        if status != "absent":
            logging.info(f"music.db {status}: {old_path.name} -> {new_path.name}")
    except Exception as e:
        logging.warning(f"music.db relink failed for {old_path.name}: {e}")

# ── Matching helpers ──────────────────────────────────────────────────────────
def _find_library_match(slsk_stem: str, ledger: dict, final_only: bool = False,
                        own_folder: bool = False) -> tuple:
    """Ledger entry whose file name is this Soulseek file's name in another spelling.
    name_key() first ('raxon-flow motion' == 'Raxon - Flow Motion'; the raw-stem
    token_set_ratio scored those < 88 and imported the same file twice on 17 Oct),
    then a fuzzy score on the normalised words, version-checked.
    final_only: ignore entries that are only YouTube copies (those get replaced).
    own_folder: only entries in this stage's audio folder (a swap target)."""
    key = name_key(slsk_stem)
    if not key:
        return None, None
    joined = " ".join(key)
    fuzzy_hit = (None, None)
    for k, v in ledger.items():
        if final_only and v.get("source") == "ytdlp":
            continue
        if own_folder and not in_folder(v, k, NEW_AUDIO):
            continue
        lstem = to_path(v.get("path", "") or k).stem
        lkey = name_key(lstem)
        if lkey == key:
            return k, v
        # token_SORT (not set): a subset ('Storm' in 'Rider On The Storm') must not match
        if fuzzy_hit[0] is None and lkey and fuzz.token_sort_ratio(joined, " ".join(lkey)) >= 92 \
                and same_version(slsk_stem, lstem):
            fuzzy_hit = (k, v)
    return fuzzy_hit


def _already_in_library(slsk_stem: str, ledger: dict) -> bool:
    return _find_library_match(slsk_stem, ledger, final_only=True)[0] is not None

# ── Hold harvest ──────────────────────────────────────────────────────────────
def harvest_hold(ledger: dict) -> int:
    hold = load_hold()
    if not hold:
        return 0
    harvested, to_remove = 0, []
    for hold_key, entry in hold.items():
        age = (datetime.now() - datetime.fromisoformat(entry["queued_at"])).total_seconds()
        if age > SLSK_HOLD_TTL:
            logging.info(f"slsk_hold expired: {hold_key}")
            to_remove.append(hold_key)
            continue
        matches = list(SLSK_DIR.rglob(f"{glob.escape(Path(entry['slsk_filename']).stem)}*"))
        if not matches:
            continue
        slsk_file  = matches[0]
        ledger_key = entry["ledger_key"]
        if ledger_key in ledger and not in_folder(ledger[ledger_key], ledger_key, NEW_AUDIO):
            logging.warning(f"hold {hold_key}: its track is not in {NEW_AUDIO} -- left alone")
            to_remove.append(hold_key)
            continue
        _held = ledger.get(ledger_key) or {}
        why = _unacceptable(slsk_file, _held.get("title", ""), _expected_ms(_held) / 1000,
                            _held.get("artist", "")) if _held else None
        if why:
            logging.warning(f"held file rejected ({why}): {slsk_file.name}")
            print(f"  ✗  held file rejected ({why}): {slsk_file.name}")
            _stats["rejected"] += 1
            # blacklisted by name: the download stage then doesn't import it as a new track
            _add_blacklist(entry.get("username", ""), entry["slsk_filename"], why)
            to_remove.append(hold_key)
            continue
        old_path   = to_path(ledger[ledger_key]["path"]) if ledger_key in ledger else None
        if old_path and old_path.exists():
            BIN_DIR.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old_path), str(BIN_DIR / old_path.name))
        new_name = (old_path.stem + slsk_file.suffix) if old_path else slsk_file.name
        dst      = NEW_AUDIO / new_name
        shutil.copy2(str(slsk_file), str(dst))
        if ledger_key in ledger:
            new_key    = to_key(str(dst))
            entry_data = ledger.pop(ledger_key)
            entry_data["source"]          = "soulseek"
            entry_data["original_source"] = "ytdlp"
            entry_data["slsk_file"]       = str(slsk_file)
            entry_data["upgraded_at"]     = datetime.now().isoformat()
            entry_data["path"]            = str(dst)
            entry_data["path_win"]        = to_win(dst)
            entry_data.update(_file_facts(dst))
            ledger[new_key] = entry_data
            if old_path:
                _relink_db(old_path, dst)
            _absorb_raw_copies(ledger, new_key)
        save_ledger(ledger)
        _mark_processed(slsk_file)
        print(f"  ✓  harvested: {slsk_file.name}")
        to_remove.append(hold_key)
        harvested += 1
    for k in to_remove:
        hold.pop(k, None)
    save_hold(hold)
    return harvested


def _mark_processed(slsk_file: Path) -> None:
    """A file swapped in is done: the folder harvest must never look at it again (on
    1 Dec it re-matched two such files to same-named entries in another library)."""
    p = load_processed()
    p.add(str(slsk_file))
    save_processed(p)

# ── SLSK_DIR harvest ──────────────────────────────────────────────────────────
def harvest_slsk_dir(ledger: dict) -> int:
    slsk_queue    = load_slsk_queue()
    processed     = load_processed()
    queue_by_stem = {}
    for fn, entry in slsk_queue.items():
        stem = Path(entry.get("filename", "").split("\\")[-1]).stem.lower()
        if stem:
            queue_by_stem[stem] = (fn, entry)

    imported = switched = skipped_hq = left_for_p00 = stale_skip = 0

    # Name key -> audio file of everything in audio/ (catches ledger orphans too).
    _audio_stems: dict = {}
    if NEW_AUDIO.exists():
        for _f in NEW_AUDIO.iterdir():
            if _f.is_file() and _f.suffix.lower() in AUDIO_EXTS:
                _audio_stems[name_key(_f.stem)] = _f

    for slsk_file in SLSK_DIR.rglob("*"):
        if slsk_file.suffix.lower() not in AUDIO_EXTS:
            continue
        if str(slsk_file) in processed:
            continue
        if holder_of(ledger, slsk_file):          # already swapped in for its track
            processed.add(str(slsk_file)); skipped_hq += 1; continue

        slsk_dur = _get_dur_s(slsk_file)
        q_match  = queue_by_stem.get(slsk_file.stem.lower())

        if q_match:
            queue_fn, q_entry = q_match
            queued_at   = datetime.fromisoformat(q_entry["queued_at"])
            age         = (datetime.now() - queued_at).total_seconds()
            resolved_at = q_entry.get("resolved_at")
            if resolved_at:
                resolved_age = (datetime.now() - datetime.fromisoformat(resolved_at)).total_seconds()
                if resolved_age > SLSK_HOLD_TTL:
                    print(f"  ✗  stale (resolved {int(resolved_age/86400)}d ago): {slsk_file.name}")
                    processed.add(str(slsk_file)); stale_skip += 1; continue
            elif age > SLSK_HOLD_TTL:
                print(f"  ✗  stale (queued {int(age/86400)}d ago): {slsk_file.name}")
                processed.add(str(slsk_file)); stale_skip += 1; continue

            meta       = q_entry.get("meta", {})
            artist     = meta.get("artist", "")
            title      = meta.get("title", "")
            duration   = meta.get("duration_ms", 0)
            playlists  = meta.get("playlists", [])
            sp_id      = meta.get("_spotify_id")
            spot       = meta.get("spot") or None
            dst_fn     = meta.get("clean_fn") or queue_fn
            dst        = (NEW_AUDIO / dst_fn).with_suffix(slsk_file.suffix)
            ledger_key = to_key(str(dst))

            if ledger_key in ledger and ledger[ledger_key].get("source") in ("soulseek", "manual"):
                processed.add(str(slsk_file)); skipped_hq += 1; continue
            if _already_in_library(slsk_file.stem, ledger):
                processed.add(str(slsk_file)); skipped_hq += 1; continue
            _on_disk = _audio_stems.get(name_key(slsk_file.stem))
            if _on_disk and to_key(str(_on_disk)) != ledger_key and not (
                    ledger.get(to_key(str(_on_disk)), {}).get("source") == "ytdlp"):
                processed.add(str(slsk_file)); skipped_hq += 1; continue
            _why = _unacceptable(slsk_file, title, (duration or 0) / 1000, artist)
            if _why:
                logging.warning(f"queued file rejected ({_why}): {slsk_file.name}")
                print(f"  ✗  rejected ({_why}): {slsk_file.name}")
                _stats["rejected"] += 1
                processed.add(str(slsk_file)); continue

            # The YouTube copy this file replaces: same key, or the same track under the
            # other extension (.mp3 when a .flac arrives) -- that one was never binned
            # before, leaving the song twice in audio/ (Osmosis Jones '24, mp3 + flac).
            old_key = ledger_key if ledger_key in ledger else next(
                (k for k, v in ledger.items()
                 if v.get("source") == "ytdlp" and in_folder(v, k, NEW_AUDIO) and (
                     (sp_id and v.get("_spotify_id") == sp_id)
                     or to_key(str(to_path(v.get("path") or k).with_suffix(""))) == to_key(str(dst.with_suffix(""))))),
                None)
            old_entry = ledger.get(old_key, {}) if old_key else {}
            old_path = to_path(old_entry.get("path") or old_key) if old_key else None
            if old_path and old_path.exists():
                BIN_DIR.mkdir(parents=True, exist_ok=True)
                shutil.move(str(old_path), str(BIN_DIR / old_path.name))
                _relink_db(old_path, dst)
                switched += 1
            else:
                imported += 1
            if old_key and old_key != ledger_key:
                ledger.pop(old_key, None)
            shutil.copy2(str(slsk_file), str(dst))
            ledger[ledger_key] = {
                "path":              str(dst),
                "path_win":          to_win(dst),
                "artist":            artist,
                "title":             title,
                "duration_ms":       duration or int((slsk_dur or 0) * 1000),
                "source":            "soulseek",
                "original_source":   old_entry.get("source", "soulseek"),
                "spotify_playlists": playlists or old_entry.get("spotify_playlists", []),
                "_spotify_id":       sp_id or old_entry.get("_spotify_id"),
                "spot":              spot or old_entry.get("spot"),
                "last_sync":         old_entry.get("last_sync"),
                "slsk_file":         str(slsk_file),
                "upgraded_at":       datetime.now().isoformat(),
            }
            ledger[ledger_key].update(_file_facts(dst))
            _absorb_raw_copies(ledger, ledger_key)
            save_ledger(ledger)
            print(f"  ✓  {'switched' if old_path else 'imported'}: {dst_fn}")
            processed.add(str(slsk_file))
        else:
            lib_key, lib_entry = _find_library_match(slsk_file.stem, ledger, own_folder=True)
            if lib_entry and lib_entry.get("source") == "ytdlp":
                _why = _unacceptable(slsk_file, lib_entry.get("title", ""),
                                     _expected_ms(lib_entry) / 1000, lib_entry.get("artist", ""))
                if _why:
                    logging.info(f"manual slsk file not swapped in ({_why}): {slsk_file.name}")
                    processed.add(str(slsk_file)); continue
                # ytdlp match — swap file, update path only, leave all other ledger fields as-is
                old_path = to_path(lib_entry["path"])
                new_name = old_path.stem + slsk_file.suffix
                new_dst  = NEW_AUDIO / new_name
                if not rekey_ok(ledger, lib_key, to_key(str(new_dst))):
                    logging.warning(f"not swapped in: {new_dst.name} is already another track's "
                                    f"file ({slsk_file.name})")
                    processed.add(str(slsk_file)); continue
                if old_path.exists():
                    BIN_DIR.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(old_path), str(BIN_DIR / old_path.name))
                shutil.copy2(str(slsk_file), str(new_dst))
                _relink_db(old_path, new_dst)
                new_key = to_key(str(new_dst))
                if new_key != lib_key:
                    ledger[new_key] = ledger.pop(lib_key)
                ledger[new_key]["path"]            = str(new_dst)
                ledger[new_key]["path_win"]        = to_win(new_dst)
                ledger[new_key]["source"]          = "soulseek"
                ledger[new_key]["original_source"] = "ytdlp"
                ledger[new_key]["slsk_file"]       = str(slsk_file)
                ledger[new_key]["upgraded_at"]     = datetime.now().isoformat()
                ledger[new_key].update(_file_facts(new_dst))
                _absorb_raw_copies(ledger, new_key)
                save_ledger(ledger)
                print(f"  ✓  replaced (manual slsk): {new_dst.name}")
                switched += 1
                processed.add(str(slsk_file))
                continue
            # Anything else in the Soulseek folder is the download stage's job: its
            # source-folder import (Cell 3.5) files it under the Spotify name, with the
            # same-song and same-audio checks. A second importer here added raw-named
            # copies of songs already in the library ('raxon-flow motion.mp3', 17 Oct).
            left_for_p00 += 1

    save_processed(processed)
    print(f"  Switched (ytdlp→slsk): {switched}")
    print(f"  Imported (manifest):   {imported}")
    print(f"  Left for the download stage's import: {left_for_p00}")
    print(f"  Skipped (already hq):  {skipped_hq}")
    print(f"  Skipped (stale):       {stale_skip}")
    return imported + switched

# ── slskd API ─────────────────────────────────────────────────────────────────
_slskd_down_warned = False

def _slskd_token() -> str | None:
    """Token for slskd's API: a session token when slskd's web login is on, "" when it
    is off (how STACKS launches it -- /session then answers an empty 401 while the API
    needs no token), None when slskd can't be reached. Same as pipeline_00."""
    global _slskd_down_warned
    try:
        r = requests.post(f"{SLSKD_URL}/api/v0/session",
                          json={"username": SLSKD_USER, "password": SLSKD_PASS},
                          timeout=10)
        if r.ok:
            tok = (r.json() or {}).get("token")
            if tok:
                return tok
    except Exception as e:
        logging.info(f"slskd login request failed ({e}); checking whether login is needed")
    try:
        r = requests.get(f"{SLSKD_URL}/api/v0/application", timeout=10)
        if r.ok:
            return ""
        problem = f"HTTP {r.status_code} (wrong Soulseek username/password in Settings?)"
    except Exception as e:
        problem = f"not reachable ({e.__class__.__name__})"
    logging.warning(f"slskd unavailable at {SLSKD_URL}: {problem}")
    if not _slskd_down_warned:
        _slskd_down_warned = True
        print(f"\n  ⚠  slskd isn't available at {SLSKD_URL}: {problem}. Is it running? "
              f"Soulseek is skipped this run.\n")
    return None


_slskd_down = False          # slskd went away during this run (stopped / crashed)


def _slskd_alive() -> bool:
    try:
        return requests.get(f"{SLSKD_URL}/api/v0/application", timeout=10).ok
    except Exception:
        return False


def _connection_lost(e: Exception) -> bool:
    """A connection error that slskd's own health check confirms: slskd is gone."""
    global _slskd_down
    if isinstance(e, (requests.ConnectionError, requests.Timeout)) and not _slskd_alive():
        _slskd_down = True
    return _slskd_down


def _slskd_headers(token: str | None) -> dict:
    return {"Authorization": f"Bearer {token}"} if token else {}

def _slskd_search(token: str, query: str) -> list:
    try:
        r = requests.post(f"{SLSKD_URL}/api/v0/searches",
                          json={"searchText": query},
                          headers=_slskd_headers(token),
                          timeout=10)
        search_id = r.json()["id"]
    except Exception as e:
        logging.warning(f"slskd search failed [{query}]: {e}")
        _connection_lost(e)
        return []

    for _ in range(SLSK_SEARCH_WAIT // 5 + 2):
        time.sleep(5)
        try:
            r = requests.get(f"{SLSKD_URL}/api/v0/searches/{search_id}",
                             headers=_slskd_headers(token),
                             timeout=10)
            if r.json().get("state", "").startswith("Completed"):
                break
        except Exception:
            pass

    try:
        r = requests.get(f"{SLSKD_URL}/api/v0/searches/{search_id}?includeResponses=true",
                         headers=_slskd_headers(token),
                         timeout=10)
        responses = r.json().get("responses", [])
    except Exception as e:
        logging.warning(f"slskd fetch failed [{query}]: {e}")
        return []

    return [c for c in slsk_match.parse_candidates(responses) if c["ext"] in CAND_EXTS]

def _load_json_dict(path: Path) -> dict:
    try:
        with open(path, encoding="utf-8-sig") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}

_peer_health = slsk_match.PeerHealth(
    {str(k): float(v) for k, v in _load_json_dict(SLSK_PEER_FLAGS).items()
     if isinstance(v, (int, float))}, now=time.time())

def _download(token: str, candidate: dict, expected_dur_s: float = 0) -> "Path | tuple | None":
    username = candidate["username"]
    filename = candidate["filename"]
    size     = candidate["size"]
    fn_clean = filename.split("\\")[-1]
    existing = [f for f in SLSK_DIR.rglob(f"{glob.escape(Path(fn_clean).stem)}*") if f.is_file()]
    if existing:
        return existing[0]
    _norm_stem = re.sub(r'^\d{1,2}[\s\-_.]+', '', Path(fn_clean).stem).lower().strip()
    existing_norm = [f for f in SLSK_DIR.rglob("*") if f.is_file()
                     and re.sub(r'^\d{1,2}[\s\-_.]+', '', f.stem).lower().strip() == _norm_stem]
    if existing_norm:
        logging.info(f"slskd already exists (norm): {existing_norm[0].name}")
        return existing_norm[0]
    try:
        r = requests.post(
            f"{SLSKD_URL}/api/v0/transfers/downloads/{username}",
            json=[{"filename": filename, "size": size}],
            headers=_slskd_headers(token),
            timeout=(5, 60),          # slskd answers once it has reached the peer
        )
        try:
            resp = r.json()
        except ValueError:
            resp = r.text
        if not isinstance(resp, dict):
            # slskd answers a refused enqueue (peer offline / unreachable) with a plain
            # message, not the usual object: 'Failed to connect to user futronic'
            logging.warning(f"slskd couldn't queue {fn_clean} from {username}: "
                            f"{str(resp)[:160]} (HTTP {r.status_code}; peer offline?)")
            return None
        items = (resp.get("enqueued") or []) + (resp.get("existing") or [])
        if not items:
            logging.warning(f"slskd enqueue empty response for {fn_clean} from {username}")
            return None
        dl_id = items[0]["id"]
    except Exception as e:
        logging.warning(f"slskd enqueue failed {fn_clean} from {username}: {e}")
        _connection_lost(e)
        return None
    try:
        record_download(DB_DIR, fn_clean)        # the download stage never imports it as "new"
    except OSError as e:
        logging.warning(f"could not record the download of {fn_clean}: {e}")
    if _peer_strikes[username] >= SLSK_PEER_MAX_STRIKES:
        logging.info(f"slskd parked without waiting ({_peer_strikes[username]} timeouts this run): {fn_clean} from {username}")
        return ("HOLD", fn_clean, username)
    poll_errors = 0
    for _ in range(SLSK_DL_TIMEOUT // 5):
        time.sleep(5)
        try:
            r = requests.get(f"{SLSKD_URL}/api/v0/transfers/downloads",
                             headers=_slskd_headers(token),
                             timeout=10)
            for u in r.json():
                for d in u.get("directories", []):
                    for f in d.get("files", []):
                        if f["id"] == dl_id:
                            state = f["state"]
                            if "Succeeded" in state:
                                matches = [mf for mf in SLSK_DIR.rglob(f"{glob.escape(Path(fn_clean).stem)}*") if mf.is_file()]
                                if not matches:
                                    return None
                                dur = _get_dur_s(matches[0])
                                if dur is not None and dur < MIN_DUR_S:
                                    if expected_dur_s > 0 and abs(dur - expected_dur_s) / max(expected_dur_s, 1) <= 0.20:
                                        pass  # genuinely short track confirmed by expected duration
                                    else:
                                        logging.warning(f"slskd rejected (too short {dur:.0f}s): {fn_clean}")
                                        matches[0].unlink(missing_ok=True)
                                        return None
                                if dur is not None and dur > MAX_DUR_S:
                                    logging.warning(f"slskd rejected (too long {dur:.0f}s): {fn_clean}")
                                    matches[0].unlink(missing_ok=True)
                                    return None
                                return matches[0]
                            elif any(s in state for s in ("Aborted", "Errored", "Rejected")):
                                why = f.get("exception") or ""
                                logging.warning(f"slskd {state}: {fn_clean} from {username}"
                                                + (f" ({why})" if why else ""))
                                if "Rejected" in state:
                                    _peer_health.rejected(username, why, now=time.time())
                                return None
                            elif "Queued, Remotely" in state:
                                place = f.get("placeInQueue", 0) or 0
                                if place > SLSK_QUEUE_POS_MAX:
                                    logging.warning(f"slskd high queue ({place}): {fn_clean} from {username} — holding")
                                    return ("HOLD", fn_clean, username)
            poll_errors = 0
        except Exception as e:
            logging.warning(f"slskd poll error: {e}")
            poll_errors += 1
            if poll_errors >= 3 and _connection_lost(e):
                return None
    logging.warning(f"slskd timeout: {fn_clean} from {username}")
    _peer_strikes[username] += 1
    return ("HOLD", fn_clean, username)

def _try_soulseek(artist: str, title: str, expected_dur_s: float = 0) -> "Path | tuple | None":
    """Same queries and checks as the download stage (slsk_match), but busy peers are
    allowed: MP3 320 > FLAC > WAV, then the shortest expected wait. A busy peer's
    transfer is parked (HOLD) and swapped in by the next run's harvest_hold. Peers
    that would take days (DJ-pool bots with 10,000+ queued uploads) are skipped."""
    global _slskd_down
    token = _slskd_token()
    if token is None:
        _slskd_down = True
        return "DOWN"
    _peer_health.new_track()
    flagged_before = len(_peer_health.flagged)
    bl = _load_blacklist()
    dur_ms = expected_dur_s * 1000

    def skip(c):
        return _peer_health.skip(c["username"]) or f"{c['username']}/{c['filename']}" in bl

    result_out = None
    for query in slsk_match.build_queries(artist, title):
        candidates = _slskd_search(token, query)
        usable, funnel, _busy = slsk_match.select(artist, title, candidates, dur_ms, skip=skip)
        logging.info(f"slskd [{query}]: " + slsk_match.funnel_text(
            len(candidates), len({c['username'] for c in candidates}), funnel, len(usable)))
        for c in usable:
            if skip(c):
                continue
            logging.info(f"slskd trying '{c['name']}' ({slsk_match.describe(c, dur_ms, title)}) "
                         f"from {c['username']}" + ("" if c["free_slot"] else f" (queue {c['queue_len']})"))
            result = _download(token, c, expected_dur_s)
            if _slskd_down:
                return "DOWN"
            if result is None:
                continue
            if isinstance(result, tuple) and result[0] == "HOLD":
                result_out = result
                break  # one queued item per track — harvest will pick it up
            why = _unacceptable(result, title, expected_dur_s, artist)
            if why:
                _stats["rejected"] += 1
                _add_blacklist(c["username"], c["filename"], why)
                continue
            result_out = result
            break
        if result_out is not None or usable:
            break
        if _slskd_down:
            return "DOWN"
    if len(_peer_health.flagged) != flagged_before:
        try:
            atomic_write_json(SLSK_PEER_FLAGS, _peer_health.flagged)
        except OSError as e:
            logging.warning(f"could not save {SLSK_PEER_FLAGS.name}: {e}")
    return result_out

# ── Main ──────────────────────────────────────────────────────────────────────
print(f"\n=== sp2slsk: Upgrade yt-dlp → Soulseek ===")

ledger = load_ledger()

if LEDGER.exists():
    _ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    shutil.copy2(str(LEDGER), str(BACKUP_DIR / f"sync_ledger_{_ts}.json"))
    _all_bk = sorted(BACKUP_DIR.glob("sync_ledger_*.json"), key=lambda f: f.stat().st_mtime)
    for _old in _all_bk[:-cfg.backup.retention]:
        _old.unlink()

try:
    seed_downloads(DB_DIR, LOG_DIR)          # first run: STACKS' own downloads from its logs
except OSError as e:
    logging.warning(f"could not build slsk_downloads.json: {e}")

print("\n── Harvesting completed holds ──")
progress(1, "Collecting finished downloads")
print(f"  Harvested: {harvest_hold(ledger)}")

print("\n── Harvesting new slsk files ──")
harvest_slsk_dir(ledger)
ledger = load_ledger()  # reload after harvest may have saved new entries

ytdlp_entries = {
    k: v for k, v in ledger.items()
    if v.get("source") == "ytdlp" and v.get("artist") and v.get("title")
    and to_path(v.get("path", "")).parent == NEW_AUDIO
}

print(f"\n── Upgrading ytdlp tracks ──")
print(f"  ytdlp entries: {len(ytdlp_entries)}")
print(f"  dry run:       {_args.dry_run}")
if _args.limit:
    print(f"  limit:         {_args.limit}")

upgraded = failed = skipped = queued = recent = 0
_check_by_ear = []          # long-version swaps worth a listen (names can't prove them)
_tried = _load_json_dict(TRIED_FILE)
_holds = load_hold()

def _save_tried():
    try:
        atomic_write_json(TRIED_FILE, _tried)
    except OSError as e:
        logging.warning(f"could not save {TRIED_FILE.name}: {e}")

def _ago(ts) -> str:
    h = (time.time() - float(ts)) / 3600
    return "less than an hour ago" if h < 1 else f"{h:.0f} h ago"

_processed = load_processed()

entries = list(ytdlp_entries.items())
if _args.limit:
    entries = entries[:_args.limit]

for n, (ledger_key, entry) in enumerate(entries, 1):
    artist   = entry["artist"]
    title    = entry["title"]
    old_path = to_path(entry["path"])

    progress(5 + 94 * (n - 1) / max(1, len(entries)), f"Searching {n}/{len(entries)}")
    print(f"  [{n}/{len(entries)}]  {artist} – {title}", end="", flush=True)

    if not old_path.exists():
        print(f"  → skipped (file missing)")
        skipped += 1; continue
    if entry.get("source") == "soulseek":
        print(f"  → already soulseek")
        skipped += 1; continue
    slsk_existing = next((
        f for f in SLSK_DIR.rglob("*")
        if f.suffix.lower() in AUDIO_EXTS
        and re.sub(r'^\d{1,2}[\s\-_.]+', '', f.stem).lower().strip()
           == re.sub(r'^\d{1,2}[\s\-_.]+', '', old_path.stem).lower().strip()
    ), None) if SLSK_DIR.exists() else None
    slsk_file = None
    if slsk_existing and str(slsk_existing) not in _processed:
        print(f"  → already in slsk dir, harvest will pick up")
        skipped += 1; continue
    if slsk_existing:
        # The folder harvest has already passed over this file (moktar - Bang, since
        # September): "harvest will pick up" never came true and the track was never
        # searched. Use it now when it is the right file, else search as usual.
        _why = _unacceptable(slsk_existing, title, _expected_ms(entry) / 1000, artist)
        if _why:
            logging.info(f"file in the Soulseek folder not used ({_why}): {slsk_existing.name}")
        elif not holder_of(ledger, slsk_existing):
            slsk_file = slsk_existing
    if f"{artist} - {title}" in _holds:
        print(f"  → waiting for a queued Soulseek download")
        skipped += 1; continue
    _t = _tried.get(ledger_key) or {}
    if (slsk_file is None and not _args.search_all
            and _t.get("matcher") == slsk_match.MATCHER_VERSION and _t.get("result") == "none"
            and time.time() - float(_t.get("ts", 0)) < TRIED_RETRY_HOURS * 3600):
        print(f"  → searched {_ago(_t['ts'])}, nothing found; searched again tomorrow")
        recent += 1; continue
    if _args.dry_run:
        print(f"  → dry run" + (f" (would use {slsk_file.name})" if slsk_file else ""))
        skipped += 1; continue

    if slsk_file is None:
        print("", flush=True)               # the search's log lines start on their own line
        slsk_file = _try_soulseek(artist, title, _expected_ms(entry) / 1000)
        if slsk_file == "DOWN" or _slskd_down:
            print(f"      → slskd stopped or isn't reachable")
            print(f"\n  ⚠  slskd went away during the run: the upgrade stops here. The remaining "
                  f"{len(entries) - n + 1} tracks are tried on the next run (start slskd first).")
            break
        _tried[ledger_key] = {"ts": time.time(), "matcher": slsk_match.MATCHER_VERSION,
                              "result": "none" if not slsk_file else
                                        "hold" if isinstance(slsk_file, tuple) else "found"}
        _save_tried()
    else:
        print(f"\n      using the file already in the Soulseek folder: {slsk_file.name}")

    if not slsk_file:
        print(f"      → no result")
        failed += 1; continue

    if isinstance(slsk_file, tuple) and slsk_file[0] == "HOLD":
        _, fn_clean, username = slsk_file
        hold = load_hold()
        hold[f"{artist} - {title}"] = {
            "slsk_filename": fn_clean,
            "username":      username,
            "ledger_key":    ledger_key,
            "queued_at":     datetime.now().isoformat(),
        }
        save_hold(hold)
        print(f"      → queued ({fn_clean})")
        queued += 1
        continue

    new_name   = old_path.stem + slsk_file.suffix
    new_dst    = NEW_AUDIO / new_name
    if not rekey_ok(ledger, ledger_key, to_key(str(new_dst))):
        logging.warning(f"not swapped in: {new_dst.name} is already another track's file")
        print(f"      → not swapped in: {new_dst.name} is already another track's file")
        skipped += 1; continue
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    shutil.move(str(old_path), str(BIN_DIR / old_path.name))
    shutil.copy2(str(slsk_file), str(new_dst))
    _relink_db(old_path, new_dst)
    new_key    = to_key(str(new_dst))
    entry_data = ledger.pop(ledger_key)
    entry_data["source"]          = "soulseek"
    entry_data["original_source"] = "ytdlp"
    entry_data["slsk_file"]       = str(slsk_file)
    entry_data["upgraded_at"]     = datetime.now().isoformat()
    entry_data["path"]            = str(new_dst)
    entry_data["path_win"]        = to_win(new_dst)
    entry_data.update(_file_facts(new_dst))
    ledger[new_key] = entry_data
    _absorb_raw_copies(ledger, new_key)
    save_ledger(ledger)
    _mark_processed(slsk_file)
    _processed.add(str(slsk_file))
    print(f"      ✓  ({slsk_file.name})")
    _exp = _expected_ms(entry_data) / 1000
    # An "(Extended Mix)" explains its length; a bare "05 - Storm.mp3" at 12 min doesn't.
    _labelled = bool(set(re.findall(r"[a-z]+", slsk_file.stem.lower())) & LENGTH_LABEL_WORDS)
    if _exp and not _labelled and (entry_data.get("duration_ms") or 0) / 1000 > 1.5 * _exp:
        _check_by_ear.append(f"{artist} - {title}: {entry_data['duration_ms'] / 60000:.1f} min "
                             f"vs Spotify {_exp / 60:.1f} min ({slsk_file.name})")
    upgraded += 1

print(f"\n── Summary ──")
print(f"  Upgraded:  {upgraded}")
print(f"  Queued:    {queued}   (parked on slow peers -- the next run's harvest picks them up)")
print(f"  No result: {failed}")
print(f"  Not searched again yet: {recent}   (searched in the last {TRIED_RETRY_HOURS} h -- "
      f"tick 'Search all again' to search them now)")
print(f"  Skipped:   {skipped}")
print(f"  Rejected:  {_stats['rejected']}   (wrong version / wrong length -- see sp2slsk.log)")
if _check_by_ear:
    print(f"\n  Check by ear: {len(_check_by_ear)} swapped in much longer than Spotify's version")
    for _l in _check_by_ear:
        print(f"    {_l}")
