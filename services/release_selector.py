"""
services/release_selector.py
----------------------------
Sonarr/Radarr-inspired NZB release title parser, junk filter, and scoring engine.

Supports:
  - Preferred Resolution ('2160p', '1080p', '720p', 'any')
  - Preferred Audio ('any', 'atmos', 'dts', 'ddp', 'aac')
  - Strict Junk Filter (CAM/TS/HC/SAMPLE/3D/passworded/wrong episode/size sanity)
  - Source tier bonus (BluRay/WEB-DL > Remux/WEBRip > HDTV)
  - PROPER / REPACK bonus & grabs tiebreaker
  - Blocklist exclusion (failed NZB GUIDs)
"""
from __future__ import annotations

import re
import math
import logging
import unicodedata
from typing import Any

from config_store import get_config
from integrations.common import clean_title

logger = logging.getLogger(__name__)

# ── Regex Patterns ───────────────────────────────────────────────────────────

_RE_RESOLUTION = re.compile(r'\b(2160p|4k|uhd|1080p|720p|480p|576p)\b', re.I)

_RE_SOURCE = [
    ('remux',  re.compile(r'\bremux\b', re.I)),
    ('bluray', re.compile(r'\b(blu[\-\.\s]?ray|bdrip|brrip)\b', re.I)),
    ('webdl',  re.compile(r'\b(web[\-\.\s]?dl|webdl|amzn|nf|dsnp|atvp|hmax|pcok)\b', re.I)),
    ('webrip', re.compile(r'\b(web[\-\.\s]?rip|webrip|\bweb\b)\b', re.I)),
    ('hdtv',   re.compile(r'\b(hdtv|pdtv|dsr)\b', re.I)),
]

_RE_AUDIO = [
    ('atmos', re.compile(r'\b(atmos|truehd|true[\-\.\s]?hd)\b', re.I)),
    ('dts',   re.compile(r'\b(dts[\-\.\s]?hd|dts[\-\.\s]?x|dts[\-\.\s]?ma|\bdts\b)\b', re.I)),
    ('ddp',   re.compile(r'\b(ddp\d*(?:\.\d)?|dd\+|e[\-\.\s]?ac[\-\.\s]?3|eac3|dd\d[\.\s]?\d|ac3|dolby[\-\.\s]?digital)\b', re.I)),
    ('aac',   re.compile(r'\b(aac\d*(?:\.\d)?|flac|opus|mp3)\b', re.I)),
]

_RE_CODEC = [
    ('av1',  re.compile(r'\bav1\b', re.I)),
    ('x265', re.compile(r'\b(x265|h[\.\s]?265|hevc)\b', re.I)),
    ('x264', re.compile(r'\b(x264|h[\.\s]?264|avc)\b', re.I)),
]

_RE_PROPER = re.compile(r'\b(proper|repack|rerip|real[\.\s]proper)\b', re.I)
_RE_DV = re.compile(r'\b(dv|dovi|dolby[\.\s]?v(?:ision)?)\b', re.I)
_RE_HDR = re.compile(r'\bhdr(?:\b|\d)', re.I)

_RE_JUNK = re.compile(
    r'\b('
    r'cam|hdcam|camrip|'
    r'ts|hdts|telesync|pdvd|'
    r'tc|telecine|'
    r'wp|workprint|'
    r'scr|screener|dvdscr|bdscr|'
    r'r5|r6|'
    r'sample|trailer|extras|bonus|'
    r'hc|hardcoded|korsub|kor[\.\s]?sub|hindi[\.\s]?sub|'
    r'3d|hsbs|sbs|hou|half[\-\.\s]?sbs|half[\-\.\s]?ou|'
    r'xxx|porn'
    r')\b',
    re.I,
)

# Episode markers: S01E02, S01E02E03, S01E02-E03, S01E02-03, 1x02
_RE_EPISODE = re.compile(r'(?:^|[\.\s_\-])S(\d{1,2})E(\d{1,3})(?:[\-E]E?(\d{1,3}))?(?:$|[\.\s_\-])', re.I)
_RE_EPISODE_ALT = re.compile(r'(?:^|[\.\s_\-])(\d{1,2})x(\d{1,3})(?:$|[\.\s_\-])', re.I)
# Daily / Date-based episode marker: YYYY.MM.DD, YYYY-MM-DD, YYYY_MM_DD
_RE_AIRDATE = re.compile(
    r'(?:^|[\.\s_\-])((?:19|20)\d{2})[\.\s_\-](0[1-9]|1[0-2])[\.\s_\-](0[1-9]|[12]\d|3[01])(?:$|[\.\s_\-])'
)
# Season pack marker (e.g. S01 without E01, or "Season 1", "Complete")
_RE_SEASON_ONLY = re.compile(r'(?:^|[\.\s_\-])(?:S(\d{1,2})(?!E\d)|Season[\.\s_\-]?(\d{1,2})|Complete[\.\s_\-]?Series)(?:$|[\.\s_\-])', re.I)
_RE_YEAR = re.compile(r'(?:^|[\.\s_\-\(\[])((?:19|20)\d{2})(?=$|[\.\s_\-\)\]])')

RES_TIERS = ['480p', '720p', '1080p', '2160p']

_NUMBER_WORD_MAP = {
    'ii': '2', 'iii': '3', 'iv': '4', 'vi': '6', 'vii': '7', 'viii': '8', 'ix': '9',
    'one': '1', 'two': '2', 'three': '3', 'four': '4', 'five': '5',
    'six': '6', 'seven': '7', 'eight': '8', 'nine': '9',
}


def parse_release(title: str) -> dict[str, Any]:
    """Parse quality, audio, source, codec, and episode/year metadata from a release title."""
    t = title or ''

    res_m = _RE_RESOLUTION.search(t)
    resolution = 'unknown'
    if res_m:
        raw_res = res_m.group(1).lower()
        if raw_res in ('4k', 'uhd', '2160p'):
            resolution = '2160p'
        elif raw_res in ('480p', '576p'):
            resolution = '480p'
        else:
            resolution = raw_res

    source = 'unknown'
    for src_name, pat in _RE_SOURCE:
        if pat.search(t):
            source = src_name
            break

    audio = 'unknown'
    for aud_name, pat in _RE_AUDIO:
        if pat.search(t):
            audio = aud_name
            break

    codec = 'unknown'
    for cod_name, pat in _RE_CODEC:
        if pat.search(t):
            codec = cod_name
            break

    season = None
    episode = None
    ep_end = None
    is_season_pack = False

    ep_m = _RE_EPISODE.search(t)
    if ep_m:
        season = int(ep_m.group(1))
        episode = int(ep_m.group(2))
        if ep_m.group(3):
            ep_end = int(ep_m.group(3))
    else:
        alt_m = _RE_EPISODE_ALT.search(t)
        if alt_m:
            season = int(alt_m.group(1))
            episode = int(alt_m.group(2))
        else:
            s_m = _RE_SEASON_ONLY.search(t)
            if s_m:
                is_season_pack = True
                s_num = s_m.group(1) or s_m.group(2)
                if s_num and s_num.isdigit():
                    season = int(s_num)

    years = [int(y) for y in _RE_YEAR.findall(t)]
    year = years[-1] if years else None
    ad_m = _RE_AIRDATE.search(t)
    airdate = f"{ad_m.group(1)}-{ad_m.group(2)}-{ad_m.group(3)}" if ad_m else None

    return {
        'resolution': resolution,
        'source': source,
        'audio': audio,
        'codec': codec,
        'is_proper': bool(_RE_PROPER.search(t)),
        'has_dv': bool(_RE_DV.search(t)),
        'has_hdr': bool(_RE_HDR.search(t)),
        'is_junk_tag': bool(_RE_JUNK.search(t)),
        'season': season,
        'episode': episode,
        'ep_end': ep_end,
        'airdate': airdate,
        'is_season_pack': is_season_pack,
        'year': year,
        'years': years,
    }


def _normalize_title_tokens(text: str) -> list[str]:
    folded = unicodedata.normalize('NFKD', text or '').encode('ascii', 'ignore').decode('ascii')
    raw_tokens = re.findall(r'[a-z0-9]+', folded.lower().replace('&', ' and '))
    return [_NUMBER_WORD_MAP.get(tok, tok) for tok in raw_tokens]


def _title_matches(release_title: str, expected_title: str) -> bool:
    """Verify the release title actually contains the expected show/movie title words."""
    if not expected_title:
        return True
    rel_tokens = _normalize_title_tokens(release_title)
    exp_tokens = _normalize_title_tokens(expected_title)
    if not exp_tokens:
        return True
    rel_joined = ''.join(rel_tokens)
    exp_joined = ''.join(exp_tokens)
    if exp_joined in rel_joined:
        return True
    # Fallback: check significant words (len >= 3, or numeric sequel numbers)
    words = [w for w in exp_tokens if (len(w) >= 3 or w.isdigit()) and w not in ('the', 'and')]
    if not words:
        return True
    rel_token_set = set(rel_tokens)
    matched = sum(1 for w in words if (w in rel_token_set if w.isdigit() else w in rel_joined))
    return matched >= max(1, math.ceil(len(words) * 0.7))


def is_junk_release(
    candidate: dict[str, Any],
    parsed: dict[str, Any],
    media_type: str,
    expected: dict[str, Any],
    blocklisted_guids: set[str],
    max_size_gb: float,
    reject_dv_without_hdr: bool = True,
    reject_keywords: list[str] | None = None,
    allow_season_packs: bool = False,
) -> tuple[bool, str]:
    """Return (True, reason) if the candidate should be hard-rejected."""
    guid = candidate.get('guid') or ''
    if guid and guid in blocklisted_guids:
        return True, 'blocklisted'

    if candidate.get('passworded'):
        return True, 'passworded'

    if parsed['is_junk_tag']:
        return True, 'junk_tag'

    if reject_dv_without_hdr and parsed.get('has_dv') and not parsed.get('has_hdr'):
        return True, 'dv_without_hdr'

    rel_title = candidate.get('title') or ''
    for kw in (reject_keywords or []):
        if kw and re.search(rf'\b{re.escape(kw)}\b', rel_title, re.I):
            return True, f'rejected_keyword ({kw})'

    size_bytes = int(candidate.get('size_bytes') or 0)
    min_mb = 80 if media_type == 'episode' else 300
    is_pack = bool(media_type == 'episode' and parsed.get('is_season_pack'))
    effective_max_gb = (max_size_gb * 12.0) if (is_pack and allow_season_packs) else max_size_gb
    if size_bytes > 0:
        if size_bytes < min_mb * 1024 * 1024:
            return True, f'too_small ({size_bytes // (1024*1024)} MB)'
        if effective_max_gb > 0 and size_bytes > effective_max_gb * (1024 ** 3):
            return True, f'too_large ({size_bytes / (1024**3):.1f} GB)'

    exp_title = expected.get('title') or ''

    if media_type == 'episode':
        if parsed['is_season_pack'] and not allow_season_packs:
            return True, 'season_pack'
        exp_s = expected.get('season')
        exp_e = expected.get('episode')
        exp_ad = expected.get('airdate')
        if parsed['season'] is not None and exp_s is not None and parsed['season'] != int(exp_s):
            return True, f"wrong_season (S{parsed['season']:02d})"
        if parsed['episode'] is not None and exp_e is not None:
            ep_ok = (parsed['episode'] == int(exp_e)) or (
                parsed['ep_end'] is not None and parsed['episode'] <= int(exp_e) <= parsed['ep_end']
            )
            if not ep_ok:
                return True, f"wrong_episode (E{parsed['episode']:02d})"
        if parsed.get('airdate') and exp_ad and parsed['airdate'] != exp_ad:
            return True, f"wrong_airdate ({parsed['airdate']} != {exp_ad})"
        if parsed['season'] is None and parsed['episode'] is None and not parsed.get('airdate'):
            return True, 'missing_episode_or_date'
        if not (candidate.get('matched_by_id') or candidate.get('matched_by_imdb')):
            titles_to_check = [t for t in ([exp_title] + list(expected.get('alt_titles') or [])) if t]
            if titles_to_check and not any(_title_matches(rel_title, t) for t in titles_to_check):
                return True, 'title_mismatch'
    else:
        # Movie checks
        if parsed['season'] is not None or parsed['is_season_pack'] or parsed.get('airdate'):
            return True, 'tv_release_for_movie'
        exp_year = expected.get('year')
        parsed_years = parsed.get('years') or ([parsed['year']] if parsed.get('year') else [])
        if exp_year and parsed_years and all(abs(int(exp_year) - y) > 1 for y in parsed_years):
            return True, f"wrong_year ({parsed['year']} != {exp_year})"
        if not candidate.get('matched_by_imdb') and not _title_matches(rel_title, exp_title):
            return True, 'title_mismatch'

    return False, ''


def score_release(
    candidate: dict[str, Any],
    parsed: dict[str, Any],
    preferred_resolution: str = '1080p',
    preferred_audio: str = 'any',
) -> float:
    """Compute a Sonarr/Radarr-inspired quality score for a non-junk release."""
    score = 0.0
    pref_res = (preferred_resolution or '1080p').lower()
    pref_aud = (preferred_audio or 'any').lower()

    # 1. Resolution match
    res = parsed['resolution']
    if pref_res == 'any':
        score += {'1080p': 50, '2160p': 45, '720p': 35, '480p': 15}.get(res, 10)
    elif res == pref_res:
        score += 100
    elif res in RES_TIERS and pref_res in RES_TIERS:
        diff = abs(RES_TIERS.index(res) - RES_TIERS.index(pref_res))
        if diff == 1:
            # Prefer stepping down slightly over stepping up unexpectedly
            score += 45 if RES_TIERS.index(res) < RES_TIERS.index(pref_res) else 35
        else:
            score += 10
    else:
        score += 5

    # 2. Audio match
    aud = parsed['audio']
    if pref_aud == 'any':
        score += {'atmos': 20, 'dts': 18, 'ddp': 16, 'aac': 12}.get(aud, 5)
    elif aud == pref_aud:
        score += 60
    else:
        # Partial credit for high-tier surround if user prefers Atmos/DTS/DDP
        if pref_aud in ('atmos', 'dts', 'ddp') and aud in ('atmos', 'dts', 'ddp'):
            score += 25
        elif aud != 'unknown':
            score += 10

    # 3. Source quality tier
    score += {
        'bluray': 30,
        'webdl':  30,
        'remux':  25,
        'webrip': 20,
        'hdtv':   10,
    }.get(parsed['source'], 5)

    # 4. PROPER / REPACK reliability bonus (like Sonarr/Radarr)
    if parsed['is_proper']:
        score += 15

    # 5. Popularity / grabs tiebreaker (capped at +10)
    grabs = int(candidate.get('grabs') or 0)
    if grabs > 0:
        score += min(10.0, math.log10(grabs + 1) * 4.0)

    # 6. Prefer single-episode releases over full season packs when both match
    if parsed.get('is_season_pack'):
        score -= 25.0

    return round(score, 2)


def select_releases(
    candidates: list[dict[str, Any]],
    media_type: str,
    expected: dict[str, Any],
    blocklisted_guids: set[str] | None = None,
    preferred_resolution: str | None = None,
    preferred_audio: str | None = None,
    max_size_gb: float | None = None,
    reject_dv_without_hdr: bool | None = None,
    reject_keywords: str | list[str] | None = None,
    allow_season_packs: bool = False,
) -> list[dict[str, Any]]:
    """
    Filter out junk/blocklisted releases and return remaining candidates sorted
    by descending score, each annotated with `parsed` and `score`.
    """
    pref_res = preferred_resolution or get_config('PREFERRED_RESOLUTION', '1080p')
    pref_aud = preferred_audio or get_config('PREFERRED_AUDIO', 'any')
    if max_size_gb is None:
        key = 'MAX_EPISODE_SIZE_GB' if media_type == 'episode' else 'MAX_MOVIE_SIZE_GB'
        default_max = 8 if media_type == 'episode' else 25
        max_size_gb = float(get_config(key, default_max))

    if reject_dv_without_hdr is None:
        reject_dv_without_hdr = bool(get_config('REJECT_DV_WITHOUT_HDR', True))

    if reject_keywords is None:
        raw_kw = get_config('REJECT_KEYWORDS', 'MULTI') or ''
        kw_list = [k.strip() for k in str(raw_kw).split(',') if k.strip()]
    elif isinstance(reject_keywords, str):
        kw_list = [k.strip() for k in reject_keywords.split(',') if k.strip()]
    else:
        kw_list = [str(k).strip() for k in reject_keywords if str(k).strip()]

    blocked = blocklisted_guids or set()
    accepted = []
    rejection_counts: dict[str, int] = {}

    for cand in candidates:
        parsed = parse_release(cand.get('title', ''))
        junk, reason = is_junk_release(
            cand, parsed, media_type, expected, blocked, max_size_gb,
            reject_dv_without_hdr=reject_dv_without_hdr,
            reject_keywords=kw_list,
            allow_season_packs=allow_season_packs,
        )
        if junk:
            rejection_counts[reason] = rejection_counts.get(reason, 0) + 1
            logger.debug(f"[ReleaseSelector] Rejected '{cand.get('title')}' ({reason})")
            continue
        sc = score_release(cand, parsed, pref_res, pref_aud)
        accepted.append({
            **cand,
            'parsed': parsed,
            'score': sc,
        })

    if candidates and not accepted:
        summary = ', '.join(f"{r}={c}" for r, c in sorted(rejection_counts.items(), key=lambda kv: -kv[1]))
        logger.info(
            f"[ReleaseSelector] All {len(candidates)} candidate(s) rejected for "
            f"'{expected.get('title') or ''}': {summary}"
        )

    accepted.sort(key=lambda r: (r['score'], r.get('grabs', 0)), reverse=True)
    return accepted
