"""tools/dedupe_library.py: keeper rule, ledger merge, grouping. Pure parts only.
    python tests/test_dedupe.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import dedupe_library as d   # noqa: E402
import library_merge as lm  # noqa: E402


def _c(name, source="soulseek", sp=None, cues=0, bitrate=320):
    return {"key": name.lower(), "path": Path(f"/mnt/e/Lib/audio/{name}"), "cues": cues, "bitrate": bitrate,
            "entry": {"source": source, "_spotify_id": sp}}


def _keeper(*cs):
    return sorted(cs, key=d.keeper_order)[0]["path"].name


def test_cue_points_win():
    assert _keeper(_c("A - B.mp3"), _c("a-b.flac", cues=3)) == "a-b.flac"


def test_mp3_320_over_flac_over_wav():
    assert _keeper(_c("A - B.flac"), _c("A - B.mp3")) == "A - B.mp3"
    assert _keeper(_c("A - B.wav"), _c("A - B.flac")) == "A - B.flac"
    assert _keeper(_c("A - B.mp3", bitrate=192), _c("A - B.wav")) == "A - B.wav"


def test_youtube_always_loses():
    assert _keeper(_c("A - B.mp3", source="ytdlp"), _c("A - B.flac")) == "A - B.flac"


def test_spotify_linked_then_proper_name():
    assert _keeper(_c("raxon-flow motion.mp3", source="manual"), _c("Raxon - Flow Motion.mp3", sp="x")) \
        == "Raxon - Flow Motion.mp3"
    assert _keeper(_c("9. Adlas - Sandbox.mp3"), _c("Adlas - Sandbox.mp3")) == "Adlas - Sandbox.mp3"


def test_durations_agree():
    assert d.durations_agree(313286, 313286) and d.durations_agree(616706, 611413)
    assert not d.durations_agree(324923, 221568)          # original vs radio edit: both kept
    assert d.durations_agree(0, 300000)


def test_merge_takes_spotify_identity_and_unions_lists():
    keep = {"artist": "raxon", "title": "flow motion", "source": "manual", "spotify_playlists": ["A"],
            "flag": "needs_review"}
    lose = {"artist": "Raxon", "title": "Flow Motion", "_spotify_id": "01b", "spot": ["Flag - Favorite"],
            "spotify_playlists": ["B", "A"]}
    m = lm.merge_entry(keep, lose, "/x/Raxon - Flow Motion.mp3")
    assert m["_spotify_id"] == "01b" and m["spot"] == ["Flag - Favorite"]
    assert (m["artist"], m["title"]) == ("Raxon", "Flow Motion")
    assert m["spotify_playlists"] == ["A", "B"] and "flag" not in m
    assert m["merged_from"] == ["/x/Raxon - Flow Motion.mp3"]


def test_candidate_groups():
    items = {
        "k1": {"path": "/mnt/e/Lib/audio/raxon-flow motion.mp3"},
        "k2": {"path": "/mnt/e/Lib/audio/Raxon - Flow Motion.mp3"},
        "k3": {"path": "/mnt/e/Lib/audio/Other - Song.mp3", "_spotify_id": "s"},
        "k4": {"path": "/mnt/e/Lib/audio/Other Song (dl).flac", "_spotify_id": "s"},
        "k5": {"path": "/mnt/e/Lib/audio/Alone - Here.mp3"},
        "k6": {"path": "/mnt/e/Lib/audio/AYYBO - RIZZ.mp3", "slsk_file": "/mnt/x/71. AYYBO - RIZZ (Extended Mix).mp3"},
        "k7": {"path": "/mnt/e/Lib/audio/AYYBO - RIZZ (Extended Mix).mp3",
               "slsk_file": "/mnt/x/71. AYYBO - RIZZ (Extended Mix).mp3"},
    }
    gs = sorted(d.candidate_groups(items))
    assert gs == [["k1", "k2"], ["k3", "k4"], ["k6", "k7"]], gs


def test_upgrade_stage_files(tmp=None):
    import json, tempfile
    with tempfile.TemporaryDirectory() as t:
        Path(t, "slsk_blacklist.json").write_text(json.dumps(
            [r"nuter77/E:\Genres\ATB\203-killer_(edit).mp3"]), encoding="utf-8")
        Path(t, "slsk_hold.json").write_text(json.dumps(
            {"Kaval - Grime Era": {"slsk_filename": "03-kaval-grime_era-tr.mp3"}}), encoding="utf-8")
        got = lm.upgrade_stage_files(t)
    assert got == {"203-killer_(edit).mp3": "rejected", "03-kaval-grime_era-tr.mp3": "hold"}, got


def test_in_folder_only_own_audio():
    root = "/mnt/e/Pipeline v1.0 - Test/audio"
    test = {"path": "/mnt/e/Pipeline v1.0 - Test/audio/Carlita, Andre Zimmer - Raf.mp3"}
    prod = {"path": "/mnt/e/Music Library/audio/Carlita, Andre Zimmer - Raf.mp3"}
    assert lm.in_folder(test, "x", root)
    assert not lm.in_folder(prod, "x", root)
    assert lm.in_folder({}, "e:/pipeline v1.0 - test/audio/a - b.mp3", root)
    assert not lm.in_folder({"path": "/mnt/e/Pipeline v1.0 - Test/audio/sub/a.mp3"}, "x", root)


def test_holder_of_and_rekey():
    src = "/mnt/e/Pipeline v1.0 - Test/source/soulseek/01-Muziek/Carlita, Andre Zimmer - Raf (Original Mix).mp3"
    ledger = {"e:/t/audio/raf.mp3": {"slsk_file": src}, "e:/t/audio/other.mp3": {}}
    assert lm.holder_of(ledger, src) == "e:/t/audio/raf.mp3"
    assert lm.holder_of(ledger, "E:\\Pipeline v1.0 - Test\\source\\soulseek\\01-Muziek\\"
                                "Carlita, Andre Zimmer - Raf (Original Mix).mp3") == "e:/t/audio/raf.mp3"
    assert lm.holder_of(ledger, "/mnt/e/x/other.mp3") is None
    assert lm.rekey_ok(ledger, "e:/m/raf.mp3", "e:/t/audio/new.mp3")
    assert lm.rekey_ok(ledger, "e:/t/audio/raf.mp3", "e:/t/audio/raf.mp3")
    assert not lm.rekey_ok(ledger, "e:/m/raf.mp3", "e:/t/audio/raf.mp3")   # 1 Dec overwrite


def test_download_names_from_logs():
    log = "\n".join([
        "2026-12-02 18:51:33,184  INFO  slskd trying '04 - Stones Taro - Sand Testing.mp3' (mp3 320, 5:20) from D504",
        "2026-12-02 18:51:57,501  INFO  slskd downloaded + validated: Legion - Souls (Original Mix).mp3 from ste123",
        "  slskd queued (pos 0): 15-b._mcqueen_theorist-chives-f7ab37d7.mp3 — waiting",
        "  ✓  harvested: 03-kaval-grime_era-tr.mp3",
        "      ✓  (09 - Rock Your Life.flac)",
        "2026-12-02 23:06:58,196  WARNING  SLSK blacklisted: Bucifer6/@@pwmbf\\Muzica\\CD 3\\15. ATB - Killer.mp3 -- duration 206s",
        "  ✓  [soulseek] The Trip - Keep Rocking.mp3  →  no Spotify match",       # an import, not a download
    ])
    got = lm.download_names_from_log(log)
    assert got == {"04 - stones taro - sand testing.mp3", "legion - souls (original mix).mp3",
                   "15-b._mcqueen_theorist-chives-f7ab37d7.mp3", "03-kaval-grime_era-tr.mp3",
                   "09 - rock your life.flac", "15. atb - killer.mp3"}, got


def test_record_and_seed_downloads():
    import json, tempfile
    with tempfile.TemporaryDirectory() as t:
        db, logs = Path(t, "db"), Path(t, "logs")
        db.mkdir(); logs.mkdir()
        (logs / "sp2slsk.log").write_text("x  INFO  slskd trying 'A - B.flac' (flac, 3:00) from u\n", encoding="utf-8")
        (db / "slsk_queue.json").write_text(json.dumps({"x.mp3": {"filename": "@@p\\M\\C - D.mp3"}}), encoding="utf-8")
        assert lm.seed_downloads(db, logs) == 2
        assert lm.seed_downloads(db, logs) == 0                    # only once
        lm.record_download(db, "E - F.MP3")
        assert lm.stacks_downloads(db) == {"a - b.flac", "c - d.mp3", "e - f.mp3"}


def test_import_cache_follows_the_target_audio():
    seen = {"key": "raf", "why": "same_audio", "fp": "OLD"}
    assert lm.cache_still_valid(seen, {"fingerprint": "OLD"})
    assert not lm.cache_still_valid(seen, {"fingerprint": "NEW"})     # Raf got the real Raf
    assert not lm.cache_still_valid(seen, None)
    assert lm.cache_still_valid({"key": "x"}, {"fingerprint": "A"})   # no fp stored


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  ok    {name}")
            except AssertionError as e:
                failed += 1
                print(f"  FAIL  {name}  {e}")
    print("\nFAILED" if failed else "\nall passed")
    sys.exit(1 if failed else 0)
