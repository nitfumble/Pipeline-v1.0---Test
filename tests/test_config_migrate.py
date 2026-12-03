"""config.migrate_config: settings written by an older STACKS are upgraded (with a
backup), never silently dropped; a newer or unknown config.json is left untouched.
Run:  python tests/test_config_migrate.py   (or pytest)
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import migrate_config, CONFIG_VERSION, MIGRATIONS   # noqa: E402


def _v1_to_v2(d):
    d["paths"]["renamed"] = d["paths"].pop("old_name", "")
    return d


def _v2_to_v3(d):
    d.setdefault("new_section", {})["enabled"] = True
    return d


STEPS = {1: _v1_to_v2, 2: _v2_to_v3}


def _write(dirpath, data):
    p = Path(dirpath) / "config.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    return p


def test_older_config_is_upgraded_step_by_step_and_saved():
    with tempfile.TemporaryDirectory() as d:
        raw = {"config_version": 1, "paths": {"old_name": "X:/music"}, "setup_complete": True}
        p = _write(d, raw)
        out = migrate_config(raw, path=p, migrations=STEPS, target=3, log=lambda m: None)
        assert out["config_version"] == 3
        assert out["paths"] == {"renamed": "X:/music"}
        assert out["new_section"] == {"enabled": True}
        assert out["setup_complete"] is True                       # untouched settings survive
        assert json.loads(p.read_text(encoding="utf-8")) == out   # written back
        backups = list((Path(d) / "backups").glob("pre-migration_v1_*.json"))
        assert len(backups) == 1
        assert json.loads(backups[0].read_text(encoding="utf-8")) == raw
        assert raw["config_version"] == 1                          # caller's dict not mutated


def test_current_version_is_a_noop():
    with tempfile.TemporaryDirectory() as d:
        raw = {"config_version": 3, "paths": {}}
        p = _write(d, raw)
        before = p.read_text(encoding="utf-8")
        assert migrate_config(raw, path=p, migrations=STEPS, target=3, log=lambda m: None) is raw
        assert p.read_text(encoding="utf-8") == before
        assert not (Path(d) / "backups").exists()


def test_newer_config_is_left_alone():
    # Downgrade: don't touch it -- validation tells the user what happened.
    with tempfile.TemporaryDirectory() as d:
        raw = {"config_version": 9, "paths": {}}
        p = _write(d, raw)
        assert migrate_config(raw, path=p, migrations=STEPS, target=3, log=lambda m: None) is raw
        assert json.loads(p.read_text(encoding="utf-8")) == raw


def test_missing_step_leaves_original_untouched():
    with tempfile.TemporaryDirectory() as d:
        raw = {"config_version": 1, "paths": {"old_name": "X:/music"}}
        p = _write(d, raw)
        out = migrate_config(raw, path=p, migrations={1: _v1_to_v2}, target=3, log=lambda m: None)
        assert out is raw                                          # no half-migrated result
        assert json.loads(p.read_text(encoding="utf-8")) == raw


def test_failing_step_leaves_original_untouched():
    def boom(_d):
        raise KeyError("paths")
    with tempfile.TemporaryDirectory() as d:
        raw = {"config_version": 1}
        p = _write(d, raw)
        assert migrate_config(raw, path=p, migrations={1: boom}, target=2, log=lambda m: None) is raw


def test_empty_or_unversioned_config_passes_through():
    assert migrate_config({}, migrations=STEPS, target=3, log=lambda m: None) == {}
    raw = {"paths": {}}
    assert migrate_config(raw, migrations=STEPS, target=3, log=lambda m: None) is raw


def test_every_shipped_version_has_a_migration_path():
    # Guard for future releases: bumping CONFIG_VERSION without adding a step would
    # strand everyone's settings.
    for v in range(1, CONFIG_VERSION):
        assert v in MIGRATIONS, f"CONFIG_VERSION is {CONFIG_VERSION} but there's no migration from {v}"


# ── v1 -> v2: the tag catalog ─────────────────────────────────────────────────
# The two real v1 shapes: the dev checkout (Floor/Flag prefixes "") and the installed
# app (prefixes "Floor - " / "Flag - "). Both are the same Rekordbox library.

def _v1_manual(floor_prefix, flag_prefix):
    tag = lambda n, s=True: {"name": n, "sync": s}
    return {
        "Floor": {"prefix": floor_prefix, "tags": [tag(n) for n in
                  ("Main Floor", "Second Floor", "Lounge", "Midnight Set", "Morning Set")]},
        "Set Position": {"prefix": "", "tags": [tag(n) for n in
                         ("Opener", "Warm Up", "Build Up", "Plateau", "Riser", "Peak Time",
                          "Bridge - Break", "Build Down", "Closer", "After Hours")]},
        "Flag": {"prefix": flag_prefix, "tags": [
            tag("Favorite"), tag("Sharing"), tag("Recently Added", False), tag("Needs Review", False),
            tag("Sampler", False), tag("Remove", False), tag("Redownload", False)]},
    }


def _v1_config(floor_prefix, flag_prefix, manual=None):
    sp_names = [f"{floor_prefix}{n} [RB]" for n in ("Main Floor", "Second Floor")]   # abridged
    return {
        "config_version": 1, "setup_complete": True,
        "paths": {"library_root": "E:\\Music"},
        "rekordbox": {"enabled": False, "master_db": "", "playlist_suffix": " [RB]",
                      "recently_added_days": 30, "overwrite": True, "commit_every": 500},
        "spotify": {"redirect_uri": "http://localhost:8888/callback",
                    "scopes": "playlist-read-private playlist-modify-private playlist-modify-public",
                    "token_cache": "/mnt/e/Music/db/.spotify_cache", "tag_playlists": sp_names},
        "tags": {
            "use_defaults": True,
            "auto_groups": {"genre": {"enabled": True, "prefix": ""}, "components": {"enabled": True, "prefix": "Comp - "}},
            "auto_tags": {"genre": ["House", "Techno"], "components": ["Acid Line"]},
            "manual_groups": _v1_manual(floor_prefix, flag_prefix) if manual is None else manual,
        },
        "backup": {"retention": 10},
    }


def _migrate(raw):
    with tempfile.TemporaryDirectory() as d:
        p = _write(d, raw)
        out = migrate_config(raw, path=p, log=lambda m: None)
        assert json.loads(p.read_text(encoding="utf-8")) == out
        assert len(list((Path(d) / "backups").glob("pre-migration_v1_*.json"))) == 1
        return out


def test_both_real_v1_shapes_become_the_default_catalog():
    import config
    for floor_prefix, flag_prefix in (("", ""), ("Floor - ", "Flag - ")):
        out = _migrate(_v1_config(floor_prefix, flag_prefix))
        assert out["config_version"] == 2
        # Names now carry their section prefix even where v1 had "", in Rekordbox order,
        # 'Bridge - Break' back to its RB spelling, ids = the default ids.
        assert out["tags"]["catalog"] == config.default_tag_catalog(), (floor_prefix, flag_prefix)
        assert set(out["tags"]) == {"use_defaults", "catalog"}       # v1 views dropped
        assert out["spotify"]["tag_lists_enabled"] is True              # lists were in use
        assert out["backup"]["retention"] == 20
        assert out["rekordbox"]["enabled"] is False                     # untouched
        assert out["setup_complete"] is True


def test_migrated_config_loads_with_prefixed_spotify_names():
    import config
    raw = _migrate(_v1_config("", ""))
    data = config._materialize(config._deep_merge(config.DEFAULTS, raw))
    assert not [p for p in config.validate_detailed(data, {}, require_setup=False, require_credentials=False)
                if p.field in ("tags", "") and p.code != "library_root_drive"]
    cfg = config.Config(data, {})
    assert "Flag - Favorite [RB]" in cfg.tag_playlists() and "Favorite [RB]" not in cfg.tag_playlists()
    assert cfg.playlist_tag_map()["Bridge - Break [RB]"] == "Bridge / Break"
    assert cfg.role_tag("redownload")["name"] == "Flag - Redownload"
    assert data["rekordbox"]["smart_playlists"] is False
    assert data["spotify"]["tag_folder"] == "Rekordbox Tags"


def test_custom_v1_tags_keep_ids_and_get_new_ones():
    import config
    manual = _v1_manual("", "")
    manual["Set Position"]["tags"] = [t for t in manual["Set Position"]["tags"] if t["name"] != "Plateau"]
    manual["Floor"]["tags"].append({"name": "Rooftop", "sync": True})
    manual["Flag"]["tags"] = [{"name": "Favorite", "sync": False}, {"name": "Favorite", "sync": False}]
    manual["Crowd"] = {"prefix": "Crowd - ", "tags": [{"name": "Big", "sync": False}]}
    manual["Misc"] = {"prefix": "", "tags": [{"name": "Opener", "sync": True}]}   # same tag twice
    out = _migrate(_v1_config("", "", manual))
    cat = out["tags"]["catalog"]
    names = [t["name"] for t in cat["tags"]]
    assert "Plateau" not in names                                     # the user's removal stands
    rooftop = next(t for t in cat["tags"] if t["name"] == "Floor - Rooftop")
    assert rooftop["id"] == "floor.rooftop" and rooftop["sp_list"] is True
    flag = [t for t in cat["tags"] if t["section"] == "Flag"]
    # their one Favorite (default id, sync off) + the flags v1 pipeline_03 always used,
    # then the unknown group's tag with its own prefix
    assert [t["name"] for t in flag] == ["Flag - Favorite", "Flag - Recently Added", "Flag - Remove",
                                         "Flag - Redownload", "Crowd - Big"]
    assert flag[0]["id"] == "flag.favorite" and flag[0]["sp_list"] is False
    assert len({t["id"] for t in cat["tags"]}) == len(cat["tags"])
    assert config.validate_catalog(cat) == []


def test_v1_without_synced_tags_keeps_tag_lists_off():
    manual = _v1_manual("Floor - ", "Flag - ")
    for g in manual.values():
        for t in g["tags"]:
            t["sync"] = False
    out = _migrate(_v1_config("Floor - ", "Flag - ", manual))
    assert out["spotify"]["tag_lists_enabled"] is False
    assert not any(t["sp_list"] for t in out["tags"]["catalog"]["tags"])


def test_v1_without_manual_groups_uses_the_v1_defaults():
    import config
    raw = _v1_config("", "")
    del raw["tags"]["manual_groups"]
    raw["backup"]["retention"] = 5                                     # user's own value stays
    out = _migrate(raw)
    assert out["tags"]["catalog"] == config.default_tag_catalog()
    assert out["backup"]["retention"] == 5


def test_load_upgrades_a_v1_config_in_a_config_dir():
    # The real path: DJ_CONFIG_DIR -> load() -> migrated, backed up, saved; run in a fresh
    # interpreter so CONFIG_DIR is read the way the stages read it.
    import os, subprocess
    with tempfile.TemporaryDirectory() as d:
        _write(d, _v1_config("Floor - ", "Flag - "))
        code = ("import json, config; c = config.load(require_setup=False); "
                "print(json.dumps([c.raw['config_version'], c.tag_playlists()[:1], len(c.all_rb_tag_names())]))")
        env = dict(os.environ, DJ_CONFIG_DIR=d)
        res = subprocess.run([sys.executable, "-c", code], cwd=str(Path(__file__).resolve().parent.parent),
                             env=env, capture_output=True, text=True, timeout=60)
        assert res.returncode == 0, res.stderr
        assert json.loads(res.stdout.strip().splitlines()[-1]) == [2, ["Opener [RB]"], 97]
        on_disk = json.loads((Path(d) / "config.json").read_text(encoding="utf-8"))
        assert on_disk["config_version"] == 2 and "manual_groups" not in on_disk["tags"]
        assert list((Path(d) / "backups").glob("pre-migration_v1_*.json"))


if __name__ == "__main__":
    fails = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  ok    {name}")
            except AssertionError as e:
                fails += 1
                print(f"  FAIL  {name}: {e}")
    print("\nall passed" if not fails else f"\n{fails} failed")
    sys.exit(1 if fails else 0)
