"""Tests for vibe.py. Run with either:
    python -m pytest tests          (if pytest is installed)
    python tests/test_vibe.py       (needs numpy only)
All data is synthetic; no music.db, no model files needed (the MAEST label list
is faked; moodtheme/instrument use vibe.py's built-in class lists).
"""
import random
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np   # noqa: E402

import vibe          # noqa: E402

LABELS = vibe.Labels(maest=[
    "Electronic---Techno", "Electronic---House", "Electronic---Acid",
    "Electronic---Acid House", "Electronic---Dubstep", "Electronic---Bassline",
    "Electronic---Drum n Bass", "Rock---Punk", "Rock---Indie Rock", "Hip Hop---Boom Bap",
    "Jazz---Bebop",
])
MT = {c: i for i, c in enumerate(vibe.MOODTHEME_CLASSES)}


def _row(party=0.5, aggressive=0.5, happy=0.5, relaxed=0.5, sad=0.5, vocals=0.3,
         bpm=128.0, mt=None, version=vibe.FEATURES_VERSION, **extra):
    mt_arr = np.full(len(vibe.MOODTHEME_CLASSES), 0.1, dtype=np.float32)
    for k, v in (mt or {}).items():
        mt_arr[MT[k]] = v
    r = {"path": extra.pop("path", f"/x/{random.random()}.mp3"), "bpm": bpm,
         "features_version": version, "mood_party": party, "party_score": party,
         "mood_aggressive": aggressive, "mood_happy": happy, "mood_relaxed": relaxed,
         "mood_sad": sad, "vocals_prob": vocals, "danceability": 0.99,
         "moodtheme": mt_arr, "moodtheme_p90": None}
    r.update(extra)
    return r


def _library(n=200, seed=1):
    rng = random.Random(seed)
    out = []
    for i in range(n):
        out.append(_row(party=rng.random(), aggressive=rng.random(), happy=rng.random(),
                        relaxed=rng.random(), sad=rng.random(), vocals=rng.random(),
                        bpm=rng.uniform(100, 175),
                        mt={c: rng.random() for c in vibe.MOODTHEME_FEATURES},
                        path=f"/lib/{i}.mp3"))
    return out


# ── vibe: versions and missing data ───────────────────────────────────────────

def test_old_feature_rows_are_excluded_and_get_no_vibe():
    lib = _library(100)
    old = [_row(party=0.99, aggressive=0.99, bpm=175, version=v, path=f"/old/{v}.mp3")
           for v in (None, 0, 1)]
    st = vibe.library_stats(lib + old, LABELS)
    assert st["n"] == 100 and st["excluded"] == 3
    for r in old:
        assert vibe.classify(r, st) == {"energy": None, "moods": []}
    # an old row in the library must not move anyone's ranks
    st2 = vibe.library_stats(lib, LABELS)
    assert [vibe.classify(r, st) for r in lib] == [vibe.classify(r, st2) for r in lib]


def test_missing_scores_give_no_tag():
    st = vibe.library_stats(_library(100), LABELS)
    r = _row(party=None, aggressive=None, happy=None, relaxed=None, sad=None, vocals=None,
             bpm=None, moodtheme=None)
    assert vibe.classify(r, st) == {"energy": None, "moods": []}
    # bpm alone (scores missing) is not enough for an energy tier
    r2 = _row(party=None, aggressive=None, bpm=170)
    assert vibe.classify(r2, st)["energy"] is None
    # missing bpm alone is fine: the tier comes from the remaining cues
    r3 = _row(party=0.99, aggressive=0.99, bpm=None,
              mt={"energetic": 0.99, "powerful": 0.99})
    assert vibe.classify(r3, st)["energy"] == "Peak"


def test_tiny_library_gives_no_vibe():
    lib = _library(vibe.MIN_LIBRARY - 1)
    st = vibe.library_stats(lib, LABELS)
    assert all(vibe.classify(r, st) == {"energy": None, "moods": []} for r in lib)


# ── vibe: energy tier ─────────────────────────────────────────────────────────

def test_energy_tiers_follow_library_shares():
    lib = _library(400)
    st = vibe.library_stats(lib, LABELS)
    counts = {t: 0 for t in vibe.ENERGY_LABELS}
    for r in lib:
        counts[vibe.classify(r, st)["energy"]] += 1
    for tier, share in vibe.ENERGY_SHARES:
        assert abs(counts[tier] / len(lib) - share) < 0.02, (tier, counts)


def test_energy_is_monotonic_in_its_cues():
    st = vibe.library_stats(_library(300), LABELS)
    order = {t: i for i, t in enumerate(vibe.ENERGY_LABELS)}
    prev = -1
    for x in np.linspace(0.0, 1.0, 21):
        r = _row(party=x, aggressive=x, bpm=100 + 75 * x,
                 mt={"energetic": x, "powerful": x})
        tier = order[vibe.classify(r, st)["energy"]]
        assert tier >= prev
        prev = tier
    assert prev == order["Peak"]


def test_energy_does_not_depend_on_absolute_level():
    # A club library where every party score is ~0.95-1.0 (as at 16 kHz) still
    # spreads over all four tiers: ranks, not thresholds.
    lib = _library(200)
    for r in lib:
        r["mood_party"] = r["party_score"] = 0.95 + 0.05 * r["mood_party"]
    st = vibe.library_stats(lib, LABELS)
    tiers = {vibe.classify(r, st)["energy"] for r in lib}
    assert tiers == set(vibe.ENERGY_LABELS)


def test_p90_is_used_for_energy_cues_when_stored():
    lib = _library(200)
    st = vibe.library_stats(lib, LABELS)
    base = _row(party=0.0, aggressive=0.0, bpm=100, mt={"energetic": 0, "powerful": 0})
    assert vibe.classify(base, st)["energy"] == "Chill"
    peaky = dict(base, mood_party_p90=1.0, mood_aggressive_p90=1.0)
    assert vibe.features(peaky, LABELS)["party"] == 1.0
    assert vibe.classify(peaky, st)["energy"] != "Chill"


# ── vibe: moods ───────────────────────────────────────────────────────────────

def test_at_most_two_moods_and_no_forced_fallback():
    lib = _library(300)
    st = vibe.library_stats(lib, LABELS)
    res = [vibe.classify(r, st) for r in lib]
    assert all(len(x["moods"]) <= vibe.MOOD_MAX for x in res)
    assert all(set(x["moods"]) <= set(vibe.MOOD_LABELS) for x in res)
    # random scores: many tracks are not extreme on any mood -> no mood at all
    assert sum(1 for x in res if not x["moods"]) > len(lib) * 0.1
    # a perfectly average track gets no mood
    mid = _row(party=0.5, aggressive=0.5, happy=0.5, relaxed=0.5, sad=0.5, vocals=0.5,
               bpm=137, mt={c: 0.5 for c in vibe.MOODTHEME_FEATURES})
    assert vibe.classify(mid, st)["moods"] == []


def test_moods_follow_their_model_labels():
    st = vibe.library_stats(_library(300), LABELS)
    dark = _row(happy=0.0, mt={"dark": 1.0})
    assert "Dark" in vibe.classify(dark, st)["moods"]
    deep = _row(relaxed=1.0, happy=0.5, mt={"deep": 1.0})
    assert "Deep" in vibe.classify(deep, st)["moods"]
    mel = _row(sad=1.0, mt={"melancholic": 1.0, "emotional": 1.0})
    assert "Melancholic" in vibe.classify(mel, st)["moods"]
    agg = _row(aggressive=1.0, mt={"heavy": 1.0})
    assert "Aggressive" in vibe.classify(agg, st)["moods"]
    # Dark and Euphoric pull happy in opposite directions
    assert "Euphoric" not in vibe.classify(dark, st)["moods"]


def test_moodtheme_is_read_by_class_name():
    # Same scores, model class list in a different order -> same tags.
    lib = _library(150)
    st = vibe.library_stats(lib, LABELS)
    perm = list(reversed(vibe.MOODTHEME_CLASSES))
    labels2 = vibe.Labels(maest=LABELS.maest, moodtheme=perm)

    def reorder(r):
        r = dict(r)
        mt = r["moodtheme"]
        r["moodtheme"] = np.array([mt[MT[c]] for c in perm], dtype=np.float32)
        return r
    lib2 = [reorder(r) for r in lib]
    st2 = vibe.library_stats(lib2, labels2)
    assert [vibe.classify(r, st) for r in lib] == [vibe.classify(r, st2) for r in lib2]


def test_mood_margin_breaks_borderline_ties():
    st = vibe.library_stats(_library(50), LABELS)
    real = vibe.mood_scores
    cases = [
        ({"Dark": 0.95, "Deep": 0.94, "Euphoric": 0.10}, ["Dark", "Deep"]),
        ({"Dark": 0.95, "Deep": 0.94, "Hypnotic": 0.93}, []),          # 3 near-tied: no clear cut
        ({"Dark": 0.99, "Deep": 0.94, "Hypnotic": 0.93}, ["Dark"]),     # clear #1, #2 ~ #3
        ({"Dark": 0.95, "Deep": 0.94, "Hypnotic": 0.85}, ["Dark", "Deep"]),
        ({"Dark": 0.81, "Deep": 0.79}, []),                            # top ~ next: none
        ({"Dark": 0.90, "Deep": 0.50}, ["Dark"]),
        ({"Dark": 0.70}, []),
    ]
    try:
        for pct, want in cases:
            vibe.mood_scores = lambda row, stats, _p=pct: dict(_p)   # classify() looks it up here
            got = vibe.classify(_row(), st)["moods"]
            assert got == want, (pct, got, want)
    finally:
        vibe.mood_scores = real


def test_vibe_tags_flattens_energy_first():
    assert vibe.vibe_tags({"energy": "Peak", "moods": ["Dark"]}) == ["Peak", "Dark"]
    assert vibe.vibe_tags({"energy": None, "moods": []}) == []


# ── genre + comp (ported from pipeline_03) ────────────────────────────────────

def _old_classify_genre(gs, elec_genre_idx, nonelec_genre_idx):
    """Verbatim copy of pipeline_03_tag.classify_genre before the move."""
    tags = []
    for g, idx in elec_genre_idx.items():
        if float(gs[idx]) >= 0.15:
            tags.append(g)
    ne = [p for p, idxs in nonelec_genre_idx.items()
          if idxs and max(gs[i] for i in idxs) >= 0.05]
    tags.extend(ne)
    if not tags:
        tags.append("Others")
    return tags


def test_genre_index_matches_by_name_and_normalised_name():
    assert LABELS.elec_genre_idx["Techno"] == 0
    assert LABELS.elec_genre_idx["Drum N Bass"] == 6      # "Drum n Bass" in MAEST
    assert LABELS.nonelec_genre_idx["Rock"] == [7, 8]
    assert LABELS.nonelec_genre_idx["Reggae"] == []


def test_classify_genre_unchanged_from_pipeline_03():
    rng = np.random.default_rng(3)
    for _ in range(300):
        gs = (rng.random(len(LABELS.maest)) ** 4).astype(np.float32)
        want = _old_classify_genre(gs, LABELS.elec_genre_idx, LABELS.nonelec_genre_idx)
        assert vibe.classify_genre(gs, LABELS) == want
        assert vibe.classify_genre({"genre_scores": gs.tobytes()}, LABELS) == want


def test_classify_genre_missing_scores_give_no_tag():
    assert vibe.classify_genre(None, LABELS) == []
    assert vibe.classify_genre({"genre_scores": None}, LABELS) == []
    assert vibe.classify_genre(np.zeros(3, dtype=np.float32), LABELS) == []   # wrong model
    assert vibe.classify_genre(np.zeros(len(LABELS.maest), dtype=np.float32), LABELS) == ["Others"]


def _old_classify_components(vp, inst_scores, gs, instrument_classes, elec_genre_idx, n_maest):
    """pipeline_03_tag.classify_components before the move (prefix kept)."""
    INST = vibe.INST
    INST_MAP = {"Comp - " + k: v for k, v in vibe.INST_MAP.items()}
    tags = []
    v = float(vp) if vp is not None else 0.5
    if v >= INST["vocal"]:        tags.append("Comp - Vocal")
    if v <  INST["instrumental"]: tags.append("Comp - Instrumental")
    if inst_scores is not None:
        cl = [c.lower() for c in instrument_classes]

        def gi(n):
            try:    return cl.index(n.lower())
            except ValueError: return None

        def mi(names):
            idxs = [gi(n) for n in names if gi(n) is not None]
            return float(np.mean([inst_scores[i] for i in idxs])) if idxs else 0.0
        for tag, (src, thr) in INST_MAP.items():
            if mi(src) >= thr:
                tags.append(tag)
        syn  = mi(["synthesizer"]); comp = mi(["computer", "sampler"])
        if syn + comp * 0.3 >= 0.67:
            tags.append("Comp - Synth Lead")
        kb = mi(["keyboard", "electricpiano"])
        if (syn + kb) / 2 >= INST["arpeggio"]:
            tags.append("Comp - Arpeggio")
        pi = [j for j in (gi(n) for n in ["piano", "keyboard", "electricpiano", "rhodes"]) if j is not None]
        if pi and max(inst_scores[i] for i in pi) >= 0.15:
            tags.append("Comp - Piano / Keys")
        if gs is not None and len(gs) == n_maest:
            bass = mi(["bass"])
            acid = max(float(gs[elec_genre_idx["Acid"]]) if "Acid" in elec_genre_idx else 0.0,
                       float(gs[elec_genre_idx["Acid House"]]) if "Acid House" in elec_genre_idx else 0.0)
            if syn >= INST["acid_synth"] and bass >= INST["acid_bass"] and acid >= INST["acid_genre"]:
                tags.append("Comp - Acid Line")
            wob = max(float(gs[elec_genre_idx["Dubstep"]]) if "Dubstep" in elec_genre_idx else 0.0,
                      float(gs[elec_genre_idx["Bassline"]]) if "Bassline" in elec_genre_idx else 0.0)
            if bass >= INST["wobble_bass"] and wob >= INST["wobble_genre"]:
                tags.append("Comp - Wobble Bass")
    return tags


def test_classify_components_unchanged_from_pipeline_03():
    rng = np.random.default_rng(5)
    n_inst = len(LABELS.instrument)
    for _ in range(400):
        vp = float(rng.random())
        inst = (rng.random(n_inst) ** 2).astype(np.float32)
        gs = (rng.random(len(LABELS.maest)) ** 3).astype(np.float32)
        want = _old_classify_components(vp, inst, gs, LABELS.instrument,
                                        LABELS.elec_genre_idx, len(LABELS.maest))
        got = vibe.classify_components({"vocals_prob": vp, "instrument": inst,
                                        "genre_scores": gs}, LABELS)
        assert [vibe.COMP_PREFIX + t for t in got] == want, (got, want)
        assert set(got) <= set(vibe.COMP_LABELS)


def test_components_missing_vocals_is_no_tag():
    # The old code treated a missing vocals score as 0.5 -> "Comp - Vocal".
    assert vibe.classify_components({"vocals_prob": None, "instrument": None}, LABELS) == []
    assert vibe.classify_components({"vocals_prob": 0.9}, LABELS) == ["Vocal"]
    assert vibe.classify_components({"vocals_prob": 0.1}, LABELS) == ["Instrumental"]


def test_rescored_vocal_cut_is_library_relative():
    # Re-scored rows read much higher on the voice head: with library stats the cut keeps
    # the old shares (top 9% Vocal, bottom 45% Instrumental) instead of the absolute 0.50.
    vals = np.linspace(0.3, 0.9, 100)
    stats = {"vocals_sorted": np.sort(vals)}
    cur = lambda v: {"vocals_prob": v, "features_version": vibe.FEATURES_VERSION}   # noqa: E731
    assert vibe.classify_components(cur(0.65), LABELS, stats) == []           # mid-library: neither
    assert vibe.classify_components(cur(0.89), LABELS, stats) == ["Vocal"]
    assert vibe.classify_components(cur(0.35), LABELS, stats) == ["Instrumental"]
    # Old rows (and calls without stats) keep the absolute cuts.
    assert vibe.classify_components({"vocals_prob": 0.55}, LABELS, stats) == ["Vocal"]


def test_track_tags_bundles_everything():
    lib = _library(50)
    st = vibe.library_stats(lib, LABELS)
    r = dict(lib[0], genre_scores=np.zeros(len(LABELS.maest), dtype=np.float32),
             instrument=None, vocals_prob=5.0)      # above the whole library: Vocal (relative cut)
    t = vibe.track_tags(r, st)
    assert t["genre"] == ["Others"] and t["components"] == ["Vocal"]
    assert t["energy"] in vibe.ENERGY_LABELS


# ── DB helpers ────────────────────────────────────────────────────────────────

def _db(v2: bool):
    c = sqlite3.connect(":memory:")
    c.executescript("""
        CREATE TABLE tracks (path TEXT PRIMARY KEY, bpm REAL, genre TEXT, date_added TEXT,
            vocals_prob REAL, danceability REAL, party_score REAL, timbre REAL,
            mood_aggressive REAL, mood_happy REAL, mood_relaxed REAL, mood_sad REAL,
            mood_acoustic REAL, mood_party REAL);
        CREATE TABLE track_metadata (track_path TEXT PRIMARY KEY, genre_scores BLOB,
            embeddings BLOB, moodtheme BLOB, instrument BLOB);
    """)
    if v2:
        for col, typ in vibe.V2_TRACK_COLUMNS.items():
            c.execute(f"ALTER TABLE tracks ADD COLUMN {col} {typ}")
        for col, typ in vibe.V2_META_COLUMNS.items():
            c.execute(f"ALTER TABLE track_metadata ADD COLUMN {col} {typ}")
    mt = np.arange(56, dtype=np.float32).tobytes()
    for i in range(4):
        c.execute("INSERT INTO tracks (path, bpm, mood_party) VALUES (?, ?, ?)", (f"/a/{i}", 120 + i, 0.5))
        c.execute("INSERT INTO track_metadata (track_path, embeddings, moodtheme) VALUES (?, ?, ?)",
                  (f"/a/{i}", b"\0" * 8 if i < 3 else None, mt))
    if v2:
        c.execute("UPDATE tracks SET features_version=2 WHERE path IN ('/a/0', '/a/3')")
    return c


def test_fetch_rows_on_an_old_db():
    rows = vibe.fetch_rows(_db(v2=False))
    assert len(rows) == 4
    assert all(r["features_version"] is None and r["moodtheme_p90"] is None for r in rows)
    assert rows[0]["moodtheme"][5] == 5.0
    assert vibe.rescore_counts(_db(v2=False)) == {"total": 3, "outdated": 3, "failed": 0, "no_file": 0}


def test_rescore_counts_after_upgrade():
    c = _db(v2=True)
    # /a/3 has no embeddings -> not counted; /a/0 is current
    assert vibe.rescore_counts(c) == {"total": 3, "outdated": 2, "failed": 0, "no_file": 0}
    rows = vibe.fetch_rows(c, paths=["/a/0"])
    assert len(rows) == 1 and vibe.is_current(rows[0])
    # A failed re-score isn't counted again, nor a track whose file is gone.
    c.execute("UPDATE tracks SET features_version=? WHERE path='/a/1'", (-vibe.FEATURES_VERSION,))
    assert vibe.rescore_counts(c, exists=lambda p: p != "/a/2") == {"total": 3, "outdated": 0,
                                                                   "failed": 1, "no_file": 1}


def test_labels_load_from_model_dir_or_fall_back(tmp_path=None):
    import json
    import tempfile
    d = Path(tmp_path or tempfile.mkdtemp())
    lab = vibe.Labels.from_model_dir(d)           # empty folder -> built-in lists
    assert lab.moodtheme == list(vibe.MOODTHEME_CLASSES) and lab.maest == []
    (d / vibe.LABEL_FILES["maest"]).write_text(json.dumps({"classes": ["Electronic---Techno"]}),
                                               encoding="utf-8")
    lab = vibe.Labels.from_model_dir(d)
    assert lab.elec_genre_idx == {"Techno": 0}


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  ok    {name}")
            except AssertionError as e:
                failed += 1
                print(f"  FAIL  {name}: {e}")
            except Exception as e:
                failed += 1
                print(f"  ERROR {name}: {type(e).__name__}: {e}")
    print(f"\n{'FAILED' if failed else 'all passed'} ({failed} failing)")
    sys.exit(1 if failed else 0)
