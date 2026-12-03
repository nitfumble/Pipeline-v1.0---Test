"""Soulseek search results: parse, check, rank. Shared by the download stage
(pipeline_00_download.py) and the yt-dlp -> Soulseek upgrade stage (sp2slsk.py),
which used to carry two drifting copies of this logic.

Pure: no config, no I/O -- unit-tested in tests/test_slsk_match.py with real results
from the 30 Nov 2026 run, where:
  * 'Yesca - U + I' got 'Yesca.mp3' (another song): the old title score gave a file
    named just after the ARTIST 100%, MP3 320 got +80 over a correct FLAC, and the
    35% duration tolerance let 287 s pass for 216 s;
  * 'For The People - Confidential Recipe Remix' tried the '(Original Mix)';
  * the exact 'Outa Space (Video Edit Remastered)' was rejected as another version;
  * a peer that lists files it doesn't serve ('File not shared') was tried 10 times;
  * good files on busy peers were dropped without a word in the log.

Order of decisions: correctness first (title words, artist, version, length), then
quality (MP3 320 > FLAC > WAV -- the user's choice: CDJ-safe first), then
availability. Quality can no longer outrank correctness."""
import math
import re
from collections import Counter

from matching import (_BRACKETS, _fold, _significant, _word_set, LENGTH_LABEL_WORDS,
                      name_explained, norm_title, parse_stem, soulseek_version_ok, variant_sig)

# Bump when the checks change: sp2slsk retries every "nothing found" track once.
MATCHER_VERSION = 4          # 3: longer versions accepted + preferred; 4: folder artist, bot queues

FORMATS = ("mp3", "flac", "wav")          # no AIFF (user decision, 30 Nov 2026)
LEN_TOL_S, LEN_TOL_PCT = 12, 0.06         # same length = within seconds of Spotify
LONG_MIN_S = 30                           # this much longer = the extended/original mix
LONG_MAX_RATIO, LONG_MAX_S = 2.0, 900     # beyond this it's a DJ mix, not a track
NEVER_WAIT_S = 3 * 86400                  # a peer that needs longer than this never delivers
AVG_FILE_BYTES = 10_000_000
# A queue this long is a DJ-pool bot (DJ-Promo: 12,000+), whatever speed it advertises:
# on 2 Dec nine upgrades were parked there and none arrived.
BOT_QUEUE = 5000


def _g(d, *keys, default=None):
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return default


def parse_candidates(responses) -> list:
    """Flatten slskd search responses (API camelCase or stored PascalCase) into
    audio-file candidates. MP3 below 320 kbps (when known) is dropped."""
    out = []
    for r in responses or []:
        user = _g(r, "username", "Username", default="")
        slot = bool(_g(r, "hasFreeUploadSlot", "HasFreeUploadSlot", default=False))
        q = _g(r, "queueLength", "QueueLength")
        queue = int(q) if q is not None else 999
        speed = int(_g(r, "uploadSpeed", "UploadSpeed", default=0) or 0)
        for f in _g(r, "files", "Files", default=[]) or []:
            path = _g(f, "filename", "Filename", default="")
            parts = re.split(r"[\\/]", path)
            name = parts[-1]
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext not in FORMATS:
                continue
            br = int(_g(f, "bitRate", "BitRate", default=0) or 0)
            if ext == "mp3" and 0 < br < 320:
                continue
            out.append({
                "username": user, "filename": path, "name": name,
                "stem": name.rsplit(".", 1)[0], "folder": " / ".join(parts[-3:-1]),
                "size": int(_g(f, "size", "Size", default=0) or 0), "bitrate": br,
                "length": int(_g(f, "length", "Length", default=0) or 0), "ext": ext,
                "free_slot": 1 if slot else 0, "queue_len": queue, "speed": speed,
            })
    return out


# ── queries ──────────────────────────────────────────────────────────────────
def _clean(s: str) -> str:
    s = re.sub(r"[’'`´]", "", s or "")                     # Don't -> Dont (not 'Don t')
    s = re.sub(r"[?!.,:;\"“”‘*/\\|<>~#]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def base_title(title: str) -> str:
    """The song's own name: no ' - Version' tail, no (...)/[...] groups."""
    t = re.sub(_BRACKETS, " ", title or "")
    return _clean(t.split(" - ")[0]) or _clean(title)


def primary_artist(artist: str) -> str:
    return re.split(r",| & | x | feat\.? | ft\.? ", artist or "", flags=re.I)[0].strip()


def build_queries(artist: str, title: str) -> list:
    """Soulseek returns only files that contain EVERY search word, so the queries are
    short (the checks below keep precision): 'Josh Ludlow, Make A Dance, Falle Nioke
    Fyah Fyah! - Slow Burn Mix' found nothing at all. Tried in order, the next one
    only when the previous gave no usable file."""
    base = base_title(title)
    q1 = _clean(f"{primary_artist(artist)} {base}")
    qs = [q1]
    long_words = [w for w in re.findall(r"\w+", base.lower()) if len(w) > 2 and not w.isdigit()]
    if len(long_words) >= 2 or len(base) >= 8:               # not 'U + I' / 'Y' on their own
        qs.append(base)                                      # files named without the artist
    folded = _fold(q1)
    if folded != q1:
        qs.append(folded)                                    # 'Pasión' -> 'Pasion'
    seen, out = set(), []
    for q in qs:
        if q and q.lower() not in seen:
            seen.add(q.lower())
            out.append(q)
    return out


# ── checks ───────────────────────────────────────────────────────────────────
def _artist_names(artist: str) -> list:
    names = re.split(r",| & | x | feat\.? | ft\.? | vs\.? ", _fold(artist or ""), flags=re.I)
    return [n.strip() for n in names if n.strip()]


def length_fit(file_s: float, dur_ms: float):
    """'same' | 'long' | None (reject) | 'unknown'. For DJ use a LONGER form of the
    right recording is wanted (Original / Extended Mix over Spotify's radio edit):
    up to 2x Spotify's length and 15 min. Shorter than Spotify is a radio edit or a
    snippet; more than 2x is a DJ mix."""
    if not file_s or not dur_ms:
        return "unknown"                     # decided after the download
    ref = dur_ms / 1000
    tol = max(LEN_TOL_S, ref * LEN_TOL_PCT)
    if file_s < ref - tol or file_s > min(ref * LONG_MAX_RATIO, LONG_MAX_S) + tol:
        return None
    return "long" if file_s >= ref + LONG_MIN_S else "same"


def length_ok(file_s: float, dur_ms: float) -> bool:
    return length_fit(file_s, dur_ms) is not None


def _has_fn(words: set, joined: str):
    def has(w):                              # whole word, or inside a run-together word
        return w in words or (len(w) >= 5 and w in joined)
    return has


def title_words_ok(title: str, stem: str) -> bool:
    """Are the song's own title words (>= 80%, whole words) in this file name? A file
    named only after the artist ('Yesca.mp3') or another song ('08 The Groove' for
    'Jack The Groove') fails."""
    stem = _fold(stem)
    has = _has_fn(_word_set(stem), re.sub(r"\W+", "", norm_title(stem.replace("_", " "))))
    head = _significant(variant_sig(_fold(title))[2])
    return not head or sum(1 for w in head if has(w)) >= max(1, math.ceil(0.8 * len(head)))


def check_candidate(artist: str, title: str, cand: dict, dur_ms: float = 0) -> tuple:
    """(ok, reason): is this file the wanted song AND version?"""
    artist, title = _fold(artist), _fold(title)
    stem = _fold(cand["stem"])
    words = _word_set(stem)
    joined = re.sub(r"\W+", "", norm_title(stem.replace("_", " ")))

    _kw, _nw, hw = variant_sig(title)
    if not title_words_ok(title, stem):
        return False, "title words missing"

    folder = _fold(cand.get("folder", ""))
    fhas = _has_fn(words | _word_set(folder),
                   joined + re.sub(r"\W+", "", norm_title(folder.replace("_", " "))))
    hit = False
    for name in _artist_names(artist):
        aw = _significant(re.findall(r"\w+", norm_title(name)))
        if aw and all(fhas(w) for w in aw):
            hit = True
            break
    if not hit and len(_significant(hw)) < 3:
        return False, "artist missing"
    if not hit and other_artist_named(artist, title, stem, folder):
        return False, "other artist"
    # '09 - Rock Your Life.flac' in 'Dr. Mablues And The Detail Horns - 2010 - Reason to
    # Moan': the name has no artist, the FOLDER names another one (2 Dec).
    if not hit and any(" - " in seg and other_artist_named(artist, title, seg, folder)
                       for seg in folder.split(" / ")):
        return False, "other artist"
    # No artist anywhere: only a clean name is trusted ("'79; Rock'n'Roll Will Ruin Your
    # Life" has 'rock', 'your' and 'life' too)
    if not hit and not name_explained(artist, title, stem):
        return False, "artist missing"

    ok, why = soulseek_version_ok(artist, title, stem)
    if not ok:
        return False, why
    # A one-word title ('Babies', 'Trust') is found inside other songs' names too
    # ('Candy's 4 Babies', 'Inca Babies - Big Cypress'): the name must be clean.
    if len(_significant(hw)) <= 1 and not name_explained(artist, title, stem):
        return False, "title words missing"

    ok, why = file_fits(artist, title, stem, cand.get("length") or 0, dur_ms)
    # A LONGER file is only trusted as the long form when the artist is named too.
    if ok and not hit and length_fit(cand.get("length") or 0, dur_ms) == "long":
        return False, "longer, but the artist isn't named"
    return ok, why


_NO_ARTIST = {"unknown", "various", "various artists", "va", "unknown artist"}


def other_artist_named(artist: str, title: str, stem: str, folder: str = "") -> bool:
    """The file name puts ANOTHER artist in front ('Rick Springfield - Rock Of Life - 09 -
    Hold On To Your Dream' for P.Vanillaboy 'Rock Your Life'; 'DJ Jeff - In Da Club
    (Stayin Alive Mashup)' for Antifarox's mashup) and no wanted artist appears
    anywhere. Reversed names ('Put That Banger On Next - Ahadadream') are not that:
    there the front part is the title."""
    a_part, _t = parse_stem(stem)
    if _fold(a_part).strip().lower() in _NO_ARTIST:
        return False
    front = set(_significant(re.findall(r"\w+", norm_title(_fold(a_part)))))
    if not front or front <= _word_set(_fold(title)):
        return False                         # 'Title - Artist' order
    seen = _word_set(_fold(f"{stem} {folder}"))
    wanted = {w for n in _artist_names(artist) for w in _significant(re.findall(r"\w+", norm_title(n)))}
    return not (wanted & seen)


def file_fits(artist: str, title: str, stem: str, file_s: float, dur_ms: float) -> tuple:
    """(ok, reason) on length, for a search result AND for a downloaded file:
    shorter than Spotify or a whole mix -> 'length'; LONGER is the long form only when
    the name says nothing but artist, title and length labels -- a long file with more
    in its name ('Alex Kenji - No Party', '(Mike & Matty Show)') is another track."""
    fit = length_fit(file_s, dur_ms)
    if fit is None:
        return False, "length"
    if fit == "long" and not name_explained(artist, title, stem):
        return False, "longer, but not just a longer version"
    return True, ""


# ── availability ─────────────────────────────────────────────────────────────
def est_wait_s(c: dict) -> float:
    if c.get("free_slot"):
        return 0.0
    q = c.get("queue_len", 999)
    speed = c.get("speed") or 0
    if speed <= 0:
        return q * 60.0                      # speed unknown: ~a minute per queued file
    return q * AVG_FILE_BYTES / speed


def never_delivers(c: dict) -> bool:
    """DJ-pool bots with 10,000+ queued uploads at a few KB/s (DJ-Promo,
    musicmasterrdjpool): days to years of waiting."""
    return est_wait_s(c) > NEVER_WAIT_S or (
        not c.get("free_slot") and (c.get("queue_len") or 0) > BOT_QUEUE)


# ── ranking ──────────────────────────────────────────────────────────────────
_BOOST = {"remaster": 10, "remastered": 10}
_NEUTRAL = {"extended", "ext", "original", "mix", "club", "radio", "edit", "full", "version"}
_PENALTY = {"bootleg": -15, "pn": -20}          # length words cost nothing (see is_long)


def quality_tier(c: dict) -> int:
    if c["ext"] == "mp3":
        return 0 if c.get("bitrate") == 320 else 3   # unknown-bitrate MP3 last
    return {"flac": 1, "wav": 2}.get(c["ext"], 4)


def _word_score(artist: str, title: str, stem: str) -> int:
    known = set(re.split(r"[\s\-\.]+", (artist + " " + title).lower()))
    words = set(re.split(r"[\s\-\.\(\)\[\]]+", stem.lower().replace("_", " ")))
    extra = {w for w in words - known - _NEUTRAL if len(w) > 2 and not w.isdigit()}
    return sum(_BOOST.get(w, _PENALTY.get(w, -15)) for w in extra)


def is_long(c: dict, dur_ms: float = 0, title: str = "") -> bool:
    """The long form of the track: clearly longer than Spotify's, or (length unknown)
    named Extended / Original / Club when the wanted title isn't itself."""
    fit = length_fit(c.get("length") or 0, dur_ms)
    if fit in ("long", "same"):
        return fit == "long"
    named = LENGTH_LABEL_WORDS & _word_set(_fold(c["stem"]))
    return bool(named - _word_set(_fold(title)))


def rank_key(artist: str, title: str, dur_ms: float = 0):
    """Long form first (DJ use), then MP3 320 > FLAC > WAV, then availability."""
    def key(c):
        return (0 if is_long(c, dur_ms, title) else 1, quality_tier(c),
                0 if c.get("free_slot") else 1, est_wait_s(c), -_word_score(artist, title, c["stem"]))
    return key


def describe(c: dict, dur_ms: float = 0, title: str = "") -> str:
    """'mp3 320, 6:19 -- longer version, Spotify 3:47' for the log."""
    fmt = f"{c['ext']} {c['bitrate']}" if c.get("bitrate") else c["ext"]
    if not c.get("length"):
        return fmt
    mmss = lambda s: f"{round(s) // 60}:{round(s) % 60:02d}"      # noqa: E731
    out = f"{fmt}, {mmss(c['length'])}"
    if dur_ms and is_long(c, dur_ms, title):
        out += f" -- longer version, Spotify {mmss(dur_ms / 1000)}"
    return out


def select(artist: str, title: str, cands: list, dur_ms: float = 0, *,
           max_queue=None, skip=None) -> tuple:
    """(ranked usable candidates, funnel {reason: count}, best busy candidate or None).

    max_queue: busy peers (no free slot, longer queue) are left out and reported as
    `busy` -- the download stage takes YouTube then and the upgrade stage (max_queue
    None) queues on them. skip(cand) -> True drops a peer (rejected / blacklisted)."""
    funnel, usable, busy = Counter(), [], []
    for c in cands:
        if skip and skip(c):
            funnel["skipped peer"] += 1
            continue
        ok, why = check_candidate(artist, title, c, dur_ms)
        if not ok:
            funnel[why] += 1
            continue
        if never_delivers(c):
            funnel["peer never delivers"] += 1
            continue
        if max_queue is not None and not c.get("free_slot") and c.get("queue_len", 999) > max_queue:
            funnel["busy peer"] += 1
            busy.append(c)
            continue
        usable.append(c)
    key = rank_key(artist, title, dur_ms)
    usable.sort(key=key)
    best_busy = min(busy, key=key) if busy else None
    return usable, dict(funnel), best_busy


def funnel_text(n_files: int, n_peers: int, funnel: dict, usable: int) -> str:
    parts = ", ".join(f"{k} {v}" for k, v in sorted(funnel.items(), key=lambda kv: -kv[1]))
    return f"{n_files} files / {n_peers} peers -> {parts or 'nothing filtered'} -> {usable} usable"


# ── peer health ──────────────────────────────────────────────────────────────
class PeerHealth:
    """Peers that refused us. One refusal skips the peer for the rest of that track;
    a second 'File not shared' in a run (a peer listing files it doesn't serve:
    '760~venada' refused all 10 tries on 30 Nov) skips it for the run and flags it
    for FLAG_DAYS; 'Banned' / 'Too many ...' skip it for the run."""
    FLAG_DAYS = 7

    def __init__(self, flagged=None, now=0.0):
        self.flagged = {u: t for u, t in (flagged or {}).items() if t > now}
        self.run_skip = set()
        self.track_skip = set()
        self.not_shared = Counter()

    def new_track(self):
        self.track_skip = set()

    def skip(self, username: str) -> bool:
        return username in self.track_skip or username in self.run_skip or username in self.flagged

    def rejected(self, username: str, reason: str = "", now: float = 0.0):
        self.track_skip.add(username)
        r = (reason or "").lower()
        if "not shared" in r:
            self.not_shared[username] += 1
            if self.not_shared[username] >= 2:
                self.run_skip.add(username)
                self.flagged[username] = now + self.FLAG_DAYS * 86400
        elif "banned" in r or "too many" in r:
            self.run_skip.add(username)
