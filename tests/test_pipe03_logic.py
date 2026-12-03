"""Tests for the pure decision helpers of pipeline_03_tag.py (who gets which tag).
Run with either:
    python -m pytest tests            (if pytest is installed)
    python tests/test_pipe03_logic.py (needs numpy only; no Rekordbox, no Spotify)
All data is synthetic: a tiny catalog, a fake rb_tags plan and hand-made rows.
"""
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np   # noqa: E402

import pipeline_03_tag as p03   # noqa: E402
import vibe                     # noqa: E402

LABELS = vibe.Labels(maest=["Electronic---Techno", "Electronic---Acid", "Rock---Punk"])
NOW = datetime(2026, 11, 30, 12, 0, 0)
AUDIO = "/mnt/e/Lib/audio"

CATALOG = {"groups": [], "tags": [
    {"id": "genre.techno", "section": "Genre", "name": "Techno", "auto_key": "Techno"},
    {"id": "genre.rock", "section": "Genre", "name": "Rock", "auto_key": "Rock"},
    {"id": "genre.others", "section": "Genre", "name": "Others", "auto_key": "Others"},
    {"id": "vibe.chill", "section": "Vibe", "name": "Chill", "auto_key": "Chill"},
    {"id": "comp.vocal", "section": "Comp", "name": "Comp - Vocal", "auto_key": "Comp - Vocal"},
    {"id": "comp.instrumental", "section": "Comp", "name": "Comp - Instrumental",
     "auto_key": "Comp - Instrumental"},
    {"id": "flag.recently_added", "section": "Flag", "name": "Flag - Recently Added", "role": "recently_added"},
    {"id": "flag.remove", "section": "Flag", "name": "Flag - Remove", "role": "remove"},
    {"id": "flag.redownload", "section": "Flag", "name": "Flag - Redownload", "role": "redownload"},
    {"id": "flag.favorite", "section": "Flag", "name": "Flag - Favorite", "sp_list": True},
    {"id": "floor.main", "section": "Floor", "name": "Floor - Main Floor", "sp_list": True},
]}
RB_ID = {"genre.techno": "11", "genre.rock": "12", "genre.others": "13", "vibe.chill": "21",
         "comp.vocal": "31", "comp.instrumental": "32", "flag.recently_added": "41",
         "flag.remove": "42", "flag.redownload": "43", "flag.favorite": "44", "floor.main": "45"}
UNKNOWN = "999"          # a tag STACKS doesn't know


def _plan(overrides=None):
    tags = []
    for t in CATALOG["tags"]:
        it = {"tag_id": t["id"], "action": "none", "rb_mytag_id": RB_ID[t["id"]], "old_name": t["name"],
              "new_name": t["name"]}
        it.update((overrides or {}).get(t["id"], {}))
        tags.append(it)
    return {"hash": "planhash", "tags": tags, "summary": {"changes": 0}}


def _gs(techno=0.0, acid=0.0, punk=0.0):
    return np.array([techno, acid, punk], dtype=np.float32)


def _row(path, gs=None, vocals=None, inst=True, date="2026-01-01", version=1):
    return {"path": path, "genre_scores": gs, "vocals_prob": vocals, "date_added": date,
            "instrument": np.zeros(len(vibe.INSTRUMENT_CLASSES), dtype=np.float32) if inst else None,
            "features_version": version}


def _path(n):
    return f"{AUDIO}/t{n}.mp3"


def _run(rows, assign, *, content=None, unanalysed=(), plan=None, ledger=None, sp=None, smart=False,
         all_content=None, fresh=(), catalog=None, overwrite=True, edits=None):
    # overwrite=True: the behaviour before 3 Dec (the default is now add-only, tested below)
    content = content if content is not None else {p03.to_key(r["path"]): f"c{i}" for i, r in enumerate(rows)}
    all_content = all_content or {cid: k for k, cid in content.items()}
    return p03.compute_changes(
        catalog=catalog or CATALOG, plan=plan or _plan(), content=content, unanalysed=set(unanalysed),
        all_content=all_content, assign={k: set(v) for k, v in assign.items()}, rows=rows, labels=LABELS,
        stats={"n": 0}, ledger=ledger or {}, sp_members=sp, now=NOW, smart_playlists=smart,
        recently_added_days=30, audio_root=AUDIO, sp_fresh=fresh, overwrite=overwrite, edits=edits)


def _ed(n, add=(), remove=()):
    return {p03.to_key(_path(n)): {"add": set(add), "remove": set(remove)}}


def test_unsynced_or_empty_list_never_strips_rb_tags():
    # The user's case: spot says Favorite + Main Floor, RB has both, the (new, prefixed)
    # Spotify lists are empty. Unsynced lists must be FILLED from RB, not read as
    # "Spotify removed these" (which would strip the user's tags in Rekordbox).
    rows = [_row(_path(0), gs=_gs(techno=0.9))]
    led = {p03.to_key(_path(0)): {"_spotify_id": "sp0", "spot": ["Flag - Favorite", "Floor - Main Floor"]}}
    sp = {"flag.favorite": set(), "floor.main": set()}
    ch = _run(rows, {"11": {"c0"}, "44": {"c0"}, "45": {"c0"}}, ledger=led, sp=sp,
              fresh={"flag.favorite", "floor.main"})
    assert "flag.favorite" not in ch["remove"] and "floor.main" not in ch["remove"]
    assert ch["sp_add"] == {"flag.favorite": ["sp0"], "floor.main": ["sp0"]}
    # Without the fresh marking the same input reads as "Spotify emptied both lists".
    ch2 = _run(rows, {"11": {"c0"}, "44": {"c0"}, "45": {"c0"}}, ledger=led, sp=sp)
    assert ch2["remove"].get("flag.favorite") == ["c0"]


def test_user_added_auto_section_tag_is_never_stripped():
    # "Bootleg" added to Genre in the editor: no classifier emits it -> hand tags stay.
    cat = {"groups": [], "tags": CATALOG["tags"] + [
        {"id": "genre.bootleg", "section": "Genre", "name": "Bootleg", "auto_key": "Bootleg"}]}
    plan = _plan()
    plan["tags"].append({"tag_id": "genre.bootleg", "action": "none", "rb_mytag_id": "14",
                         "old_name": "Bootleg", "new_name": "Bootleg"})
    rows = [_row(_path(0), gs=_gs(techno=0.9))]
    ch = _run(rows, {"11": {"c0"}, "14": {"c0"}}, plan=plan, catalog=cat)
    assert "genre.bootleg" not in ch["remove"]


def test_unsynced_list_still_takes_rb_changes():
    # RB gained a tag since spot: it is added to the unsynced list too.
    rows = [_row(_path(0), gs=_gs(techno=0.9))]
    led = {p03.to_key(_path(0)): {"_spotify_id": "sp0", "spot": []}}
    ch = _run(rows, {"11": {"c0"}, "44": {"c0"}}, ledger=led, sp={"flag.favorite": set()},
              fresh={"flag.favorite"})
    assert ch["sp_add"] == {"flag.favorite": ["sp0"]} and ch["remove"] == {}


def test_first_sync_is_a_union_never_a_removal():
    # 1 Dec 2026: the Set Position lists were linked for the first time; tracks the user
    # had just put on them (no spot yet, no RB tag) were taken OFF Spotify. A first sync
    # merges: Spotify-only -> tagged in RB, RB-only -> added to the list, nothing removed.
    rows = [_row(_path(0), gs=_gs(techno=0.9)), _row(_path(1), gs=_gs(techno=0.9)),
            _row(_path(2), gs=_gs(techno=0.9))]
    k = [p03.to_key(_path(i)) for i in range(3)]
    led = {k[0]: {"_spotify_id": "sp0", "spot": None},                 # new download, on the list
           k[1]: {"_spotify_id": "sp1", "spot": ["Flag - Favorite"]},  # RB tag only
           k[2]: {"_spotify_id": "sp2", "spot": ["Flag - Favorite"]}}  # old agreed state, now nowhere
    sp = {"flag.favorite": {"sp0"}, "floor.main": set()}
    ch = _run(rows, {"11": {"c0", "c1", "c2"}, "44": {"c1"}}, ledger=led, sp=sp,
              fresh={"flag.favorite", "floor.main"})
    assert ch["add"].get("flag.favorite") == ["c0"]
    assert ch["sp_add"].get("flag.favorite") == ["sp1"]
    assert not ch["sp_remove"] and "flag.favorite" not in ch["remove"]
    assert ch["spot"][k[0]]["spot"] == ["Flag - Favorite"]


def test_notes_are_readable_and_grouped():
    lines = p03.note_lines([f"sp_list_filled_from_rb:set_position.{n}" for n in ("riser", "closer")]
                           + ["rb_duplicate_tracks", "some_new_code:x"])
    assert lines == ["2 Spotify lists synced for the first time: Rekordbox and Spotify are merged, "
                     "nothing is removed."]


def test_auto_label_strips_comp_prefix():
    assert p03.auto_label({"section": "Comp", "auto_key": "Comp - Acid Line"}) == "Acid Line"
    assert p03.auto_label({"section": "Comp", "auto_key": "Acid Line"}) == "Acid Line"
    assert p03.auto_label({"section": "Genre", "auto_key": "Funk / Soul"}) == "Funk / Soul"
    assert p03.auto_label({"section": "Flag", "auto_key": None}) is None


def test_genre_reassigned_and_unknown_tag_untouched():
    rows = [_row(_path(0), gs=_gs(techno=0.9))]
    ch = _run(rows, {"12": {"c0"}, UNKNOWN: {"c0"}})
    assert ch["add"] == {"genre.techno": ["c0"]}
    assert ch["remove"] == {"genre.rock": ["c0"]}
    assert ch["counts"]["Genre"] == {"add": 1, "remove": 1, "tracks_first": 0, "tracks_changed": 1,
                                     "tracks_kept": 0}
    assert UNKNOWN not in str(ch["remove"])


def test_default_keeps_hand_tags_and_fills_empty_groups():
    # 3 Dec (user): tags set by hand are never replaced; only groups a track has no tag in
    # get STACKS' tags. t0 has Rock by hand (STACKS says Techno) -> kept; t1 has no Genre.
    rows = [_row(_path(0), gs=_gs(techno=0.9)), _row(_path(1), gs=_gs(techno=0.9))]
    ch = _run(rows, {"12": {"c0"}}, overwrite=False)
    assert ch["add"] == {"genre.techno": ["c1"]}, ch["add"]
    assert ch["remove"] == {}
    assert ch["counts"]["Genre"]["tracks_kept"] == 1 and ch["counts"]["Genre"]["tracks_first"] == 1
    # a hand-added tag in an auto group the classifier never emits still counts as "tagged"
    cat = {"groups": [], "tags": CATALOG["tags"] + [
        {"id": "genre.bootleg", "section": "Genre", "name": "Bootleg", "kind": "manual"}]}
    rb = dict(RB_ID, **{"genre.bootleg": "14"})
    plan = {"hash": "p", "summary": {"changes": 0}, "tags": [
        {"tag_id": t["id"], "action": "none", "rb_mytag_id": rb[t["id"]], "old_name": t["name"],
         "new_name": t["name"]} for t in cat["tags"]]}
    ch = _run([_row(_path(0), gs=_gs(techno=0.9))], {"14": {"c0"}}, catalog=cat, plan=plan, overwrite=False)
    assert "genre.techno" not in ch["add"]
    # the old behaviour on request, and preview/apply can't mix the modes
    ch_ow = _run(rows, {"12": {"c0"}}, overwrite=True)
    assert ch_ow["remove"] == {"genre.rock": ["c0"]}
    assert p03.changes_hash(_plan(), ch) != p03.changes_hash(_plan(), ch_ow)


def test_default_still_syncs_the_users_own_removals():
    # Floor - Main Floor was agreed (spot) and is gone from Spotify now: the user removed
    # it there, so it goes in Rekordbox too -- also in the add-only default.
    rows = [_row(_path(0), gs=_gs(techno=0.9))]
    led = {p03.to_key(_path(0)): {"_spotify_id": "sp0", "spot": ["Floor - Main Floor"]}}
    ch = _run(rows, {"45": {"c0"}}, ledger=led, sp={"floor.main": set(), "flag.favorite": {"x"}},
              overwrite=False)
    assert ch["remove"].get("floor.main") == ["c0"], ch["remove"]


def test_editor_edits_win_on_auto_tags_and_removals_stay_off():
    # t0 already tagged Rock (default mode keeps it); the editor adds Techno and removes
    # Rock -> both written although the group is "already tagged".
    rows = [_row(_path(0), gs=_gs(techno=0.9))]
    k0 = p03.to_key(_path(0))
    ch = _run(rows, {"12": {"c0"}}, overwrite=False, edits=_ed(0, add={"genre.others"}, remove={"genre.rock"}))
    assert ch["add"] == {"genre.others": ["c0"]} and ch["remove"] == {"genre.rock": ["c0"]}
    assert ch["edits"] == {"applied": [k0], "pending": []}
    assert ch["user_removed"] == {k0: {"add": ["genre.rock"], "clear": ["genre.others"]}}
    # the removal is remembered: with Genre empty, STACKS fills it -- but never with a tag
    # the user took off (here Techno, the classifier's pick)
    led = {k0: {}}
    p03.update_ledger(led, _run(rows, {}, overwrite=False, edits=_ed(0, remove={"genre.techno"})), spot=False)
    assert led[k0]["tags_removed_by_user"] == ["genre.techno"]
    ch2 = _run(rows, {}, overwrite=False, ledger=led)
    assert "genre.techno" not in ch2["add"]
    # Overwrite: STACKS decides again and the memory is cleared
    ch3 = _run(rows, {}, overwrite=True, ledger=led)
    assert ch3["add"].get("genre.techno") == ["c0"]
    p03.update_ledger(led, ch3, spot=False)
    assert "tags_removed_by_user" not in led[k0]
    # adding it back in the editor clears it too
    led[k0]["tags_removed_by_user"] = ["genre.techno"]
    p03.update_ledger(led, _run(rows, {}, overwrite=False, ledger=led, edits=_ed(0, add={"genre.techno"})),
                      spot=False)
    assert "tags_removed_by_user" not in led[k0]


def test_editor_edit_on_synced_tag_counts_as_rekordbox_change():
    # Favorite added and Main Floor removed in the editor: Rekordbox AND Spotify follow.
    rows = [_row(_path(0), gs=_gs(techno=0.9))]
    k0 = p03.to_key(_path(0))
    led = {k0: {"_spotify_id": "sp0", "spot": ["Floor - Main Floor"]}}
    sp = {"flag.favorite": set(), "floor.main": {"sp0"}}
    ch = _run(rows, {"11": {"c0"}, "45": {"c0"}}, ledger=led, sp=sp, overwrite=False,
              edits=_ed(0, add={"flag.favorite"}, remove={"floor.main"}))
    assert ch["add"] == {"flag.favorite": ["c0"]} and ch["remove"] == {"floor.main": ["c0"]}
    assert ch["sp_add"] == {"flag.favorite": ["sp0"]} and ch["sp_remove"] == {"floor.main": ["sp0"]}
    assert ch["spot"][k0]["spot"] == ["Flag - Favorite"]
    assert ch["authority"] == {"editor": 1}
    # an edit that only reverts an unsynced Rekordbox change still gets written
    led2 = {k0: {"_spotify_id": "sp0", "spot": []}}
    ch2 = _run(rows, {"11": {"c0"}, "44": {"c0"}}, ledger=led2, sp={"flag.favorite": set(), "floor.main": set()},
               overwrite=False, edits=_ed(0, remove={"flag.favorite"}))
    assert ch2["remove"] == {"flag.favorite": ["c0"]} and not ch2["sp_add"]


def test_editor_edits_without_spotify_sync_and_pending_tracks():
    # Spotify tag lists off: user tags are written straight to Rekordbox.
    rows = [_row(_path(0), gs=_gs(techno=0.9)), _row(_path(1), gs=_gs(techno=0.9))]
    content = {p03.to_key(_path(0)): "c0"}                   # t1 not in Rekordbox yet
    edits = {**_ed(0, add={"floor.main"}), **_ed(1, add={"flag.favorite"})}
    ch = _run(rows, {"11": {"c0"}}, content=content, sp=None, overwrite=False, edits=edits)
    assert ch["add"] == {"floor.main": ["c0"]}
    assert ch["edits"] == {"applied": [p03.to_key(_path(0))], "pending": [p03.to_key(_path(1))]}
    # the edits change what an apply does, so they are part of the hash
    plain = _run(rows, {"11": {"c0"}}, content=content, sp=None, overwrite=False)
    assert p03.changes_hash(_plan(), ch) != p03.changes_hash(_plan(), plain)


def test_counts_split_first_tag_from_changed_tag():
    # t0 has no Genre tag in RB yet (first tag), t1 had Rock and becomes Techno (changed).
    rows = [_row(_path(0), gs=_gs(techno=0.9)), _row(_path(1), gs=_gs(techno=0.9))]
    ch = _run(rows, {"12": {"c1"}})
    assert ch["add"] == {"genre.techno": ["c0", "c1"]}
    c = ch["counts"]["Genre"]
    assert (c["tracks_first"], c["tracks_changed"]) == (1, 1), c


def test_missing_scores_keep_existing_tags():
    rows = [_row(_path(0), gs=None, vocals=None, inst=False)]
    ch = _run(rows, {"12": {"c0"}, "21": {"c0"}, "31": {"c0"}})
    assert ch["add"] == {} and ch["remove"] == {}
    assert ch["tagged"] == 1


def test_vibe_needs_current_scores():
    # stats n=0 / features_version 1: old Vibe tags stay until Embed re-scores.
    rows = [_row(_path(0), gs=_gs(techno=0.9))]
    ch = _run(rows, {"11": {"c0"}, "21": {"c0"}})
    assert "vibe.chill" not in ch["remove"]


def test_comp_not_judged_on_old_scores():
    # Old (pre-re-score) rows keep their Comp tags: old and new scores aren't comparable.
    rows = [_row(_path(0), gs=_gs(techno=0.9), vocals=0.9, version=1)]
    ch = _run(rows, {"11": {"c0"}, "32": {"c0"}})
    assert "comp.instrumental" not in ch["remove"] and "comp.vocal" not in ch["add"]


def test_comp_vocal_judged_only_with_vocals_score():
    rows = [_row(_path(0), gs=_gs(techno=0.9), vocals=None, version=2),
            _row(_path(1), gs=_gs(techno=0.9), vocals=0.9, version=2)]
    ch = _run(rows, {"11": {"c0", "c1"}, "31": {"c0"}, "32": {"c0", "c1"}})
    assert ch["add"] == {"comp.vocal": ["c1"]}
    assert ch["remove"] == {"comp.instrumental": ["c1"]}


def test_skipped_tracks_not_in_rb_or_not_analysed():
    rows = [_row(_path(0), gs=_gs(techno=0.9)), _row(_path(1)), _row(_path(2))]
    content = {p03.to_key(_path(0)): "c0"}
    ch = _run(rows, {}, content=content, unanalysed={p03.to_key(_path(2))})
    assert ch["skipped_not_in_rb"] == sorted([_path(1), _path(2)])
    assert ch["not_analysed"] == [_path(2)]
    assert ch["touched"] == [p03.to_key(_path(0))]


def test_recently_added_smart_mode_removes_everywhere():
    rows = [_row(_path(0), gs=_gs(techno=0.9), date="2026-11-29")]
    ch = _run(rows, {"11": {"c0"}, "41": {"c0", "c_not_in_library"}}, smart=True)
    assert ch["remove"]["flag.recently_added"] == ["c0", "c_not_in_library"]
    assert "flag.recently_added" not in ch["add"]
    assert ch["recently_added"]["mode"] == "smart"


def test_recently_added_tag_mode_is_date_based():
    rows = [_row(_path(0), gs=_gs(techno=0.9), date=(NOW - timedelta(days=2)).isoformat()),
            _row(_path(1), gs=_gs(techno=0.9), date="2026-01-01"),
            _row(_path(2), gs=_gs(techno=0.9), date=None)]
    ch = _run(rows, {"11": {"c0", "c1", "c2"}, "41": {"c1", "c2"}})
    assert ch["add"]["flag.recently_added"] == ["c0"]
    assert ch["remove"]["flag.recently_added"] == ["c1"]      # c2: no date -> left alone


def test_flags_inside_library_only_and_excluded_from_tagging():
    rows = [_row(_path(0), gs=_gs(techno=0.9)), _row(_path(1), gs=_gs(techno=0.9))]
    content = {p03.to_key(_path(0)): "c0", p03.to_key(_path(1)): "c1"}
    all_content = {"c0": _path(0), "c1": _path(1), "cx": "/mnt/c/Elsewhere/x.mp3"}
    ch = _run(rows, {"42": {"c0", "cx"}, "43": {"c1"}}, content=content, all_content=all_content)
    assert [i["content_id"] for i in ch["flags"]["remove"]] == ["c0", "cx"]
    assert [i["in_library"] for i in ch["flags"]["remove"]] == [True, False]
    assert ch["remove"]["flag.remove"] == ["c0"]                 # cx outside the library: untouched
    assert ch["remove"]["flag.redownload"] == ["c1"]
    assert ch["touched"] == []                                   # flagged tracks aren't tagged
    assert "genre.techno" not in ch["add"]


def test_spotify_sync_off_leaves_user_tags():
    rows = [_row(_path(0), gs=_gs(techno=0.9))]
    led = {p03.to_key(_path(0)): {"_spotify_id": "sp0", "spot": ["Flag - Favorite"]}}
    ch = _run(rows, {"11": {"c0"}}, ledger=led, sp=None)
    assert "flag.favorite" not in ch["add"] and ch["spot"] == {} and ch["sp_add"] == {}


def test_spotify_wins_when_only_spotify_changed():
    rows = [_row(_path(0), gs=_gs(techno=0.9))]
    led = {p03.to_key(_path(0)): {"_spotify_id": "sp0", "spot": []}}
    ch = _run(rows, {"11": {"c0"}}, ledger=led, sp={"flag.favorite": {"sp0"}, "floor.main": set()})
    assert ch["add"] == {"flag.favorite": ["c0"]}
    assert ch["spot"][p03.to_key(_path(0))]["spot"] == ["Flag - Favorite"]
    assert ch["authority"] == {"sp_wins": 1}


def test_rb_wins_pushes_to_spotify_and_missing_list_is_not_a_removal():
    rows = [_row(_path(0), gs=_gs(techno=0.9))]
    led = {p03.to_key(_path(0)): {"_spotify_id": "sp0", "spot": ["Floor - Main Floor"]}}
    # Favorite list read (empty); Main Floor list couldn't be found -> not in sp_members.
    ch = _run(rows, {"11": {"c0"}, "44": {"c0"}, "45": {"c0"}}, ledger=led, sp={"flag.favorite": set()})
    assert ch["sp_add"] == {"flag.favorite": ["sp0"]}
    assert "floor.main" not in ch["remove"]
    # Main Floor stays in spot although it wasn't part of this sync.
    assert ch["spot"][p03.to_key(_path(0))]["spot"] == ["Flag - Favorite", "Floor - Main Floor"]


def test_cloned_and_taken_over_tags():
    plan = _plan({"genre.techno": {"action": "clone", "rb_mytag_id": None},
                  "genre.rock": {"action": "rename", "takeover": True, "lost_assignments": 1}})
    rows = [_row(_path(0), gs=_gs(techno=0.9, punk=0.9))]
    ch = _run(rows, {"12": {"c0"}}, plan=plan)
    # Taken-over row's old assignments are cleared by apply_rb_changes, so Rock is an add.
    assert ch["add"] == {"genre.rock": ["c0"], "genre.techno": ["c0"]}
    assert ch["remove"] == {}


def test_skipped_plan_tag_is_never_assigned():
    plan = _plan({"genre.techno": {"action": "none", "rb_mytag_id": None, "reason": "group_full"}})
    ch = _run([_row(_path(0), gs=_gs(techno=0.9))], {}, plan=plan)
    assert "genre.techno" not in ch["add"]


def test_resolve_authority_rules():
    syn = {"A", "B"}
    assert p03.resolve_authority(None, {"A"}, set(), True, syn) == ({"A"}, "first_run_rb")
    assert p03.resolve_authority(None, set(), {"B"}, True, syn) == ({"B"}, "first_run_sp")
    assert p03.resolve_authority(None, set(), {"B"}, False, syn) == (set(), "first_run_sp")
    assert p03.resolve_authority(["A"], {"A", "B"}, {"A"}, True, syn) == ({"A", "B"}, "rb_wins")
    assert p03.resolve_authority(["A"], set(), {"A"}, True, syn) == ({"A"}, "reapplied")
    assert p03.resolve_authority(["A"], {"A"}, {"B"}, True, syn) == ({"B"}, "sp_wins")
    assert p03.resolve_authority(["A"], {"B"}, set(), True, syn) == ({"B"}, "rb_wins")
    assert p03.resolve_authority(["A"], {"A"}, {"A"}, True, syn) == (None, "no_change")
    # No Spotify ID: an empty SP side is not a change.
    assert p03.resolve_authority(["A"], {"A"}, set(), False, syn) == (None, "no_change")
    # Names outside the synced set don't count.
    assert p03.resolve_authority(["A", "Old"], {"A"}, {"A"}, True, syn) == (None, "no_change")


def test_hash_follows_changes_not_counts():
    rows = [_row(_path(0), gs=_gs(techno=0.9))]
    a = _run(rows, {"12": {"c0"}})
    b = _run(rows, {"12": {"c0"}})
    c = _run(rows, {"12": {"c0"}, "11": {"c0"}})
    plan = _plan()
    assert p03.changes_hash(plan, a) == p03.changes_hash(plan, b)
    assert p03.changes_hash(plan, a) != p03.changes_hash(plan, c)
    assert p03.changes_hash(plan, a) != p03.changes_hash(dict(plan, hash="other"), a)


def test_hold_allows_only_newer_matching_preview():
    hold = {"created": "2026-11-30T10:00:00Z"}
    assert p03.hold_allows(None, None, "h")
    assert not p03.hold_allows(hold, None, "h")
    assert not p03.hold_allows(hold, {"hash": "h", "created": "2026-11-30T09:59:59Z"}, "h")
    assert not p03.hold_allows(hold, {"hash": "x", "created": "2026-11-30T10:00:01Z"}, "h")
    assert p03.hold_allows(hold, {"hash": "h", "created": "2026-11-30T10:00:01Z"}, "h")
    assert not p03.hold_allows({"created": None}, {"hash": "h", "created": "2026-11-30T10:00:01Z"}, "h")


def test_plan_renames_skip_takeovers():
    plan = {"tags": [
        {"action": "rename", "old_name": "Bridge - Break", "new_name": "Bridge / Break"},
        {"action": "rename", "takeover": True, "old_name": "_spare_3", "new_name": "New"},
        {"action": "adopt", "old_name": "X", "new_name": "X"},
    ]}
    assert p03.plan_renames(plan) == {"Bridge - Break": "Bridge / Break"}


def test_bin_target_never_overwrites():
    d = Path(tempfile.mkdtemp())
    assert p03.bin_target(d, "a.mp3") == d / "a.mp3"
    (d / "a.mp3").write_text("x")
    (d / "a (2).mp3").write_text("x")
    assert p03.bin_target(d, "a.mp3") == d / "a (3).mp3"


def test_update_ledger_spot_and_last_sync():
    k0, k1 = p03.to_key(_path(0)), p03.to_key(_path(1))
    led = {k0: {"spot": None, "last_sync": None}}
    ch = {"spot": {k0: {"spot": ["A"], "path": _path(0)}, k1: {"spot": ["B"], "path": _path(1)}},
          "touched": [k0, k1]}
    assert p03.update_ledger(led, ch, now_str="T") == 2
    assert led[k0] == {"spot": ["A"], "last_sync": "T"}
    assert led[k1]["spot"] == ["B"] and led[k1]["last_sync"] == "T" and led[k1]["source"] == "ytdlp"
    led2 = {k0: {"spot": ["old"], "last_sync": None}}
    p03.update_ledger(led2, ch, spot=False, now_str="T")
    assert led2[k0] == {"spot": ["old"], "last_sync": "T"} and k1 not in led2


def test_has_changes_kinds():
    ch = {"add": {}, "remove": {}, "sp_add": {}, "sp_remove": {}, "flags": {"remove": [{"in_library": False}]}}
    assert p03.has_changes({"summary": {"changes": 0}}, ch) == {"rekordbox": False, "spotify": False,
                                                                 "flags": False}
    ch["sp_add"] = {"t": ["x"]}
    assert p03.has_changes({"summary": {"changes": 1}}, ch)["rekordbox"]
    assert p03.has_changes({"summary": {"changes": 0}}, ch)["spotify"]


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
