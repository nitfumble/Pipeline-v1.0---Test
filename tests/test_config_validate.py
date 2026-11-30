"""config.validate_detailed / blocking_problems / resolve_model_dir / parse_version,
and the vibe classifier's behaviour after the Spotify danceability input was removed.
Run:  python tests/test_config_validate.py   (or pytest)   -- inside WSL
"""
import ast
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config                                                   # noqa: E402
from config import (DEFAULTS, SECRETS_DEFAULTS, Config, _deep_merge, _materialize,   # noqa: E402
                    blocking_problems, parse_version, resolve_model_dir, validate_detailed)

GOOD_SECRETS = {"spotify": {"client_id": "id", "client_secret": "secret"},
                "slskd": {"username": "user", "password": "pw"}}


def _data(root="", rb_enabled=False, rb_db=""):
    d = _materialize(_deep_merge(DEFAULTS, {}))
    d["paths"]["library_root"] = root
    d["rekordbox"]["enabled"] = rb_enabled
    d["rekordbox"]["master_db"] = rb_db
    return d


def _codes(problems):
    return {p.code for p in problems}


def _a_mounted_drive_root():
    """A Windows folder that exists from WSL's point of view (None when not on WSL)."""
    for letter in "ce":
        if os.path.ismount(f"/mnt/{letter}"):
            return f"{letter.upper()}:\\Users\\someone\\Music"
    return None


def test_empty_library_folder_gets_a_plain_message_not_a_config_key():
    probs = validate_detailed(_data(""), GOOD_SECRETS, require_setup=False)
    p = [x for x in probs if x.code == "library_root_empty"][0]
    assert p.field == "library_root"
    assert "paths." not in p.message and "library_root" not in p.message
    assert "folder" in p.message


def test_program_files_and_other_protected_folders_are_refused():
    for bad in ("C:\\Program Files\\STACKS", "c:/program files (x86)/x", "C:\\Windows\\Temp", "/mnt/c/Program Files/STACKS"):
        probs = validate_detailed(_data(bad), GOOD_SECRETS, require_setup=False)
        assert "library_root_location" in _codes(probs), bad
        assert "library_root_location" in {p.code for p in blocking_problems(probs)}


def test_paths_that_are_not_on_a_windows_drive_are_refused():
    for bad in ("Music", "relative\\dir", "/home/someone/Music", "\\\\server\\share\\music"):
        probs = validate_detailed(_data(bad), GOOD_SECRETS, require_setup=False)
        assert "library_root_invalid" in _codes(probs), bad


def test_unavailable_drive_is_reported_clearly():
    if not os.path.isdir("/mnt/c") or os.path.ismount("/mnt/z"):
        return                                           # not WSL / Z: really exists
    probs = validate_detailed(_data("Z:\\Music"), GOOD_SECRETS, require_setup=False)
    p = [x for x in probs if x.code == "library_root_drive"][0]
    assert "Z:" in p.message


def test_a_normal_folder_passes():
    root = _a_mounted_drive_root()
    if root is None:
        return
    assert not blocking_problems(validate_detailed(_data(root), GOOD_SECRETS, require_setup=False,
                                                   require_credentials=True))


def test_accounts_are_required_but_rekordbox_is_not():
    root = _a_mounted_drive_root()
    if root is None:
        return
    probs = validate_detailed(_data(root), SECRETS_DEFAULTS, require_setup=False, require_credentials=True)
    assert {"spotify_client_id_empty", "spotify_client_secret_empty",
            "slskd_username_empty", "slskd_password_empty"} <= _codes(blocking_problems(probs))
    assert not any(c.startswith("rb_") for c in _codes(probs))       # Rekordbox off: nothing to say
    # without the credentials check (CLI --validate of a fresh config) they are not demanded
    probs = validate_detailed(_data(root), SECRETS_DEFAULTS, require_setup=False, require_credentials=False)
    assert not any("empty" in c and c != "library_root_empty" for c in _codes(probs))


def test_rekordbox_database_is_only_required_when_rekordbox_is_on():
    root = _a_mounted_drive_root()
    if root is None:
        return
    on = validate_detailed(_data(root, rb_enabled=True), GOOD_SECRETS, require_setup=False)
    assert "rb_master_empty" in {p.code for p in blocking_problems(on)}
    off = validate_detailed(_data(root, rb_enabled=False), GOOD_SECRETS, require_setup=False)
    assert "rb_master_empty" not in _codes(off)


def test_messages_are_plain_language():
    probs = validate_detailed(_data(""), SECRETS_DEFAULTS, require_setup=True, require_credentials=True)
    for p in probs:
        assert "secrets." not in p.message and "config.json:" not in p.message, p.message


def test_validate_still_returns_strings():
    out = config.validate(_data(""), SECRETS_DEFAULTS, require_setup=False)
    assert out and all(isinstance(s, str) for s in out)


def test_model_dir_prefers_a_folder_that_really_has_the_models():
    with tempfile.TemporaryDirectory() as d:
        app_dir, lib = Path(d) / "app", Path(d) / "lib"
        (app_dir / "models").mkdir(parents=True)
        (app_dir / "models" / config.MODEL_PROBE).write_bytes(b"x")
        (lib / "models").mkdir(parents=True)                      # empty, like ensure_dirs() used to make
        old = config.APP_DIR
        config.APP_DIR = app_dir
        try:
            assert resolve_model_dir(str(lib / "models")) == app_dir / "models"
            (lib / "models" / config.MODEL_PROBE).write_bytes(b"x")       # now the configured one is complete
            assert resolve_model_dir(str(lib / "models")) == lib / "models"
            assert resolve_model_dir("") == app_dir / "models"
        finally:
            config.APP_DIR = old


def test_ensure_dirs_does_not_leave_empty_twins_of_the_installed_models_and_slskd():
    with tempfile.TemporaryDirectory() as d:
        app_dir, lib = Path(d) / "app", Path(d) / "lib"
        (app_dir / "models").mkdir(parents=True)
        (app_dir / "models" / config.MODEL_PROBE).write_bytes(b"x")
        (app_dir / "slskd").mkdir(parents=True)
        (app_dir / "slskd" / "slskd.exe").write_bytes(b"x")
        data = _data(str(lib))
        old = config.APP_DIR
        config.APP_DIR = app_dir
        try:
            Config(json.loads(json.dumps(data)), GOOD_SECRETS).ensure_dirs()
        finally:
            config.APP_DIR = old
        assert (lib / "audio").is_dir() and (lib / "db").is_dir()
        assert not (lib / "slskd").exists() and not (lib / "models").exists()


def test_config_object_does_not_pin_expanded_paths_into_the_saved_settings():
    # Regression: Config() used to expand {root}/{db} in the dict the caller then saved,
    # so changing the library folder later left token_cache / model_dir on the old one.
    data = _data("C:\\Users\\x\\Music")
    before = json.dumps(data, sort_keys=True)
    cfg = Config(data, GOOD_SECRETS)
    assert json.dumps(data, sort_keys=True) == before
    assert cfg.raw["embed"]["model_dir"] == "{root}/models"
    assert cfg.raw["spotify"]["token_cache"] == "{db}/.spotify_cache"
    assert str(cfg.embed.model_dir) == "/mnt/c/Users/x/Music/models"
    assert cfg.resolved["spotify"]["token_cache"] == "/mnt/c/Users/x/Music/db/.spotify_cache"


def test_editing_a_loaded_config_does_not_change_the_factory_defaults():
    # Regression: a merged config shared its nested dicts with DEFAULTS, so typing a library
    # folder into the setup form changed the defaults too -- and "Factory reset" then
    # restored that folder instead of an empty one until the server was restarted.
    merged = _materialize(_deep_merge(DEFAULTS, {}))
    merged["paths"]["library_root"] = "C:\\Users\\x\\Music"
    merged["rekordbox"]["enabled"] = not DEFAULTS["rekordbox"]["enabled"]
    assert DEFAULTS["paths"]["library_root"] == ""
    assert _materialize(_deep_merge(DEFAULTS, {}))["paths"]["library_root"] == ""


def test_version_parsing_and_ordering():
    assert parse_version("v1.10.0") > parse_version("1.9.0")
    assert parse_version("1.0") == (1, 0, 0)
    assert parse_version("v1.0-assets") is None
    assert parse_version("0.0.0-dev") is None
    assert parse_version("") is None


def _load_classify_vibe():
    """classify_vibe lives in a script that runs a whole pipeline on import, so pull
    just that function out of the source."""
    try:
        import numpy as np
    except ImportError:
        return None
    src = (Path(__file__).resolve().parent.parent / "pipeline_03_tag.py").read_text(encoding="utf-8")
    fn = next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "classify_vibe")
    ns = {"np": np,
          "VIBE_DANCE_T": {"chill": 0.30, "groovy": 0.50, "driving": 0.70},
          "MOOD_T": {k: 0.5 for k in ("party_p75", "party_p25", "party_p50", "sad_p75", "sad_p50",
                                      "aggressive_p90", "aggressive_p75", "aggressive_p50", "relaxed_p75")}}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "classify_vibe", "exec"), ns)
    return ns["classify_vibe"]


def test_vibe_classification_is_unchanged_for_tracks_without_spotify_danceability():
    cv = _load_classify_vibe()
    if cv is None:
        return                                           # numpy not installed here
    import numpy as np

    def new_vibe(v):
        return "Chill" if v < 0.30 else "Groovy" if v < 0.50 else "Driving" if v < 0.70 else "Peak"

    for party in (None, 0.0, 0.2, 0.5, 0.8, 1.0):
        for bpm in (None, 0, 90, 124, 128, 150, 175):
            got = cv(party, bpm, 0.1, 0.1, 0.1, 0.1)
            got_vibe = [t for t in got if t in ("Chill", "Groovy", "Driving", "Peak")]
            # expected: what the old code produced when sp_dance was None -- its positional
            # weights[:len(scores)] gave party 0.50 and tempo 0.35
            scores, weights = [], []
            if party is not None: scores.append(party); weights.append(0.50)
            if bpm and bpm > 0:   scores.append(float(np.clip((bpm - 80) / 100, 0, 1))); weights.append(0.35)
            if scores:
                exp = new_vibe(float(np.average(scores, weights=weights)))
                assert got_vibe == [exp], (party, bpm, got_vibe, exp)
            else:
                assert got_vibe == [], (party, bpm, got_vibe)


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
