"""Regression tests for matching.py, using the real strings from the 10 Oct 2026
download log. Run with either:
    python -m pytest tests          (if pytest is installed)
    python tests/test_matching.py   (no dependencies beyond rapidfuzz)
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from matching import (same_version, ids_conflict, guess_sp_track, folder_match_ok,   # noqa: E402
                      title_score, conflicting_version, yt_candidate_ok)


# ── version awareness ────────────────────────────────────────────────────────
def test_dub_is_not_main_mix():
    # The log's Photon Inc. case: two different Spotify tracks, merged by the old matcher.
    assert not same_version("Generate Power (feat. Paula Brion) (Jimpster Dub)",
                            "Generate Power (feat. Paula Brion) (Jimpster Main Mix)")


def test_spotify_dash_form_equals_parenthesised_form():
    assert same_version("Generate Power (feat. Paula Brion) - Jimpster Dub",
                        "Generate Power (feat. Paula Brion) (Jimpster Dub)")


def test_plain_vs_extended_and_remix():
    assert not same_version("Sweet Harmony", "Sweet Harmony (Extended)")
    assert not same_version("Hot Squid", "02. Hot Squid (Roza Terenzi Remix)")
    assert not same_version("Coco Jamboo", "Mr. President - Coco Jamboo (Extended Version)")


def test_original_mix_is_no_suffix():
    assert same_version("Waterfall", "Waterfall - Original Mix")
    assert same_version("Ralph Jezzard Mix", "Ralph Jezzard Remix")


def test_raw_filename_forms():
    # artist prefix + title in a filename must not read as a "version"
    assert same_version("Astro Black - The Big Wow Mix", "09. Freedom Satellite - Astro Black (The Big Wow Mix)")
    assert same_version("Coco Jamboo", "002. Mr. President - Coco Jamboo")
    assert same_version("Club Tropicana", "Wham! - Club Tropicana")
    assert same_version("Think About The Way - Extended Mix", "ICE MC - think about the way EXTENDED MIX")
    assert not same_version("Think About The Way", "ICE MC - think about the way EXTENDED MIX")


def test_ids_conflict():
    assert ids_conflict("2hDf8v", "9xQ1pz")
    assert not ids_conflict("2hDf8v", "2hDf8v")
    assert not ids_conflict(None, "2hDf8v")


# ── raw soulseek file -> Spotify track guess (Cell 3.5) ──────────────────────
POOL = [
    {"artist": "Viikatory, manao", "title": "ID", "_spotify_id": "id1"},
    {"artist": "Mr. President", "title": "Coco Jamboo", "_spotify_id": "coco"},
    {"artist": "Carlita, Andre Zimmer", "title": "Raf", "_spotify_id": "raf"},
]


def test_two_letter_title_does_not_swallow_other_files():
    # all of these were "already_have -> viikatory, manao - id.mp3" in the log
    for stem in ("SAVAS PASCALIDIS - Superman", "Ride It Out - Carre",
                 "07 - Kid Cudi - Day 'N' Nite (nightmare)", "03-thabo_(de)-corridor_nights-010ce6ec",
                 "Sidney Charles - No Way Out (Extended Mix) (Clean) 8A 132"):
        track, _ = guess_sp_track(stem, POOL)
        assert track is None or track["_spotify_id"] != "id1", stem


def test_real_short_title_still_matches():
    track, _ = guess_sp_track("Carlita, Andre Zimmer - Raf", POOL)
    assert track and track["_spotify_id"] == "raf"


def test_extended_file_is_not_bound_to_plain_spotify_track():
    track, _ = guess_sp_track("54 - Mr. President - Coco Jamboo (Extended Version)", POOL)
    assert track is None
    track, _ = guess_sp_track("002. Mr. President - Coco Jamboo", POOL)
    assert track and track["_spotify_id"] == "coco"


# ── manual/source folder matching (_match_folder) ────────────────────────────
def test_folder_match_rejects_substring_hits():
    # 'sex' in 'sexyback', 'phat' in 'phatt'
    assert not folder_match_ok("Cruncheurs", "Automatic Sex", "SexyBack (feat. Timbaland) - Justin Timberlake, Timbaland")
    assert not folder_match_ok("L.I.F.T.", "Phat People", "Unknown - 14 - Pon de Replay (Full Phatt remix)")
    assert folder_match_ok("Mr. President", "Coco Jamboo", "002. Mr. President - Coco Jamboo")


def test_title_score_unchanged_for_exact_names():
    assert title_score("Mr. President", "Coco Jamboo", "Mr. President - Coco Jamboo") > 95


# ── 16/17 Oct run ────────────────────────────────────────────────────────────
def test_catalogue_number_is_not_a_version():
    # 'KVLDUB001' contains 'dub'; the survivor of a content-dup was never linked to the
    # Spotify track, so Kaval - Soundclash stayed "M3U8 missing" and was re-downloaded.
    assert same_version("Soundclash", "Soundclash EP (KVLDUB001) - 02 Soundclash")
    assert same_version("Dream", "Dream (Mixtape Edition)")
    # real version words in brackets still count
    assert not same_version("Soundclash", "Soundclash (Kaval Dub)")
    assert not same_version("Song", "Song (Club Remixes)")


def test_conflicting_version_blocks_wrong_remix_upgrades():
    # sp2slsk replaced the plain track with these three on 17 Oct
    assert conflicting_version("Yessir", "Yessir (Anja Schneider Remix) - Hilit Kolet")
    assert conflicting_version("Acidité", "The Populists - Acidité (Lauer Remix)")
    assert conflicting_version("Big Dipper 2.0", "Lo'99 - Big Dipper 2.0 (Extended Mix) 136")


def test_conflicting_version_allows_plain_and_matching_candidates():
    assert not conflicting_version("Yessir", "01-hilit_kolet-yessir")
    assert not conflicting_version("Yessir", "Hilit Kolet - Yessir (Original Mix)")
    assert not conflicting_version("Left / Right", "Ahadadream, Dismantle & Jamakabi - Left Right (Clean) 136")
    # plain file offered for a "Radio Edit" request: not provably wrong, duration gate decides
    assert not conflicting_version("Hey Hey - Radio Edit", "Dennis Ferrer - Hey Hey")
    assert not conflicting_version("Generate Power (feat. Paula Brion) (Jimpster Dub)",
                                   "02. Photon Inc., Paula Brion - Generate Power (Jimpster Dub)")
    assert conflicting_version("Generate Power (feat. Paula Brion) (Jimpster Dub)",
                               "Photon Inc. - Generate Power (Jimpster Main Mix)")


def test_dup_survivor_name_check_without_version_gate():
    # Cell 4 links a content-dup to its survivor when the NAME fits (audio is identical already)
    assert folder_match_ok("Kaval", "Soundclash", "Kaval - Soundclash EP (KVLDUB001) - 02 Soundclash", check_version=False)
    assert folder_match_ok("Ahadadream, Champion, Logan_olm", "Big Boy Tracks",
                           "Big Boy Tracks - Champion, Ahadadream, Logan Olm (Extended Mix) 125", check_version=False)
    # ...but a wrongly picked file is still refused
    assert not folder_match_ok("Cruncheurs", "Automatic Sex", "SexyBack - Justin Timberlake", check_version=False)
    # and the audit uses it to spot mis-named library files
    assert not folder_match_ok("Viikatory, manao", "ID", "02. 4am Kru & Guido YZ - Real Lo Remix (Extended Mix)", check_version=False)
    assert not folder_match_ok("Pieter K, DJ DB", "Proof", "La Roux, Lumarii - Bulletproof (2026)", check_version=False)
    assert not folder_match_ok("Carlita, Andre Zimmer", "Raf", "CucaRafa - Reservado", check_version=False)


# ── 21 Nov run: YouTube candidates (yt_candidate_ok) ─────────────────────────
YT_WRONG = [   # picked by the old gate (title_score only), all the wrong song or version
    ("Oh Voyage", "Raks", "Oh Voyage - Gaflet (live)"),
    ("Spiller, Sophie Ellis-Bextor, Ernest Saint Laurent",
     "Groovejet (If This Ain't Love) - Ernest Saint Laurent 'Spicy Blackbird' Remix",
     "Spiller Feat. Sophie Ellis-Bextor – Groovejet (If This Ain't Love) - Vocal Mix"),
    ("The Tamperer, Get Far, Alex Farolfi, Maya", "Feel It - Blunt Edit",
     "The Tamperer, Get Far, Alex Farolfi, Maya - Feel It ; Español & Lyrics"),
    # plain request, remix offered
    ("Serge Santiago", "Take Me Away", "Serge Santiago - Take Me Away (Dixon Edit)"),
]
YT_RIGHT = [   # correct picks from the same run: must still pass
    ("The Trip, Papa Nugs", "Keep Rocking - Casa Moda Edit", "Papa Nugs & The Trip - Keep Rocking (Casa Moda Mix) [Audio]"),
    ("Savas Pascalidis", "Shot In The Dark", "Savas Pascalidis - Shot in the dark"),
    ("Van Damn", "Hit You", "Hit You"),
    ("Mochakk, DJ Gigola, Joni", "Da Fonk (feat. Joni) - DJ Gigola Remix", "Mochakk - Da Fonk feat. Joni (DJ Gigola Remix)"),
    ("Robotman, Marshall Jefferson, Richie Hawtin, Jamie Jones", "Do Da Doo - Jamie Jones Niagra Remix",
     "Do Da Doo (Jamie Jones Niagra Remix)"),
    ("Serge Santiago", "Take Me Away", "Serge Santiago - Take Me Away"),
    ("D Mob, Gary Haisman, Serge Santiago", "We Call It Acieeed (feat. Gary Haisman) - Serge Santiago Remix",
     "D Mob (Feat Gary Haisman) - We Call It Acieeed (Serge Santiago Remix)"),
    ("Mija", "On The Floor - Radio Edit", "Mija - On the Floor (Visualizer)"),
    ("Mija", "On The Floor - Radio Edit", "On The Floor (Radio Edit)"),
    ("Late London", "Ice Breaker - Radio Mix", "Ice Breaker (Radio Mix)"),
    ("The Lisa Marie Experience, Bizarre Inc", "Keep On Jumpin' - Bizarre Inc Remix ; Edit",
     "Lisa Marie Experience - Keep On Jumpin' (Bizarre Inc remix edit)"),
    ("Fish Go Deep, Tracey K, Dennis Ferrer", "The Cure & The Cause - Radio Edit",
     "Fish Go Deep feat. Tracey K - The Cure & The Cause (Radio Edit)"),
    ("Sweet Female Attitude, Ill Phil", "Freak - Ill Phil Remix", "Freak (Ill Phil Remix)"),
    ("Papa Nugs, DJ ADHD, Jorg Kuning", "The Voices - Jorg Kuning Remix", "The Voices (Jorg Kuning Remix)"),
    ("Oh Voyage", "Sad Saz House", "Sad Saz House"),
    # from older logs: accents, run-together words, upload labels, '93-style years
    ("Human Movement, TÂCHES", "Right Thang - TÂCHES Remix", "Human Movement - Right Thang (TÂCHES Remix)"),
    ("DJ Dan, H Foundation", "Put The Record Back On - H Foundation Remix", "DJ DAN - PUT THAT RECORD BACK ON [H-FOUNDATION MIX]"),
    ("Tom Novy, Eniac", "Superstar - Vocal Clubmix", "Tom Novy vs.  Eniac - Superstar (Vocal Club Mix)"),
    ("Dr. Motte, Westbam", "Sunshine", "Dr. Motte & Westbam - Sunshine (Love Parade 1997) (Remastered HD Music Video)"),
    ("Intrance, D-Sign", "Te Quierro '97 - Original '93 Version", "Intrance feat. D-Sign - Te Quierro (Original Mix)"),
]


def test_yt_candidate_rejects_wrong_song_or_version():
    for artist, title, cand in YT_WRONG:
        ok, why = yt_candidate_ok(artist, title, cand)
        assert not ok, f"{title!r} accepted {cand!r}"


def test_yt_candidate_keeps_correct_picks():
    for artist, title, cand in YT_RIGHT:
        ok, why = yt_candidate_ok(artist, title, cand)
        assert ok, f"{title!r} rejected {cand!r}: {why}"


# ── 1 Dec 2026 log: Soulseek-folder files skipped as "already_have" ──────────────
# (query artist, query title) as Cell 3.5 parses the file, (library artist, title)
SKIP_WRONG = [
    (("Gabriel Belabbas", "Rider On The Storm (Original Mix)"), ("Storm", "Storm")),
    (("Moktar", "Bank Storm"), ("Storm", "Storm")),
    (("Unknown", "02 - Like Thiz"), ("Funk Assault", "Soft Power - 02 Like Me, Watch Me")),
    (("Unknown", "01 - Off the Chain"), ("Funk Assault", "Minimum One Post A Week - 01 Signing Your Own Post")),
    (("Unknown", "16 - California Dreamin' (Demo)"), ("Unknown", "16 What The...")),
    (("Jeff The Fool & Wilt", "Jericho"), ("Jeff The Fool, Contrecoeur", "Faubourg Saint-Denis")),
    (("Unknown", "04 - Salsoul Nugget (If U Wanna) [M&S Klub]"), ("Funk Assault", "Soft Power - 04 Obedience Spa")),
    (("Unknown", "07 - Alien Virus (West Indian Centre, Leeds)"),
     ("Vladimir Dubyshkin", "Ivanovo Night Luxe - 07 Birthday Cake")),
    (("Bad Boombox", "Hysteria (Original Mix)"), ("Da Bomb", "The Original - Da Bomb Strikes Back")),
    (("Unknown", "08 - Lisa"), ("Vladimir Dubyshkin", "Ivanovo Night Luxe - 08 Nothingburger")),
    (("Unknown", "02-crystal_distortion-house_2000"), ("Storm", "Storm")),
    (("Various Artists", "-NTVA02- TRANSMISSION - 08 B4 RKM333 - GET WICKED"), ("Various Artists", "Schranzmission")),
]
SKIP_RIGHT = [
    (("Osmosis Jones, Dubplate Pressure", "Watch Ya Bass Bins '24"), ("Osmosis Jones, Dubplate Pressure", "Watch Ya Bass Bins '24")),
    (("SHOOTA", "Zero"), ("Zero", "SHOOTA")),
    (("Put That Banger On Next", "Ahadadream, Capo Lee"), ("Ahadadream, Capo Lee", "Put That Banger On Next")),
    (("Dj Babatr", "To-K"), ("Dj Babatr", "To-K")),
    (("T.NO", "Yards EP - 02 Yards"), ("T.NO", "Yards")),
    (("04 - MM", "Constricted"), ("MM", "Constricted")),
    (("Unknown", "01-j.o.s.h.u.a-algorithm"), ("Unknown", "01-j.o.s.h.u.a-algorithm")),
    (("Luke Alessi", "Guacamole Original Mix"), ("Luke Alessi", "Guacamole")),
    (("Captain Nikouze", "Kitchen Plug (Original Mix) 131"), ("Kitchen Plug", "Captain Nikouze")),
    (("Little Dragon [Ritual Union", "EP] 02 Ritual Union (Maya Jane Coles remix)"),
     ("Little Dragon", "Ritual Union - Maya Jane Coles Remix")),
    (("89 (feat. Dariam Coco)", "Asa Tate"), ("Asa Tate, Dariam Coco", "89")),
    (("Warm Light", "Carré"), ("Carré", "Warm Light")),
    (("The Egyptian Lover", "1985 - 01 - To 1985"), ("The Egyptian Lover", "To 1985")),
    (("Unknown", "04. Poppin'"), ("Unknown", "04. Poppin'")),
]


def test_same_song_words_rejects_wrong_already_have():
    from matching import same_song_words
    for (qa, qt), (la, lt) in SKIP_WRONG:
        assert not same_song_words(qa, qt, la, lt), f"{qa} - {qt}  ==  {la} - {lt}"


def test_same_song_words_keeps_right_already_have():
    from matching import same_song_words
    for (qa, qt), (la, lt) in SKIP_RIGHT:
        assert same_song_words(qa, qt, la, lt), f"{qa} - {qt}  !=  {la} - {lt}"


def test_name_key_spellings():
    from matching import name_key
    same = [("raxon-flow motion", "Raxon - Flow Motion"),
            ("neida-wetlands", "Neida - Wetlands"),
            ("01-neida-wetlands", "Neida - Wetlands"),
            ("04-bashkka--c-quence_of_calamities-79646b65", "Bashkka - C-Quence Of Calamities"),
            ("Woody McBride - Dr J (Original Mix)", "Woody McBride - Dr J - Original Mix"),
            ("Siu Mata & Amor Satyr - Jiggy Bow", "Siu Mata, Amor Satyr - Jiggy Bow"),
            ("Marcel Dettmann x Norman Nodge - The Call", "Marcel Dettmann, Norman Nodge - The Call"),
            ("Dennis Ferrer - Hey Hey (Radio Edit)", "Dennis Ferrer - Hey Hey - Radio Edit"),
            ("Santé - Sunset Blvd [www.slider.kz]", "Sante - Sunset Blvd")]
    for a, b in same:
        assert name_key(a) == name_key(b), (a, b)
    differ = [("Axwell, Max C - I Found U - Remode", "Axwell, Max C - I Found U - Vocal Remode"),
              ("Raxon - Flow Motion", "Raxon - Basick Beat"),
              ("Dennis Ferrer - Hey Hey", "Dennis Ferrer - Hey Hey - Radio Edit")]
    for a, b in differ:
        assert name_key(a) != name_key(b), (a, b)


def test_guess_needs_the_title_words():
    # 'Spiller, ..., William Kiss - Groovejet ...' was guessed as William Kiss 'Das Right'.
    pool = [{"artist": "William Kiss", "title": "Das Right", "_spotify_id": "x"}]
    stem = ("01 - Spiller, Sophie Ellis-Bextor, not without friends, Luke Alessi, Jordan Brando, "
            "William Kiss - Groovejet (If This Ain't Love) - not without friend [6yb14tUTLWfBStXgcQJbPV]")
    assert guess_sp_track(stem, pool)[0] is None


def test_parse_stem():
    from matching import parse_stem
    assert parse_stem("02 - Like Thiz") == ("Unknown", "02 - Like Thiz")
    assert parse_stem("03. Moktar - Bank Storm") == ("Moktar", "Bank Storm")
    assert parse_stem("Gabriel Belabbas - Rider On The Storm (Original Mix)") == \
        ("Gabriel Belabbas", "Rider On The Storm (Original Mix)")


def test_guess_is_checked_both_ways():
    # 1 Dec: 'Rider On The Storm' was guessed as Spotify 'Storm - Storm' and swapped in.
    pool = [{"artist": "Storm", "title": "Storm", "_spotify_id": "5jh"}]
    assert guess_sp_track("Gabriel Belabbas - Rider On The Storm (Original Mix)", pool)[0] is None
    assert guess_sp_track("03. Moktar - Bank Storm", pool)[0] is None
    assert guess_sp_track("09 - Storm - Storm", pool)[0] is not None


def test_names_differ_only_for_other_songs():
    # same audio found under two names: warn only when they are different songs
    from matching import title_in_name
    same = [("Hitty - House FM", "Hitty", "House FM - Extended Mix"),
            ("230 - De Indische Waterlelies _Afrikaan Beat_", "Efteling", "De Indische Waterlelies"),
            ("1 - Ping Pong Peggy", "Vladimir Cosma", "Ping Pong Peggy (Nico's Theme from Eigin Huis & Tuin)"),
            ("24. Chris Cuevas - Hip Hop (Masters At)", "Chris Cuevas, Kenny Dope, Louie Vega",
             "Hip Hop (Masters at Work Dub)"),
            ("52_dan_madams_and_gav_adam_-_move_your_body_(extended_mix)", "Dan Madams, Gav Adam",
             "Move Your Body - Mix Cut")]
    for stem, la, lt in same:
        assert title_in_name(lt, stem), stem
    differ = [("1498618_Sandstorm_(Extended)", "Storm", "Storm"),
              ("CucaRafa - Reservado", "Carlita, Andre Zimmer", "Raf"),
              ("Sidney Charles - No Way Out (Extended Mix) (Clean) 8A 132", "Viikatory, manao", "ID")]
    for stem, la, lt in differ:
        assert not title_in_name(lt, stem), stem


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
