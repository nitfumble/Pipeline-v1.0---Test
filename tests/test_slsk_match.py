"""slsk_match on real search results from the 30 Nov 2026 run (slskd search.db) and
on wrong files found in the library audit. Run: python tests/test_slsk_match.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import slsk_match as sm  # noqa: E402


def _resp(user, files, slot=True, q=0, speed=1_000_000):
    return {"Username": user, "HasFreeUploadSlot": slot, "QueueLength": q, "UploadSpeed": speed,
            "Files": [{"Filename": fn, "BitRate": br, "Length": ln, "Size": 10_000_000}
                      for fn, br, ln in files]}


def _cands(*resps):
    return sm.parse_candidates(list(resps))


def _ok(artist, title, path, dur_s=0, length=0, br=320):
    c = _cands(_resp("u", [(path, br, length)]))
    assert c, f"not parsed: {path}"
    return sm.check_candidate(artist, title, c[0], dur_s * 1000)


def _pick(artist, title, dur_s, *resps, max_queue=None):
    usable, funnel, busy = sm.select(artist, title, _cands(*resps), dur_s * 1000, max_queue=max_queue)
    return (usable[0]["filename"] if usable else None), funnel, busy


def test_yesca_never_picks_the_artist_named_file():
    # 'Yesca.mp3' (SXSW compilation, 287 s) used to win on MP3-320 bonus + 100% title score.
    pick, funnel, _ = _pick("Yesca", "U + I", 216,
        _resp("mrwarmth", [(r"Music\Compilations\SXSW 2016\Yesca.mp3", 320, 287)], q=22),
        _resp("kasperwelner", [(r"Downloaded\nicotine+\Yesca - U + I (2025).flac", 0, 215)]),
        _resp("kbkoll", [(r"Music\Dance\Yesca\U + I - Yesca.flac", 0, 215)], slot=False, q=38),
        _resp("AnG", [(r"Muziek\Yesca - U + I (Extended Mix).mp3", 320, 357)], q=20),
        _resp("fermion", [(r"iDJ Pool\Yesca - U & I (Original Club Mix) 135.mp3", 320, 357)]))
    # DJ rule (1 Dec): the long form of the right song first -- Extended / Original Club Mix
    assert pick and ("Extended Mix" in pick or "Original Club Mix" in pick), (pick, funnel)
    assert funnel.get("title words missing") == 1
    # without a long form: the correct same-length FLAC, never 'Yesca.mp3'
    pick, _, _ = _pick("Yesca", "U + I", 216,
        _resp("mrwarmth", [(r"Music\Compilations\SXSW 2016\Yesca.mp3", 320, 287)], q=22),
        _resp("kasperwelner", [(r"Downloaded\nicotine+\Yesca - U + I (2025).flac", 0, 215)]))
    assert pick.endswith("Yesca - U + I (2025).flac"), pick
    assert sm.check_candidate("Yesca", "U + I", _cands(_resp("x", [("Yesca.mp3", 320, 0)]))[0])[0] is False


def test_mellow_trax_video_edit_remastered_is_the_wanted_version():
    for p in (r"x\01-mellow_trax-outa_space_(video_edit_remastered_).flac",
              r"x\01-Mellow Trax-Outa Space (Video Edit Remastered).flac"):
        assert _ok("Mellow Trax", "Outa Space - Video Edit [Remastered]", p, 234, 233)[0], p
    assert not _ok("Mellow Trax", "Outa Space - Video Edit [Remastered]",
                   r"x\03-mellow_trax-outa_space_(ramon_zenker_remix_remastered_).flac", 234, 234)[0]


def test_original_mix_is_not_a_wanted_remix():
    t = "For The People - Confidential Recipe Remix"
    assert not _ok("Jaymie Silk, Confidential Recipe", t,
                   r"x\01-jaymie_silk-for_the_people_(original_mix).flac", 311, 311)[0]
    assert _ok("Jaymie Silk, Confidential Recipe", t,
               r"x\02-jaymie_silk-for_the_people_(confidential_recipe_remix)-5e994df8.mp3", 311, 311)[0]
    # ...but 'Original Mix' for a plain title is fine
    assert _ok("Joe Milli", "Y?", r"DJPOOLS\Joe Milli - Y (Original Mix).mp3", 277, 278)[0]


def test_artist_in_folder_counts():
    ok, why = _ok("Black Rave Culture", "Morgan Freeman",
                  r"Music\Black Rave Culture - Morgan Freeman EP\01-01. Morgan Freeman.flac", 244, 244)
    assert ok, why
    ok, why = _ok("Black Rave Culture", "Morgan Freeman", r"Music\Misc\01-01. Morgan Freeman.flac", 244, 244)
    assert not ok and why == "artist missing"


def test_short_titles_need_their_words():
    assert _ok("Joe Milli", "Y?", r"x\Joe Milli - Y (Original Mix) [www.dj-promo.org].mp3", 277, 278)[0]
    assert not _ok("Joe Milli", "Y?", r"x\Joe Milli - Malaya (Official Video).mp3", 277, 278)[0]


def test_audit_wrong_songs_are_rejected():
    bad = [("ATB", "Killer", r"x\1989 - Spiller - Groovejet (If This Ain't Love) [feat. Sophie Ellis-Bextor] (Extended Vocal Mix).mp3"),
           ("Bushwacka!", "Jack The Groove", r"x\08 The Groove.mp3"),
           ("Carlita, Andre Zimmer", "Raf", r"x\CucaRafa - Reservado.mp3"),
           ("FENIM0RE", "Mediaval", r"x\04-fenim0re-enma.mp3"),
           ("Dusty Dan", "Up Up", r"x\Dusty Dan  - Down To The Low (Frazer Ray Remix).mp3"),
           ("Hilit Kolet", "Yessir", r"x\Yessir (Anja Schneider Remix) - Hilit Kolet.mp3"),
           ("The Populists", "Acidité", r"x\The Populists - Acidité (Lauer Remix).mp3")]
    for a, t, p in bad:
        assert not _ok(a, t, p)[0], (a, t, p)
    good = [("Interplanetary Criminal", "Gyaldem Dub", r"x\Interplanetary Criminal - Gyaldem Dub.mp3"),
            ("Kaval", "Badness Dub", r"x\Kaval - Badness Dub.mp3"),
            ("Doberwomann", "ASHAFREDDY VIP", r"x\Doberwomann - 02 ASHAFREDDY VIP.mp3"),
            ("Ketiov, Megane Mercury", "La Dopamina - Extended",
             r"Scene2\Ketiov-Im_OK_EP\02-ketiov_and_megane_mercury-la_dopamina_(extended).mp3"),
            # remixer is also a credited artist: the same version, not "another"
            ("LP Giobbi, Walker & Royce", "Take My Hand (Walker & Royce Remix)",
             r"x\LP Giobbi, Walker & Royce - Take My Hand (Walker & Royce Remix).mp3"),
            ("Nathalie Duchene, You Man", "Bass For Love - You Man Remix",
             r"x\Nathalie Duchene, You Man - Bass For Love - You Man Remix.mp3"),
            ("Kink, Raredub, Special Request", "Time to Change - Special Request VIP",
             r"x\Kink, Raredub - Time To Change (Special Request VIP) (Clean) 8A 144.mp3")]
    for a, t, p in good:
        ok, why = _ok(a, t, p)
        assert ok, (a, t, p, why)


def test_length_shorter_never_longer_up_to_twice():
    assert _ok("Yesca", "U + I", r"x\Yesca - U + I.mp3", 216, 225)[0]       # within 12 s
    assert _ok("Yesca", "U + I", r"x\Yesca - U + I.mp3", 216, 287)[0]       # longer form: wanted
    assert not _ok("Yesca", "U + I", r"x\Yesca - U + I.mp3", 216, 190)[0]   # radio edit / snippet
    assert not _ok("Yesca", "U + I", r"x\Yesca - U + I.mp3", 216, 480)[0]   # > 2x: a DJ mix
    assert sm.length_ok(0, 216000) and sm.length_ok(300, 0)
    assert sm.length_fit(379, 226_900) == "long" and sm.length_fit(230, 226_900) == "same"


def test_m_high_dark_web_pinger_long_version():
    # 1 Dec upgrade stage: "no result", while Levan456 had the 6:19 original for Spotify's 3:47.
    resps = [_resp("Levan456", [(r"@@hvlua\2026\M-High - Dark Web Pinger.mp3", 320, 379)], speed=1_140_000),
             _resp("other", [(r"x\M-High - Dark Web Pinger.flac", 0, 227)])]
    pick, funnel, _ = _pick("M-High", "Dark Web Pinger", 226.9, *resps)
    assert pick and pick.endswith(r"@@hvlua\2026\M-High - Dark Web Pinger.mp3"), (pick, funnel)
    c = _cands(resps[0])[0]
    assert sm.describe(c, 226_900, "Dark Web Pinger") == "mp3 320, 6:19 -- longer version, Spotify 3:47"


def test_versions_identity_vs_length_labels():
    plain_ok = [r"x\M-High - Dark Web Pinger (Original Mix).mp3", r"x\M-High - Dark Web Pinger (Extended Mix).mp3",
                r"x\M-High - Dark Web Pinger (Radio Edit).mp3", r"x\M-High - Dark Web Pinger (Club Mix).mp3"]
    plain_bad = [r"x\M-High - Dark Web Pinger (Mella Dee Remix).mp3", r"x\M-High - Dark Web Pinger (Dub).mp3",
                 r"x\M-High - Dark Web Pinger (VIP).mp3", r"x\M-High - Dark Web Pinger (Live).mp3"]
    for p in plain_ok:
        assert _ok("M-High", "Dark Web Pinger", p, 227, 0)[0], p
    for p in plain_bad:
        assert not _ok("M-High", "Dark Web Pinger", p, 227, 0)[0], p
    want = "A&E - Drumskull Remix"
    assert _ok("Brink, Lutsu, Drumskull", want, r"x\01-04 A&E (Drumskull Remix).flac")[0]
    assert _ok("Brink, Lutsu, Drumskull", want, r"x\Brink - A&E (Drumskull Extended Remix).mp3")[0]
    assert not _ok("Brink, Lutsu, Drumskull", want, r"x\Brink - A&E (Original Mix).mp3")[0]
    assert not _ok("Brink, Lutsu, Drumskull", want, r"x\Brink - A&E (Hamdi Remix).mp3")[0]
    # a named edit is a version, not a length label
    assert not _ok("Jay-Z", "Otis", r"x\Jay-Z & Kanye West - Otis (Fuzz Edit).mp3")[0]


def test_longer_files_must_be_just_a_longer_version():
    # Replay of the stored November searches with "longer is fine": these were picked
    # and are other songs or other versions. (artist, title, Spotify s, file, file s)
    wrong = [("Alex Party", "Alex Party - Original Mix", 306, r"x\22 - Alex Kenji - No Party (Original Mix).mp3", 341),
             ("Fire Island, Ricardo Da Force", "Fire Island", 486, r"x\02-fire_island-back_to_the_bones_(original_mix).flac", 516),
             ("BIG J", "babies", 273, r"x\07 water babies.mp3", 415),
             ("BIG J", "babies", 273, r"x\4.  Candy's 4 Babies.mp3", 296),
             ("Hodge", "Trust", 284, r"x\01 - Max Cooper & Tom Hodge feat Kathrin Deboer Christian Loffler Revision - Trust (Christian Loffler Revision).mp3", 444),
             ("DJ Zinc, Ms. Dynamite", "Wile Out", 301, r"x\01._DJ_Zinc_and_Ms._Dynamite-Wile_Out_Vato_Gonzalez_Remix_.flac", 402),
             ("Sthlm Soundmachine", "Beautiful People", 430, r"x\02. Sthlm Soundmachine - Beautiful People (Remake).flac", 588),
             ("Francois K", "Hypnodelic", 428, r"x\01 Hypnodelic (Mike & Matty Show).mp3", 482),
             ("Laurent Wolf, Eric Carter", "No Stress", 200,
              r"x\03-laurent_wolf_x_armano-no_stress_2014_(armano_vs_laurent_wolf)_club_mix_feat_eric_carter_(original_mix).flac", 399)]
    for a, t, d, p, ln in wrong:
        assert not _ok(a, t, p, d, ln)[0], p
    right = [("Dario G", "Sunchyme", 234, r"x\Dario G - Sunchyme (Extended).mp3", 379),
             ("Sean Paul, Odd Mob", "Get Busy - Odd Mob Club Mix", 166,
              r"x\Sean Paul, Odd Mob - Get Busy (Odd Mob Extended Club Mix).mp3", 221),
             ("Make A Dance, Falle Nioke", "Fyah Fyah! - Luke Alessi Mix", 278,
              r"x\Luke Alessi, Falle Nioke, Make A Dance - Fyah Fyah! (Luke Alessi Mix).mp3", 360),
             ("Enur, Natasja", "Calabria 2007 - Radio Edit", 241, r"x\02-enur_x_natasja-calabria_2007_(club_mix).flac", 391),
             ("BIG J", "babies", 273, r"x\BIG J - babies.wav", 273),
             ("Joe Milli", "Y?", 277, r"x\Joe Milli - Y (Original Mix) [www.dj-promo.org].mp3", 278)]
    for a, t, d, p, ln in right:
        ok, why = _ok(a, t, p, d, ln)
        assert ok, (p, why)


def test_another_artist_in_front_is_another_track():
    # 1 Dec upgrade run: both were swapped in (3+ title words made the artist optional)
    assert not _ok("P.Vanillaboy, penglord", "Rock Your Life",
                   r"x\Rick Springfield - Rock Of Life - 09 - Hold On To Your Dream.mp3", 278, 278)[0]
    assert not _ok("Antifarox, DJ Kuff", "Stayin Alive x In Da Club (Mashup)",
                   r"x\DJ Jeff - In Da Club (Stayin Alive Mashup Re-Drum).mp3", 212, 212)[0]
    keep = [("SHOOTA", "Zero", r"x\Zero - SHOOTA.mp3"),
            ("Ahadadream, Capo Lee", "Put That Banger On Next", r"x\Put That Banger On Next - Ahadadream, Capo Lee.mp3"),
            ("Jon the Dentist, Ollie Jaye, Untidy Dubs", "Imagination - Untidy Dub",
             r"x\Jon The Dentist vs. Ollie Jaye - Imagination (Untidy Dub).mp3"),
            ("Etienne de Crecy, Julien Delfaud", "Someone Like You",
             r"x\Étienne de Crécy - Someone Like You - 04 - Someone Like You.flac"),
            ("Koperblond, Dj Babatr", "Make A Scene - Dj Babatr Remix", r"Koperblond\01 - Make A Scene (Dj Babatr Remix).flac")]
    for a, t, p in keep:
        ok, why = _ok(a, t, p)
        assert ok, (p, why)
    ok, why = _ok("Black Rave Culture", "Morgan Freeman",
                  r"Music\Black Rave Culture - Morgan Freeman EP\01-01. Morgan Freeman.flac", 244, 244)
    assert ok, why


def test_long_form_beats_quality_tier():
    pick, _, _ = _pick("TSVI", "Kataklisma", 300,
        _resp("a", [(r"x\04. TSVI - Kataklisma.mp3", 320, 300)]),
        _resp("b", [(r"x\TSVI - Kataklisma (Extended Mix).flac", 0, 390)], slot=False, q=5))
    assert pick.endswith("(Extended Mix).flac"), pick


def test_mp3_320_beats_flac_for_the_same_correct_file():
    pick, _, _ = _pick("TSVI", "Kataklisma", 300,
        _resp("a", [(r"x\04. TSVI - Kataklisma.flac", 0, 300)]),
        _resp("b", [(r"x\04. TSVI - Kataklisma.mp3", 320, 300)], slot=False, q=5))
    assert pick.endswith(".mp3")


def test_busy_and_never_delivering_peers():
    grenoybel = dict(free_slot=0, queue_len=1816, speed=2_787_445)
    djpromo = dict(free_slot=0, queue_len=11020, speed=29_392)
    mmdj = dict(free_slot=0, queue_len=123638, speed=4_518)
    assert not sm.never_delivers(grenoybel)
    assert sm.never_delivers(djpromo) and sm.never_delivers(mmdj)
    assert not sm.never_delivers(dict(free_slot=0, queue_len=36, speed=0))   # unknown speed, short queue
    resps = [_resp("Grenoybel", [(r"x\02-ketiov_and_megane_mercury-la_dopamina_(extended).mp3", 320, 273)],
                   slot=False, q=1816, speed=2_787_445),
             _resp("DJ-Promo", [(r"x\Ketiov, Megane Mercury - La Dopamina (Extended) [www.dj-promo.org].mp3", 320, 271)],
                   slot=False, q=11020, speed=29_392)]
    # download stage (max_queue 10): nothing usable, Grenoybel reported as the busy option
    pick, funnel, busy = _pick("Ketiov, Megane Mercury", "La Dopamina - Extended", 273, *resps, max_queue=10)
    assert pick is None and busy["username"] == "Grenoybel"
    assert funnel == {"busy peer": 1, "peer never delivers": 1}, funnel
    # upgrade stage (no max_queue): Grenoybel is usable
    pick, _, _ = _pick("Ketiov, Megane Mercury", "La Dopamina - Extended", 273, *resps)
    assert "02-ketiov" in pick


def test_dj_pool_queue_never_delivers_whatever_its_speed():
    # 2 Dec: DJ-Promo advertised a fast upload, queue 12,599 -- 9 upgrades parked, none came
    assert sm.never_delivers(dict(free_slot=0, queue_len=12599, speed=5_000_000))
    assert not sm.never_delivers(dict(free_slot=0, queue_len=4876, speed=2_787_445))
    assert not sm.never_delivers(dict(free_slot=1, queue_len=12599, speed=5_000_000))


def test_folder_naming_another_artist():
    # 2 Dec: P.Vanillaboy 'Rock Your Life' <- a blues band's album track
    ok, why = _ok("P.Vanillaboy, penglord", "Rock Your Life",
                  r"@@x\Music\Dr. Mablues And The Detail Horns - 2010 - Reason to Moan @Flac\09 - Rock Your Life.flac",
                  282, 325, br=0)
    assert not ok and why == "other artist", why
    # the wanted artist in the folder still counts; compilations (VA) are no other artist
    assert _ok("Black Rave Culture", "Morgan Freeman",
               r"x\Black Rave Culture - Morgan Freeman\01 - Morgan Freeman.mp3", 244, 244)[0]
    assert _ok("Yesca", "Work It Out Now",
               r"x\VA - Club Tools 2026\07 - Work It Out Now.mp3", 204, 204)[0]


def test_longer_file_needs_the_artist_named():
    ok, why = _ok("Somebody", "Rock Your Life", r"x\Misc\09 - Rock Your Life.flac", 282, 325, br=0)
    assert not ok and "artist" in why, why
    assert _ok("Somebody", "Rock Your Life", r"x\Misc\Somebody - Rock Your Life (Extended Mix).mp3", 282, 345)[0]


def test_no_aiff_and_low_bitrate():
    c = _cands(_resp("p", [(r"x\Ovrtic - Eyes On The Prize.aiff", 0, 232),
                           (r"x\Ovrtic - Eyes On The Prize.aif", 0, 232),
                           (r"x\Ovrtic - Eyes On The Prize.mp3", 256, 232),
                           (r"x\Ovrtic - Eyes On The Prize.m4a", 256, 232)]))
    assert c == []


def test_parse_camel_case_api_responses():
    c = sm.parse_candidates([{"username": "a", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 5,
                              "files": [{"filename": r"A\B\x - y.mp3", "bitRate": 320, "length": 200, "size": 9}]}])
    assert c[0]["username"] == "a" and c[0]["folder"] == "A / B" and c[0]["stem"] == "x - y"


def test_build_queries():
    assert sm.build_queries("Josh Ludlow, Make A Dance, Falle Nioke", "Fyah Fyah! - Slow Burn Mix") == \
        ["Josh Ludlow Fyah Fyah", "Fyah Fyah"]
    assert sm.build_queries("Joe Milli", "Y?") == ["Joe Milli Y"]
    assert sm.build_queries("Matteo Just", "Pasión") == ["Matteo Just Pasión", "Matteo Just Pasion"]
    assert sm.build_queries("Mellow Trax", "Outa Space - Video Edit [Remastered]")[0] == "Mellow Trax Outa Space"
    assert sm.build_queries("Yesca", "U + I") == ["Yesca U + I"]
    assert sm.build_queries("Black Rave Culture", "Morgan Freeman") == ["Black Rave Culture Morgan Freeman",
                                                                       "Morgan Freeman"]
    assert sm.build_queries("X", "Don't Talk")[0] == "X Dont Talk"


def test_peer_health():
    h = sm.PeerHealth(flagged={"old": 50.0, "gone": 5.0}, now=10.0)
    assert h.skip("old") and not h.skip("gone")
    h.rejected("760~venada", "Transfer rejected: File not shared.", now=100.0)
    assert h.skip("760~venada")
    h.new_track()
    assert not h.skip("760~venada")                        # one strike: this track only
    h.rejected("760~venada", "File not shared.", now=100.0)
    h.new_track()
    assert h.skip("760~venada") and h.flagged["760~venada"] == 100.0 + 7 * 86400
    h.rejected("b", "Banned", now=1.0)
    h.new_track()
    assert h.skip("b") and "b" not in h.flagged


if __name__ == "__main__":
    n = 0
    for k, v in list(globals().items()):
        if k.startswith("test_") and callable(v):
            v(); n += 1; print("ok", k)
    print(f"{n} passed")
