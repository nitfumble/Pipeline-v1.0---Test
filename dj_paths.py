#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dj_paths.py
===========
THE single source of truth for path handling across every pipeline script.

Three physical forms exist and can't be collapsed into one string:
  - POSIX  /mnt/e/Music Library/audio/x.mp3   ← WSL needs this to open files
  - WIN    E:\\Music Library\\audio\\x.mp3      ← Rekordbox / M3U need this
  - KEY    e:/music library/audio/x.mp3       ← the ledger's canonical identity

Every other script used to re-implement these conversions slightly differently
(_norm, _root, _norm_path, inline win-conversion) — and they disagreed, which is
what caused ghosts, orphans, and dedup misses. From now on:

    from dj_paths import to_key, to_posix, to_path, to_win, db_variants

and never write a path conversion by hand again. All functions are idempotent and
accept any of the three forms as input.

  to_key(p)   -> canonical ledger KEY (lowercased, drive-letter, forward slashes)
  to_posix(p) -> POSIX string for the filesystem (case preserved)
  to_path(p)  -> pathlib.Path that resolves on this filesystem (== Path(to_posix(p)))
  to_win(p)   -> Windows string for Rekordbox / M3U (case preserved)
  db_variants(p) -> every string a DB `path` column might hold, for matching
                    during the migration period (deletes/queries try all of them)
"""
from pathlib import Path
import json, os, re, subprocess


def _is_mnt_drive(s: str) -> bool:
    """True for '/mnt/<letter>' and '/mnt/<letter>/...' (a Windows drive as WSL
    sees it) -- but not '/mnt/wsl', '/mnt/wslg' and friends."""
    return (s.startswith("/mnt/") and len(s) >= 6 and s[5].isalpha()
            and (len(s) == 6 or s[6] == "/"))


def to_key(p) -> str:
    """Canonical ledger key. Lowercased so lookups are case-insensitive.
       /mnt/e/Music Library/x.mp3 -> e:/music library/x.mp3
       E:\\Music Library\\x.mp3    -> e:/music library/x.mp3  (idempotent)"""
    s = str(p).replace("\\", "/")
    if _is_mnt_drive(s):
        parts = s.split("/", 3)
        s = parts[2] + ":/" + (parts[3] if len(parts) > 3 else "")
    return s.lower()


def to_posix(p) -> str:
    """Filesystem form for WSL. Case PRESERVED (/mnt is case-sensitive).
       e:/x -> /mnt/e/x ;  E:\\x -> /mnt/e/x ;  /mnt/e/x -> unchanged"""
    s = str(p).replace("\\", "/")
    if len(s) > 1 and s[1] == ":":
        s = "/mnt/" + s[0].lower() + s[2:]
    return s


def to_path(p) -> Path:
    """A Path that actually resolves on this (WSL) filesystem."""
    return Path(to_posix(p))


def to_win(p) -> str:
    """Windows form for Rekordbox / M3U. Case PRESERVED.
       /mnt/e/x -> E:\\x ;  e:/x -> E:\\x ;  E:\\x -> unchanged"""
    s = str(p).replace("\\", "/")
    if _is_mnt_drive(s):
        s = s[5].upper() + ":" + (s[6:] or "/")       # bare '/mnt/d' -> 'D:\'
    elif len(s) > 1 and s[1] == ":":
        s = s[0].upper() + s[1:]
    return s.replace("/", "\\")


# ── Windows user folders, as seen from WSL ───────────────────────────────────
# The server runs as the WSL user (e.g. 'bart', $HOME=/home/bart), which has
# nothing to do with the Windows user ('bart_', C:\Users\bart_). Anything that
# should point at the person's Windows folders therefore has to ask Windows;
# Path.home() / $USER would be wrong (and invisible from Explorer).
_WIN_FOLDERS = None
_WIN_PATH_RE = re.compile(r"^[A-Za-z]:\\|^\\\\")     # 'C:\...' or a UNC path


def is_wsl() -> bool:
    try:
        return "microsoft" in Path("/proc/version").read_text().lower()
    except OSError:
        return False


_LOOPBACK_RE = re.compile(r"//(127\.0\.0\.1|localhost)(?=[:/]|$)", re.I)


def wsl_host_ip() -> str:
    """The Windows host's IP as seen from a WSL2 VM in NAT mode (the default gateway);
    '' outside WSL or when it can't be read."""
    if not is_wsl():
        return ""
    try:
        out = subprocess.run(["ip", "route", "show", "default"], capture_output=True,
                             text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0] == "default" and parts[1] == "via":
            return parts[2]
    return ""


def windows_service_urls(url: str) -> list:
    """Candidate URLs for a service running on Windows (slskd). From WSL2 in NAT mode
    Windows' 127.0.0.1 is NOT reachable -- only the host IP is; in mirrored mode
    127.0.0.1 works. So a loopback URL gets the host-IP form as a second candidate."""
    cands = [url]
    if _LOOPBACK_RE.search(url or ""):
        ip = wsl_host_ip()
        if ip:
            cands.append(_LOOPBACK_RE.sub("//" + ip, url, count=1))
    return cands


def reachable_service_url(url: str, probe: str = "/", timeout: float = 2.0):
    """First candidate from windows_service_urls() that answers HTTP at all (any status,
    e.g. 401, counts as 'up'); None when nothing answers."""
    import urllib.request, urllib.error
    for cand in windows_service_urls(url):
        try:
            urllib.request.urlopen(cand.rstrip("/") + probe, timeout=timeout).close()
            return cand
        except urllib.error.HTTPError:
            return cand
        except Exception:
            continue
    return None


def _run_win(args, timeout=8) -> str:
    """Run a Windows executable from WSL; stdout as text ('' on any failure)."""
    try:
        r = subprocess.run(args, capture_output=True, timeout=timeout, cwd="/mnt/c")
    except (OSError, subprocess.SubprocessError):
        return ""
    if r.returncode != 0:
        return ""
    return r.stdout.decode("utf-8", errors="replace").replace("\ufeff", "")


def windows_known_folders() -> dict:
    """{'music','documents','desktop','downloads','profile'} -> Windows paths
    ('C:\\Users\\<name>\\Music', ...). Missing keys = couldn't be determined.
    Honours redirected folders (OneDrive "Music" etc.). Cached for the process."""
    global _WIN_FOLDERS
    if _WIN_FOLDERS is not None:
        return _WIN_FOLDERS
    out = {}
    if is_wsl():
        script = ("$e = New-Object System.Text.UTF8Encoding $false; [Console]::OutputEncoding = $e; "
                  "'music=' + [Environment]::GetFolderPath('MyMusic'); "
                  "'documents=' + [Environment]::GetFolderPath('MyDocuments'); "
                  "'desktop=' + [Environment]::GetFolderPath('Desktop'); "
                  "'profile=' + [Environment]::GetFolderPath('UserProfile')")
        text = _run_win(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script])
        for line in text.splitlines():
            key, _, val = line.partition("=")
            val = val.strip()
            if key in ("music", "documents", "desktop", "profile") and _WIN_PATH_RE.match(val):
                out[key] = val
        if "profile" not in out:
            # PowerShell unavailable: ask cmd.exe, then fall back to the only profile on disk.
            val = (_run_win(["cmd.exe", "/c", "echo %USERPROFILE%"]).strip().splitlines() or [""])[-1].strip()
            if _WIN_PATH_RE.match(val):
                out["profile"] = val
            else:
                try:
                    skip = {"public", "default", "default user", "all users"}
                    users = [d.name for d in Path("/mnt/c/Users").iterdir()
                             if d.is_dir() and d.name.lower() not in skip and not d.name.startswith(".")]
                    if len(users) == 1:
                        out["profile"] = "C:\\Users\\" + users[0]
                except OSError:
                    pass
        prof = out.get("profile")
        if prof:
            out.setdefault("music", prof + "\\Music")
            out.setdefault("documents", prof + "\\Documents")
            out.setdefault("desktop", prof + "\\Desktop")
            out["downloads"] = prof + "\\Downloads"
    else:
        home = Path.home()
        out = {"music": str(home / "Music"), "documents": str(home / "Documents"),
               "desktop": str(home / "Desktop"), "downloads": str(home / "Downloads"),
               "profile": str(home)}
    _WIN_FOLDERS = out
    return out


def windows_music_dir() -> str:
    """The person's Windows Music folder, e.g. 'C:\\Users\\<name>\\Music' ('' if unknown).
    Default for the library folder prompt."""
    return windows_known_folders().get("music", "")


def db_variants(p) -> list:
    """Every string form a DB row's `path` column might use, de-duped, ordered.
       Use during the transition while the DB may hold mixed conventions."""
    posix = to_posix(p)
    win_b = to_win(p)
    win_f = win_b.replace("\\", "/")
    out, seen = [], set()
    for v in (posix, win_b, win_f, str(p)):
        if v not in seen:
            seen.add(v)
            out.append(v)
    return out


def atomic_write_json(path, obj) -> None:
    """Crash-safe ledger/JSON write. Writes a temp file IN THE SAME DIRECTORY as
    the target, fsyncs, then os.replace()s it over the target — an atomic,
    same-filesystem rename. No cross-directory shutil.move, no copy fallback.
    A kill mid-write leaves the previous file intact."""
    p = to_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.parent / (p.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)


def db_relink_track(conn, old_path, new_path) -> str:
    """Point a track's music.db rows (tracks + track_metadata) from `old_path` to
    `new_path` -- e.g. after an .mp3 was replaced by a .flac of the same song, so
    the embeddings/BPM/key already computed stay attached to the file.

    Returns 'absent' (no row for old_path), 'same', 'merged' (new_path already
    has its own row: the stale old row is deleted) or 'moved'. The caller owns
    the transaction (commit)."""
    old, new = to_posix(old_path), to_posix(new_path)
    if old == new:
        return "same"
    if not conn.execute("SELECT 1 FROM tracks WHERE path=?", (old,)).fetchone():
        return "absent"
    conn.execute("PRAGMA defer_foreign_keys = ON")
    if conn.execute("SELECT 1 FROM tracks WHERE path=?", (new,)).fetchone():
        conn.execute("DELETE FROM track_metadata WHERE track_path=?", (old,))
        conn.execute("DELETE FROM tracks WHERE path=?", (old,))
        return "merged"
    p = Path(new)
    size_mb = (p.stat().st_size / (1024 * 1024)) if p.exists() else None   # DB stores size in MB
    conn.execute("UPDATE tracks SET path=?, filename=?, extension=?, size=COALESCE(?, size) WHERE path=?",
                 (new, p.name, p.suffix.lower(), size_mb, old))
    conn.execute("UPDATE track_metadata SET track_path=? WHERE track_path=?", (new, old))
    return "moved"


_last_progress = [None]


def progress(pct: float, label: str = "") -> None:
    """Real progress for the web UI: a 'STACKS_PROGRESS <pct> <label>' line that the app
    takes out of the log (the UI used to add 0.5 % per log line and then sat at 99 % for
    most of a long stage). Printed only when the app runs the stage (STACKS_PROGRESS=1);
    repeated values are skipped."""
    if os.environ.get("STACKS_PROGRESS") != "1":
        return
    p = max(0, min(100, int(pct)))
    if _last_progress[0] == (p, label):
        return
    _last_progress[0] = (p, label)
    print(f"STACKS_PROGRESS {p} {label}", flush=True)


def atomic_write_text(path, text: str) -> None:
    """Same crash-safety as atomic_write_json, for plain text files."""
    p = to_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.parent / (p.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)


# Quick self-check: python3 dj_paths.py
if __name__ == "__main__":
    samples = [
        r"/mnt/e/Music Library/audio/Artist - Title.mp3",
        r"E:\Music Library\audio\Artist - Title.mp3",
        r"e:/music library/audio/artist - title.mp3",
    ]
    for s in samples:
        print(f"\nINPUT  {s}")
        print(f"  key   {to_key(s)}")
        print(f"  posix {to_posix(s)}")
        print(f"  win   {to_win(s)}")
    # idempotency
    k = to_key(samples[0])
    assert to_key(to_posix(k)) == k == to_key(to_win(k)), "NOT idempotent!"
    print("\n✓ idempotent across all forms")
