"""Find library tracks that are the WRONG SONG -- not just another version of it --
and (with --apply) hand them to the yt-dlp -> Soulseek upgrade stage to be fetched again.

Wrong song, when either:
  * the Soulseek file it came from doesn't carry the song's title words
    (ATB 'Killer' <- Spiller 'Groovejet', 'Jack The Groove' <- '08 The Groove'), or
  * the file is under half or over twice Spotify's length (a whole DJ mix, a snippet).
Another version of the right song (extended / radio / club mix, a remix with the right
title) is listed as 'version differs -- kept' and never touched: the user decided so.

--apply sets source='ytdlp' (+ original_source, requeue_reason, requeued_at) on the
wrong-song entries, after a ledger backup. sp2slsk then searches them with the fixed
matcher; on success it bins the wrong file and swaps the right one in. Nothing is
deleted here.

Also read: db/name_mismatch_review.txt, where the download stage notes a source file
with the SAME AUDIO as a library file of another name. When the two names are
different songs ('1498618_Sandstorm_(Extended)' == 'Storm - Storm.mp3'), the library
file is the wrong song. db/content_dups.json entries made from a wrong file (the
Yesca compilation track kept 'Yesca - U + I' from ever downloading) are dropped.

Only entries in the library folder (paths.audio) are relabelled; others are listed.
Spotify lengths come from db/sp_metadata.json (by Spotify ID), file lengths from
music.db. Read-only without --apply.

    python tools/audit_wrong_files.py            # report -> db/wrong_files_report.txt
    python tools/audit_wrong_files.py --apply    # + relabel the wrong-song entries
"""
import argparse
import json
import re
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config import load                                    # noqa: E402
from dj_paths import atomic_write_json, to_key, to_path   # noqa: E402
from matching import conflicting_version                   # noqa: E402
import slsk_match                                          # noqa: E402


def _sp_durations(db_dir: Path) -> dict:
    try:
        d = json.load(open(db_dir / "sp_metadata.json", encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return {k: v.get("duration_ms") for k, v in (d.get("by_id") or {}).items()
            if isinstance(v, dict) and v.get("duration_ms")}


def _file_durations(music_db: Path) -> dict:
    try:
        con = sqlite3.connect(f"file:{music_db}?mode=ro", uri=True)
    except sqlite3.Error:
        return {}
    try:
        return {to_key(p): d for p, d in con.execute("select path, duration from tracks") if p and d}
    finally:
        con.close()


def _title_guess(stem: str) -> str:
    """The song part of a raw file name: no track number, the part after the last ' - '."""
    s = re.sub(r"^\(?\d{1,7}\)?[\s._-]+", "", stem.replace("_", " ")).strip()
    return s.rsplit(" - ", 1)[-1] if " - " in s else s


def mismatch_is_wrong_song(lib_entry: dict, lib_name: str, src_stem: str) -> bool:
    """Same audio, different names: is the library entry another SONG than the file?
    Both ways: the library title's words in the source name, and the source title's
    words in the library name ('Storm' is inside 'Sandstorm', but 'Sandstorm' isn't
    in 'Storm - Storm')."""
    title = lib_entry.get("title") or Path(lib_name).stem
    lib_text = f"{lib_entry.get('artist') or ''} {title} {Path(lib_name).stem}"
    return not (slsk_match.title_words_ok(title, src_stem)
                and slsk_match.title_words_ok(_title_guess(src_stem), lib_text))


def _name_mismatches(db_dir: Path) -> dict:
    """{library file name (lower): source file stem} from name_mismatch_review.txt."""
    out = {}
    try:
        for line in (db_dir / "name_mismatch_review.txt").read_text(encoding="utf-8").splitlines():
            parts = line.split("	")
            if len(parts) >= 3:
                out[parts[2].strip().lower()] = parts[1].strip().rsplit(".", 1)[0]
    except OSError:
        pass
    return out


def stale_content_dups(dups: dict) -> list:
    """content_dups.json keys whose recorded file isn't the track's song at all."""
    bad = []
    for sid, v in (dups or {}).items():
        track = Path(str((v or {}).get("track") or "")).stem
        f = re.split(r"[\\/]", str((v or {}).get("file") or ""))[-1].rsplit(".", 1)[0]
        if " - " in track and f and not slsk_match.title_words_ok(track.split(" - ", 1)[1], f):
            bad.append(sid)
    return bad


def classify(entry: dict, sp_ms, file_s):
    """('wrong' | 'version' | None, [reasons])"""
    title, artist = entry.get("title") or "", entry.get("artist") or ""
    wrong, version = [], []
    src = entry.get("slsk_file") or ""
    if src and title:
        stem = re.split(r"[\\/]", src)[-1].rsplit(".", 1)[0]
        if not slsk_match.title_words_ok(title, stem):
            wrong.append(f"source file '{stem}' lacks the title words")
        elif conflicting_version(title, stem):
            version.append(f"source file '{stem}' names another version")
    if sp_ms and file_s:
        ratio = file_s * 1000 / sp_ms
        if ratio < 0.5 or ratio > 2.0:
            wrong.append(f"file {file_s:.0f}s vs Spotify {sp_ms / 1000:.0f}s (mix / snippet)")
        elif not slsk_match.length_ok(file_s, sp_ms):
            version.append(f"file {file_s:.0f}s vs Spotify {sp_ms / 1000:.0f}s")
    if wrong:
        return "wrong", wrong + version
    if version:
        return "version", version
    return None, []


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true", help="relabel wrong-song entries for re-download")
    ap.add_argument("--exclude", action="append", default=[], metavar="TEXT",
                    help="leave out wrong-song entries whose 'Artist - Title' contains TEXT "
                         "(case-insensitive; repeatable), e.g. --exclude 'Otis'")
    args = ap.parse_args()
    excl = [x.lower() for x in args.exclude]

    cfg = load()
    ledger_path = Path(cfg.paths.ledger)
    ledger = json.load(open(ledger_path, encoding="utf-8-sig"))
    sp = _sp_durations(Path(cfg.paths.db))
    fd = _file_durations(Path(cfg.paths.music_db))
    audio = Path(cfg.paths.audio)

    mism = _name_mismatches(Path(cfg.paths.db))
    wrong, version = [], []
    for key, e in ledger.items():
        if e.get("source") not in ("soulseek", "manual"):
            continue
        sp_ms = sp.get(e.get("_spotify_id") or e.get("spotify_track_id") or "")
        kind, why = classify(e, sp_ms, fd.get(to_key(e.get("path", ""))))
        lib_name = to_path(e.get("path", "") or key).name
        src = mism.get(lib_name.lower())
        if src:
            if mismatch_is_wrong_song(e, lib_name, src):
                kind = "wrong"
                why = [f"holds the same audio as '{src}' (a different song)"] + why
            elif kind is None:
                kind, why = "version", [f"holds the same audio as '{src}'"]
        if kind == "wrong" and any(x in f"{e.get('artist')} - {e.get('title')}".lower() for x in excl):
            kind, why = "version", ["excluded by you (--exclude)"] + why
        if kind == "wrong":
            wrong.append((key, e, why))
        elif kind == "version":
            version.append((key, e, why))

    out = Path(cfg.paths.db) / "wrong_files_report.txt"
    lines = [f"STACKS wrong-file audit  {datetime.now():%Y-%m-%d %H:%M}",
             f"Spotify lengths known for {len(sp)} tracks (db/sp_metadata.json); file lengths from music.db.", "",
             f"WRONG SONG -- {len(wrong)} track(s){' (relabelled for re-download)' if args.apply else ''}:"]
    for _k, e, why in sorted(wrong, key=lambda x: (x[1].get('artist') or '').lower()):
        far = "" if to_path(e.get("path", "")).parent == audio else "   [not in the library folder: the upgrade stage skips it]"
        lines.append(f"  {e.get('artist')} - {e.get('title')}   ({e.get('source')})   {to_path(e.get('path','')).name}{far}")
        lines += [f"      - {w}" for w in why]
    lines += ["", f"VERSION DIFFERS -- kept as they are -- {len(version)} track(s):"]
    for _k, e, why in sorted(version, key=lambda x: (x[1].get('artist') or '').lower()):
        lines.append(f"  {e.get('artist')} - {e.get('title')}   ({e.get('source')})   {'; '.join(why)}")
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"{len(wrong)} wrong song(s), {len(version)} other version(s) kept -> {out}")

    cd_path = Path(cfg.paths.db) / "content_dups.json"
    try:
        cdups = json.load(open(cd_path, encoding="utf-8-sig"))
    except (OSError, ValueError):
        cdups = {}
    stale = stale_content_dups(cdups)
    if stale:
        print(f"{len(stale)} content_dups.json entr(ies) made from a wrong file: "
              + ", ".join(Path(str(cdups[s].get('track'))).stem for s in stale))
    if args.apply and stale:
        for sid in stale:
            cdups.pop(sid, None)
        atomic_write_json(cd_path, cdups)
        print("  removed: those tracks are downloaded again on the next run.")

    wrong_here = [w for w in wrong if to_path(w[1].get("path", "")).parent == audio]
    if args.apply and len(wrong_here) < len(wrong):
        print(f"{len(wrong) - len(wrong_here)} wrong song(s) outside the library folder are only reported.")
    wrong = wrong_here
    if args.apply and wrong:
        bk = Path(cfg.paths.backups) / f"sync_ledger_{datetime.now():%Y%m%d_%H%M%S}_before_wrong_files.json"
        bk.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ledger_path, bk)
        now = datetime.now().isoformat(timespec="seconds")
        for key, e, why in wrong:
            ent = ledger[key]
            ent["original_source"] = ent.get("source")
            ent["source"] = "ytdlp"
            ent["requeue_reason"] = "; ".join(why)
            ent["requeued_at"] = now
        atomic_write_json(ledger_path, ledger)
        print(f"relabelled {len(wrong)} entr(ies) as 'ytdlp' (ledger backup: {bk.name}). "
              "Run the 'yt-dlp -> Soulseek' upgrade stage to fetch the right files.")


if __name__ == "__main__":
    main()
