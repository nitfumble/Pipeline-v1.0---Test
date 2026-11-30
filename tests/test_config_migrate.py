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
