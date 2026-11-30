#!/usr/bin/env python3
"""sp_popularity.py -- refresh Spotify's popularity score for library tracks.

Popularity is Spotify's 0-100 score of how much a track is played *recently*, relative
to all other tracks. Spotify doesn't publish play counts through its API, so this is the
closest official signal. Stored in the ledger as sp_popularity (+ sp_popularity_at) and
shown in the Tracks table as "Spotify popularity".

pipeline_00 already updates it for every track in the playlists it downloads; this
stage updates all tracks that have a Spotify ID (Settings → "Refresh Spotify popularity").

    python sp_popularity.py            # every track with a Spotify ID
    python sp_popularity.py --missing  # only tracks that don't have a score yet

Uses the Spotify login cached by Settings → Spotify Auth; never opens a browser.
"""
import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import load                                          # noqa: E402
from dj_paths import atomic_write_json                           # noqa: E402

ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
ap.add_argument("--missing", action="store_true", help="only tracks without a popularity score yet")
ap.add_argument("--all", action="store_true", help="every track with a Spotify ID (the default)")
ap.add_argument("--no-interactive", action="store_true", help=argparse.SUPPRESS)   # passed by the web UI
args = ap.parse_args()

import json                                                      # noqa: E402
import spotipy as sp                                             # noqa: E402
from spotipy.oauth2 import SpotifyOAuth                          # noqa: E402
from spotipy.cache_handler import CacheFileHandler               # noqa: E402

cfg = load()
secrets = cfg.secrets.get("spotify", {})
LEDGER = cfg.paths.ledger
SAVE_EVERY = 200
BATCH = 50


def fail(msg):
    print(f"\n!! {msg}", flush=True)
    sys.exit(1)


auth = SpotifyOAuth(client_id=secrets.get("client_id"), client_secret=secrets.get("client_secret"),
                    scope=cfg.spotify.scopes, redirect_uri=cfg.spotify.redirect_uri,
                    cache_handler=CacheFileHandler(cache_path=str(cfg.spotify.token_cache)),
                    open_browser=False)
try:
    token = auth.get_cached_token()
except Exception:
    token = None
if not token:
    fail("STACKS isn't logged in to Spotify (or the login expired). Open Settings → Spotify Auth, "
         "click Connect / Re-authenticate, then run this again.")
client = sp.Spotify(auth_manager=auth, retries=5, status_retries=5, backoff_factor=0.5)

ledger = json.loads(Path(LEDGER).read_text(encoding="utf-8"))
targets = {}                                      # spotify id -> [ledger keys]
for k, v in ledger.items():
    sid = v.get("_spotify_id") or v.get("spotify_track_id")
    if not sid or (args.missing and v.get("sp_popularity") is not None):
        continue
    targets.setdefault(sid, []).append(k)
ids = list(targets)
print(f"Spotify popularity: {len(ids)} tracks to look up"
      f"{' (only those without a score)' if args.missing else ''}", flush=True)
if not ids:
    sys.exit(0)


def fetch_batch(chunk):
    """{id: popularity or None}. Batch endpoint first; Spotify removed it for some apps
    in 2026, so fall back to one request per track."""
    try:
        return {t["id"]: t.get("popularity") for t in client.tracks(chunk)["tracks"] if t}
    except sp.SpotifyException as e:
        if e.http_status not in (403, 404):
            raise
    out = {}
    for sid in chunk:
        try:
            t = client.track(sid)
            out[sid] = t.get("popularity") if t else None
        except sp.SpotifyException as e:
            if e.http_status == 404:
                continue                          # track removed from Spotify
            raise
    return out


updated = unchanged = missing = 0
since_save = 0
now = datetime.now().isoformat(timespec="seconds")
start = time.time()
try:
    for i in range(0, len(ids), BATCH):
        chunk = ids[i:i + BATCH]
        got = fetch_batch(chunk)
        if i == 0 and got and all(p is None for p in got.values()):
            fail("Spotify didn't send popularity scores for these tracks. Spotify has been removing this "
                 "field for some apps since February 2026; existing scores were left as they were.")
        for sid in chunk:
            pop = got.get(sid)
            if pop is None:
                missing += 1
                continue
            for k in targets[sid]:
                e = ledger[k]
                if e.get("sp_popularity") == pop:
                    unchanged += 1
                else:
                    updated += 1
                    since_save += 1
                e["sp_popularity"], e["sp_popularity_at"] = pop, now
        done = min(i + BATCH, len(ids))
        print(f"  {done}/{len(ids)}  updated {updated}  unchanged {unchanged}  not found {missing}", flush=True)
        if since_save >= SAVE_EVERY:
            atomic_write_json(LEDGER, ledger)
            since_save = 0
except sp.SpotifyException as e:
    atomic_write_json(LEDGER, ledger)
    if e.http_status == 401:
        fail("Spotify rejected the login. Open Settings → Spotify Auth and re-authenticate, then run this again.")
    fail(f"Spotify answered with an error ({e.http_status}): {str(e.msg)[:200]}. Scores fetched so far were saved.")
except KeyboardInterrupt:
    atomic_write_json(LEDGER, ledger)
    fail("Stopped. Scores fetched so far were saved.")

atomic_write_json(LEDGER, ledger)
print(f"\nDone in {time.time() - start:.0f}s: {updated} updated, {unchanged} unchanged, "
      f"{missing} not found on Spotify.", flush=True)
