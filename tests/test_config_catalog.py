"""The v2 tag catalog (config.py) and the name/ID links (tag_links.py): the default catalog
is the user's Rekordbox taxonomy, the old accessors still answer the same questions, and
renames are detected from the links instead of guessed from names.
Run:  python tests/test_config_catalog.py   (or pytest)   -- inside WSL
"""
import ast
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import config                                                   # noqa: E402
import tag_links                                                # noqa: E402
from config import (DEFAULTS, SECRETS_DEFAULTS, Config, _deep_merge, _materialize,   # noqa: E402
                    default_tag_catalog, display_name, make_tag, new_tag_id, validate_catalog)

GOOD_SECRETS = {"spotify": {"client_id": "id", "client_secret": "secret"},
                "slskd": {"username": "user", "password": "pw"}}

# The user's Rekordbox (master.db, 2026-11) -- names and order per section.
RB_GENRE = [
    "Techno", "House", "Trance", "Tech House", "Hard Techno", "Electro", "Breakbeat", "Hardcore",
    "Hard Trance", "Acid", "Hard House", "Jungle", "Deep House", "Drum N Bass", "Progressive House",
    "Euro House", "UK Garage", "Tribal", "Progressive Trance", "Breaks", "Dubstep", "Bassline",
    "Electro House", "Minimal", "Tech Trance", "Downtempo", "Disco", "Speed Garage", "Garage House",
    "Synth-Pop", "Deep Techno", "Donk", "Experimental", "Acid House", "Psy-Trance", "Dance-Pop",
    "Ambient", "Eurodance", "Hardstyle", "Happy Hardcore", "Schranz", "Tribal House", "Nu-Disco",
    "Grime", "Rock", "Funk / Soul", "Pop", "Hip Hop", "Reggae", "Others"]
RB_SET_POSITION = ["Opener", "Warm Up", "Build Up", "Plateau", "Riser", "Peak Time", "Bridge / Break",
                   "Build Down", "Closer", "After Hours"]
RB_VIBE = ["Chill", "Groovy", "Driving", "Peak", "Dark", "Euphoric", "Aggressive", "Hypnotic",
           "Uplifting", "Melancholic", "Deep", "Dramatic"]
RB_EXTRAS = [
    "Floor - Main Floor", "Floor - Second Floor", "Floor - Midnight Set", "Floor - Lounge",
    "Floor - Morning Set", "Flag - Recently Added", "Flag - Needs Review", "Flag - Favorite",
    "Flag - Sharing", "Flag - Sampler", "Flag - Remove", "Flag - Redownload", "Comp - Acid Line",
    "Comp - Arpeggio", "Comp - Beat", "Comp - Brass", "Comp - Instrumental", "Comp - Organic",
    "Comp - Percussion Heavy", "Comp - Piano / Keys", "Comp - Strings", "Comp - Sub Bass Heavy",
    "Comp - Synth Lead", "Comp - Vocal", "Comp - Wobble Bass"]


def _cfg(**over):
    d = _materialize(_deep_merge(DEFAULTS, over))
    return Config(json.loads(json.dumps(d)), GOOD_SECRETS)


def _names(tags):
    return [t["name"] for t in tags]


# ── default catalog ───────────────────────────────────────────────────────────

def test_shipped_asset_matches_the_builtin_default():
    on_disk = json.loads(config.DEFAULT_CATALOG_PATH.read_text(encoding="utf-8"))
    assert on_disk == config._builtin_default_catalog()
    assert DEFAULTS["tags"]["catalog"] == on_disk


def test_default_catalog_is_the_users_rekordbox_taxonomy():
    cat = default_tag_catalog()
    assert [(g["id"], g["rb_name"], g["in_rb"]) for g in cat["groups"]] == [
        ("genre", "Genre", True), ("set_position", "Set Position", True),
        ("vibe", "Vibe", True), ("extras", "Extras", True)]
    by_group = {g: [t["name"] for t in cat["tags"] if t["group"] == g] for g in config.GROUP_IDS}
    assert by_group["genre"] == RB_GENRE
    assert by_group["set_position"] == RB_SET_POSITION
    assert by_group["vibe"] == RB_VIBE
    assert by_group["extras"] == RB_EXTRAS
    counts = {s: sum(t["section"] == s for t in cat["tags"]) for s in config.SECTIONS}
    assert counts == {"Genre": 50, "Set Position": 10, "Vibe": 12, "Floor": 5, "Flag": 7, "Comp": 13}
    assert validate_catalog(cat) == []


def test_default_ownership_spotify_lists_and_roles():
    cat = default_tag_catalog()
    for t in cat["tags"]:
        auto = t["section"] in ("Genre", "Vibe", "Comp")
        assert (t["kind"], t["owner"]) == (("auto", "stacks") if auto else ("manual", "user")), t
        assert t["in_rb"] is True
        assert (t["auto_key"] is not None) == auto, t
    sp = [t["name"] for t in cat["tags"] if t["sp_list"]]
    assert sp == RB_SET_POSITION + RB_EXTRAS[:5] + ["Flag - Favorite", "Flag - Sharing"]
    roles = {t["role"]: t["name"] for t in cat["tags"] if t["role"]}
    assert roles == {"recently_added": "Flag - Recently Added", "remove": "Flag - Remove",
                     "redownload": "Flag - Redownload"}
    ids = [t["id"] for t in cat["tags"]]
    assert len(ids) == len(set(ids))
    assert "flag.favorite" in ids and "set_position.bridge_break" in ids and "genre.funk_soul" in ids


def _p03_list(name):
    """GENRE_TAGS / VIBE_TAGS / COMP_TAGS as pipeline_03 has them (None once moved)."""
    src = (ROOT / "pipeline_03_tag.py").read_text(encoding="utf-8")
    for node in ast.parse(src).body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == name for t in node.targets):
            try:
                return ast.literal_eval(node.value)
            except ValueError:
                return None
    return None


def test_auto_keys_are_the_classifier_labels():
    cat = default_tag_catalog()
    keys = {s: [t["auto_key"] for t in cat["tags"] if t["section"] == s] for s in ("Genre", "Vibe", "Comp")}
    assert keys["Genre"] == RB_GENRE and keys["Vibe"] == RB_VIBE
    assert keys["Comp"] == RB_EXTRAS[12:]                   # Comp labels carry the prefix
    for section, const in (("Genre", "GENRE_TAGS"), ("Vibe", "VIBE_TAGS"), ("Comp", "COMP_TAGS")):
        labels = _p03_list(const)
        if labels is not None:                              # skip once moved out of pipeline_03
            assert sorted(keys[section]) == sorted(labels), section


# ── accessors ─────────────────────────────────────────────────────────────────

def test_spotify_list_names_follow_the_rb_names():
    cfg = _cfg()
    assert cfg.sp_name({"name": "Bridge / Break"}) == "Bridge - Break [RB]"
    assert cfg.sp_name("Flag - Favorite") == "Flag - Favorite [RB]"
    pm = cfg.playlist_tag_map()
    assert pm["Flag - Favorite [RB]"] == "Flag - Favorite"
    assert pm["Bridge - Break [RB]"] == "Bridge / Break"
    assert len(pm) == 17 and cfg.tag_playlists() == list(pm)
    assert cfg.tag_playlist_map()["Floor - Lounge"] == "Floor - Lounge [RB]"
    assert cfg.resolved["spotify"]["tag_playlists"] == cfg.tag_playlists()


def test_rb_tag_names_roles_and_filters():
    cfg = _cfg()
    assert cfg.all_rb_tag_names() == RB_GENRE + RB_SET_POSITION + RB_VIBE + RB_EXTRAS
    assert cfg.role_tag("remove")["name"] == "Flag - Remove"
    assert cfg.role_tag("nope") is None
    assert _names(cfg.catalog_tags("Floor")) == RB_EXTRAS[:5]
    assert len(cfg.catalog_tags(in_rb=True)) == 97 and cfg.catalog_tags(in_rb=False) == []
    assert cfg.tag_by_id("flag.favorite")["name"] == "Flag - Favorite"
    # copies: editing a result doesn't change the config
    cfg.catalog_tags("Flag")[0]["name"] = "x"
    cfg.tag_catalog()["tags"][0]["name"] = "x"
    assert cfg.catalog_tags("Flag")[0]["name"] == "Flag - Recently Added"


def test_group_or_tag_switched_off_for_rekordbox():
    cat = default_tag_catalog()
    for g in cat["groups"]:
        if g["id"] == "vibe":
            g["in_rb"] = False
    for t in cat["tags"]:
        if t["name"] == "Techno":
            t["in_rb"] = False
    cfg = _cfg(tags={"catalog": cat})
    names = cfg.all_rb_tag_names()
    assert "Techno" not in names and not set(RB_VIBE) & set(names)
    assert len(names) == 97 - 1 - 12
    assert "Chill" in _names(cfg.catalog_tags(in_rb=False))
    # a Spotify-only tag still has its list
    assert "Opener [RB]" in cfg.tag_playlists()


def test_old_tag_views_still_work_for_v1_callers():
    cfg = _cfg()
    tags = cfg.resolved["tags"]
    # pipeline_03's _mtags(group): prefix + name per manual group
    mt = lambda g: [f"{tags['manual_groups'][g]['prefix']}{t['name']}" for t in tags["manual_groups"][g]["tags"]]
    assert mt("Floor") == RB_EXTRAS[:5] and mt("Flag") == RB_EXTRAS[5:12]
    assert mt("Set Position") == RB_SET_POSITION
    # app.py's _build_tag_classifier: auto_groups prefix + auto_tags, mapped to the UI groups
    lookup = {}
    for g_key, dest in {"genre": "Genre", "mood": "Vibe", "danceability": "Vibe", "components": "Extras"}.items():
        for tag in tags["auto_tags"][g_key]:
            lookup[f"{tags['auto_groups'][g_key]['prefix']}{tag}"] = dest
    assert lookup["Comp - Acid Line"] == "Extras" and lookup["Techno"] == "Genre"
    assert lookup["Chill"] == "Vibe" and lookup["Melancholic"] == "Vibe"
    assert set(tags["auto_tags"]["danceability"]) == {"Chill", "Groovy", "Driving", "Peak"}


def test_save_writes_the_catalog_but_not_the_derived_views():
    with tempfile.TemporaryDirectory() as d:
        old = (config.CONFIG_DIR, config.CONFIG_PATH, config.SECRETS_PATH)
        config.CONFIG_DIR, config.CONFIG_PATH = Path(d), Path(d) / "config.json"
        config.SECRETS_PATH = Path(d) / "secrets.json"
        try:
            data = _materialize(_deep_merge(DEFAULTS, {}))
            data["tags"]["catalog"]["tags"][0]["name"] = "Techno!"
            config.save(data)
            on_disk = json.loads(config.CONFIG_PATH.read_text(encoding="utf-8"))
            assert set(on_disk["tags"]) == {"use_defaults", "catalog"}
            assert on_disk["config_version"] == config.CONFIG_VERSION
            cfg = config.load(require_setup=False)
            assert cfg.all_rb_tag_names()[0] == "Techno!"
            assert cfg.resolved["tags"]["auto_tags"]["genre"][0] == "Techno!"
            assert "manual_groups" in cfg.raw["tags"]               # still there in memory
        finally:
            config.CONFIG_DIR, config.CONFIG_PATH, config.SECRETS_PATH = old


def test_template_has_no_derived_views():
    tmpl = json.loads((ROOT / "config.template.json").read_text(encoding="utf-8"))
    assert tmpl["config_version"] == config.CONFIG_VERSION
    assert set(tmpl["tags"]) == {"use_defaults", "catalog"}
    assert tmpl["tags"]["catalog"] == default_tag_catalog()
    assert tmpl["spotify"]["tag_lists_enabled"] is False and tmpl["rekordbox"]["smart_playlists"] is False


def test_new_ids_names_and_display_names():
    cat = default_tag_catalog()
    assert new_tag_id(cat, "Flag", "Flag - Favorite") == "flag.favorite_2"     # taken -> suffixed
    assert new_tag_id(cat, "Floor", "Rooftop") == "floor.rooftop"
    t = make_tag("Floor", "Rooftop", catalog=cat, sp_list=True)
    assert t["name"] == "Floor - Rooftop" and t["group"] == "extras" and t["owner"] == "user"
    assert display_name(t) == "Rooftop"
    assert display_name({"name": "Bridge / Break", "section": "Set Position"}) == "Bridge / Break"
    assert display_name({"name": "Favs", "section": "Flag"}) == "Favs"         # renamed without prefix
    assert make_tag("Comp", "Comp - Bells", catalog=cat)["kind"] == "auto"


def test_normalize_fills_missing_fields_and_groups():
    cat = config.normalize_catalog({"tags": [{"id": "x", "section": "Floor", "name": "Floor - X"}]})
    assert [g["id"] for g in cat["groups"]] == list(config.GROUP_IDS)
    t = cat["tags"][0]
    assert (t["group"], t["in_rb"], t["sp_list"], t["kind"], t["owner"], t["role"]) == \
           ("extras", True, False, "manual", "user", None)


# ── tag_links ─────────────────────────────────────────────────────────────────

def test_links_roundtrip_and_missing_file():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "db" / "tag_links.json"
        assert tag_links.load_links(p) == tag_links.empty_links()
        links = tag_links.empty_links()
        e = tag_links.tag_entry(links, "flag.favorite")
        e.update(rb_mytag_id="4057315391", rb_name="Flag - Favorite")
        tag_links.group_entry(links, "extras")["rb_group_id"] = "4"
        links["rb_folders"]["root"] = {"id": "1", "name": "STACKS Tag Playlists"}
        tag_links.save_links(p, links)
        back = tag_links.load_links(p)
        assert back["tags"]["flag.favorite"]["rb_mytag_id"] == "4057315391"
        assert back["tags"]["flag.favorite"]["sp_playlist_id"] is None
        assert back["groups"]["extras"] == {"rb_group_id": "4", "rb_name": None}
        assert back["rb_folders"]["root"]["name"] == "STACKS Tag Playlists"
        assert not list(Path(p.parent).glob("*.tmp"))


def test_damaged_links_file_is_set_aside_not_lost():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "tag_links.json"
        p.write_text("{not json", encoding="utf-8")
        assert tag_links.load_links(p) == tag_links.empty_links()
        kept = list(Path(d).glob("tag_links.json.corrupt-*"))
        assert len(kept) == 1 and kept[0].read_text(encoding="utf-8") == "{not json"


def test_update_links_is_read_modify_write():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "tag_links.json"
        tag_links.update_links(p, lambda l: tag_links.tag_entry(l, "a").update(sp_playlist_id="SP1"))
        tag_links.update_links(p, lambda l: tag_links.tag_entry(l, "b").update(rb_mytag_id="7"))
        back = tag_links.load_links(p)
        assert back["tags"]["a"]["sp_playlist_id"] == "SP1" and back["tags"]["b"]["rb_mytag_id"] == "7"


def _linked(cat):
    links = tag_links.empty_links()
    for t in cat["tags"]:
        e = tag_links.tag_entry(links, t["id"])
        e.update(rb_mytag_id="1", rb_name=t["name"], rb_smart_id="9", rb_smart_name=display_name(t))
        if t["sp_list"]:
            e.update(sp_playlist_id="sp", sp_name=f"{config._sp_safe(t['name'])} [RB]")
    return links


def test_pending_renames_per_side():
    cat = default_tag_catalog()
    links = _linked(cat)
    for side in tag_links.SIDES:
        assert tag_links.pending_renames(cat, links, side) == []
    fav = next(t for t in cat["tags"] if t["id"] == "flag.favorite")
    fav["name"] = "Flag - Faves"
    assert tag_links.pending_renames(cat, links, "rb") == [
        {"tag_id": "flag.favorite", "old": "Flag - Favorite", "new": "Flag - Faves"}]
    assert tag_links.pending_renames(cat, links, "sp") == [
        {"tag_id": "flag.favorite", "old": "Flag - Favorite [RB]", "new": "Flag - Faves [RB]"}]
    assert tag_links.pending_renames(cat, links, "smart") == [
        {"tag_id": "flag.favorite", "old": "Favorite", "new": "Faves"}]
    # switched off / never linked -> nothing to rename (removing a tag only stops syncing)
    fav["in_rb"], fav["sp_list"] = False, False
    assert all(tag_links.pending_renames(cat, links, s) == [] for s in tag_links.SIDES)
    links["tags"].pop("flag.favorite")
    fav["in_rb"] = fav["sp_list"] = True
    assert all(tag_links.pending_renames(cat, links, s) == [] for s in tag_links.SIDES)
    try:
        tag_links.pending_renames(cat, links, "x")
        assert False, "bad side accepted"
    except ValueError:
        pass


def test_pending_group_renames():
    cat = default_tag_catalog()
    links = tag_links.empty_links()
    tag_links.group_entry(links, "vibe").update(rb_group_id="3", rb_name="Vibe")
    assert tag_links.pending_group_renames(cat, links) == []
    cat["groups"][2]["rb_name"] = "Mood"
    assert tag_links.pending_group_renames(cat, links) == [{"group_id": "vibe", "old": "Vibe", "new": "Mood"}]


def test_remap_ledger_names():
    ledger = {
        "/a.mp3": {"spot": ["Flag - Favorite", "Techno"], "spotify_playlists": ["Flag - Favorite [RB]", "Mine"]},
        "/b.mp3": {"spot": None, "spotify_playlists": []},
        "/c.mp3": {"spot": ["Flag - Faves", "Flag - Favorite"], "spotify_playlists": ["Other"]},
        "_meta": "not an entry",
    }
    n = tag_links.remap_ledger_names(ledger, {"Flag - Favorite": "Flag - Faves"},
                                     {"Flag - Favorite [RB]": "Flag - Faves [RB]"})
    assert n == 3
    assert ledger["/a.mp3"]["spot"] == ["Flag - Faves", "Techno"]            # sorted stays sorted
    assert ledger["/a.mp3"]["spotify_playlists"] == ["Flag - Faves [RB]", "Mine"]
    assert ledger["/c.mp3"]["spot"] == ["Flag - Faves"]                      # no duplicate
    assert ledger["/b.mp3"]["spot"] is None
    assert tag_links.remap_ledger_names(ledger, {}, {}) == 0


def test_legacy_spotify_lists():
    current = _cfg().tag_playlists()
    assert tag_links.is_legacy_sp_list("Favorite [RB]", current, " [RB]")
    assert not tag_links.is_legacy_sp_list("Flag - Favorite [RB]", current, " [RB]")
    assert not tag_links.is_legacy_sp_list("My Summer Mix", current, " [RB]")
    assert not tag_links.is_legacy_sp_list("Favorite [RB]", current, "")


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  ok    {name}")
            except AssertionError as e:
                failed += 1
                print(f"  FAIL  {name}  {e}")
    print("\nFAILED" if failed else "\nall passed")
    sys.exit(1 if failed else 0)
