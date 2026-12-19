"""
services/plex_poller.py
-----------------------
Stateless background daemon thread that polls Plex / Jellyfin watch history.

For each watched TV episode found:
  Deletes its file directly from disk (if enabled), removes from Plex / refreshes Jellyfin,
  and applies the rolling-window logic via TVMaze + NZBgeek + built-in Usenet downloader.

For each watched Movie found:
  Deletes its media file directly from disk (if enabled) and updates Rolarr's catalog.
"""
from __future__ import annotations

import os
import time
import threading
import logging
import datetime
from typing import Any

import requests

from integrations.common import now_str as _now, get_plex_credentials, get_jellyfin_credentials, get_jellyfin_headers
from integrations import metadata
from services import db, media_manager

from config_store import get_config, save_config

logger = logging.getLogger(__name__)

# ── Shared state (read by the Flask UI) ──────────────────────────────────────

poller_state = {
    'enabled':           False,
    'plex_url':          'Not configured',
    'poll_interval':     3600,
    'status':            'starting',   # starting | ok | unreachable | not_configured | polling
    'last_check':        None,
    'next_check':        None,
    'episodes_session':  0,            # media processed total in current session
    'last_episode':      None,         # human-readable last processed item
    'last_error':        None,
}

_state_lock  = threading.Lock()
_wake_event  = threading.Event()
_poll_active = threading.Lock()

# Callback wired by app.py so the poller writes into the shared activity log
_log_callback = None


def set_log_callback(fn):
    global _log_callback
    _log_callback = fn


def _activity_log(status: str, message: str, payload=None):
    logger.info(f"[PlexPoller] {message}")
    if _log_callback:
        _log_callback(status, message, payload)


def _update_state(**kwargs):
    with _state_lock:
        poller_state.update(kwargs)


def get_state() -> dict:
    """Return a thread-safe snapshot of the poller state."""
    plex_url, plex_token = get_plex_credentials()
    jf_url, jf_key = get_jellyfin_credentials()
    poll_interval = int(get_config('PLEX_WATCH_INTERVAL', 3600))

    _update_state(
        enabled=bool((plex_url and plex_token) or (jf_url and jf_key)),
        plex_url=plex_url or 'Not configured',
        jellyfin_url=jf_url or 'Not configured',
        poll_interval=poll_interval,
        watchlist_sync=bool(plex_url and plex_token and get_config('PLEX_WATCHLIST_SYNC', True)),
        delete_watched=bool(get_config('DELETE_WATCHED_EPISODES', True)),
        episodes_session=max(poller_state.get('episodes_session') or 0, int(get_config('STATS_MEDIA_PROCESSED', 0) or 0)),
    )
    with _state_lock:
        return dict(poller_state)


def trigger_now() -> dict:
    """Trigger an immediate stateless re-check cycle."""
    plex_url, plex_token = get_plex_credentials()
    jf_url, jf_key = get_jellyfin_credentials()

    if not ((plex_url and plex_token) or (jf_url and jf_key)):
        return {'status': 'error', 'message': 'Neither Plex nor Jellyfin is configured'}
    
    logger.info("[PlexPoller] Stateless re-check triggered by user")
    _activity_log('info', "Stateless re-check triggered by user")
    _wake_event.set()
    return {'status': 'success', 'message': 'Re-check cycle triggered'}


def sync_watched_now() -> int:
    """Synchronously run a watched-media poll & cleanup pass if Plex or Jellyfin is configured."""
    plex_url, plex_token = get_plex_credentials()
    jf_url, jf_key = get_jellyfin_credentials()
    if not ((plex_url and plex_token) or (jf_url and jf_key)):
        return 0
    with _poll_active:
        try:
            return _execute_poll()
        except Exception as exc:
            logger.warning(f"[PlexPoller] Synchronous watched-media sync failed: {exc}")
            return 0


# ── Plex API helpers ──────────────────────────────────────────────────────────

PLEX_DISCOVER_BASE = 'https://discover.provider.plex.tv'


def _plex_get(path: str, params: dict = None) -> dict | None:
    plex_url, plex_token = get_plex_credentials()

    if not plex_url or not plex_token:
        return None
    try:
        r = requests.get(
            f"{plex_url}{path}",
            headers={'Accept': 'application/json'},
            params={'X-Plex-Token': plex_token, **(params or {})},
            timeout=10,
        )
        r.raise_for_status()
        return r.json()
    except Exception as exc:
        logger.warning(f"[PlexPoller] Plex request failed ({path}): {exc}")
        return None


def _get_library_sections() -> list:
    """Return list of library sections from Plex."""
    data = _plex_get('/library/sections')
    if data is None:
        return []
    return data.get('MediaContainer', {}).get('Directory') or []


def _fetch_all_watched_from_library() -> list | None:
    """
    Scan all Plex library sections and return every item with a watched tick mark
    (viewCount > 0), for both Movies and TV episodes.
    Returns None on Plex connectivity failure.
    """
    sections = _get_library_sections()
    if sections is None:
        return None

    watched_items = []
    plex_reachable = False

    for section in sections:
        stype = section.get('type', '')
        skey = section.get('key', '')

        if stype == 'movie':
            # Fetch all watched movies in this section
            data = _plex_get(f'/library/sections/{skey}/all', {
                'type': 1,
                'viewCount>>': 0,
                'X-Plex-Container-Start': 0,
                'X-Plex-Container-Size': 10000,
            })
            if data is not None:
                plex_reachable = True
                for item in (data.get('MediaContainer', {}).get('Metadata') or []):
                    if int(item.get('viewCount', 0)) > 0:
                        item['type'] = 'movie'
                        watched_items.append(item)

        elif stype == 'show':
            # Fetch all watched episodes in this section
            data = _plex_get(f'/library/sections/{skey}/all', {
                'type': 4,
                'viewCount>>': 0,
                'X-Plex-Container-Start': 0,
                'X-Plex-Container-Size': 10000,
            })
            if data is not None:
                plex_reachable = True
                for item in (data.get('MediaContainer', {}).get('Metadata') or []):
                    if int(item.get('viewCount', 0)) > 0:
                        item['type'] = 'episode'
                        watched_items.append(item)

    if not plex_reachable and not sections:
        return None

    return watched_items


def _enrich_metadata(item: dict) -> dict:
    """Fill in missing metadata fields from the full metadata endpoint if incomplete."""
    itype = str(item.get('type', '')).lower()
    if itype in ('4', 'episode'):
        if item.get('grandparentTitle') and item.get('parentIndex') is not None and item.get('index') is not None:
            return item
    elif itype in ('1', 'movie'):
        if item.get('title'):
            return item

    rating_key = item.get('ratingKey')
    if rating_key:
        meta_data = _plex_get(f"/library/metadata/{rating_key}")
        if meta_data:
            hit = (meta_data.get('MediaContainer', {}).get('Metadata') or [None])[0]
            if hit:
                item = {**item, **hit}
    return item


# ── Plex Watchlist Auto-Import & Auto-Removal ─────────────────────────────────

def _parse_plex_guids(item: dict) -> dict[str, Any]:
    """Extract imdb_id, tmdb_id, and tvdb_id from Plex Guid array or primary guid string."""
    ids: dict[str, Any] = {'imdb_id': None, 'tmdb_id': None, 'tvdb_id': None}
    raw_guids = []
    for g in (item.get('Guid') or []):
        if isinstance(g, dict) and g.get('id'):
            raw_guids.append(str(g['id']))
    if item.get('guid'):
        raw_guids.append(str(item['guid']))

    for gid in raw_guids:
        low = gid.lower()
        if 'imdb://' in low:
            val = gid.split('imdb://', 1)[1].split('?')[0].strip('/')
            if val.startswith('tt'):
                ids['imdb_id'] = val
        elif 'tmdb://' in low:
            val = gid.split('tmdb://', 1)[1].split('?')[0].strip('/')
            if val.isdigit():
                ids['tmdb_id'] = int(val)
        elif 'tvdb://' in low or 'thetvdb://' in low:
            sep = 'thetvdb://' if 'thetvdb://' in low else 'tvdb://'
            val = gid.split(sep, 1)[1].split('?')[0].strip('/')
            if val.isdigit():
                ids['tvdb_id'] = int(val)
    return ids


def _fetch_plex_watchlist() -> list[dict] | None:
    """Fetch all items currently on the user's Plex Watchlist from discover.provider.plex.tv."""
    _, plex_token = get_plex_credentials()
    if not plex_token:
        return None
    try:
        r = requests.get(
            f"{PLEX_DISCOVER_BASE}/library/sections/watchlist/all",
            headers={'Accept': 'application/json', 'X-Plex-Token': plex_token},
            params={
                'X-Plex-Token': plex_token,
                'includeGuids': 1,
                'X-Plex-Container-Start': 0,
                'X-Plex-Container-Size': 200,
            },
            timeout=10,
        )
        r.raise_for_status()
        data = r.json() or {}
        return data.get('MediaContainer', {}).get('Metadata') or []
    except Exception as exc:
        logger.warning(f"[PlexPoller] Plex Watchlist fetch failed: {exc}")
        return None


def _enrich_watchlist_item(item: dict) -> dict:
    """Fetch full Discover metadata for a watchlist item if inline external GUIDs are absent."""
    parsed = _parse_plex_guids(item)
    if parsed['imdb_id'] or parsed['tmdb_id'] or parsed['tvdb_id']:
        return item
    rating_key = item.get('ratingKey')
    _, plex_token = get_plex_credentials()
    if not rating_key or not plex_token:
        return item
    try:
        r = requests.get(
            f"{PLEX_DISCOVER_BASE}/library/metadata/{rating_key}",
            headers={'Accept': 'application/json', 'X-Plex-Token': plex_token},
            params={'X-Plex-Token': plex_token, 'includeGuids': 1},
            timeout=10,
        )
        if r.ok:
            hit = ((r.json() or {}).get('MediaContainer', {}).get('Metadata') or [None])[0]
            if hit:
                item = {**item, **hit}
    except Exception as exc:
        logger.debug(f"[PlexPoller] Watchlist metadata enrich failed (ratingKey={rating_key}): {exc}")
    return item


def _remove_from_plex_watchlist(rating_key: str | None) -> bool:
    """Remove an imported item from the user's Plex Watchlist via discover.provider.plex.tv."""
    _, plex_token = get_plex_credentials()
    if not rating_key or not plex_token:
        return False
    try:
        r = requests.put(
            f"{PLEX_DISCOVER_BASE}/actions/removeFromWatchlist",
            headers={'Accept': 'application/json', 'X-Plex-Token': plex_token},
            params={'ratingKey': rating_key, 'X-Plex-Token': plex_token},
            timeout=10,
        )
        if r.status_code in (200, 204):
            logger.info(f"[PlexPoller] Removed ratingKey={rating_key} from Plex Watchlist")
            return True
        logger.warning(f"[PlexPoller] Plex Watchlist removal returned HTTP {r.status_code} for ratingKey={rating_key}")
        return False
    except Exception as exc:
        logger.warning(f"[PlexPoller] Failed removing ratingKey={rating_key} from Plex Watchlist: {exc}")
        return False


def sync_plex_watchlist() -> int:
    """
    Poll the user's Plex Watchlist, automatically add any new Movies or TV Shows to Rolarr,
    and immediately remove them from the Plex Watchlist.
    """
    if not bool(get_config('PLEX_WATCHLIST_SYNC', True)):
        return 0
    _, plex_token = get_plex_credentials()
    if not plex_token:
        return 0

    wl_items = _fetch_plex_watchlist()
    if not wl_items:
        return 0

    tracked_movies = db.list_movies()
    movies_by_tmdb = {int(m['tmdb_id']): m for m in tracked_movies if m.get('tmdb_id') and int(m['tmdb_id']) > 0}
    movies_by_imdb = {str(m['imdb_id']).strip(): m for m in tracked_movies if m.get('imdb_id')}
    movies_by_clean = {media_manager.clean_title(m['title']): m for m in tracked_movies if m.get('title')}

    tracked_shows = db.list_shows()
    shows_by_tvmaze = {int(s['tvmaze_id']): s for s in tracked_shows if s.get('tvmaze_id') and int(s['tvmaze_id']) > 0}
    shows_by_clean = {media_manager.clean_title(s['title']): s for s in tracked_shows if s.get('title')}

    imported_count = 0
    for raw_item in wl_items:
        try:
            item = _enrich_watchlist_item(raw_item)
            rating_key = item.get('ratingKey')
            itype = str(item.get('type') or '').lower()
            title = (item.get('title') or '').strip()
            year = item.get('year')
            thumb = item.get('thumb') or ''
            guids = _parse_plex_guids(item)

            if not title:
                continue

            if itype == 'movie':
                already = (
                    (guids['tmdb_id'] and guids['tmdb_id'] in movies_by_tmdb)
                    or (guids['imdb_id'] and guids['imdb_id'] in movies_by_imdb)
                    or (media_manager.clean_title(title) in movies_by_clean)
                )
                if already:
                    _remove_from_plex_watchlist(rating_key)
                    continue

                res = media_manager.add_movie(
                    tmdb_id=guids['tmdb_id'],
                    title=title,
                    year=year,
                    imdb_id=guids['imdb_id'],
                    poster_url=thumb,
                )
                if res.get('status') in ('success', 'warning'):
                    removed = _remove_from_plex_watchlist(rating_key)
                    rm_note = ' & removed from Plex Watchlist' if removed else ''
                    _activity_log(res['status'], f"[Watchlist] {res.get('message', f'Added {title}')}{rm_note}")
                    imported_count += 1
                    mov = res.get('movie') or {}
                    if mov.get('tmdb_id') and int(mov['tmdb_id']) > 0:
                        movies_by_tmdb[int(mov['tmdb_id'])] = mov
                    if mov.get('imdb_id'):
                        movies_by_imdb[str(mov['imdb_id']).strip()] = mov
                    movies_by_clean[media_manager.clean_title(title)] = mov

            elif itype == 'show':
                info = metadata.find_show_by_external_id(
                    imdb_id=guids['imdb_id'],
                    tvdb_id=guids['tvdb_id'],
                    title=title,
                    year=year,
                )
                if not info or not info.get('tvmaze_id'):
                    _activity_log('warning', f"[Watchlist] Could not resolve TV show '{title}' on TVMaze — skipped")
                    continue

                tvmaze_id = int(info['tvmaze_id'])
                already = (
                    tvmaze_id in shows_by_tvmaze
                    or media_manager.clean_title(info['title']) in shows_by_clean
                    or media_manager.clean_title(title) in shows_by_clean
                )
                if already:
                    _remove_from_plex_watchlist(rating_key)
                    continue

                res = media_manager.add_show(tvmaze_id, auto_queue=True, start_season=1, start_episode=1)
                if res.get('status') in ('success', 'warning'):
                    removed = _remove_from_plex_watchlist(rating_key)
                    rm_note = ' & removed from Plex Watchlist' if removed else ''
                    _activity_log(res['status'], f"[Watchlist] {res.get('message', f'Added {title}')}{rm_note}")
                    imported_count += 1
                    shows_by_tvmaze[tvmaze_id] = res.get('show') or info
                    shows_by_clean[media_manager.clean_title(info['title'])] = res.get('show') or info
        except Exception as exc:
            logger.warning(f"[PlexPoller] Failed processing Watchlist item '{raw_item.get('title')}': {exc}")

    return imported_count


# ── Jellyfin API helpers ──────────────────────────────────────────────────────

def _jellyfin_get(path: str, params: dict = None):
    jf_url, jf_key = get_jellyfin_credentials()
    if not jf_url or not jf_key:
        return None
    try:
        r = requests.get(
            f"{jf_url}{path}",
            headers=get_jellyfin_headers(jf_key),
            params=params or {},
            timeout=10,
        )
        r.raise_for_status()
        return r.json()
    except Exception as exc:
        logger.warning(f"[PlexPoller] Jellyfin request failed ({path}): {exc}")
        return None


def _fetch_all_watched_from_jellyfin() -> list | None:
    """
    Scan all Jellyfin users for watched Movies and TV Episodes (IsPlayed=true).
    Returns normalized item dicts compatible with _process_episode / _process_movie,
    or None if Jellyfin is unreachable.
    """
    users = _jellyfin_get('/Users')
    if users is None:
        return None

    seen_ids = set()
    watched_items = []
    for user in users:
        uid = user.get('Id')
        if not uid:
            continue
        data = _jellyfin_get(f'/Users/{uid}/Items', {
            'Recursive': 'true',
            'IncludeItemTypes': 'Movie,Episode',
            'IsPlayed': 'true',
            'Fields': 'Path,ProductionYear',
        })
        if data is None:
            continue
        for item in (data.get('Items') or []):
            item_id = item.get('Id')
            if not item_id or item_id in seen_ids:
                continue
            seen_ids.add(item_id)
            jtype = item.get('Type', '')
            if jtype == 'Movie':
                watched_items.append({
                    '_source': 'jellyfin',
                    'type': 'movie',
                    'jellyfinId': item_id,
                    'title': item.get('Name') or '',
                    'year': item.get('ProductionYear'),
                    'filePath': item.get('Path') or '',
                })
            elif jtype == 'Episode':
                watched_items.append({
                    '_source': 'jellyfin',
                    'type': 'episode',
                    'jellyfinId': item_id,
                    'grandparentTitle': item.get('SeriesName') or '',
                    'parentIndex': item.get('ParentIndexNumber'),
                    'index': item.get('IndexNumber'),
                    'title': item.get('Name') or '',
                    'filePath': item.get('Path') or '',
                })
    return watched_items


def _jellyfin_refresh_library() -> bool:
    """Trigger a Jellyfin library refresh so deleted files are removed from the UI."""
    jf_url, jf_key = get_jellyfin_credentials()
    if not jf_url or not jf_key:
        return False
    try:
        r = requests.post(
            f"{jf_url}/Library/Refresh",
            headers=get_jellyfin_headers(jf_key),
            timeout=10,
        )
        if r.status_code in (200, 204):
            logger.info("[PlexPoller] Triggered Jellyfin library refresh")
            return True
        logger.warning(f"[PlexPoller] Jellyfin library refresh returned HTTP {r.status_code}")
        return False
    except Exception as exc:
        logger.warning(f"[PlexPoller] Failed to trigger Jellyfin library refresh: {exc}")
        return False


def _has_active_plex_sessions() -> bool:
    """
    Return True if Plex currently has any active playback session.
    Deleting a watched episode/movie from Plex while a client is streaming
    triggers an ItemsDeleted library broadcast that can abort active playback
    (especially on Plex for Android when the deleted item is in the play queue).
    """
    plex_url, plex_token = get_plex_credentials()
    if not plex_url or not plex_token:
        return False
    try:
        r = requests.get(
            f"{plex_url}/status/sessions",
            params={'X-Plex-Token': plex_token},
            headers={'Accept': 'application/json'},
            timeout=5,
        )
        r.raise_for_status()
        mc = r.json().get('MediaContainer', {})
        size = int(mc.get('size', 0) or 0)
        metadata_list = mc.get('Metadata') or []
        return size > 0 or len(metadata_list) > 0
    except Exception as exc:
        logger.warning(f"[PlexPoller] Failed checking active Plex sessions: {exc}")
        return False


def _plex_delete_item(rating_key):
    """
    Immediately remove an item from the Plex library by its ratingKey.
    Uses DELETE /library/metadata/{ratingKey} which is synchronous and reliable.
    """
    if not rating_key:
        return False
    try:
        plex_url, plex_token = get_plex_credentials()
        if not plex_url or not plex_token:
            return False
        r = requests.delete(
            f"{plex_url}/library/metadata/{rating_key}",
            params={'X-Plex-Token': plex_token},
            headers={'Accept': 'application/json'},
            timeout=10,
        )
        if r.status_code in (200, 204):
            logger.info(f"[PlexPoller] Plex item ratingKey={rating_key} deleted from library")
            return True
        else:
            logger.warning(f"[PlexPoller] Plex delete returned HTTP {r.status_code} for ratingKey={rating_key}")
            return False
    except Exception as exc:
        logger.warning(f"[PlexPoller] Failed to delete Plex item ratingKey={rating_key}: {exc}")
        return False


def trigger_plex_refresh() -> bool:
    """Trigger a Plex library refresh across all movie/show sections."""
    plex_url, plex_token = get_plex_credentials()
    if not plex_url or not plex_token:
        return False
    sections = _get_library_sections()
    refreshed = False
    for sec in sections:
        if sec.get('type') in ('movie', 'show') and sec.get('key'):
            try:
                r = requests.get(
                    f"{plex_url}/library/sections/{sec['key']}/refresh",
                    params={'X-Plex-Token': plex_token},
                    timeout=10,
                )
                if r.status_code in (200, 204):
                    refreshed = True
                requests.put(
                    f"{plex_url}/library/sections/{sec['key']}/emptyTrash",
                    params={'X-Plex-Token': plex_token},
                    timeout=10,
                )
            except Exception as exc:
                logger.warning(f"[PlexPoller] Failed refreshing Plex section {sec.get('key')}: {exc}")
    return refreshed


def _extract_reported_path(item: dict) -> str | None:
    """Extract the on-disk file path reported by Plex or Jellyfin metadata, if present."""
    if item.get('filePath'):
        return item['filePath']
    media_list = item.get('Media') or []
    if media_list and isinstance(media_list, list):
        parts = media_list[0].get('Part') or []
        if parts and isinstance(parts, list):
            return parts[0].get('file')
    return None


# ── Built-in rolling-window logic (Episodes) ──────────────────────────────────

def _process_episode(item: dict) -> tuple[str, str]:
    """Delete watched TV episode directly from disk and queue the next N aired episodes."""
    item        = _enrich_metadata(item)
    show_title  = (item.get('grandparentTitle') or '').strip()
    season_num  = item.get('parentIndex')
    episode_num = item.get('index')

    if not show_title or season_num is None or episode_num is None:
        return 'warning', f"Incomplete metadata for ratingKey {item.get('ratingKey')} — skipped"

    season_num  = int(season_num)
    episode_num = int(episode_num)
    ep_str      = f"S{season_num:02d}E{episode_num:02d}"

    delete_enabled = bool(get_config('DELETE_WATCHED_EPISODES', True))
    rating_key = item.get('ratingKey')
    source = item.get('_source', 'plex')
    reported_path = _extract_reported_path(item)

    # Resolve show in Rolarr DB / TVMaze first so we can match canonical title & cancel in-flight upgrades
    show = media_manager.resolve_or_track_show(show_title)
    target_cleans = {media_manager.clean_title(show_title)}
    if show and show.get('title'):
        target_cleans.add(media_manager.clean_title(show['title']))

    # Cancel any queued/active download (e.g. quality upgrade) for this or earlier watched episodes
    for d in db.list_active_downloads():
        if (
            d.get('media_type') == 'episode'
            and (
                (show and show.get('id') and d.get('media_id') == show['id'])
                or media_manager.clean_title(d.get('title') or '') in target_cleans
            )
            and d.get('season') is not None
            and d.get('episode') is not None
            and (int(d['season']), int(d['episode'])) <= (season_num, episode_num)
        ):
            media_manager.usenet_downloader.cancel_download(int(d['id']))

    if delete_enabled:
        deleted, detail = media_manager.delete_episode_file(show_title, season_num, episode_num, reported_path=reported_path)
        if not deleted and show and show.get('title') and show['title'] != show_title:
            deleted, detail = media_manager.delete_episode_file(show['title'], season_num, episode_num, reported_path=reported_path)
        if source == 'plex':
            deleted_from_plex = _plex_delete_item(rating_key)
            media_note = ", removed from Plex" if deleted_from_plex else ", Plex removal failed"
        else:
            media_note = " (from Jellyfin)"
        file_action = f"{detail}{media_note}" if deleted else f"cleanup skipped ({detail}{media_note})"
    else:
        file_action = "delete disabled (file kept on disk)"

    if not show:
        return 'warning', f"{show_title} {ep_str} watched — {file_action}; show not found on TVMaze"

    if show.get('id'):
        db.update_show_watch_cursor(show['id'], season_num, episode_num)

    episodes = metadata.get_show_episodes(show['tvmaze_id'])
    aired = [e for e in episodes if e['aired']]
    upcoming = [e for e in aired if (e['season'], e['episode']) > (season_num, episode_num)]
    next_eps = upcoming[:media_manager.get_rolling_window()]

    if not next_eps:
        return 'success', f"{show['title']} {ep_str} watched — {file_action}; no newer aired episodes to queue"

    newly, skipped = [], []
    for e in next_eps:
        tag = f"S{e['season']:02d}E{e['episode']:02d}"
        ok, _ = media_manager.queue_episode(show, e['season'], e['episode'])
        if ok:
            newly.append(tag)
        else:
            skipped.append(tag)

    return 'success', (
        f"{show['title']} {ep_str} watched — {file_action}; "
        f"queued: {newly or 'none'}, already present/queued: {skipped or 'none'}"
    )


# ── Built-in movie cleanup logic ──────────────────────────────────────────────

def _process_movie(item: dict) -> tuple[str, str]:
    """Delete watched movie directly from disk and update Rolarr catalog."""
    item   = _enrich_metadata(item)
    title  = (item.get('title') or '').strip()
    year   = item.get('year')

    if not title:
        return 'warning', f"Incomplete movie title for ratingKey {item.get('ratingKey')} — skipped"

    delete_enabled = bool(get_config('DELETE_WATCHED_EPISODES', True))
    reported_path = _extract_reported_path(item)
    source = item.get('_source', 'plex')

    # Cancel any queued/active download (e.g. quality upgrade) for this watched movie
    target_clean = media_manager.clean_title(title)
    for d in db.list_active_downloads():
        if d.get('media_type') == 'movie' and media_manager.clean_title(d.get('title') or '') == target_clean:
            media_manager.usenet_downloader.cancel_download(int(d['id']))

    if delete_enabled:
        deleted, detail = media_manager.delete_movie_file(title, year, reported_path=reported_path)
        action_detail = detail if deleted else f"cleanup skipped ({detail})"
    else:
        action_detail = "file kept on disk (delete disabled)"

    db.mark_movie_watched_by_title(title, year)

    if source == 'plex':
        deleted_from_plex = _plex_delete_item(item.get('ratingKey'))
        media_note = ", removed from Plex" if deleted_from_plex else ", Plex removal failed"
    else:
        media_note = " (from Jellyfin)"

    return 'success', f"Movie '{title}' watched — {action_detail}{media_note}"


# ── Main loop ─────────────────────────────────────────────────────────────────


def _execute_poll() -> int:
    now_ts = _now()
    plex_url, plex_token = get_plex_credentials()
    jf_url, jf_key = get_jellyfin_credentials()
    plex_configured = bool(plex_url and plex_token)
    jf_configured = bool(jf_url and jf_key)

    items = []
    any_reachable = False
    scanned_sources = []

    if plex_configured:
        try:
            sync_plex_watchlist()
        except Exception as wl_exc:
            logger.warning(f"[PlexPoller] Watchlist sync error: {wl_exc}")
        logger.info("[PlexPoller] Scanning Plex library for all watched items (viewCount > 0)...")
        plex_items = _fetch_all_watched_from_library()
        if plex_items is None:
            msg = "Plex library scan failed — Plex server unreachable or invalid token"
            logger.warning(f"[PlexPoller] {msg}")
            _activity_log('warning', msg)
        else:
            any_reachable = True
            scanned_sources.append('Plex')
            if plex_items and _has_active_plex_sessions():
                msg = (
                    f"Plex playback active — deferring cleanup of {len(plex_items)} "
                    "watched item(s) until streams finish"
                )
                logger.info(f"[PlexPoller] {msg}")
                _activity_log('info', msg)
            else:
                for it in plex_items:
                    it['_source'] = 'plex'
                items.extend(plex_items)

    if jf_configured:
        logger.info("[PlexPoller] Scanning Jellyfin library for all watched items (IsPlayed=true)...")
        jf_items = _fetch_all_watched_from_jellyfin()
        if jf_items is None:
            msg = "Jellyfin library scan failed — Jellyfin server unreachable or invalid API key"
            logger.warning(f"[PlexPoller] {msg}")
            _activity_log('warning', msg)
        else:
            any_reachable = True
            scanned_sources.append('Jellyfin')
            items.extend(jf_items)

    if not any_reachable:
        msg = "Media library scan failed — configured media server(s) unreachable"
        _update_state(status='unreachable', last_check=now_ts, last_error=msg)
        return 0

    _update_state(status='ok', last_check=now_ts, last_error=None)
    source_label = ' & '.join(scanned_sources)
    if not items:
        msg = f"{source_label} library scanned — 0 items with watched tick mark found"
        logger.info(f"[PlexPoller] {msg}")
        _activity_log('info', msg)
        return 0

    logger.info(f"[PlexPoller] Found {len(items)} watched item(s) across {source_label}.")
    _activity_log('info', f"{source_label} library scanned — {len(items)} watched item(s) found, processing...")
    
    items_this_run = 0
    jellyfin_processed = False
    seen_media_keys = set()
    rolling_count = int(get_config('STATS_MEDIA_PROCESSED', 0))
    last_item = None
        
    for item in items:
        try:
            itype = str(item.get('type', '')).lower()
            if itype in ('4', 'episode'):
                dedup_key = ('episode', (item.get('grandparentTitle') or '').lower().strip(), item.get('parentIndex'), item.get('index'))
                if dedup_key in seen_media_keys:
                    if item.get('_source') == 'plex':
                        _plex_delete_item(item.get('ratingKey'))
                    continue
                seen_media_keys.add(dedup_key)
                status, msg = _process_episode(item)
            elif itype in ('1', 'movie'):
                dedup_key = ('movie', (item.get('title') or '').lower().strip(), item.get('year'))
                if dedup_key in seen_media_keys:
                    if item.get('_source') == 'plex':
                        _plex_delete_item(item.get('ratingKey'))
                    continue
                seen_media_keys.add(dedup_key)
                status, msg = _process_movie(item)
            else:
                continue

            if item.get('_source') == 'jellyfin':
                jellyfin_processed = True
            items_this_run += 1
            last_item = item
            _activity_log(status, msg, {
                'title': item.get('title') or item.get('grandparentTitle'),
                'type':  item.get('type'),
                'source': item.get('_source', 'plex'),
            })
            # Intentionally don't save every iteration to avoid IO overhead, just keep running tally
            rolling_count += 1
            _update_state(episodes_session=rolling_count, last_episode=msg)
        except Exception as exc:
            _activity_log('error', f"Failed processing watched item: {exc}")

    if jellyfin_processed or (jf_configured and items_this_run > 0):
        _jellyfin_refresh_library()

    if items_this_run > 0:
        save_config({'STATS_MEDIA_PROCESSED': rolling_count})

    _update_state(
        status='ok',
        episodes_session=rolling_count,
        last_check=datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        last_episode=f"{last_item.get('grandparentTitle', '')} S{last_item.get('parentIndex')}E{last_item.get('index')} - {last_item.get('title', '')}" if last_item else None
    )
    return items_this_run


def _poller_loop():
    logger.info(f"[PlexPoller] Starting stateless media poller loop. Delaying 15s to allow media servers to spin up...")
    time.sleep(15)

    while True:
        try:
            plex_url, plex_token = get_plex_credentials()
            jf_url, jf_key = get_jellyfin_credentials()
            poll_interval = int(get_config('PLEX_WATCH_INTERVAL', 3600))

            if not ((plex_url and plex_token) or (jf_url and jf_key)):
                _update_state(status='not_configured')
                time.sleep(10)
                continue

            with _poll_active:
                try:
                    _execute_poll()
                except Exception as exc:
                    logger.error(f"[PlexPoller] Execution failed: {exc}")

            # Calculate sleep until top-of-the-hour (or interval multiple)
            now_epoch = time.time()
            sleep_sec = poll_interval - int(now_epoch % poll_interval)
            if sleep_sec <= 0:
                sleep_sec = poll_interval

            next_dt = datetime.datetime.now() + datetime.timedelta(seconds=sleep_sec)
            next_ts = next_dt.strftime('%Y-%m-%d %H:%M:%S')
            _update_state(next_check=next_ts)
            
            # Wait until top-of-hour OR until triggered manually
            # Also check for config changes every 2 seconds
            target_time = time.time() + sleep_sec
            while time.time() < target_time:
                if _wake_event.wait(timeout=2):
                    break
                
                current_interval = int(get_config('PLEX_WATCH_INTERVAL', 3600))
                if current_interval != poll_interval:
                    logger.info("[PlexPoller] Watch interval configuration changed. Adjusting sleep.")
                    poll_interval = current_interval
                    
                    # Recalculate sleep to top-of-the-hour or interval multiple
                    now_epoch = time.time()
                    sleep_sec = poll_interval - int(now_epoch % poll_interval)
                    if sleep_sec <= 0:
                        sleep_sec = poll_interval
                        
                    target_time = time.time() + sleep_sec
                    next_dt = datetime.datetime.now() + datetime.timedelta(seconds=sleep_sec)
                    _update_state(poll_interval=poll_interval, next_check=next_dt.strftime('%Y-%m-%d %H:%M:%S'))
            
            _wake_event.clear()
        except Exception as exc:
            logger.error(f"[PlexPoller] Unhandled loop exception: {exc}")
            time.sleep(10)


def start():
    """Start the media poller as a background daemon thread."""
    t = threading.Thread(target=_poller_loop, name='plex-media-poller', daemon=True)
    t.start()
    logger.info("[PlexPoller] Background thread started.")
