#!/usr/bin/env python3
"""Fetch all Spotify playlists and print as JSON. Used by the web UI playlist picker.

Exits 0 with JSON array on success.
Exits 1 with JSON {"error": ..., "message": ...} on stderr if auth is missing.
Never opens a browser — only works with a pre-cached Spotify token.
"""
import json, sys
sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))

from config import load
from tag_links import is_legacy_sp_list
import spotipy as sp
from spotipy.oauth2 import SpotifyOAuth
from spotipy.cache_handler import CacheFileHandler

cfg     = load()
secrets = cfg.secrets.get("spotify", {})

auth_manager = SpotifyOAuth(
    client_id     = secrets["client_id"],
    client_secret = secrets["client_secret"],
    scope         = cfg.spotify.scopes,
    redirect_uri  = cfg.spotify.redirect_uri,
    cache_handler = CacheFileHandler(cache_path=str(cfg.spotify.token_cache)),
    open_browser  = False,
)

# Only use the cached token — never open a browser or prompt
token_info = auth_manager.get_cached_token()
if not token_info:
    print(json.dumps({
        "error": "no_token",
        "message": "No Spotify auth token cached. Run pipeline_00_download.py from a terminal once to complete the OAuth flow.",
    }), file=sys.stderr)
    sys.exit(1)

# Refresh silently if expired (uses refresh_token, no browser needed)
if auth_manager.is_token_expired(token_info):
    try:
        token_info = auth_manager.refresh_access_token(token_info["refresh_token"])
    except Exception as e:
        print(json.dumps({"error": "refresh_failed", "message": str(e)}), file=sys.stderr)
        sys.exit(1)

client = sp.Spotify(auth=token_info["access_token"])

try:
    me = (client.current_user() or {}).get("id")
except Exception:
    me = None

# Current tag lists are flagged (the picker hides them: Download reads them anyway);
# legacy "... [RB]" lists that are no tag list any more are left out entirely.
tag_names = set(cfg.tag_playlists())
suffix    = cfg.rekordbox.get("playlist_suffix", " [RB]")

# Spotify lists them in the user's library order (usually newest made/followed first).
# pos keeps that order for the picker's "Spotify order" sort; Spotify has no created-at.
out, offset, pos = {}, 0, 0
while True:
    page = client.current_user_playlists(limit=50, offset=offset)
    for p in (page.get("items") or []):
        if not p or p["name"] in out or is_legacy_sp_list(p["name"], tag_names, suffix):
            continue
        counts = p.get("tracks") or p.get("items") or {}      # renamed "items" in Spotify's 2026 API
        out[p["name"]] = {
            "name":   p["name"],
            "id":     p["id"],
            "pos":    pos,
            "tracks": counts.get("total") if isinstance(counts, dict) else None,
            "mine":   bool(me) and (p.get("owner") or {}).get("id") == me,
            "tag_list": p["name"] in tag_names,
        }
        pos += 1
    if not page.get("next"):
        break
    offset += 50

print(json.dumps(list(out.values())))
