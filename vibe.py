#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
vibe.py
=======
The one place STACKS turns model scores into Genre, Vibe and Comp tags.

pipeline_02 (tags.json for the UI) and pipeline_03 (Rekordbox) both call this
module, so a track gets the same tags everywhere. Pure numpy + stdlib: no
essentia, no pyrekordbox, safe to import from either venv.

Vibe = one energy tier + up to two moods.

    stats = library_stats(rows, labels)      # once per run, over the whole library
    classify(row, stats)                     # -> {"energy": "Groovy", "moods": ["Deep"]}

Why library-relative: at the correct 16 kHz input the effnet heads saturate on
club music (median party ~0.97, danceability ~1.0), so fixed thresholds tag
everything the same. Every feature is therefore ranked against the user's own
library, and tiers/moods are cut at fixed library shares.

Feature versions (column tracks.features_version, written by pipeline_01):
    NULL/0/1  scores from the old embed code: effnet fed 44.1 kHz audio (it expects
              16 kHz) and the aggressive/happy/acoustic/party columns read the
              negative class. These rows are excluded from the library stats and
              get no vibe; pipeline_01 re-scores them automatically.
    2         effnet on 16 kHz, head columns picked by class name, mean + p90.
Genre (MAEST) was always computed correctly, so classify_genre ignores the version.

Rows are plain dicts (see fetch_rows for the keys). Missing scores never turn into
a tag: a track with no scores gets no energy tier and no mood.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import numpy as np

# ══════════════════════════════════════════════════════════════════════════════
# CONSTANTS
# ══════════════════════════════════════════════════════════════════════════════

FEATURES_VERSION = 2          # bump when pipeline_01's scoring changes meaningfully

# Columns pipeline_01 adds for version 2 (it owns the schema; listed here so the
# readers -- this module, app.py's rescore status -- agree on the names).
V2_TRACK_COLUMNS = {
    "features_version":    "INTEGER",
    "danceability_p90":    "REAL",
    "mood_party_p90":      "REAL",
    "mood_aggressive_p90": "REAL",
    "mood_happy_p90":      "REAL",
    "mood_relaxed_p90":    "REAL",
    "mood_sad_p90":        "REAL",
    "mood_acoustic_p90":   "REAL",
    "vocals_p90":          "REAL",
}
V2_META_COLUMNS = {
    "moodtheme_p90": "BLOB",   # float32[56], 90th percentile over effnet frames
}

# Classifier labels. For auto tags the catalog's auto_key is this label, which is
# also the tag's display name (RB name without its section prefix).
ENERGY_LABELS = ("Chill", "Groovy", "Driving", "Peak")
MOOD_LABELS   = ("Euphoric", "Melancholic", "Aggressive", "Dramatic",
                 "Hypnotic", "Dark", "Uplifting", "Deep")
VIBE_LABELS   = ENERGY_LABELS + MOOD_LABELS

ELECTRONIC_GENRES = (
    "Techno", "House", "Trance", "Tech House", "Hard Techno", "Electro", "Breakbeat",
    "Hardcore", "Hard Trance", "Acid", "Hard House", "Jungle", "Deep House",
    "Drum N Bass", "Progressive House", "Euro House", "UK Garage", "Tribal",
    "Progressive Trance", "Breaks", "Dubstep", "Bassline", "Electro House", "Minimal",
    "Tech Trance", "Downtempo", "Disco", "Speed Garage", "Garage House", "Synth-Pop",
    "Deep Techno", "Donk", "Experimental", "Acid House", "Psy-Trance", "Dance-Pop",
    "Ambient", "Eurodance", "Hardstyle", "Happy Hardcore", "Schranz", "Tribal House",
    "Nu-Disco", "Grime",
)
NON_ELECTRONIC_PARENTS = ("Rock", "Funk / Soul", "Pop", "Hip Hop", "Reggae")
GENRE_FALLBACK = "Others"
GENRE_LABELS = ELECTRONIC_GENRES + NON_ELECTRONIC_PARENTS + (GENRE_FALLBACK,)

COMP_PREFIX = "Comp - "       # RB name = COMP_PREFIX + label
COMP_LABELS = ("Acid Line", "Arpeggio", "Beat", "Brass", "Instrumental", "Organic",
               "Percussion Heavy", "Piano / Keys", "Strings", "Sub Bass Heavy",
               "Synth Lead", "Vocal", "Wobble Bass")

# ── Genre thresholds (MAEST scores, unchanged from pipeline_03) ───────────────
ELEC_THRESH    = 0.15         # an electronic sub-genre at >= 15% gets its tag
NONELEC_THRESH = 0.05         # any style under a non-electronic parent at >= 5%

# ── Comp thresholds (unchanged from pipeline_03; tuned on the old 44.1 kHz
#    scores -- re-check once the library is re-scored) ─────────────────────────
INST = {
    "vocal": 0.50, "instrumental": 0.20, "sub_bass": 0.25, "percussion": 0.15,
    "beat":  0.12, "organic": 0.12, "strings": 0.03, "brass": 0.02,
    "arpeggio": 0.32, "acid_synth": 0.50, "acid_bass": 0.20, "acid_genre": 0.08,
    "wobble_bass": 0.25, "wobble_genre": 0.03, "synth_lead": 0.67, "piano": 0.15,
}
# Library shares the old cuts produced on the author's library (Rekordbox, 1,611 tagged
# tracks: Vocal 144 = 9%, Instrumental 732 = 45%). Re-scored rows keep those shares.
VOCAL_SHARE        = 0.09
INSTRUMENTAL_SHARE = 0.45
INST_MAP = {   # label -> (instrument classes averaged, threshold)
    "Sub Bass Heavy":   (("bass",),                              INST["sub_bass"]),
    "Percussion Heavy": (("drums", "drummachine", "percussion"), INST["percussion"]),
    "Beat":             (("beat", "drummachine"),                INST["beat"]),
    "Strings":          (("strings", "violin", "cello", "viola"), INST["strings"]),
    "Brass":            (("brass", "trumpet", "trombone"),       INST["brass"]),
    "Organic":          (("acousticguitar", "guitar"),           INST["organic"]),
}

# ── Vibe: features ────────────────────────────────────────────────────────────
# feature -> (mean column, p90 column). Since version 2 every column holds the
# head's POSITIVE class (picked by name from the model .json).
HEAD_FEATURES = {
    "party":      ("mood_party",      "mood_party_p90"),
    "aggressive": ("mood_aggressive", "mood_aggressive_p90"),
    "happy":      ("mood_happy",      "mood_happy_p90"),
    "relaxed":    ("mood_relaxed",    "mood_relaxed_p90"),
    "sad":        ("mood_sad",        "mood_sad_p90"),
    "vocals":     ("vocals_prob",     "vocals_p90"),
    "dance":      ("danceability",    "danceability_p90"),
}
# moodtheme (MTG-Jamendo, 56 labels) classes used, read by NAME from the label list
MOODTHEME_FEATURES = ("energetic", "powerful", "heavy", "dark", "deep", "melancholic",
                      "sad", "emotional", "uplifting", "hopeful", "inspiring", "happy",
                      "dramatic", "epic", "meditative", "space")
# Energy cues peak in the drop and intros/breakdowns dilute a whole-track mean,
# so these use the 90th percentile over frames (on 110 hand-labelled tracks party
# separated warm-up from peak-time with AUC 0.78 at p90 vs 0.75 for the mean).
# Moods describe the whole track, so they use the mean.
USE_P90 = frozenset({"party", "aggressive", "mt_energetic", "mt_powerful"})

# ── Vibe: energy tier ─────────────────────────────────────────────────────────
# Weighted mean of library ranks. Weights follow how well each cue separated the
# user's hand-tagged low/high-energy tracks (AUC: bpm .79, party .78,
# aggressive .76, moodtheme energetic .71, powerful .70).
ENERGY_WEIGHTS = {"bpm": 0.25, "party": 0.25, "aggressive": 0.20,
                  "mt_energetic": 0.15, "mt_powerful": 0.15}
ENERGY_REQUIRED = ("party", "aggressive")      # without these: no tier (bpm alone isn't a vibe)
# Library share per tier, low to high. Fixed shares instead of a BPM cut, so the
# tiers stay meaningful whatever the library's tempo range.
ENERGY_SHARES = (("Chill", 0.15), ("Groovy", 0.45), ("Driving", 0.30), ("Peak", 0.10))

# ── Vibe: moods ───────────────────────────────────────────────────────────────
# mood -> ((feature, weight), ...). A feature prefixed "-" counts as 1 - rank.
# "energy" is the track's energy rank; "energy_mid" peaks for mid-energy tracks.
# Each mood maps to model labels that mean the same thing (the old code used
# e.g. the "relaxed" head as "Deep" and "happy" as "Euphoric").
MOOD_RECIPES = {
    "Euphoric":    (("mt_uplifting", 1.0), ("happy", 1.0), ("energy", 1.0)),
    "Uplifting":   (("mt_uplifting", 1.0), ("mt_hopeful", 0.5), ("mt_inspiring", 0.5),
                    ("happy", 1.0)),
    "Melancholic": (("mt_melancholic", 1.0), ("sad", 1.0), ("mt_emotional", 0.5)),
    "Aggressive":  (("aggressive", 1.0), ("mt_heavy", 1.0)),
    "Dramatic":    (("mt_dramatic", 1.0), ("mt_epic", 1.0)),
    "Hypnotic":    (("mt_meditative", 1.0), ("mt_space", 1.0), ("-vocals", 0.5),
                    ("energy_mid", 0.5)),
    "Dark":        (("mt_dark", 1.5), ("-happy", 1.0)),
    "Deep":        (("mt_deep", 1.5), ("relaxed", 1.0)),
}
MOOD_MIN_PCT = 0.80   # a mood needs to be in the library's top 20% for that mood
MOOD_MARGIN  = 0.03   # ...and clearly ahead of the next mood (else it's a coin flip)
MOOD_MAX     = 2      # at most two moods per track; no forced fallback mood
MIN_LIBRARY  = 10     # fewer current tracks than this: ranks are noise -> no vibe

# Class lists of the two effnet multi-label heads, used when the model .json
# isn't available (e.g. tests, or the web server venv). The .json wins if present.
MOODTHEME_CLASSES = (
    "action", "adventure", "advertising", "background", "ballad", "calm", "children",
    "christmas", "commercial", "cool", "corporate", "dark", "deep", "documentary",
    "drama", "dramatic", "dream", "emotional", "energetic", "epic", "fast", "film",
    "fun", "funny", "game", "groovy", "happy", "heavy", "holiday", "hopeful",
    "inspiring", "love", "meditative", "melancholic", "melodic", "motivational",
    "movie", "nature", "party", "positive", "powerful", "relaxing", "retro",
    "romantic", "sad", "sexy", "slow", "soft", "soundscape", "space", "sport",
    "summer", "trailer", "travel", "upbeat", "uplifting",
)
INSTRUMENT_CLASSES = (
    "accordion", "acousticbassguitar", "acousticguitar", "bass", "beat", "bell",
    "bongo", "brass", "cello", "clarinet", "classicalguitar", "computer", "doublebass",
    "drummachine", "drums", "electricguitar", "electricpiano", "flute", "guitar",
    "harmonica", "harp", "horn", "keyboard", "oboe", "orchestra", "organ", "pad",
    "percussion", "piano", "pipeorgan", "rhodes", "sampler", "saxophone", "strings",
    "synthesizer", "trombone", "trumpet", "viola", "violin", "voice",
)
LABEL_FILES = {
    "maest":      "discogs-maest-30s-pw-519l-2.json",
    "moodtheme":  "mtg_jamendo_moodtheme-discogs-effnet-1.json",
    "instrument": "mtg_jamendo_instrument-discogs-effnet-1.json",
}


# ══════════════════════════════════════════════════════════════════════════════
# LABELS
# ══════════════════════════════════════════════════════════════════════════════

class Labels:
    """Class-name lists of the models whose blobs we read, plus name->index maps.
    Everything is looked up by name, never by position."""

    def __init__(self, maest=(), moodtheme=MOODTHEME_CLASSES, instrument=INSTRUMENT_CLASSES):
        self.maest      = list(maest)
        self.moodtheme  = list(moodtheme)
        self.instrument = list(instrument)
        self.mt_idx   = {c.lower(): i for i, c in enumerate(self.moodtheme)}
        self.inst_idx = {c.lower(): i for i, c in enumerate(self.instrument)}

        # Electronic sub-genre -> MAEST index ("Electronic---Drum n Bass" etc.)
        self.elec_genre_idx = {}
        for genre in ELECTRONIC_GENRES:
            for i, cls in enumerate(self.maest):
                if cls.lower() == f"electronic---{genre}".lower():
                    self.elec_genre_idx[genre] = i
                    break
            if genre not in self.elec_genre_idx:
                ng = genre.lower().replace(" ", "").replace("-", "")
                for i, cls in enumerate(self.maest):
                    if cls.startswith("Electronic---"):
                        cn = cls.replace("Electronic---", "").lower().replace(" ", "").replace("-", "")
                        if cn == ng:
                            self.elec_genre_idx[genre] = i
                            break
        # Non-electronic parent -> every MAEST style under it
        self.nonelec_genre_idx = {
            p: [i for i, cls in enumerate(self.maest)
                if cls.split("---")[0].strip().lower() == p.lower()]
            for p in NON_ELECTRONIC_PARENTS
        }

    @classmethod
    def from_model_dir(cls, model_dir) -> "Labels":
        d = Path(model_dir) if model_dir else None

        def _classes(key, fallback):
            if d is not None:
                f = d / LABEL_FILES[key]
                if f.exists():
                    try:
                        return json.loads(f.read_text(encoding="utf-8"))["classes"]
                    except (OSError, ValueError, KeyError):
                        pass
            return fallback

        return cls(maest=_classes("maest", ()),
                   moodtheme=_classes("moodtheme", MOODTHEME_CLASSES),
                   instrument=_classes("instrument", INSTRUMENT_CLASSES))


_DEFAULT_LABELS: dict = {}


def default_labels(model_dir=None) -> Labels:
    """Labels from `model_dir` (pass resolve_model_dir(cfg.embed.model_dir)), else
    the repo's bundled models/ folder. Cached per folder."""
    d = str(model_dir) if model_dir else str(Path(__file__).resolve().parent / "models")
    if d not in _DEFAULT_LABELS:
        _DEFAULT_LABELS[d] = Labels.from_model_dir(d)
    return _DEFAULT_LABELS[d]


# ══════════════════════════════════════════════════════════════════════════════
# ROWS
# ══════════════════════════════════════════════════════════════════════════════

_ROW_TRACK_COLS = ("path", "bpm", "genre", "date_added", "vocals_prob", "danceability",
                   "party_score", "timbre", "mood_aggressive", "mood_happy", "mood_relaxed",
                   "mood_sad", "mood_acoustic", "mood_party") + tuple(V2_TRACK_COLUMNS)
_ROW_META_COLS  = ("genre_scores", "moodtheme", "instrument") + tuple(V2_META_COLUMNS)


def decode_blob(blob):
    """float32 blob -> np.ndarray (None stays None)."""
    if blob is None or (isinstance(blob, (bytes, bytearray, memoryview)) and len(blob) == 0):
        return None
    if isinstance(blob, np.ndarray):
        return blob
    return np.frombuffer(bytes(blob), dtype=np.float32)


def fetch_rows(conn: sqlite3.Connection, paths=None) -> list:
    """Read the rows vibe/genre/comp classification needs from music.db.
    Works on a DB that pipeline_01 hasn't upgraded yet (missing columns -> None).
    Blobs are decoded to numpy arrays. `paths`: optional iterable to restrict to."""
    tcols = {r[1] for r in conn.execute("PRAGMA table_info(tracks)")}
    mcols = {r[1] for r in conn.execute("PRAGMA table_info(track_metadata)")}
    sel = [f"t.{c}" if c in tcols else "NULL" for c in _ROW_TRACK_COLS]
    sel += [f"tm.{c}" if c in mcols else "NULL" for c in _ROW_META_COLS]
    sql = (f"SELECT {', '.join(sel)} FROM tracks t "
           f"LEFT JOIN track_metadata tm ON t.path = tm.track_path")
    keys = _ROW_TRACK_COLS + _ROW_META_COLS
    want = set(paths) if paths is not None else None
    rows = []
    for rec in conn.execute(sql):
        r = dict(zip(keys, rec))
        if want is not None and r["path"] not in want:
            continue
        for k in _ROW_META_COLS:
            r[k] = decode_blob(r[k])
        rows.append(r)
    return rows


def features_version(row) -> int:
    try:
        return int(row.get("features_version") or 0)
    except (TypeError, ValueError):
        return 0


def is_current(row) -> bool:
    """True when the row's model scores come from the current pipeline_01 scoring."""
    return features_version(row) >= FEATURES_VERSION


def rescore_counts(conn: sqlite3.Connection, exists=None) -> dict:
    """{"total": tracks with embeddings, "outdated": of those, what the next Embed run
    re-scores}. Matches pipeline_01: tracks marked as failed (-FEATURES_VERSION) aren't
    retried, and with `exists` (path -> bool) tracks whose file is gone aren't counted
    either (pipeline_01 can't re-score them). Before pipeline_01 adds the column, every
    embedded track counts. Read-only; for the UI's "N tracks will be re-scored"."""
    tcols = {r[1] for r in conn.execute("PRAGMA table_info(tracks)")}
    has_fv = "features_version" in tcols
    rows = conn.execute(
        "SELECT tm.track_path, " + ("COALESCE(t.features_version, 0) " if has_fv else "0 ")
        + "FROM track_metadata tm LEFT JOIN tracks t ON t.path = tm.track_path "
          "WHERE tm.embeddings IS NOT NULL").fetchall()
    out = {"total": len(rows), "outdated": 0, "failed": 0, "no_file": 0}
    for path, fv in rows:
        if fv >= FEATURES_VERSION:
            continue
        if fv == -FEATURES_VERSION:
            out["failed"] += 1
        elif exists is not None and not exists(path):
            out["no_file"] += 1
        else:
            out["outdated"] += 1
    return out


# ══════════════════════════════════════════════════════════════════════════════
# VIBE
# ══════════════════════════════════════════════════════════════════════════════

def _num(v) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return float("nan")
    return f


def features(row, labels: Labels | None = None) -> dict:
    """Named raw features of one row (NaN = missing). Head features use p90 for the
    names in USE_P90 when stored, else the mean; moodtheme features likewise."""
    labels = labels or default_labels()
    f = {}
    bpm = _num(row.get("bpm"))
    f["bpm"] = bpm if bpm > 0 else float("nan")
    for name, (mean_col, p90_col) in HEAD_FEATURES.items():
        v = _num(row.get(p90_col)) if name in USE_P90 else float("nan")
        f[name] = v if np.isfinite(v) else _num(row.get(mean_col))
    mt_mean = decode_blob(row.get("moodtheme"))
    mt_p90  = decode_blob(row.get("moodtheme_p90"))
    n_mt = len(labels.moodtheme)
    for c in MOODTHEME_FEATURES:
        key, v = f"mt_{c}", float("nan")
        i = labels.mt_idx.get(c)
        if i is not None:
            src = mt_p90 if (key in USE_P90 and mt_p90 is not None and len(mt_p90) == n_mt) else mt_mean
            if src is not None and len(src) == n_mt:
                v = float(src[i])
        f[key] = v
    return f


def _rank(x: float, sorted_vals: np.ndarray) -> float:
    """Mid-rank of x in the library's sorted values, in [0, 1]. NaN if unknown."""
    n = len(sorted_vals)
    if not n or not np.isfinite(x):
        return float("nan")
    lo = np.searchsorted(sorted_vals, x, side="left")
    hi = np.searchsorted(sorted_vals, x, side="right")
    return float((lo + hi) / (2.0 * n))


def _energy_raw(f: dict, fs: dict) -> float:
    if any(not np.isfinite(f.get(k, np.nan)) for k in ENERGY_REQUIRED):
        return float("nan")
    num = den = 0.0
    for k, w in ENERGY_WEIGHTS.items():
        r = _rank(f.get(k, np.nan), fs.get(k, np.empty(0)))
        if np.isfinite(r):
            num += w * r
            den += w
    return num / den if den else float("nan")


def _mood_raw(mood: str, f: dict, fs: dict, energy_rank: float) -> float:
    num = den = 0.0
    for feat, w in MOOD_RECIPES[mood]:
        neg = feat.startswith("-")
        name = feat.lstrip("-")
        if name == "energy":
            r = energy_rank
        elif name == "energy_mid":
            r = 1.0 - abs(2.0 * energy_rank - 1.0) if np.isfinite(energy_rank) else float("nan")
        else:
            r = _rank(f.get(name, np.nan), fs.get(name, np.empty(0)))
        if not np.isfinite(r):
            return float("nan")          # a mood is only judged on all its cues
        num += w * ((1.0 - r) if neg else r)
        den += w
    return num / den if den else float("nan")


def library_stats(rows, labels: Labels | None = None) -> dict:
    """Library-wide reference distributions for classify(). Rows scored before
    FEATURES_VERSION are left out (they'd skew the ranks; they get re-scored)."""
    labels = labels or default_labels()
    cur = [r for r in rows if is_current(r)]
    feats = [features(r, labels) for r in cur]

    names = ["bpm", *HEAD_FEATURES, *(f"mt_{c}" for c in MOODTHEME_FEATURES)]
    fs = {}
    for k in names:
        v = np.array([f[k] for f in feats], dtype=float)
        fs[k] = np.sort(v[np.isfinite(v)])

    e_raw = np.array([_energy_raw(f, fs) for f in feats], dtype=float)
    e_sorted = np.sort(e_raw[np.isfinite(e_raw)])
    if len(e_sorted):
        cum = np.cumsum([s for _, s in ENERGY_SHARES])[:-1]
        cuts = [float(c) for c in np.quantile(e_sorted, cum)]
    else:
        cuts = []

    m_sorted = {}
    e_rank = [_rank(e, e_sorted) for e in e_raw]
    for mood in MOOD_RECIPES:
        v = np.array([_mood_raw(mood, f, fs, er) for f, er in zip(feats, e_rank)], dtype=float)
        m_sorted[mood] = np.sort(v[np.isfinite(v)])

    vp = np.array([_num(_get(r, "vocals_prob")) for r in cur], dtype=float)
    return {
        "vocals_sorted":  np.sort(vp[np.isfinite(vp)]),     # Comp Vocal/Instrumental (re-scored rows)
        "version":        FEATURES_VERSION,
        "n":              len(cur),
        "excluded":       len(rows) - len(cur),
        "labels":         labels,
        "feature_sorted": fs,
        "energy_sorted":  e_sorted,
        "energy_cuts":    cuts,
        "mood_sorted":    m_sorted,
    }


def mood_scores(row, stats: dict) -> dict:
    """mood -> library percentile (0..1) for this row; moods it can't judge are left
    out. Exposed for previews/debugging; classify() is what assigns tags."""
    f = features(row, stats["labels"])
    fs = stats["feature_sorted"]
    er = _rank(_energy_raw(f, fs), stats["energy_sorted"])
    out = {}
    for mood in MOOD_RECIPES:
        p = _rank(_mood_raw(mood, f, fs, er), stats["mood_sorted"].get(mood, np.empty(0)))
        if np.isfinite(p):
            out[mood] = p
    return out


def classify(row, stats: dict) -> dict:
    """{"energy": tier or None, "moods": [<= MOOD_MAX moods]} for one track."""
    none = {"energy": None, "moods": []}
    if not is_current(row) or stats.get("n", 0) < MIN_LIBRARY:
        return none
    f = features(row, stats["labels"])
    fs = stats["feature_sorted"]

    energy = None
    e = _energy_raw(f, fs)
    cuts = stats.get("energy_cuts") or []
    if np.isfinite(e) and len(cuts) == len(ENERGY_SHARES) - 1:
        tier = int(np.searchsorted(cuts, e, side="right"))
        energy = ENERGY_SHARES[tier][0]

    pct = mood_scores(row, stats)
    ranked = sorted(pct.items(), key=lambda kv: -kv[1])
    # Keep the k best moods (k <= MOOD_MAX, all in the library's top share) only where
    # the cut is clear: mood k must beat mood k+1 by the margin. Try the largest k first;
    # if no cut is clear (e.g. three near-tied moods), give no mood rather than a coin flip.
    q = 0
    while q < min(MOOD_MAX, len(ranked)) and ranked[q][1] >= MOOD_MIN_PCT:
        q += 1
    moods = []
    for k in range(q, 0, -1):
        nxt = ranked[k][1] if k < len(ranked) else 0.0
        if ranked[k - 1][1] - nxt >= MOOD_MARGIN:
            moods = [m for m, _p in ranked[:k]]
            break
    return {"energy": energy, "moods": moods}


def vibe_tags(result: dict) -> list:
    """classify() result -> flat label list (energy first), e.g. ["Driving", "Dark"]."""
    return ([result["energy"]] if result.get("energy") else []) + list(result.get("moods") or [])


# ══════════════════════════════════════════════════════════════════════════════
# GENRE + COMP (moved from pipeline_03_tag.py, behaviour unchanged)
# ══════════════════════════════════════════════════════════════════════════════

def _get(row, key):
    return row.get(key) if isinstance(row, dict) else None


def classify_genre(row, labels: Labels | None = None) -> list:
    """Genre labels from MAEST scores. `row` is a row dict (uses "genre_scores") or
    the score array itself. No/mismatched scores -> [] (no tag); scores present but
    nothing above threshold -> ["Others"]."""
    labels = labels or default_labels()
    gs = decode_blob(row.get("genre_scores") if isinstance(row, dict) else row)
    if gs is None or not labels.maest or len(gs) != len(labels.maest):
        return []
    tags = [g for g, idx in labels.elec_genre_idx.items() if float(gs[idx]) >= ELEC_THRESH]
    tags += [p for p, idxs in labels.nonelec_genre_idx.items()
             if idxs and max(float(gs[i]) for i in idxs) >= NONELEC_THRESH]
    return tags or [GENRE_FALLBACK]


def classify_components(row, labels: Labels | None = None, stats: dict | None = None) -> list:
    """Comp labels (without the "Comp - " prefix) from the vocals score, the
    instrument blob and MAEST genre scores. Missing vocals -> neither Vocal nor
    Instrumental; missing instrument scores -> no instrument comps.

    The absolute INST cuts were tuned on the old (44.1 kHz) scores. The re-scored voice
    head reads much higher (median 0.18 -> 0.42 on a 148-track sample: "Vocal" would go
    from 7 to 60 tracks), so for re-scored rows, with library `stats`, Vocal /
    Instrumental are library-relative: the same shares of the library as the old cuts
    gave (VOCAL_SHARE / INSTRUMENTAL_SHARE)."""
    labels = labels or default_labels()
    tags = []
    vp = _num(_get(row, "vocals_prob"))
    if np.isfinite(vp):
        vs = (stats or {}).get("vocals_sorted") if is_current(row) else None
        if vs is not None and len(vs) >= MIN_LIBRARY:
            r = _rank(vp, vs)
            if r >= 1.0 - VOCAL_SHARE:
                tags.append("Vocal")
            if r < INSTRUMENTAL_SHARE:
                tags.append("Instrumental")
        else:
            if vp >= INST["vocal"]:
                tags.append("Vocal")
            if vp < INST["instrumental"]:
                tags.append("Instrumental")

    inst = decode_blob(_get(row, "instrument"))
    if inst is None or len(inst) != len(labels.instrument):
        return tags
    gs = decode_blob(_get(row, "genre_scores"))

    def mi(names):
        idxs = [labels.inst_idx[n] for n in names if n in labels.inst_idx]
        return float(np.mean([inst[i] for i in idxs])) if idxs else 0.0

    for tag, (src, thr) in INST_MAP.items():
        if mi(src) >= thr:
            tags.append(tag)

    syn = mi(("synthesizer",))
    comp = mi(("computer", "sampler"))
    if syn + comp * 0.3 >= INST["synth_lead"]:
        tags.append("Synth Lead")
    kb = mi(("keyboard", "electricpiano"))
    if (syn + kb) / 2 >= INST["arpeggio"]:
        tags.append("Arpeggio")
    pi = [labels.inst_idx[n] for n in ("piano", "keyboard", "electricpiano", "rhodes")
          if n in labels.inst_idx]
    if pi and max(float(inst[i]) for i in pi) >= INST["piano"]:
        tags.append("Piano / Keys")

    if gs is not None and labels.maest and len(gs) == len(labels.maest):
        gi = labels.elec_genre_idx

        def g(name):
            return float(gs[gi[name]]) if name in gi else 0.0

        bass = mi(("bass",))
        acid = max(g("Acid"), g("Acid House"))
        if syn >= INST["acid_synth"] and bass >= INST["acid_bass"] and acid >= INST["acid_genre"]:
            tags.append("Acid Line")
        wob = max(g("Dubstep"), g("Bassline"))
        if bass >= INST["wobble_bass"] and wob >= INST["wobble_genre"]:
            tags.append("Wobble Bass")
    return tags


def track_tags(row, stats: dict, labels: Labels | None = None) -> dict:
    """All auto tags of one track: {"genre", "energy", "moods", "components"}."""
    labels = labels or stats.get("labels") or default_labels()
    v = classify(row, stats)
    return {"genre": classify_genre(row, labels), "energy": v["energy"],
            "moods": v["moods"], "components": classify_components(row, labels, stats)}
