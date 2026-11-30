"""cluster_naming.py -- human-readable names for clusters, e.g. "Deep House · Disco · 122 BPM".

Used by app.py for every clustering method on the Library Map (HDBSCAN fine/coarse,
K-Means, Hierarchical). Pure Python, no numpy, so it is cheap to test.

How a name is built
-------------------
Genres: picked by how *distinctive* they are for the cluster, not how common. Counting
alone would call half the clusters "House" in a house-heavy library. Each track's genre
list (ordered most-likely first) gives its top genres a weight (1, 1/2, 1/3, normalised
to sum to 1), and for every genre

    share_c   = average weight of the genre over the cluster's tracks
    share_lib = the same over the whole library
    score     = share_c * log(share_c / share_lib)

so a genre scores high when it is both a big part of the cluster and over-represented
in it compared to the library. The best genre is always shown. A second one is added
when it scores at least SECOND_GENRE_RATIO of the best. They are shown largest share
first: the main genre, then its flavour.

BPM: the median when the middle half of the cluster sits within TIGHT_IQR BPM of each
other ("122 BPM"), otherwise the interquartile range ("118-128 BPM").

Duplicates: clusters with the same genres and a median BPM less than CLASH_BPM apart
would read as the same thing. Each of them then gets one extra term chosen *against its
rivals*, not the library: the genre it has clearly more of than the clusters it clashes
with, or failing that such a vibe tag (Driving, Melancholic ...). This repeats up to
three times. Any names that are still identical are numbered as a last resort
(II, III ...), biggest cluster first.
"""
from collections import Counter, defaultdict
from math import log
from statistics import median
from typing import Dict, List, Optional, Sequence

SEP = " · "                 # " · "
TOP_RANKS = 3                     # genres per track that count
MIN_SHARE = 0.10                  # a genre must carry at least this share of the cluster
SECOND_GENRE_RATIO = 0.4
TIGHT_IQR = 6.0
CLASH_BPM = 4.0                   # same genres closer than this in median BPM = a name clash
CONTRAST_GENRE = 0.04             # min share lead over rivals for a disambiguating genre
CONTRAST_VIBE = 0.10              # ... and for a disambiguating vibe tag
ROMAN = ["II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X"]


def _genre_weights(genres: Sequence[str]) -> Dict[str, float]:
    """{genre: weight} for one track: top TOP_RANKS genres, weights 1, 1/2, 1/3 ... summing to 1."""
    seen, out = set(), []
    for g in genres or ():
        g = (g or "").strip()
        if g and g.lower() not in seen:
            seen.add(g.lower())
            out.append(g)
        if len(out) == TOP_RANKS:
            break
    if not out:
        return {}
    raw = [1.0 / (i + 1) for i in range(len(out))]
    total = sum(raw)
    return {g: w / total for g, w in zip(out, raw)}


def _ranked(cluster_share: Dict[str, float], lib_share: Dict[str, float]) -> List[tuple]:
    """[(score, share_c, genre)] best first, for genres with share_c >= MIN_SHARE."""
    ranked = []
    for g, sc in cluster_share.items():
        if sc < MIN_SHARE:
            continue
        sl = lib_share.get(g) or sc
        ranked.append((sc * log(sc / sl), sc, g))
    ranked.sort(key=lambda r: (-r[0], -r[1], r[2]))
    # Nothing over-represented (e.g. one-genre library): fall back to plain share.
    if ranked and ranked[0][0] <= 0:
        ranked.sort(key=lambda r: (-r[1], r[2]))
    return ranked


def _quartiles(values: List[float]):
    v = sorted(values)
    n = len(v)

    def q(p):
        i = (n - 1) * p
        lo = int(i)
        hi = min(lo + 1, n - 1)
        return v[lo] + (v[hi] - v[lo]) * (i - lo)
    return q(0.25), q(0.5), q(0.75)


def bpm_label(bpms: Sequence[Optional[float]]) -> str:
    vals = [float(b) for b in bpms if b is not None and b == b and float(b) > 0]
    if not vals:
        return ""
    q1, med, q3 = _quartiles(vals)
    if q3 - q1 <= TIGHT_IQR:
        return f"{round(med)} BPM"
    lo, hi = round(q1), round(q3)
    return f"{lo}–{hi} BPM" if lo != hi else f"{lo} BPM"


def name_clusters(assignments: Sequence[int],
                  genres: Sequence[Sequence[str]],
                  bpms: Sequence[Optional[float]],
                  vibes: Optional[Sequence[Sequence[str]]] = None,
                  fallback_prefix: str = "Cluster",
                  noise_id: int = -1) -> Dict[int, dict]:
    """Name every cluster in one clustering.

    All sequences are per track, in the same order. genres[i] is the track's genre list
    (most likely first), vibes[i] its mood/danceability tags (optional).
    Returns {cluster_id: {"name", "genres", "bpm_median", "size"}}; the noise id is skipped.
    """
    n = len(assignments)
    vibes = vibes if vibes is not None else [[] for _ in range(n)]

    # Library-wide genre and vibe shares (over every track, noise included).
    lib_g = defaultdict(float)
    track_w = []
    for gl in genres:
        w = _genre_weights(gl)
        track_w.append(w)
        for g, x in w.items():
            lib_g[g] += x
    lib_g = {g: x / max(n, 1) for g, x in lib_g.items()}
    lib_v = Counter(v for vl in vibes for v in set(vl or ()))
    lib_v = {v: c / max(n, 1) for v, c in lib_v.items()}

    members = defaultdict(list)
    for i, cid in enumerate(assignments):
        if cid != noise_id:
            members[int(cid)].append(i)

    info = {}
    for cid, idx in members.items():
        size = len(idx)
        cg = defaultdict(float)
        for i in idx:
            for g, x in track_w[i].items():
                cg[g] += x
        cg = {g: x / size for g, x in cg.items()}
        ranked = _ranked(cg, lib_g)

        chosen = [r for r in ranked[:1]]
        if len(ranked) > 1 and ranked[0][0] > 0 and ranked[1][0] >= SECOND_GENRE_RATIO * ranked[0][0]:
            chosen.append(ranked[1])

        cv = Counter(v for i in idx for v in set(vibes[i] or ()))
        bl = [bpms[i] for i in idx]
        vals = [float(b) for b in bl if b is not None and b == b and float(b) > 0]
        info[cid] = {
            "size": size,
            "genres": [g for _, _, g in sorted(chosen, key=lambda r: (-r[1], r[2]))],
            "extra": [],                                   # added while disambiguating
            "gshare": cg,
            "vshare": {v: c / size for v, c in cv.items()},
            "bpm": bpm_label(bl),
            "bpm_median": round(median(vals), 1) if vals else None,
        }

    def build(cid, with_bpm=True):
        d = info[cid]
        parts = d["genres"] + d["extra"]
        if not d["genres"]:
            parts = [f"{fallback_prefix} {cid + 1}"] + parts
        if with_bpm and d["bpm"]:
            parts.append(d["bpm"])
        return SEP.join(parts)

    def clashing(a, b):
        """Same words and BPM within CLASH_BPM of each other: reads as the same cluster
        even when the BPM text differs by a hair ("128 BPM" vs "127 BPM")."""
        ma, mb = info[a]["bpm_median"], info[b]["bpm_median"]
        return ma is None or mb is None or abs(ma - mb) < CLASH_BPM

    def contrast_term(cid, rivals):
        """The genre (else vibe) this cluster has clearly more of than any rival -- what
        tells it apart from the clusters it would otherwise share a name with."""
        d = info[cid]
        used = set(d["genres"] + d["extra"])
        for key, floor in (("gshare", CONTRAST_GENRE), ("vshare", CONTRAST_VIBE)):
            best, best_c = None, floor
            for term, share in d[key].items():
                if term in used:
                    continue
                c = share - max(info[r][key].get(term, 0.0) for r in rivals)
                if c > best_c or (c == best_c and best is not None and term < best):
                    best, best_c = term, c
            if best:
                return best
        return None

    for _ in range(3):
        groups = defaultdict(list)
        for cid in info:
            groups[build(cid, with_bpm=False)].append(cid)
        rivals = defaultdict(set)
        for ids in groups.values():
            for i, a in enumerate(ids):
                for b in ids[i + 1:]:
                    if clashing(a, b):
                        rivals[a].add(b)
                        rivals[b].add(a)
        if not rivals:
            break
        added = {cid: contrast_term(cid, rs) for cid, rs in rivals.items()}
        if not any(added.values()):
            break
        for cid, term in added.items():
            if term:
                info[cid]["extra"].append(term)
    names = {cid: build(cid) for cid in info}

    # Last resort: number the remaining duplicates, biggest cluster keeps the plain name.
    groups = defaultdict(list)
    for cid, nm in names.items():
        groups[nm].append(cid)
    for nm, ids in groups.items():
        if len(ids) > 1:
            ids.sort(key=lambda c: (-info[c]["size"], c))
            for k, cid in enumerate(ids[1:]):
                names[cid] = f"{nm} {ROMAN[k] if k < len(ROMAN) else k + 2}"

    return {cid: {"name": names[cid], "genres": info[cid]["genres"],
                  "bpm_median": info[cid]["bpm_median"], "size": info[cid]["size"]}
            for cid in info}
