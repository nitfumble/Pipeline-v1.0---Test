#!/usr/bin/env python3
"""audit_library.py -- READ-ONLY report of library files that hold the same audio.

Groups ledger entries by Chromaprint fingerprint (computing it for entries that
never stored one) and writes db/audit_report.txt with two sections:

  NAME MISMATCH   same audio under names that do not fit each other. One of the
                  files is mis-named (an old title-matching bug filed raw files
                  under the wrong Spotify track: 'Viikatory - ID.flac' holding a
                  4am Kru remix). These need a human decision.
  DUPLICATES      same audio, names fit: plain duplicates, usually one of them
                  a raw 'manual import' that can be binned.

Nothing is renamed, moved or written to the ledger -- the report is the only output.

Run inside WSL with the pipeline venv:
    python tools/audit_library.py
"""
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import load                       # noqa: E402
from dj_paths import to_path                  # noqa: E402
from fingerprint import fingerprint_file      # noqa: E402
from matching import folder_match_ok          # noqa: E402
import json                                   # noqa: E402

cfg = load()
LEDGER = Path(cfg.paths.ledger)
REPORT = Path(cfg.paths.db) / "audit_report.txt"
FP_LEN = cfg.download.fingerprint_len

with open(LEDGER, encoding="utf-8-sig") as f:
    ledger = json.load(f)

print(f"Ledger entries: {len(ledger)}")
groups = defaultdict(list)       # fingerprint -> [(key, entry, path)]
missing = computed = 0
items = list(ledger.items())
for i, (key, entry) in enumerate(items, 1):
    path = to_path(entry.get("path") or key)
    if not path.exists():
        missing += 1
        continue
    fp = entry.get("fingerprint")
    if not fp:
        fp = fingerprint_file(path, FP_LEN)
        computed += 1
        if computed % 50 == 0:
            print(f"  fingerprinted {computed} files without a stored fingerprint ({i}/{len(items)}) ...", flush=True)
    if fp:
        groups[fp].append((key, entry, path))

dups = [g for g in groups.values() if len(g) > 1]


def _fits(a, b) -> bool:
    """Does entry a's (artist, title) fit file b's name?"""
    return folder_match_ok(a[1].get("artist", ""), a[1].get("title", ""), b[2].stem, check_version=False)


mismatch, plain = [], []
for g in dups:
    ok = all(_fits(a, b) or _fits(b, a) for i, a in enumerate(g) for b in g[i + 1:])
    (plain if ok else mismatch).append(g)


def _line(item) -> str:
    key, entry, path = item
    return (f"    {path.name}   [{entry.get('source', '?')}"
            f"{', needs_review' if entry.get('flag') == 'needs_review' else ''}]")


out = [f"STACKS library audit  {datetime.now():%Y-%m-%d %H:%M}",
       f"ledger entries {len(ledger)}  |  files missing {missing}  |  fingerprints computed here {computed}",
       f"groups of identical audio: {len(dups)}  (name mismatch {len(mismatch)}, plain duplicates {len(plain)})",
       "", "=" * 78, "NAME MISMATCH -- same audio, names do not fit: one is mis-named", "=" * 78]
for g in sorted(mismatch, key=lambda g: g[0][2].name.lower()):
    out.append("  same audio:")
    out.extend(_line(x) for x in g)
out += ["", "=" * 78, "DUPLICATES -- same audio, names fit: candidates to bin", "=" * 78]
for g in sorted(plain, key=lambda g: g[0][2].name.lower()):
    out.append("  same audio:")
    out.extend(_line(x) for x in g)

REPORT.write_text("\n".join(out) + "\n", encoding="utf-8")
print(f"Groups of identical audio: {len(dups)}  (name mismatch {len(mismatch)}, plain duplicates {len(plain)})")
print(f"Report: {REPORT}")
