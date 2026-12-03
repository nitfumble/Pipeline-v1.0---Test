#!/usr/bin/env python3
"""dedupe_library.py -- one song, one file in the library audio folder.

Finds songs that are in paths.audio more than once (same Spotify ID, the same file
name in another spelling -- 'raxon-flow motion.mp3' / 'Raxon - Flow Motion.mp3' --
or the same fingerprint) and keeps one copy:

  * two files only count as the same song when their lengths agree (max 2 s / 1 %)
    AND they hold the same audio (identical bytes, identical fingerprint, or a raw
    fingerprint match for mp3 vs flac). A radio edit and the extended mix share
    their first minutes, so the length check is what keeps both.
  * keeper: the copy with Rekordbox cue points; otherwise MP3 320 > FLAC > WAV >
    other MP3; a YouTube copy always loses; then the copy linked to Spotify.
  * the other copy goes to bin/ (never deleted). Its ledger entry is merged into
    the keeper's (Spotify ID, tag-list memberships, ...) and removed; its music.db
    rows are dropped (or moved to the keeper when the keeper has none yet).
  * keeper files are not renamed, so Rekordbox keeps their cues. Rekordbox shows
    the binned copies as missing files.

Files outside paths.audio (e.g. a production library also in this ledger) are
reported, never touched.

Dry run by default (report only: db/dedupe_report.txt). Inside WSL, pipeline venv:
    python tools/dedupe_library.py
    python tools/dedupe_library.py --apply
"""
import argparse
import filecmp
import json
import re
import shutil
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import load                                        # noqa: E402
from dj_paths import to_path, to_key, atomic_write_json, db_relink_track   # noqa: E402
from fingerprint import same_audio                             # noqa: E402
from matching import name_key                                  # noqa: E402
from library_merge import merge_entry                          # noqa: E402

# ── pure helpers (unit-tested) ────────────────────────────────────────────────
def durations_agree(a_ms, b_ms) -> bool:
    if not a_ms or not b_ms:
        return True
    return abs(a_ms - b_ms) <= max(2000, 0.01 * max(a_ms, b_ms))


def quality_tier(source: str, ext: str, bitrate_kbps: int) -> int:
    """Lower is better: MP3 320 > FLAC > WAV/AIFF > other MP3 > anything else; a
    YouTube download is always last."""
    if source == "ytdlp":
        return 9
    ext = ext.lower().lstrip(".")
    if ext == "mp3":
        return 0 if (bitrate_kbps or 0) >= 320 else 3
    return {"flac": 1, "wav": 2, "aiff": 2, "aif": 2}.get(ext, 4)


def keeper_order(c: dict) -> tuple:
    """Sort key for the copies of one song; the first one is kept.
    c: {key, entry, path, cues, bitrate}"""
    e = c["entry"]
    return (0 if c.get("cues") else 1,
            quality_tier(e.get("source", ""), c["path"].suffix, c.get("bitrate") or 0),
            0 if e.get("_spotify_id") else 1,
            0 if e.get("source") != "manual" else 1,
            1 if raw_name(c["path"].stem) else 0,
            str(c["path"]).lower())


def raw_name(stem: str) -> bool:
    """A file name straight from a download ('9. Adlas - Sandbox', 'neida-wetlands',
    '(03) - Lil' Kleine …') rather than STACKS's 'Artist - Title'."""
    return bool(re.match(r"^\(?\d{1,4}\)?[\s.\-_]", stem) or " - " not in stem or stem == stem.lower())


class _UF:
    def __init__(self):
        self.p = {}

    def find(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        self.p[self.find(a)] = self.find(b)


def candidate_groups(items: dict) -> list:
    """items: {key: entry}. Keys grouped by Spotify ID, name key or fingerprint."""
    uf = _UF()
    by = defaultdict(list)
    for k, e in items.items():
        uf.find(k)
        if e.get("_spotify_id"):
            by[("sp", e["_spotify_id"])].append(k)
        nk = name_key(to_path(e.get("path") or k).stem)
        if nk:
            by[("nk", nk)].append(k)
        if e.get("fingerprint"):
            by[("fp", e["fingerprint"])].append(k)
        if e.get("slsk_file"):         # imported twice from the same Soulseek file
            by[("src", Path(str(e["slsk_file"]).replace("\\", "/")).name.lower())].append(k)
    for ks in by.values():
        for k in ks[1:]:
            uf.union(ks[0], k)
    groups = defaultdict(list)
    for k in items:
        groups[uf.find(k)].append(k)
    return [sorted(g) for g in groups.values() if len(g) > 1]


# ── I/O helpers ───────────────────────────────────────────────────────────────
def _audio_facts(path: Path) -> tuple:
    try:
        from mutagen import File as MF
        m = MF(str(path))
        if m is not None and m.info:
            return int((m.info.length or 0) * 1000), int((getattr(m.info, "bitrate", 0) or 0) / 1000)
    except Exception:                          # noqa: BLE001
        pass
    return 0, 0


def _same_tail(pa: Path, pb: Path, n: int = 512 * 1024) -> bool:
    """Same audio data with different tags in front: the last half MB (minus a
    possible 128-byte ID3v1 tag) is byte-identical. fpcalc can't read some of these."""
    try:
        sa, sb = pa.stat().st_size, pb.stat().st_size
        if min(sa, sb) < 2 * n or pa.suffix.lower() != pb.suffix.lower():
            return False
        with open(pa, "rb") as fa, open(pb, "rb") as fb:
            fa.seek(sa - n - 128)
            fb.seek(sb - n - 128)
            return fa.read(n) == fb.read(n)
    except OSError:
        return False


def _same_file_audio(a: dict, b: dict) -> str | None:
    """Why two copies are the same audio, or None."""
    if not durations_agree(a["dur"], b["dur"]):
        return None
    if a["path"].stat().st_size == b["path"].stat().st_size and filecmp.cmp(a["path"], b["path"], shallow=False):
        return "identical file"
    if _same_tail(a["path"], b["path"]):
        return "same file, only the tags differ"
    fa, fb = a["entry"].get("fingerprint"), b["entry"].get("fingerprint")
    if fa and fb and fa == fb:
        return "same fingerprint"
    if same_audio(a["path"], b["path"]):
        return "same audio (other format/encode)"
    return None


def _rb_cues(cfg) -> dict:
    """{track key: number of cue points} from a read-only copy of master.db; {} when
    Rekordbox isn't available (the quality rule decides alone then)."""
    try:
        import rb_safety
        from sqlalchemy import text
        out = defaultdict(int)
        with rb_safety.open_readonly(rb_safety._master_db(cfg)) as db:
            rows = db.session.execute(text(
                "SELECT c.FolderPath, COUNT(q.ID) FROM djmdContent c JOIN djmdCue q ON q.ContentID = c.ID "
                "WHERE COALESCE(c.rb_local_deleted,0)=0 AND COALESCE(q.rb_local_deleted,0)=0 "
                "GROUP BY c.FolderPath")).fetchall()
        for fp, n in rows:
            out[to_key(fp)] += int(n or 0)
        return dict(out)
    except Exception as e:                     # noqa: BLE001
        print(f"  (Rekordbox cue points not read: {e}; keeping by quality only)")
        return {}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true", help="bin the extra copies and fix the ledger")
    args = ap.parse_args(argv)

    cfg = load()
    audio_root = to_key(str(cfg.paths.audio)).rstrip("/") + "/"
    ledger_path = Path(cfg.paths.ledger)
    ledger = json.loads(ledger_path.read_text(encoding="utf-8-sig"))

    inside, outside = {}, {}
    for k, e in ledger.items():
        p = to_path(e.get("path") or k)
        if not p.exists():
            continue
        (inside if to_key(str(p)).startswith(audio_root) else outside)[k] = e

    cues = _rb_cues(cfg)
    merges, kept, report_only = [], [], []
    for g in candidate_groups(inside):
        cs = []
        for k in g:
            p = to_path(ledger[k].get("path") or k)
            dur, br = _audio_facts(p)
            cs.append({"key": k, "entry": ledger[k], "path": p, "dur": dur or ledger[k].get("duration_ms") or 0,
                       "bitrate": br, "cues": cues.get(to_key(str(p)), 0)})
        # confirmed-same sub-groups
        uf, why = _UF(), {}
        for i in range(len(cs)):
            for j in range(i + 1, len(cs)):
                w = _same_file_audio(cs[i], cs[j])
                if w:
                    uf.union(i, j)
                    why[(i, j)] = w
        subs = defaultdict(list)
        for i in range(len(cs)):
            subs[uf.find(i)].append(i)
        for idx in subs.values():
            if len(idx) < 2:
                continue
            members = sorted((cs[i] for i in idx), key=keeper_order)
            reason = next((w for (i, j), w in why.items() if i in idx and j in idx), "")
            merges.append((members[0], members[1:], reason))
        if any(len(idx) == 1 for idx in subs.values()):
            kept.append(cs)            # at least one copy is a different recording/length
    for g in candidate_groups(outside):
        report_only.append(g)

    # ── report ──
    lines = [f"dedupe_library -- {datetime.now():%Y-%m-%d %H:%M}  ({'APPLIED' if args.apply else 'dry run'})",
             f"library folder: {cfg.paths.audio}", ""]
    lines.append(f"SAME SONG, ONE COPY KEPT ({sum(len(l) for _, l, _ in merges)} extra copies)")
    for keep, losers, reason in merges:
        lines.append(f"  keep  {keep['path'].name}"
                     + (f"   [{keep['cues']} cue points]" if keep["cues"] else ""))
        for l in losers:
            lines.append(f"   bin  {l['path'].name}   ({reason}"
                         + (f"; {l['cues']} cue points" if l["cues"] else "") + ")")
    lines += ["", "SAME NAME OR SPOTIFY ID, BUT DIFFERENT AUDIO OR LENGTH -- all kept (check by ear)"]
    for grp in kept:
        lines.append("  " + "  |  ".join(f"{c['path'].name} ({c['dur'] / 1000:.0f}s)" for c in grp))
    lines += ["", f"OUTSIDE THE LIBRARY FOLDER -- reported only ({len(report_only)} groups)"]
    for g in report_only:
        lines.append("  " + "  |  ".join(to_path(ledger[k].get("path") or k).name for k in g))
    report = Path(cfg.paths.db) / "dedupe_report.txt"
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines[:4 + sum(1 + len(l) for _, l, _ in merges)]))
    print(f"\n  {len(merges)} songs with extra copies, {len(kept)} groups kept as different, "
          f"{len(report_only)} groups outside the library folder.  Report: {report}")

    if not args.apply or not merges:
        if not args.apply:
            print("  Dry run: nothing changed. Run with --apply to bin the extra copies.")
        return 0

    # ── apply ──
    ts = f"{datetime.now():%Y%m%d_%H%M%S}"
    bdir = Path(cfg.paths.backups)
    bdir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ledger_path, bdir / f"sync_ledger_{ts}_before_dedupe.json")
    mdb = Path(cfg.paths.music_db)
    if mdb.exists():
        (bdir / "music_db").mkdir(parents=True, exist_ok=True)
        shutil.copy2(mdb, bdir / "music_db" / f"{mdb.stem}_{ts}_before_dedupe.db")
    bin_dir = Path(cfg.paths.bin)
    bin_dir.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(mdb)) if mdb.exists() else None
    moved = 0
    try:
        for keep, losers, _reason in merges:
            for l in losers:
                dst = bin_dir / l["path"].name
                n = 2
                while dst.exists():
                    dst = bin_dir / f"{l['path'].stem} ({n}){l['path'].suffix}"
                    n += 1
                shutil.move(str(l["path"]), str(dst))
                ledger[keep["key"]] = merge_entry(ledger[keep["key"]], ledger[l["key"]], str(l["path"]))
                ledger.pop(l["key"], None)
                if con is not None:
                    with con:
                        db_relink_track(con, l["path"], keep["path"])
                moved += 1
                atomic_write_json(ledger_path, ledger)        # after every file: crash-safe
    finally:
        if con is not None:
            con.close()
    print(f"  Applied: {moved} extra copies moved to {bin_dir}; ledger and music.db updated "
          f"(backups: sync_ledger_{ts}_before_dedupe.json, music_db/{mdb.stem}_{ts}_before_dedupe.db).")
    print("  Rekordbox lists the binned copies as missing files; remove them there.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
