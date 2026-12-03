"""Tests for tag_edits.py (the tag editor's pending edits). Run with either:
    python -m pytest tests
    python tests/test_tag_edits.py
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tag_edits as te   # noqa: E402

CAT = [{"id": "genre.techno", "section": "Genre", "name": "Techno"},
       {"id": "flag.favorite", "section": "Flag", "name": "Flag - Favorite"},
       {"id": "floor.main", "section": "Floor", "name": "Floor - Main Floor"}]


def test_diff_and_cancel():
    base = {"Genre": ["Techno"], "Set Position": [], "Vibe": ["Dark"], "Extras": []}
    new = {"Genre": ["Techno", "House"], "Set Position": [], "Vibe": [], "Extras": ["Flag - Favorite"]}
    assert te.diff(base, new) == {"add": ["Flag - Favorite", "House"], "remove": ["Dark"]}
    # putting a removed tag back cancels the edit: nothing stored for the track
    edits = te.set_edit({}, "k", te.diff(base, new), at="t")
    assert edits["k"]["remove"] == ["Dark"]
    te.set_edit(edits, "k", te.diff(base, base))
    assert edits == {}


def test_apply_display():
    tags = {"Genre": ["Techno"], "Set Position": [], "Vibe": ["Dark"], "Extras": []}
    out = te.apply_display(tags, {"add": ["Flag - Favorite", "Peak Time"], "remove": ["Dark"]},
                           {"Peak Time": "Set Position", "Flag - Favorite": "Extras"})
    assert out == {"Genre": ["Techno"], "Set Position": ["Peak Time"], "Vibe": [], "Extras": ["Flag - Favorite"]}
    assert tags["Vibe"] == ["Dark"]                         # input untouched
    assert te.apply_display(tags, None, {}) == tags


def test_name_index_and_resolve():
    idx = te.name_index(CAT)
    assert idx["Flag - Favorite"] == "flag.favorite" and idx["Favorite"] == "flag.favorite"
    r, unknown = te.resolve({"k": {"add": ["Techno", "Main Floor", "Bogus"], "remove": ["Flag - Favorite"]}}, idx)
    assert r == {"k": {"add": {"genre.techno", "floor.main"}, "remove": {"flag.favorite"}}}
    assert unknown == {"Bogus"}


def test_load_ignores_legacy_and_drop_applied_keeps_newer_edits():
    with tempfile.TemporaryDirectory() as d:
        # the old tag_overrides.json shape (full sets per group) is not an edit
        (Path(d) / te.EDITS_FILE).write_text(json.dumps({
            "old": {"Genre": ["House"], "Extras": ["Flag - Favorite"]},
            "a": {"add": ["Techno"], "remove": [], "at": "1"},
            "b": {"add": [], "remove": ["Flag - Favorite"], "at": "1"}}), encoding="utf-8")
        edits = te.load(d)
        assert set(edits) == {"a", "b"}
        run_saw = dict(edits)
        # while the Tag run was going the user edited b again
        te.set_edit(edits, "b", {"add": ["Techno"], "remove": []}, at="2")
        te.save(d, edits)
        assert te.drop_applied(d, run_saw) == 1
        assert set(te.load(d)) == {"b"}
    with tempfile.TemporaryDirectory() as d:
        assert te.load(d) == {}
        (Path(d) / te.EDITS_FILE).write_text("{broken", encoding="utf-8")
        assert te.load(d) == {}


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
