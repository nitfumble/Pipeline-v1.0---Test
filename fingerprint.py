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
