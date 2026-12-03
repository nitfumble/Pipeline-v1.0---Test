"""Chromaprint content fingerprint via fpcalc -- the one implementation shared by
pipeline_00_download.py and sp2slsk.py.

Identity for exact-duplicate detection: the same audio twice gives the identical
string; a different encode of the same song gives a different one (near-duplicates
are the embedding pass's job). Free of config and pipeline state so it can be
imported anywhere; callers pass `length` (config download.fingerprint_len, 0 = the
whole file)."""
import logging
import subprocess
from pathlib import Path


def fingerprint_file(path, length: int = 0, timeout: int = 60) -> str | None:
    """FINGERPRINT string for `path`, or None if fpcalc is missing/fails."""
    path = Path(path)
    try:
        out = subprocess.run(
            ["fpcalc", "-length", str(length), str(path)],
            capture_output=True, text=True, timeout=timeout,
        )
        for line in out.stdout.splitlines():
            if line.startswith("FINGERPRINT="):
                return line.split("=", 1)[1].strip() or None
    except Exception as e:
        logging.warning(f"fpcalc failed for {path.name}: {e}")
    return None


def raw_fingerprint(path, length: int = 120, timeout: int = 60) -> list | None:
    """fpcalc -raw: the fingerprint as 32-bit integers (about 8 per second)."""
    path = Path(path)
    try:
        out = subprocess.run(["fpcalc", "-raw", "-length", str(length), str(path)],
                             capture_output=True, text=True, timeout=timeout)
        for line in out.stdout.splitlines():
            if line.startswith("FINGERPRINT="):
                vals = line.split("=", 1)[1].strip()
                return [int(v) & 0xFFFFFFFF for v in vals.split(",") if v.strip()] or None
    except Exception as e:
        logging.warning(f"fpcalc -raw failed for {path.name}: {e}")
    return None


def raw_similarity(a: list, b: list, max_shift: int = 12) -> float:
    """1 - bit error rate of the best alignment (encoders add a little delay)."""
    best = 0.0
    for shift in range(-max_shift, max_shift + 1):
        x, y = (a[shift:], b) if shift >= 0 else (a, b[-shift:])
        n = min(len(x), len(y))
        if n < 40:                                   # < ~5 s overlap says nothing
            continue
        diff = sum(bin(x[i] ^ y[i]).count("1") for i in range(n))
        best = max(best, 1 - diff / (32 * n))
    return best


# Measured on the library (1 Dec 2026): mp3/flac of one master 0.85-0.98, identical
# 1.0, different songs 0.53-0.61. A radio edit scores 1.0 over its first two minutes
# too -- callers must also compare durations.
SAME_AUDIO_MIN = 0.80


def same_audio(path_a, path_b, length: int = 120) -> bool:
    """Do two files hold the same recording, even in different formats (mp3 vs
    flac)? The exact fingerprint string differs between encodes; the raw
    fingerprints still match bit for bit apart from a few percent."""
    a, b = raw_fingerprint(path_a, length), raw_fingerprint(path_b, length)
    if not a or not b:
        return False
    return raw_similarity(a, b) >= SAME_AUDIO_MIN
