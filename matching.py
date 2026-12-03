"""Pure track-matching helpers shared by the pipeline scripts.

Kept free of any pipeline state (no config, no I/O) so they can be imported and
unit-tested on their own -- the pipeline_0x scripts run everything at import
time and cannot be.

The theme is *version awareness*: a fuzzy title match must never merge two
versions of a song (Dub vs Main Mix, Radio Edit vs Extended), because those are
different Spotify tracks and different files.
"""
import re

from rapidfuzz import fuzz


def norm_title(s: str) -> str:
    s = s.lower()
    s = re.sub(r'\s*&\s*', ' and ', s)
    s = re.sub(r'[(\[]', ' ', s)
    s = re.sub(r'[)\]]', '', s)
    return re.sub(r'\s+', ' ', s).strip()


def title_score(artist: str, title: str, fn_stem: str) -> float:
    """0-100 similarity of (artist, title) to a filename stem. partial_ratio is a
    SUBSTRING score -- callers that act on it must add their own gates
    (see guess_sp_track, same_version)."""
    fn_lower = norm_title(fn_stem)
    full_query = norm_title(f"{artist} {title}")
    title_n = norm_title(title)
    score1 = fuzz.partial_ratio(full_query, fn_lower)
    score2 = fuzz.partial_ratio(title_n, fn_lower)
    base   = norm_title(title.split(" - ")[0].strip())
    score3 = fuzz.partial_ratio(base, fn_lower)
    track_score = max(score1, score2, score3)
    primary_artist = norm_title(artist.split(",")[0].strip())
    artist_score   = fuzz.partial_ratio(primary_artist, fn_lower)
    return 0.75 * track_score + 0.25 * artist_score


_VARIANT_KEYWORDS = {'remix', 'mix', 'edit', 'dub', 'version', 'rework', 'vip', 'extended',
                     'club', 'bootleg', 'instrumental', 'acapella', 'cappella', 'radio',
                     'live', 'remaster', 'flip', 'refix', 'reprise', 'original', 'dirty',
                     'clean', 'vocal'}


def _has_variant_keyword(norm_text: str) -> bool:
    """True when a *word* of the (already normalised) text is a version keyword.
    A substring test read the catalogue number in '(KVLDUB001)' as a 'dub' and
    'Mixtape Edition' as a mix/edit. Plural / past-tense forms still count."""
    for tok in re.findall(r'\w+', norm_text):
        if tok in _VARIANT_KEYWORDS or tok in ('remastered', 'remixed', 'edited', 'remixes', 'edits',
                                               'dubs', 'mixes', 'versions', 'vocals', 'instrumentals'):
            return True
    return False
# Words that name a *kind* of version. Two titles whose kinds differ are
# different versions, whatever else they share.
_VARIANT_TYPES   = {'dub', 'instrumental', 'acapella', 'cappella', 'radio', 'extended', 'club',
                    'vip', 'bootleg', 'rework', 'live', 'remaster', 'flip', 'refix', 'reprise',
                    'dirty', 'clean', 'vocal', 'edit'}
# Words that carry no version information ("Original Mix" == no suffix).
_VARIANT_GENERIC = {'mix', 'remix', 'version', 'original', 'the', 'a', 'of', 'and', 'vs', 'x'}


_VARIANT_LAST_WORDS = {'remix', 'mix', 'edit', 'dub', 'version', 'rework', 'vip', 'extended',
                       'club', 'bootleg', 'instrumental', 'acapella', 'cappella', 'radio',
                       'live', 'remaster', 'remastered', 'flip', 'refix', 'reprise', 'dirty',
                       'clean', 'vocal', 'original'}
_BRACKETS = r'[(\[][^)\]]*[)\]]'


def variant_sig(title: str):
    """(kinds, names, head) describing which version of the song `title` is.

    Version information comes from
      * every (...)/[...] group that mentions a version keyword (feat./prod.
        credits and subtitles like '(If This Ain't Love)' are ignored), and
      * the text after the last ' - ' when that has no brackets of its own and
        ends in a version word ('Title - Jimpster Dub', 'Title - Extended Mix').
    `head` is the rest of the title (the song itself). In a raw filename the
    part after ' - ' may be the title plus a version ('Artist - Title EXTENDED
    MIX'); same_version() uses `head` of the *other* string to discard those
    title words from `names`."""
    title = (title or "").replace('_', ' ')
    parts = title.rsplit(' - ', 1)
    head_text, tail = (parts[0], parts[1]) if len(parts) == 2 else (title, "")

    texts = [g for g in re.findall(r'[(\[]([^)\]]*)[)\]]', title)]
    tail_used = False
    if tail:
        # 'Outa Space - Video Edit [Remastered]': the tail's own words count too (the
        # bracket groups are already in `texts`). Ignoring a tail with brackets made
        # the exact file '(Video Edit Remastered)' look like another version.
        core = re.sub(_BRACKETS, ' ', tail)
        words = [w for w in re.findall(r'\w+', norm_title(core)) if not w.isdigit()]
        if words and words[-1] in _VARIANT_LAST_WORDS:
            texts.append(core)
            tail_used = True

    kinds, names = set(), set()
    for g in texts:
        n = norm_title(g)
        if re.match(r'(feat|ft|featuring|with|prod)\b', n):
            continue
        if not _has_variant_keyword(n):
            continue
        for tok in re.findall(r'\w+', n):
            tok = 'remaster' if tok == 'remastered' else tok
            if tok in _VARIANT_TYPES:
                kinds.add(tok)
            elif tok in _VARIANT_GENERIC or tok.isdigit():
                continue                      # no version info: years (compared elsewhere),
                                              # track numbers ('- 02 Title VIP'), BPMs ('135')
            else:
                names.add(tok)
    head_src = head_text if tail_used else title
    head = frozenset(re.findall(r'\w+', norm_title(re.sub(_BRACKETS, ' ', head_src))))
    return frozenset(kinds), frozenset(names), head


def same_version(a: str, b: str) -> bool:
    """True when two track titles (or a title and a filename stem) name the same
    version of the song."""
    ka, na, ha = variant_sig(a)
    kb, nb, hb = variant_sig(b)
    if ka - {'clean', 'dirty'} != kb - {'clean', 'dirty'}:   # a content rating, not a version
        return False
    if na == nb:                      # identical version names ('(Walker & Royce Remix)' twice) --
        return True                   # before the leak removal below, which drops them when the
                                      # remixer is also a credited artist in one string's head
    na, nb = na - hb, nb - ha         # drop title words that leaked in from a raw filename
    if na == nb:
        return True
    if not na or not nb:              # 'X (Jimpster Remix)' vs plain 'X'
        return False
    return fuzz.token_sort_ratio(' '.join(sorted(na)), ' '.join(sorted(nb))) >= 80


def conflicting_version(wanted_title: str, candidate_stem: str) -> bool:
    """True when `candidate_stem` (a raw filename) explicitly names a version that
    is not the one `wanted_title` asks for -- e.g. 'Yessir (Anja Schneider Remix)'
    offered for a plain 'Yessir', or an '(Extended Mix)' for a radio-length track.

    Asymmetric on purpose: a candidate with NO version marker is never a conflict
    (most files are named plainly; the duration gate catches wrong lengths), and
    'clean'/'dirty' alone is a content rating, not another version."""
    kc, nc, hc = variant_sig(candidate_stem)
    kw, nw, hw = variant_sig(wanted_title)
    kc = kc - {'clean', 'dirty'} - hw     # 'Gyaldem Dub': the kind word is the song's own name
    nc = nc - hw
    if not kc and not nc:
        # An explicit 'Original Mix' is the un-remixed song: a conflict when a named
        # remix or another recording (dub, VIP, live ...) is wanted. (It is not one
        # for 'Extended'/'Radio Edit': Beatport's Original Mix is often exactly the
        # extended version, and the length check decides those.)
        says_original = 'original' in _word_set(candidate_stem) and 'original' not in hw
        return says_original and bool((nw - hc) or (kw & _STRONG_KINDS))
    return not same_version(wanted_title, candidate_stem)


# Version kinds that make a different recording, not just a different length:
# a YouTube upload labelled with one of these is never the plain/other version.
# radio/edit/club/extended/vocal stay out: those are left to the duration score.
_STRONG_KINDS = {'live', 'dub', 'instrumental', 'acapella', 'cappella', 'vip', 'bootleg',
                 'rework', 'flip', 'refix', 'reprise'}


# Upload labels, not versions: '(Remastered HD Music Video)' is still the original.
_UPLOAD_NOISE = {'music', 'video', 'official', 'audio', 'lyric', 'lyrics', 'visualizer',
                 'visualiser', 'hd', 'hq', '4k', 'upscale', 'clip', 'full', 'remastered',
                 'remaster', 'premiere', 'free', 'download'}
_STOP = {'the', 'and', 'a', 'an', 'of', 'that', 'this'}


def _fold(s: str) -> str:
    """Accent-fold, so 'TÂCHES' typed by Spotify (NFC) and YouTube (NFD) compare equal."""
    import unicodedata
    s = unicodedata.normalize('NFKD', s or '')
    return ''.join(ch for ch in s if not unicodedata.combining(ch))


def _word_set(s: str) -> set:
    return set(re.findall(r'\w+', norm_title((s or '').replace('_', ' '))))


def _significant(words) -> list:
    """Words longer than 2 chars (minus filler); all words when none are left ('Da Do')."""
    long_ = [w for w in words if len(w) > 2 and w not in _STOP and not w.isdigit()]
    return long_ or [w for w in words if not w.isdigit()]


def yt_candidate_ok(artist: str, title: str, cand_title: str) -> tuple:
    """(ok, reason): is this YouTube video title the song AND version we want?

    title_score() is a substring score with the artist folded in, so it rated
    'Oh Voyage - Gaflet (live)' 88% for 'Oh Voyage - Raks', and 100% for an
    original 'Vocal Mix' when a named remix was wanted. This adds the checks
    it lacks:
      * the song's own title words must be there (whole words, >= 80%);
      * a wanted remix/edit name ('Ernest Saint Laurent', 'Blunt') must be there;
      * the video must not name another remix, or a different kind of recording
        (live, dub, instrumental, ...).
    A plain upload for a 'Radio Edit' / 'Extended Mix' is fine: the duration
    score decides those."""
    artist, title, cand_title = _fold(artist), _fold(title), _fold(cand_title)
    cw = _word_set(cand_title)
    joined = re.sub(r'\W+', '', norm_title(cand_title))

    def has(w):   # whole word, or inside a run-together word ('Clubmix' vs 'Club Mix')
        return w in cw or (len(w) >= 5 and w in joined)

    kw, nw, hw = variant_sig(title)
    kc, nc, _hc = variant_sig(cand_title)

    head = _significant(hw)
    if head:
        need = max(1, -(-4 * len(head) // 5))                 # ceil(80%)
        if sum(1 for w in head if has(w)) < need:
            return False, "different song (title words missing)"

    names = _significant(nw - hw)
    if names:
        need = max(1, -(-len(names) // 2))                     # ceil(50%)
        if sum(1 for w in names if has(w)) < need:
            return False, f"wanted version '{' '.join(sorted(names))}' not named"

    # A kind word that is part of the song's own title ('Gyaldem Dub') is no other version.
    strong = (kc & _STRONG_KINDS) - kw - hw
    if strong:
        return False, f"other version ({', '.join(sorted(strong))})"

    extra = {w for w in nc - nw - hw - _word_set(artist) - _UPLOAD_NOISE
             if len(w) > 2 and not w.isdigit()}
    if extra and not (nc & nw):
        return False, f"other version ({' '.join(sorted(extra))})"
    return True, ""


def _covers(title: str, text: str, whole: bool = False) -> bool:
    """Are >= 80% of `title`'s own significant words (no version text, no track
    numbers) whole words of `text`, or (whole=False) inside a run-together word of it?"""
    text = _fold(text)
    words = _word_set(text)
    joined = re.sub(r'\W+', '', norm_title(text.replace('_', ' ')))
    title = re.sub(r'\b(?:mix|dj|radio|club)\s+cut\b', ' ', title or '', flags=re.I)   # 'Mix Cut' = a length
    head = _significant(variant_sig(_fold(title))[2])
    # version words outside brackets ('Guacamole Original Mix') are no title words;
    # versions are compared by same_version()
    # nor are DJ-pool key/BPM tags ('Bend Down (Dirty) 12A 64')
    head = [w for w in head if w not in _VARIANT_LAST_WORDS and not re.fullmatch(r'\d{1,2}[ab]', w)] or head
    if not head:
        return True
    hit = sum(1 for w in head if w in words or (not whole and len(w) >= 5 and w in joined))
    return hit >= max(1, -(-4 * len(head) // 5))


# ── Soulseek: version identity vs length labels ──────────────────────────────
# For DJ use the same recording in a LONGER form is preferred (Original / Extended
# Mix over Spotify's radio edit), so these words describe a length, not another
# recording. A remixer/editor name and the kinds below (dub, VIP, instrumental, ...)
# are the identity and must match what was asked for.
_LENGTH_KINDS = {'extended', 'radio', 'club', 'original', 'edit', 'remaster', 'clean', 'dirty'}
_LENGTH_NAMES = {'video', 'full', 'album', 'single', 'main', 'short', 'long', 'ext', 'inch',
                 'version', 'original', 'remastered', 'remaster', 'radio', 'extended', 'club', 'mix',
                 'edit', 'cut', 'explicit', 'clean', 'dirty', 'vrs'}
LENGTH_LABEL_WORDS = {'extended', 'ext', 'original', 'club', 'full'}   # "this is the long one"


def version_identity(title: str, other_head=frozenset()) -> tuple:
    """(kinds, names) that make a different RECORDING; length labels left out.
    other_head: title words of the other string (a raw file name's leaked title)."""
    k, n, h = variant_sig(_fold(title))
    kinds = frozenset(k - _LENGTH_KINDS - h - other_head)
    names = frozenset(w for w in n - h - other_head - _LENGTH_NAMES if not w.isdigit())
    return kinds, names


def soulseek_version_ok(artist: str, wanted: str, cand_stem: str) -> tuple:
    """(ok, reason): does this file hold the wanted RECORDING (any length)?
      'Title'              accepts 'Title (Original Mix)', '(Extended Mix)', '(Radio Edit)';
                           rejects 'Title (X Remix)', '(Dub)', '(VIP)'.
      'Title - X Remix'    accepts '(X Remix)', '(X Extended Remix)';
                           rejects '(Original Mix)', '(Y Remix)'.
    A plain file name ('Artist - Title.mp3') is fine unless a remix NAME is wanted."""
    wanted, cand = _fold(wanted), _fold(cand_stem)
    if version_word_unasked(artist, wanted, cand):
        return False, "other version"
    _kw, _nw, hw = variant_sig(wanted)
    _kc, _nc, hc = variant_sig(cand)
    kw, nw = version_identity(wanted, hc)
    kc, nc = version_identity(cand, hw)
    cw = _word_set(cand)
    joined = re.sub(r'\W+', '', norm_title(cand.replace('_', ' ')))

    def has(w):
        return w in cw or (len(w) >= 5 and w in joined)

    names_w = _significant(nw)
    if names_w and sum(1 for w in names_w if has(w)) < max(1, -(-len(names_w) // 2)):
        return False, "wanted version not named"
    artist_w = _word_set(_fold(artist))
    extra = {w for w in nc - nw - artist_w if len(w) > 2}
    if extra and not (nc & nw):
        return False, "other version"
    if kc - kw:                                      # a dub / VIP / live ... not asked for
        return False, "other version"
    if kw - kc and (kc or nc):                       # a dub asked, another named version offered
        return False, "other version"
    # An explicit 'Original Mix' is the un-remixed recording: never a wanted remix/dub.
    if (nw or kw) and 'original' in cw and 'original' not in hw and not (nc & nw):
        return False, "other version"
    return True, ""


# A version word ANYWHERE in a file name -- not only in (...) -- names another
# recording: '01._DJ_Zinc_and_Ms._Dynamite-Wile_Out_Vato_Gonzalez_Remix_.flac'.
_OTHER_VERSION_WORDS = {'remix', 'rmx', 'rework', 'remake', 'revision', 'bootleg', 'flip', 'refix',
                        'vip', 'dub', 'live', 'instrumental', 'acapella', 'cappella', 'mashup', 'cover',
                        'karaoke', 'reprise'}
# Words a clean file name may carry besides the artist and the title.
_NAME_NOISE_WORDS = _LENGTH_NAMES | {'feat', 'featuring', 'ft', 'vs', 'and', 'the', 'with', 'www', 'com',
                                     'net', 'org', 'pn', 'hq', 'bpm', 'kbps', 'prod', 'presents', 'pres'}


def version_word_unasked(artist: str, title: str, stem: str) -> str:
    """A remix/dub/VIP/... word in the file name that the wanted track doesn't have."""
    extra = (_word_set(_fold(stem)) & _OTHER_VERSION_WORDS) - _word_set(_fold(f"{artist} {title}"))
    return " ".join(sorted(extra))


def name_explained(artist: str, title: str, stem: str) -> bool:
    """Does the file name say nothing beyond the artist(s), the title and length labels
    (track numbers, years, catalogue codes and hashes aside)? Required before a LONGER
    file is taken as the long form: 'Alex Kenji - No Party (Original Mix)' for 'Alex
    Party', '(Christian Loffler Revision)', '(Mike & Matty Show)' all say more."""
    allowed = _word_set(_fold(f"{artist} {title}")) | _NAME_NOISE_WORDS
    stem = _SITE_TAG.sub(" ", _fold(stem))
    extra = {w for w in _word_set(stem) - allowed
             if len(w) > 2 and not any(ch.isdigit() for ch in w)}
    return not extra


# '[www.dj-promo.org]', '- www.djsoundtop.com', '[www.slider.kz]'
_SITE_TAG = re.compile(r'\[[^\]]*(?:www\.|\.com|\.org|\.net|\.kz)[^\]]*\]|\bwww\.\S+|\S+\.(?:com|org|net|kz)\b', re.I)


def parse_stem(stem: str) -> tuple:
    """(artist, title) of a raw file name as the source import reads it: no leading
    track number, split at the first ' - ', else ('Unknown', stem)."""
    parts = re.sub(r"^\d+[\s\-_.]+", "", stem or "").split(" - ", 1)
    return (parts[0].strip(), parts[1].strip()) if len(parts) == 2 else ("Unknown", stem or "")


def title_in_name(title: str, stem: str) -> bool:
    """The library title's words, as WHOLE words, in a file name holding the same audio.
    False = the library file is probably another song ('Storm' vs '1498618_Sandstorm',
    'Raf' vs 'CucaRafa - Reservado'); subtitles and version text in the file name
    ('De Indische Waterlelies _Afrikaan Beat_', 'House FM') don't matter."""
    return _covers(title, stem, whole=True)


def _is_unknown(artist: str) -> bool:
    return (artist or "").strip().lower() in ("", "unknown", "various artists", "va")


def same_song_words(q_artist: str, q_title: str, lib_artist: str, lib_title: str) -> bool:
    """Two-way word check: is the query (a raw file parsed into artist/title, or a
    Spotify track) the same SONG as this library entry? title_score() is a substring
    score, so 'Rider On The Storm' matched a library 'Storm - Storm', and '02 - Like
    Thiz' matched '02 Like Me, Watch Me' through the track number. Here the library
    title's words must be in the query AND the query title's words in the library
    name. With no parsed artist ('Unknown') the library artist must be in the query
    too, unless the title alone is distinctive (3+ significant words)."""
    q_text = f"{q_artist} {q_title}"
    lib_text = f"{lib_artist} {lib_title}"
    if not _covers(lib_title, q_text) or not _covers(q_title, lib_text):
        return False
    if _is_unknown(q_artist) and not _is_unknown(lib_artist) \
            and len(_significant(variant_sig(_fold(lib_title))[2])) < 3:
        prim = re.split(r',| & | x | feat\.? | ft\.? ', lib_artist, flags=re.I)[0]
        aw = _significant(re.findall(r'\w+', norm_title(_fold(prim))))
        qw = _word_set(_fold(q_text))
        if aw and not any(w in qw for w in aw):
            return False
    return True


_NAME_NOISE = re.compile(r'\[[^\]]*(www\.|\.com|\.kz|\.net)[^\]]*\]|\((original mix|original)\)'
                         r'|\boriginal mix\b|\b(feat|ft|featuring)\b\.?', re.I)


def name_key(stem: str) -> tuple:
    """Spelling-independent key of a file name, for 'same file under another name':
    'raxon-flow motion', '01-raxon-flow_motion-5dbdb103' and 'Raxon - Flow Motion'
    all give ('flow', 'motion', 'raxon'). Accents, track numbers, scene hashes,
    '(Original Mix)', 'feat.' and separators (- _ & x ,) don't count; version words
    ('Extended Mix', 'Dub') do, so two versions keep different keys."""
    s = _fold(stem or "").lower().replace('_', ' ')
    s = re.sub(r'[-\s]([0-9a-f]{8})$', '', s)               # scene hash '-79646b65'
    s = re.sub(r'^\s*[\[(]?\d{1,4}[\])]?\s*[-.]?\s*', '', s)  # leading track number
    s = _NAME_NOISE.sub(' ', s)
    s = re.sub(r'\s+&\s+|\s+x\s+|\s+and\s+', ' ', s)
    words = re.findall(r'[a-z0-9]+', s)
    return tuple(sorted(w for w in words if not (w.isdigit() and len(w) <= 2)))


def ids_conflict(id_a, id_b) -> bool:
    """Two known, different Spotify IDs = two different tracks, full stop."""
    return bool(id_a and id_b and id_a != id_b)


def guess_sp_track(stem: str, pool) -> tuple:
    """Which Spotify track (if any) is this raw source file? Returns (track, score).
    Deliberately strict: a wrong guess either drops the file as 'already_have' or
    files it under the wrong identity. title_score uses partial_ratio, a
    *substring* score, so a 2-letter title like 'ID' scores 100 inside
    kid/ride/president/pascalidis -- hence the word-boundary, artist and
    version gates below."""
    fname = norm_title(stem.replace('_', ' '))
    best, best_score = None, 0.0
    for track in pool:
        score = title_score(track["artist"], track["title"], stem)
        if score < 75 or score <= best_score:
            continue
        base = norm_title(track["title"].split(" - ")[0])
        if len(base) < 5 and not re.search(r'(?<!\w)' + re.escape(base) + r'(?!\w)', fname):
            continue
        primary = norm_title(track["artist"].split(",")[0])
        if fuzz.partial_ratio(primary, fname) < 80 and score < 95:
            continue
        if not same_version(track["title"], stem):
            continue
        # The track's own title words must be in the file name ('William Kiss - Das
        # Right' was guessed for a 'Spiller, … William Kiss - Groovejet' file).
        if not _covers(track["title"], stem):
            continue
        # ...and both ways: 'Rider On The Storm' holds 'Storm', but isn't 'Storm - Storm'
        qa, qt = parse_stem(stem.replace('_', ' '))
        if not same_song_words(qa, qt, track["artist"], track["title"]):
            continue
        best, best_score = track, score
    return best, best_score


def folder_words(s: str) -> list:
    """Lower-case words (>2 chars) of a title/filename, for whole-word matching."""
    return [w for w in re.findall(r"\w+", s.lower().replace('_', ' ')) if len(w) > 2]


def folder_match_ok(artist: str, title: str, file_stem: str, check_version: bool = True) -> bool:
    """Whole-word filename match used for the manual/source folders. Substring
    matching on 60% of the words ('sex' in 'sexyback', 'phat' in 'phatt') used to
    pick a different song, which was then binned as a duplicate of itself.

    check_version=False is for callers that already know the two files hold the
    same audio (identical fingerprint) and only need to know whether the NAME fits."""
    t_words = folder_words(title)
    if not t_words:
        return False
    a_words = folder_words(artist.split(",")[0])          # primary artist
    need = max(1, (4 * len(t_words) + 4) // 5)            # ceil(80% of the title words)
    fwords = set(re.findall(r"\w+", file_stem.lower().replace('_', ' ')))
    if sum(1 for w in t_words if w in fwords) < need:
        return False
    a_hit = any(w in fwords for w in a_words)
    if not a_hit and len(t_words) < 3:
        return False                                      # short title, no artist: too ambiguous
    return same_version(title, file_stem) if check_version else True
