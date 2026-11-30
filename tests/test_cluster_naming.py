"""Tests for cluster_naming.py. Run with either:
    python -m pytest tests          (if pytest is installed)
    python tests/test_cluster_naming.py   (no dependencies)
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cluster_naming import name_clusters, bpm_label, SEP   # noqa: E402


def _lib(spec):
    """spec: list of (cluster_id, genres, bpm, vibes) repeated n times -> parallel lists."""
    a, g, b, v = [], [], [], []
    for n, cid, genres, bpm, vibes in spec:
        for _ in range(n):
            a.append(cid); g.append(list(genres)); b.append(bpm); v.append(list(vibes))
    return a, g, b, v


def test_distinctive_genre_beats_common_one():
    # House is everywhere; cluster 1 is still House-heavy but its *flavour* is Disco.
    a, g, b, v = _lib([
        (60, 0, ["House", "Tech House"], 128, []),
        (40, 1, ["House", "Disco"], 122, []),
        (60, 2, ["House", "Deep House"], 120, []),
    ])
    names = name_clusters(a, g, b, v)
    assert "Disco" in names[1]["genres"]
    assert "Disco" in names[1]["name"]


def test_dominant_genre_shown_first():
    a, g, b, v = _lib([
        (50, 0, ["Techno", "Hard Techno"], 145, []),
        (50, 1, ["Drum N Bass", "Jungle"], 174, []),
    ])
    names = name_clusters(a, g, b, v)
    assert names[0]["name"].startswith("Techno")
    assert names[1]["name"].startswith("Drum N Bass")


def test_bpm_tight_vs_wide():
    assert bpm_label([124, 124, 125, 123]) == "124 BPM"
    assert bpm_label([110, 118, 126, 134, 140]) == "118–134 BPM"
    assert bpm_label([None, 0, float("nan")]) == ""


def test_near_duplicate_names_are_disambiguated():
    # Same two genres, BPM 1 apart: must not both read "House · Tech House · 12x BPM".
    a, g, b, v = _lib([
        (40, 0, ["House", "Tech House", "Techno"], 128, ["Driving"]),
        (40, 1, ["House", "Tech House", "Deep House"], 127, ["Deep"]),
        (40, 2, ["Trance"], 138, []),
    ])
    names = name_clusters(a, g, b, v)
    n0 = names[0]["name"].split(SEP)[:-1]
    n1 = names[1]["name"].split(SEP)[:-1]
    assert n0 != n1


def test_identical_clusters_get_numbered():
    a, g, b, v = _lib([
        (30, 0, ["House"], 124, []),
        (20, 1, ["House"], 124, []),
    ])
    names = name_clusters(a, g, b, v)
    assert names[0]["name"] != names[1]["name"]
    assert names[1]["name"].endswith(" II")     # smaller cluster gets the suffix


def test_no_genre_falls_back_to_prefix():
    a, g, b, v = _lib([(10, 0, [], 120, []), (10, -1, ["House"], 125, [])])
    names = name_clusters(a, g, b, v, fallback_prefix="K-Means")
    assert names[0]["name"] == f"K-Means 1{SEP}120 BPM"
    assert -1 not in names                       # noise isn't named


def test_one_genre_library_still_names():
    a, g, b, v = _lib([(20, 0, ["Techno"], 130, []), (20, 1, ["Techno"], 145, [])])
    names = name_clusters(a, g, b, v)
    assert names[0]["name"] == f"Techno{SEP}130 BPM"
    assert names[1]["name"] == f"Techno{SEP}145 BPM"


if __name__ == "__main__":
    fails = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok    {name}")
            except AssertionError as e:
                fails += 1
                print(f"FAIL  {name}: {e}")
    sys.exit(1 if fails else 0)
