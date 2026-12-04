import asyncio
import copy
import json
import logging
import os
import re
import time
import urllib.parse
import weakref
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

import httpx

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Input limits
# ---------------------------------------------------------------------------
# Only this much free text is ever parsed for links / IDs, and at most this many
# entries are returned. Anything beyond is silently ignored.
MAX_PARSE_CHARS = 100_000
MAX_PARSED_ENTRIES = 200
# A single URL longer than this is not a real YouTube link; skip it unparsed.
MAX_URL_TOKEN_CHARS = 2048
MAX_SEARCH_QUERY_CHARS = 200
MAX_SEARCH_RESULTS = 20
MAX_TEXT_FIELD_CHARS = 300
# Clip start/end times above this are rejected (no YouTube video is longer than a day).
MAX_CLIP_SECONDS = 24 * 60 * 60

RAW_VIDEO_ID_PATTERN = re.compile(r'^[A-Za-z0-9_-]{11}$')
_VIDEO_ID_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")

# Candidate URL tokens in free text. Every alternative is a fixed prefix followed by
# one greedy character class with nothing after it, so matching is linear.
_URL_TOKEN_PATTERN = re.compile(
    r'https?://[^\s"\'<>]+|(?:www\.|m\.|music\.)?youtube\.com/[^\s"\'<>]+|youtu\.be/[^\s"\'<>]+'
)
_YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"})
_YOUTU_BE_HOSTS = frozenset({"youtu.be", "www.youtu.be"})
_ID_PATH_PREFIXES = frozenset({"embed", "v", "shorts"})

PLAYLIST_URL_PARAM_PATTERN = re.compile(r'[?&]list=([A-Za-z0-9_-]{10,})')
RAW_PLAYLIST_ID_PATTERN = re.compile(r'^(?:PL|OLAK5uy_|UU|FL|RD)[A-Za-z0-9_-]{8,}$')
_CHANNEL_ID_PATTERN = re.compile(r'^UC[A-Za-z0-9_-]{16,40}$')
_CHANNEL_PLAYLIST_ID_PATTERN = re.compile(r'^[A-Za-z0-9_-]{8,64}$')
_BARE_HANDLE_PATTERN = re.compile(r'^@[A-Za-z0-9._-]{3,100}$')
_HANDLE_TOKEN_PATTERN = re.compile(r'^@[^\s/?#\\<>"\'\x00-\x1f]{2,100}$')
_SAFE_CHANNEL_SLUG_PATTERN = re.compile(r'^[A-Za-z0-9._-]{1,100}$')
_CHANNEL_TAB_SLUGS = frozenset({
    "playlists", "featured", "videos", "shorts", "streams", "live",
    "podcasts", "releases", "community", "posts", "channels", "about", "search",
})
_NON_CHANNEL_ROOT_PATHS = frozenset({
    "watch", "playlist", "embed", "v", "shorts", "live", "clip", "results", "feed",
    "gaming", "music", "podcasts", "news", "sports", "learning", "fashion", "movies",
    "storefronts", "premium", "red", "tv", "kids", "creators", "about", "ads",
    "howyoutubeworks", "t", "account", "channel", "c", "user", "oembed",
    "attribution_link", "redirect", "post", "hashtag", "verify_age",
    "supported_browsers", "signin", "logout", "oops", "404", "error",
    "favicon.ico", "robots.txt", "sitemap.xml", "youtubei", "api",
    "iframe_api", "player_api", "paid_memberships", "reporthistory",
})

# ---------------------------------------------------------------------------
# Outbound request headers
# ---------------------------------------------------------------------------
# Honest identification for API calls (YouTube Data API, oEmbed).
API_HEADERS = {
    "User-Agent": "Webjam/0.1 (+https://github.com/dbolser/webjam)",
    "Accept": "application/json",
}

# LEGACY scrape headers, used only by the HTML scraping paths (/embed playability,
# the dev-only /results search fallback and /playlist import). These are slated
# for removal in Phase 4 when everything moves to the Data API. Never use them
# for API calls.
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Cookie": "SOCS=CAISNQgDEitib3FfaWRlbnRpdHlmcm9udGVuZHVpc2VydmVyXzIwMjMwODI5LjA3X3AxGgJlbiACGgYIgJnPpwY; CONSENT=YES+cb",
}

YOUTUBE_API_SEARCH_URL = "https://www.googleapis.com/youtube/v3/search"
YOUTUBE_API_VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"
YOUTUBE_API_CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"
YOUTUBE_API_PLAYLISTS_URL = "https://www.googleapis.com/youtube/v3/playlists"
YOUTUBE_BROWSE_URL = "https://www.youtube.com/youtubei/v1/browse"
YOUTUBE_OEMBED_URL = "https://www.youtube.com/oembed"
_THUMBNAIL_PREFIX = "https://i.ytimg.com/"

# ---------------------------------------------------------------------------
# Caching and outbound concurrency
# ---------------------------------------------------------------------------
EMBED_CACHE_TTL_SECONDS = 6 * 60 * 60
EMBED_NEGATIVE_CACHE_TTL_SECONDS = 60 * 60
EMBED_CACHE_MAX_ENTRIES = 5000
SEARCH_CACHE_TTL_SECONDS = 60 * 60
SEARCH_CACHE_MAX_ENTRIES = 500
CHANNEL_CACHE_TTL_SECONDS = 10 * 60
CHANNEL_CACHE_MAX_ENTRIES = 200
MAX_CHANNEL_PLAYLISTS = 100
MAX_CONCURRENT_OUTBOUND = 4


class _TTLCache:
    """Small in-process TTL cache with LRU eviction. Values are deep-copied in and
    out so callers can mutate what they get back without touching the cache."""

    def __init__(self, ttl_seconds: float, max_entries: int) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._data: "OrderedDict[Any, Tuple[float, Any]]" = OrderedDict()

    def get(self, key: Any) -> Any:
        item = self._data.get(key)
        if item is None:
            return None
        expires_at, value = item
        if expires_at <= time.monotonic():
            self._data.pop(key, None)
            return None
        self._data.move_to_end(key)
        return copy.deepcopy(value)

    def set(self, key: Any, value: Any, ttl_seconds: Optional[float] = None) -> None:
        ttl = self.ttl_seconds if ttl_seconds is None else ttl_seconds
        self._data[key] = (time.monotonic() + ttl, copy.deepcopy(value))
        self._data.move_to_end(key)
        while len(self._data) > self.max_entries:
            self._data.popitem(last=False)

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        return len(self._data)


# video_id -> embeddability + oEmbed metadata result dict
_EMBED_CACHE = _TTLCache(EMBED_CACHE_TTL_SECONDS, EMBED_CACHE_MAX_ENTRIES)
# (mode, query, max_results) -> list of result dicts
_SEARCH_CACHE = _TTLCache(SEARCH_CACHE_TTL_SECONDS, SEARCH_CACHE_MAX_ENTRIES)
# (mode, canonical_channel_key, max_playlists) -> channel playlists payload
_CHANNEL_PLAYLISTS_CACHE = _TTLCache(CHANNEL_CACHE_TTL_SECONDS, CHANNEL_CACHE_MAX_ENTRIES)

# One semaphore per event loop (asyncio primitives must not cross loops, and the
# test client / lifespan may run several loops over the process lifetime).
_OUTBOUND_SEMAPHORES: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = (
    weakref.WeakKeyDictionary()
)


def _outbound_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _OUTBOUND_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(MAX_CONCURRENT_OUTBOUND)
        _OUTBOUND_SEMAPHORES[loop] = sem
    return sem


def clear_youtube_caches() -> None:
    """Drop all cached YouTube lookups (used by tests)."""
    _EMBED_CACHE.clear()
    _SEARCH_CACHE.clear()
    _CHANNEL_PLAYLISTS_CACHE.clear()
    _search_budget.update(day="", used=0)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def is_valid_video_id(value: Any) -> bool:
    return isinstance(value, str) and RAW_VIDEO_ID_PATTERN.fullmatch(value) is not None


def _leading_video_id(segment: str) -> Optional[str]:
    """Return the 11-char video id at the start of segment if it is followed by a
    non-id character (or nothing)."""
    candidate = segment[:11]
    if not is_valid_video_id(candidate):
        return None
    if len(segment) > 11 and segment[11] in _VIDEO_ID_CHARS:
        return None
    return candidate


def _clean_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:MAX_TEXT_FIELD_CHARS]


def _safe_thumbnail(url: Any, video_id: str) -> str:
    if isinstance(url, str) and url.startswith(_THUMBNAIL_PREFIX) and len(url) <= MAX_URL_TOKEN_CHARS:
        return url
    return _default_thumbnail(video_id)


def _safe_playlist_thumbnail(url: Any, fallback_video_id: str = "") -> str:
    if isinstance(url, str) and len(url) <= MAX_URL_TOKEN_CHARS:
        try:
            parsed = urllib.parse.urlsplit(url)
            host = (parsed.hostname or "").lower()
            if parsed.scheme.lower() == "https" and (host == "ytimg.com" or host.endswith(".ytimg.com")):
                return url
        except ValueError:
            pass
    if is_valid_video_id(fallback_video_id):
        return _default_thumbnail(fallback_video_id)
    return ""


def _default_thumbnail(video_id: str) -> str:
    return f"https://i.ytimg.com/vi/{urllib.parse.quote(video_id, safe='')}/hqdefault.jpg"


def parse_timestamp_seconds(val: Any) -> Optional[int]:
    """
    Parse a timestamp into integer seconds.
    Supports:
      - int / float / numeric strings: "90" -> 90
      - mm:ss or hh:mm:ss: "1:30" -> 90, "01:02:03" -> 3723
      - YouTube duration strings: "1h2m30s", "2m15s", "45s" -> 135, 45
    Returns None if empty, invalid, negative or longer than MAX_CLIP_SECONDS.
    """
    sec = _parse_timestamp_raw(val)
    if sec is None or sec < 0 or sec > MAX_CLIP_SECONDS:
        return None
    return sec


def _parse_timestamp_raw(val: Any) -> Optional[int]:
    if val is None:
        return None
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        try:
            return int(val)
        except (OverflowError, ValueError):  # inf / nan
            return None

    s = str(val).strip().lower()
    if not s:
        return None

    if re.match(r'^\d+$', s):
        return int(s)

    # Check mm:ss or hh:mm:ss
    if ':' in s:
        parts = s.split(':')
        if all(p.isdigit() for p in parts) and 2 <= len(parts) <= 3:
            nums = [int(p) for p in parts]
            if len(nums) == 2:
                return nums[0] * 60 + nums[1]
            return nums[0] * 3600 + nums[1] * 60 + nums[2]

    # Check YouTube style 1h2m30s
    m = re.match(r'^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s?)?$', s)
    if m and any(m.groups()):
        h = int(m.group(1) or 0)
        mins = int(m.group(2) or 0)
        secs = int(m.group(3) or 0)
        return h * 3600 + mins * 60 + secs

    return None


def _parse_youtube_url(token: str) -> Optional[Dict[str, Any]]:
    """
    Parse one URL-ish token with urllib.parse (no backtracking regex). Supports
    youtube.com/watch?v=..., youtu.be/..., youtube.com/embed|v|shorts/...,
    on www./m./music. hosts. Returns {video_id, start_seconds, end_seconds} or None.
    """
    if len(token) > MAX_URL_TOKEN_CHARS:
        return None
    try:
        parsed = urllib.parse.urlsplit(token if "://" in token else f"https://{token}")
        if parsed.scheme.lower() not in ("http", "https"):
            return None
        host = (parsed.hostname or "").lower()
        qs = urllib.parse.parse_qs(parsed.query, max_num_fields=50)
    except ValueError:
        return None

    vid: Optional[str] = None
    if host in _YOUTU_BE_HOSTS:
        vid = _leading_video_id(parsed.path.lstrip("/").split("/", 1)[0])
    elif host in _YOUTUBE_HOSTS:
        parts = parsed.path.split("/")
        if len(parts) >= 2 and parts[1] == "watch":
            for value in qs.get("v", []):
                vid = _leading_video_id(value)
                if vid:
                    break
        elif len(parts) >= 3 and parts[1] in _ID_PATH_PREFIXES:
            vid = _leading_video_id(parts[2])
    if not vid:
        return None

    start_val = (qs.get("start") or qs.get("t") or [None])[0]
    end_val = (qs.get("end") or [None])[0]
    return {
        "video_id": vid,
        "start_seconds": parse_timestamp_seconds(start_val),
        "end_seconds": parse_timestamp_seconds(end_val),
    }


def extract_video_entries(text: str) -> List[Dict[str, Any]]:
    """
    Extract one or more YouTube video IDs along with optional start_seconds / end_seconds
    parsed from URL query parameters (?t=..., &start=..., &end=...).

    Runs in linear time; only the first MAX_PARSE_CHARS characters are read and at most
    MAX_PARSED_ENTRIES entries are returned.
    """
    if not text or not isinstance(text, str):
        return []
    text = text[:MAX_PARSE_CHARS].strip()
    if is_valid_video_id(text):
        return [{"video_id": text, "start_seconds": None, "end_seconds": None}]

    entries: List[Dict[str, Any]] = []
    seen = set()

    for match in _URL_TOKEN_PATTERN.finditer(text):
        entry = _parse_youtube_url(match.group(0))
        if not entry or entry["video_id"] in seen:
            continue
        seen.add(entry["video_id"])
        entries.append(entry)
        if len(entries) >= MAX_PARSED_ENTRIES:
            return entries

    if not entries:
        for token in re.split(r'[\s,]+', text):
            if is_valid_video_id(token) and token not in seen:
                seen.add(token)
                entries.append({"video_id": token, "start_seconds": None, "end_seconds": None})
                if len(entries) >= MAX_PARSED_ENTRIES:
                    break

    return entries


def extract_video_ids(text: str) -> List[str]:
    """Extract one or more 11-character YouTube video IDs from arbitrary text or URLs."""
    return [e["video_id"] for e in extract_video_entries(text)]


# ---------------------------------------------------------------------------
# Embeddability checks
# ---------------------------------------------------------------------------
# Unambiguous alternation (an escaped pair, or a char that is neither quote nor
# backslash) so a run of backslashes cannot backtrack exponentially.
_EMBED_PLAYER_RESPONSE_PATTERN = re.compile(r'"embedded_player_response":"((?:\\.|[^"\\])*)"')


def _parse_embed_playability(embed_html: str) -> Dict[str, Any]:
    """Parse previewPlayabilityStatus from YouTube's /embed/{video_id} HTML."""
    m = _EMBED_PLAYER_RESPONSE_PATTERN.search(embed_html)
    if not m:
        return {"embeddable": False, "status": "UNKNOWN", "reason": "No embed player response"}
    try:
        raw_json = json.loads('"' + m.group(1) + '"')
        data = json.loads(raw_json)
        ps = data.get("previewPlayabilityStatus", {})
        status = ps.get("status", "UNKNOWN")
        if not isinstance(status, str):
            status = "UNKNOWN"
        reason = _clean_text(ps.get("reason")) or None
        return {
            "embeddable": status == "OK",
            "status": status[:64],
            "reason": reason,
        }
    except Exception:
        # Never echo parser exception text back to clients.
        return {"embeddable": False, "status": "PARSE_ERROR", "reason": "Could not read embed status"}


def _invalid_video_result(video_id: Any) -> Dict[str, Any]:
    return {
        "video_id": video_id if is_valid_video_id(video_id) else "",
        "title": "Unknown YouTube Track",
        "channel_title": "YouTube Artist",
        "thumbnail_url": "",
        "embeddable": False,
        "status": "INVALID_ID",
        "reason": "Not a valid YouTube video ID",
    }


async def _fetch_embeddability(
    video_id: str, client: httpx.AsyncClient
) -> Tuple[Dict[str, Any], Optional[float]]:
    """Do the outbound requests for one (already validated) video id.
    Returns (result, cache_ttl_seconds or None if the result must not be cached)."""
    watch_url = f"https://www.youtube.com/watch?{urllib.parse.urlencode({'v': video_id})}"
    oembed_url = f"{YOUTUBE_OEMBED_URL}?{urllib.parse.urlencode({'url': watch_url, 'format': 'json'})}"
    # LEGACY scrape of the embed page (Phase 4 replaces this with videos.list +
    # the IFrame player's onError as the final word).
    embed_url = f"https://www.youtube.com/embed/{urllib.parse.quote(video_id, safe='')}"
    default_thumb = _default_thumbnail(video_id)
    headers_embed = {**DEFAULT_HEADERS, "Referer": "http://127.0.0.1:8000/"}

    o_resp, e_resp = await asyncio.gather(
        client.get(oembed_url, headers=API_HEADERS),
        client.get(embed_url, headers=headers_embed),
        return_exceptions=True,
    )

    not_found = {
        "video_id": video_id,
        "title": f"YouTube Track ({video_id})",
        "channel_title": "YouTube Artist",
        "thumbnail_url": default_thumb,
        "embeddable": False,
        "status": "NOT_FOUND",
        "reason": "Video unavailable or does not allow oEmbed",
    }
    # Network errors, 429/5xx and garbled replies say nothing about the video itself.
    unavailable = {
        **not_found,
        "status": "UNAVAILABLE",
        "reason": "YouTube could not be reached; try again in a moment",
    }
    if isinstance(o_resp, BaseException):
        return unavailable, None
    if o_resp.status_code != 200:
        # 4xx from oEmbed is a definitive answer (missing, private, embedding off);
        # 429/5xx are transient and must not be cached.
        if o_resp.status_code in (400, 401, 403, 404):
            return not_found, EMBED_NEGATIVE_CACHE_TTL_SECONDS
        return unavailable, None

    try:
        o_data = o_resp.json()
        if not isinstance(o_data, dict):
            raise ValueError("unexpected oEmbed payload")
    except ValueError:
        return unavailable, None

    title = _clean_text(o_data.get("title")) or f"YouTube Track ({video_id})"
    channel_title = _clean_text(o_data.get("author_name")) or "YouTube Artist"
    thumbnail_url = _safe_thumbnail(o_data.get("thumbnail_url"), video_id)

    if isinstance(e_resp, BaseException) or e_resp.status_code != 200:
        return (
            {
                "video_id": video_id,
                "title": title,
                "channel_title": channel_title,
                "thumbnail_url": thumbnail_url,
                "embeddable": True,
                "status": "OEMBED_OK",
                "reason": None,
            },
            None,
        )

    playability = _parse_embed_playability(e_resp.text)
    ttl = None if playability["status"] in ("UNKNOWN", "PARSE_ERROR") else EMBED_CACHE_TTL_SECONDS
    return (
        {
            "video_id": video_id,
            "title": title,
            "channel_title": channel_title,
            "thumbnail_url": thumbnail_url,
            "embeddable": playability["embeddable"],
            "status": playability["status"],
            "reason": playability["reason"],
        },
        ttl,
    )


async def check_video_embeddability(
    video_id: str,
    client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    """
    Verify whether a YouTube video exists (via oEmbed) AND actually allows external
    IFrame embedding (by inspecting /embed/{video_id} previewPlayabilityStatus).

    Invalid ids never reach the network. Definitive results are cached in-process
    for EMBED_CACHE_TTL_SECONDS, and outbound checks are limited to
    MAX_CONCURRENT_OUTBOUND at a time.
    """
    if not is_valid_video_id(video_id):
        return _invalid_video_result(video_id)

    cached = _EMBED_CACHE.get(video_id)
    if cached is not None:
        return cached

    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=5.5)
    try:
        async with _outbound_semaphore():
            result, ttl = await _fetch_embeddability(video_id, client)
    finally:
        if owns_client:
            await client.aclose()

    if ttl is not None:
        _EMBED_CACHE.set(video_id, result, ttl)
    return result


async def fetch_youtube_metadata(video_id: str, custom_title: Optional[str] = None) -> Dict[str, Any]:
    """
    Fetch YouTube video title, channel name, and embeddability status.
    Nothing proxies or touches media streams; only public page metadata is read.
    """
    info = await check_video_embeddability(video_id)
    if custom_title and custom_title.strip():
        info["title"] = custom_title.strip()
    return info


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------
def _video_resource_to_result(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Map a Data API `videos` resource to our search/embeddability result shape."""
    vid = item.get("id")
    if not is_valid_video_id(vid):
        return None
    snippet = item.get("snippet") or {}
    status = item.get("status") or {}
    details = item.get("contentDetails") or {}

    thumbs = snippet.get("thumbnails") or {}
    thumb_url = None
    for size in ("high", "medium", "default"):
        t = thumbs.get(size)
        if isinstance(t, dict) and t.get("url"):
            thumb_url = t["url"]
            break

    reason: Optional[str] = None
    if status.get("embeddable") is not True:
        reason = "The owner does not allow embedding"
    elif status.get("privacyStatus") not in ("public", "unlisted"):
        reason = "Video is private"
    elif status.get("uploadStatus") in ("deleted", "failed", "rejected"):
        reason = "Video is unavailable"
    elif (details.get("contentRating") or {}).get("ytRating") == "ytAgeRestricted":
        reason = "Age-restricted videos cannot be embedded"

    return {
        "video_id": vid,
        "title": _clean_text(snippet.get("title")) or f"YouTube Track ({vid})",
        "channel_title": _clean_text(snippet.get("channelTitle")) or "YouTube Artist",
        "thumbnail_url": _safe_thumbnail(thumb_url, vid),
        "embeddable": reason is None,
        "status": "OK" if reason is None else "UNPLAYABLE",
        "reason": reason,
    }


async def _search_via_data_api(
    clean_q: str, max_results: int, api_key: str, client: httpx.AsyncClient
) -> List[Dict[str, Any]]:
    """search.list for candidates, then videos.list?part=status,contentDetails for
    embeddable/privacy/age status. Costs 101 quota units per call."""
    sem = _outbound_semaphore()
    search_params = {
        "part": "snippet",
        "type": "video",
        "videoEmbeddable": "true",
        "videoCategoryId": "10",
        "maxResults": str(min(max_results * 2, 25)),
        "q": clean_q,
        "key": api_key,
    }
    try:
        async with sem:
            resp = await client.get(YOUTUBE_API_SEARCH_URL, params=search_params, headers=API_HEADERS)
        if resp.status_code != 200:
            logger.warning("YouTube search.list failed with HTTP %s", resp.status_code)
            return []
        candidate_ids: List[str] = []
        for item in resp.json().get("items", []) or []:
            vid = (item.get("id") or {}).get("videoId") if isinstance(item, dict) else None
            if is_valid_video_id(vid) and vid not in candidate_ids:
                candidate_ids.append(vid)
        if not candidate_ids:
            return []

        video_params = {
            "part": "snippet,status,contentDetails",
            "id": ",".join(candidate_ids),
            "key": api_key,
        }
        async with sem:
            v_resp = await client.get(YOUTUBE_API_VIDEOS_URL, params=video_params, headers=API_HEADERS)
        if v_resp.status_code != 200:
            logger.warning("YouTube videos.list failed with HTTP %s", v_resp.status_code)
            return []
        by_id: Dict[str, Dict[str, Any]] = {}
        for item in v_resp.json().get("items", []) or []:
            if isinstance(item, dict):
                info = _video_resource_to_result(item)
                if info:
                    by_id[info["video_id"]] = info
    except (httpx.HTTPError, ValueError, AttributeError, TypeError) as exc:
        # Log only the exception type: the request URL carries the API key.
        logger.warning("YouTube Data API search failed: %s", type(exc).__name__)
        return []

    verified: List[Dict[str, Any]] = []
    for vid in candidate_ids:
        info = by_id.get(vid)
        if not info:
            continue
        _EMBED_CACHE.set(vid, info)
        if info["embeddable"]:
            verified.append(info)
            if len(verified) >= max_results:
                break
    return verified


async def _search_via_scrape_dev_only(
    clean_q: str, max_results: int, client: httpx.AsyncClient
) -> List[Dict[str, Any]]:
    """
    DEV-ONLY FALLBACK, used only when YOUTUBE_API_KEY is not set. Scrapes
    youtube.com/results with browser-like headers, which is against YouTube's ToS.
    Production deployments must set YOUTUBE_API_KEY. Removed in Phase 4.
    """
    candidate_ids: List[str] = []
    seen = set()
    limit = max(max_results * 2, 14)
    try:
        async with _outbound_semaphore():
            resp = await client.get(
                "https://www.youtube.com/results",
                params={"search_query": clean_q},
                headers=DEFAULT_HEADERS,
            )
    except httpx.HTTPError:
        return []
    if resp.status_code != 200:
        return []
    for match in re.finditer(r'"videoId":"([A-Za-z0-9_-]{11})"', resp.text):
        vid = match.group(1)
        if vid not in seen:
            seen.add(vid)
            candidate_ids.append(vid)
        if len(candidate_ids) >= limit:
            break
    if not candidate_ids:
        return []

    checks = await asyncio.gather(
        *(check_video_embeddability(vid, client=client) for vid in candidate_ids),
        return_exceptions=True,
    )
    verified: List[Dict[str, Any]] = []
    for item in checks:
        if isinstance(item, dict) and item.get("embeddable"):
            verified.append(item)
            if len(verified) >= max_results:
                break
    return verified


class SearchBudgetExceeded(Exception):
    """The daily YouTube Data API search budget is used up."""


# search.list costs 100 of the default 10,000 daily quota units; stop well before Google does.
_search_budget = {"day": "", "used": 0}


def _search_daily_cap() -> int:
    try:
        return max(0, int(os.environ.get("WEBJAM_SEARCH_DAILY_CAP", "80")))
    except ValueError:
        return 80


def _charge_search_budget() -> None:
    day = time.strftime("%Y-%m-%d", time.gmtime())
    if _search_budget["day"] != day:
        _search_budget["day"], _search_budget["used"] = day, 0
    if _search_budget["used"] >= _search_daily_cap():
        raise SearchBudgetExceeded()
    _search_budget["used"] += 1


def _search_cache_key(query: str, max_results: Any) -> Optional[Tuple[str, str, int]]:
    clean_q = (query or "").strip()[:MAX_SEARCH_QUERY_CHARS].strip()
    if not clean_q:
        return None
    try:
        max_results = int(max_results)
    except (TypeError, ValueError):
        max_results = 8
    max_results = max(1, min(max_results, MAX_SEARCH_RESULTS))
    api_key = os.environ.get("YOUTUBE_API_KEY", "").strip()
    return ("api" if api_key else "scrape", clean_q, max_results)


def cached_search_results(query: str, max_results: int = 8) -> Optional[List[Dict[str, Any]]]:
    """Results already cached for this search (no outbound request), else None."""
    key = _search_cache_key(query, max_results)
    if key is None:
        return []
    return _SEARCH_CACHE.get(key)


async def search_embeddable_youtube_songs(query: str, max_results: int = 8) -> List[Dict[str, Any]]:
    """
    Search YouTube for music videos and filter to those verified as embeddable.

    If YOUTUBE_API_KEY is set, uses only the YouTube Data API v3: `search.list`
    (`type=video`, `videoEmbeddable=true`, `videoCategoryId=10`) for candidates, then
    `videos.list?part=status,contentDetails` for embeddable/privacy/age status. It never
    falls back to scraping. Without a key, a DEV-ONLY scraping fallback is used.

    The query is capped at MAX_SEARCH_QUERY_CHARS; non-empty results are cached.
    """
    cache_key = _search_cache_key(query, max_results)
    if cache_key is None:
        return []
    _mode, clean_q, max_results = cache_key
    api_key = os.environ.get("YOUTUBE_API_KEY", "").strip()
    cached = _SEARCH_CACHE.get(cache_key)
    if cached is not None:
        return cached

    if api_key:
        _charge_search_budget()  # raises SearchBudgetExceeded
    async with httpx.AsyncClient(timeout=6.5) as client:
        if api_key:
            results = await _search_via_data_api(clean_q, max_results, api_key, client)
        else:
            results = await _search_via_scrape_dev_only(clean_q, max_results, client)

    if results:
        _SEARCH_CACHE.set(cache_key, results)
    return results


# ---------------------------------------------------------------------------
# Playlist import
# ---------------------------------------------------------------------------
def extract_playlist_id(text: str) -> Optional[str]:
    """Extract a YouTube playlist ID from a URL or raw playlist ID string."""
    if not text:
        return None
    s = text[:MAX_PARSE_CHARS].strip()
    # If the user pasted multiple lines of video URLs, treat as URL list unless it's a single playlist link
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    if len(lines) == 1:
        if RAW_PLAYLIST_ID_PATTERN.match(lines[0]):
            return lines[0]
        if "youtube.com/playlist" in lines[0] or ("list=" in lines[0] and "watch?v=" not in lines[0]):
            m = PLAYLIST_URL_PARAM_PATTERN.search(lines[0])
            if m:
                return m.group(1)
        # Also support watch?v=...&list=PL... when a single URL with list= is pasted
        m = PLAYLIST_URL_PARAM_PATTERN.search(lines[0])
        if m and m.group(1).startswith(("PL", "OLAK5uy_", "UU", "FL")):
            return m.group(1)
    return None


def _parse_youtube_channel_url(token: str) -> Optional[Dict[str, str]]:
    """
    Parse one YouTube channel URL token with urllib.parse (no backtracking regex).
    Supports:
      - youtube.com/@handle[/playlists|...]
      - youtube.com/channel/UC...[/playlists|...]
      - youtube.com/c/<slug>[/playlists|...]
      - youtube.com/user/<name>[/playlists|...]
      - legacy custom URLs: youtube.com/<slug>[/playlists|...]
    on youtube.com, www., m., music. hosts. Returns {kind, value, playlists_path, canonical_url} or None.
    """
    if not isinstance(token, str) or not token or len(token) > MAX_URL_TOKEN_CHARS:
        return None
    low = token.lower()
    if "://" in token:
        url_str = token
    elif low.startswith(("youtube.com/", "www.youtube.com/", "m.youtube.com/", "music.youtube.com/")):
        url_str = f"https://{token}"
    else:
        return None

    try:
        parsed = urllib.parse.urlsplit(url_str)
        if parsed.scheme.lower() not in ("http", "https"):
            return None
        host = (parsed.hostname or "").lower()
        if host not in _YOUTUBE_HOSTS:
            return None
        qs = urllib.parse.parse_qs(parsed.query, max_num_fields=50)
    except ValueError:
        return None

    if "v" in qs or "list" in qs:
        return None

    segments = [seg for seg in parsed.path.split("/") if seg]
    if not segments:
        return None

    first_raw = urllib.parse.unquote(segments[0]).strip()
    first_low = first_raw.lower()

    if first_raw.startswith("@"):
        if len(segments) > 2:
            return None
        if len(segments) == 2 and urllib.parse.unquote(segments[1]).strip().lower() not in _CHANNEL_TAB_SLUGS:
            return None
        if not _HANDLE_TOKEN_PATTERN.fullmatch(first_raw):
            return None
        encoded = urllib.parse.quote(first_raw, safe="@._-")
        return {
            "kind": "handle",
            "value": first_raw,
            "playlists_path": f"/{encoded}/playlists",
            "canonical_url": f"https://www.youtube.com/{encoded}",
        }

    if first_low == "channel":
        if len(segments) not in (2, 3):
            return None
        if len(segments) == 3 and urllib.parse.unquote(segments[2]).strip().lower() not in _CHANNEL_TAB_SLUGS:
            return None
        cid = urllib.parse.unquote(segments[1]).strip()
        if not _CHANNEL_ID_PATTERN.fullmatch(cid):
            return None
        return {
            "kind": "channel_id",
            "value": cid,
            "playlists_path": f"/channel/{cid}/playlists",
            "canonical_url": f"https://www.youtube.com/channel/{cid}",
        }

    if first_low in ("c", "user"):
        if len(segments) not in (2, 3):
            return None
        if len(segments) == 3 and urllib.parse.unquote(segments[2]).strip().lower() not in _CHANNEL_TAB_SLUGS:
            return None
        slug = urllib.parse.unquote(segments[1]).strip()
        if not _SAFE_CHANNEL_SLUG_PATTERN.fullmatch(slug):
            return None
        encoded = urllib.parse.quote(slug, safe="._-")
        return {
            "kind": "user" if first_low == "user" else "custom",
            "value": slug,
            "playlists_path": f"/{first_low}/{encoded}/playlists",
            "canonical_url": f"https://www.youtube.com/{first_low}/{encoded}",
        }

    # Legacy custom channel URL: youtube.com/<slug>[/<tab>]
    if len(segments) > 2:
        return None
    if len(segments) == 2 and urllib.parse.unquote(segments[1]).strip().lower() not in _CHANNEL_TAB_SLUGS:
        return None
    if first_low in _NON_CHANNEL_ROOT_PATHS:
        return None
    if first_low.endswith((".html", ".php", ".xml", ".txt", ".json", ".ico", ".js", ".css")):
        return None
    if len(first_raw) < 2 or not _SAFE_CHANNEL_SLUG_PATTERN.fullmatch(first_raw):
        return None
    if RAW_PLAYLIST_ID_PATTERN.match(first_raw):
        return None
    encoded = urllib.parse.quote(first_raw, safe="._-")
    return {
        "kind": "custom",
        "value": first_raw,
        "playlists_path": f"/{encoded}/playlists",
        "canonical_url": f"https://www.youtube.com/{encoded}",
    }


def extract_channel_ref(text: str) -> Optional[Dict[str, str]]:
    """
    Extract a single YouTube channel reference from a YouTube channel URL
    (or bare @handle / UC... channel ID). Returns None for playlists, videos,
    or multi-line inputs. Runs in linear time.
    """
    if not text or not isinstance(text, str):
        return None
    s = text[:MAX_PARSE_CHARS].strip()
    if not s:
        return None
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    if len(lines) != 1:
        return None
    line = lines[0]
    if len(line) > MAX_URL_TOKEN_CHARS:
        return None
    if RAW_PLAYLIST_ID_PATTERN.match(line) or extract_playlist_id(line):
        return None

    parsed = _parse_youtube_channel_url(line)
    if parsed:
        return parsed

    if _BARE_HANDLE_PATTERN.fullmatch(line):
        encoded = urllib.parse.quote(line, safe="@._-")
        return {
            "kind": "handle",
            "value": line,
            "playlists_path": f"/{encoded}/playlists",
            "canonical_url": f"https://www.youtube.com/{encoded}",
        }

    if _CHANNEL_ID_PATTERN.fullmatch(line):
        return {
            "kind": "channel_id",
            "value": line,
            "playlists_path": f"/channel/{line}/playlists",
            "canonical_url": f"https://www.youtube.com/channel/{line}",
        }

    return None


# `remastered[^)\]]*` swallows everything up to the closing bracket and is atomic, so it
# never overlaps with the `\s*` that follows (the old `remastered.*?\s*` was quadratic).
_MIGRATION_NOISE_PATTERN = re.compile(
    r"(\(|\[)\s*(official\s*(music\s*)?video|official\s*audio|lyric\s*video|hd|4k|hq|(?>remastered[^)\]]*)|visualizer)\s*(\)|\])",
    re.IGNORECASE,
)
MAX_MIGRATION_TITLE_CHARS = 300


def clean_migration_query(title: str, channel_title: str = "") -> str:
    """Build a clean search query to find embeddable alternatives for a restricted track."""
    title = (title or "")[:MAX_MIGRATION_TITLE_CHARS]
    channel_title = (channel_title or "")[:MAX_MIGRATION_TITLE_CHARS]
    cleaned = _MIGRATION_NOISE_PATTERN.sub("", title).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if " - " not in cleaned and channel_title and channel_title.lower() not in ("youtube", "youtube artist"):
        ch_clean = re.sub(r"\s*-\s*topic$", "", channel_title, flags=re.IGNORECASE).strip()
        ch_clean = re.sub(r"vevo$", "", ch_clean, flags=re.IGNORECASE).strip()
        if ch_clean and ch_clean.lower() not in cleaned.lower():
            return f"{ch_clean} - {cleaned}"
    return cleaned or title


def _extract_yt_initial_data(html_text: str) -> Optional[Dict[str, Any]]:
    """Safely parse ytInitialData JSON from YouTube HTML in linear time."""
    if not html_text:
        return None
    for marker in ("var ytInitialData = ", "var ytInitialData=", 'window["ytInitialData"] = '):
        idx = html_text.find(marker)
        if idx < 0:
            continue
        start = html_text.find("{", idx + len(marker))
        if start < 0 or start - (idx + len(marker)) > 16:
            continue
        end = html_text.find(";</script>", start)
        if end > start:
            try:
                data = json.loads(html_text[start:end])
                if isinstance(data, dict):
                    return data
            except ValueError:
                pass
        try:
            data, _ = json.JSONDecoder().raw_decode(html_text, start)
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
    return None


def _extract_ytcfg_values(html_text: str) -> Tuple[str, str]:
    api_key = ""
    client_ver = "2.20250101.00.00"
    m_key = re.search(r'"INNERTUBE_API_KEY"\s*:\s*"([A-Za-z0-9_-]{10,120})"', html_text)
    if m_key:
        api_key = m_key.group(1)
    m_ver = re.search(r'"(?:INNERTUBE_CLIENT_VERSION|clientVersion)"\s*:\s*"([0-9.]{3,32})"', html_text)
    if m_ver:
        client_ver = m_ver.group(1)
    return api_key, client_ver


def _text_from_runs_or_simple(val: Any) -> str:
    if isinstance(val, str):
        return val
    if not isinstance(val, dict):
        return ""
    if isinstance(val.get("content"), str):
        return val["content"]
    if isinstance(val.get("simpleText"), str):
        return val["simpleText"]
    runs = val.get("runs")
    if isinstance(runs, list):
        return "".join(r.get("text", "") for r in runs if isinstance(r, dict))
    return ""


def _parse_video_count_text(val: Any) -> Optional[int]:
    if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
        return val
    txt = _text_from_runs_or_simple(val).strip()
    if not txt:
        return None
    if "no video" in txt.lower():
        return 0
    m = re.search(r"(\d[\d,]*)", txt)
    if not m:
        return None
    try:
        return int(m.group(1).replace(",", ""))
    except ValueError:
        return None


def _pick_thumbnail_from_sources(sources: Any) -> str:
    if not isinstance(sources, list):
        return ""
    # Prefer the largest valid .ytimg.com source URL.
    for src in reversed(sources):
        if isinstance(src, dict):
            url = _safe_playlist_thumbnail(src.get("url"))
            if url:
                return url
    return ""


def _find_playlists_tab_root(data: Dict[str, Any]) -> Any:
    for key in ("twoColumnBrowseResultsRenderer", "singleColumnBrowseResultsRenderer"):
        tabs = (data.get("contents") or {}).get(key, {}).get("tabs")
        if isinstance(tabs, list) and tabs:
            for tab in tabs:
                tr = tab.get("tabRenderer") if isinstance(tab, dict) else None
                if isinstance(tr, dict) and tr.get("selected"):
                    return tr.get("content", tr)
            for tab in tabs:
                tr = tab.get("tabRenderer") if isinstance(tab, dict) else None
                if isinstance(tr, dict):
                    ep_url = (
                        (tr.get("endpoint") or {}).get("commandMetadata", {}).get("webCommandMetadata", {}).get("url", "")
                    )
                    if ep_url.endswith("/playlists") or (tr.get("title") or "").lower() == "playlists":
                        return tr.get("content", tr)
    return data


def _extract_channel_playlists_from_initial_data(data: Any) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    Walk YouTube's ytInitialData (or /youtubei/v1/browse continuation JSON)
    and return (public_playlists, next_continuation_token).
    Supports modern `lockupViewModel` as well as `gridPlaylistRenderer` and
    classic `playlistRenderer`.
    """
    playlists: List[Dict[str, Any]] = []
    seen = set()
    continuation_token: Optional[str] = None
    root = _find_playlists_tab_root(data) if isinstance(data, dict) else data

    def add_playlist(
        pid: Any,
        title: str,
        item_count: Optional[int],
        thumb_url: str,
        fallback_vid: str = "",
    ) -> None:
        if not isinstance(pid, str) or not _CHANNEL_PLAYLIST_ID_PATTERN.fullmatch(pid):
            return
        if pid in seen:
            return
        seen.add(pid)
        safe_thumb = _safe_playlist_thumbnail(thumb_url, fallback_vid)
        playlists.append(
            {
                "id": pid,
                "title": _clean_text(title) or f"Playlist ({pid})",
                "item_count": item_count,
                "thumbnail_url": safe_thumb,
                "url": "https://www.youtube.com/playlist?" + urllib.parse.urlencode({"list": pid}),
            }
        )

    def walk(node: Any) -> None:
        nonlocal continuation_token
        if isinstance(node, dict):
            if "lockupViewModel" in node and isinstance(node["lockupViewModel"], dict):
                lvm = node["lockupViewModel"]
                ctype = str(lvm.get("contentType") or "")
                pid = lvm.get("contentId")
                if (not ctype and isinstance(pid, str) and pid.startswith(("PL", "OLAK5uy_"))) or (
                    "PLAYLIST" in ctype
                ):
                    meta_vm = (lvm.get("metadata") or {}).get("lockupMetadataViewModel") or {}
                    title = _text_from_runs_or_simple(meta_vm.get("title"))
                    content_img = lvm.get("contentImage") or {}
                    thumb_vm = (
                        (content_img.get("collectionThumbnailViewModel") or {}).get("primaryThumbnail") or content_img
                    ).get("thumbnailViewModel") or {}
                    sources = (thumb_vm.get("image") or {}).get("sources")
                    thumb_url = _pick_thumbnail_from_sources(sources)

                    fallback_vid = ""
                    watch_ep = (
                        ((lvm.get("itemPlayback") or {}).get("inlinePlayerData") or {})
                        .get("onSelect", {})
                        .get("innertubeCommand", {})
                        .get("watchEndpoint")
                    )
                    if not isinstance(watch_ep, dict):
                        watch_ep = (
                            ((lvm.get("rendererContext") or {}).get("commandContext") or {})
                            .get("onTap", {})
                            .get("innertubeCommand", {})
                            .get("watchEndpoint")
                        )
                    if isinstance(watch_ep, dict) and is_valid_video_id(watch_ep.get("videoId")):
                        fallback_vid = watch_ep["videoId"]

                    item_count: Optional[int] = None
                    for ov in thumb_vm.get("overlays") or []:
                        if not isinstance(ov, dict):
                            continue
                        badges = (ov.get("thumbnailOverlayBadgeViewModel") or {}).get("thumbnailBadges") or []
                        for badge in badges:
                            bvm = badge.get("thumbnailBadgeViewModel") if isinstance(badge, dict) else None
                            if isinstance(bvm, dict) and bvm.get("text"):
                                parsed_cnt = _parse_video_count_text(bvm.get("text"))
                                if parsed_cnt is not None:
                                    item_count = parsed_cnt
                                    break
                        if item_count is not None:
                            break

                    add_playlist(pid, title, item_count, thumb_url, fallback_vid)
                    return

            if "gridPlaylistRenderer" in node and isinstance(node["gridPlaylistRenderer"], dict):
                gpr = node["gridPlaylistRenderer"]
                pid = gpr.get("playlistId")
                title = _text_from_runs_or_simple(gpr.get("title"))
                cnt = _parse_video_count_text(gpr.get("videoCountText"))
                if cnt is None:
                    cnt = _parse_video_count_text(gpr.get("videoCountShortText"))
                sources = (gpr.get("thumbnail") or {}).get("thumbnails")
                thumb_url = _pick_thumbnail_from_sources(sources)
                add_playlist(pid, title, cnt, thumb_url)
                return

            if "playlistRenderer" in node and isinstance(node["playlistRenderer"], dict):
                pr = node["playlistRenderer"]
                pid = pr.get("playlistId")
                title = _text_from_runs_or_simple(pr.get("title"))
                cnt = _parse_video_count_text(pr.get("videoCount"))
                if cnt is None:
                    cnt = _parse_video_count_text(pr.get("videoCountText"))
                thumb_url = ""
                for th_entry in pr.get("thumbnails") or []:
                    if isinstance(th_entry, dict):
                        thumb_url = _pick_thumbnail_from_sources(th_entry.get("thumbnails"))
                        if thumb_url:
                            break
                if not thumb_url:
                    thumb_url = _pick_thumbnail_from_sources((pr.get("thumbnail") or {}).get("thumbnails"))
                add_playlist(pid, title, cnt, thumb_url)
                return

            if "continuationCommand" in node and isinstance(node["continuationCommand"], dict):
                tok = node["continuationCommand"].get("token")
                if isinstance(tok, str) and 0 < len(tok) <= MAX_URL_TOKEN_CHARS:
                    continuation_token = tok

            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for elem in node:
                walk(elem)

    walk(root)
    return playlists, continuation_token


def _channel_error_from_initial_data(data: Dict[str, Any]) -> bool:
    for alert in data.get("alerts") or []:
        ar = alert.get("alertRenderer") if isinstance(alert, dict) else None
        if isinstance(ar, dict) and str(ar.get("type") or "").upper() == "ERROR":
            return True
    return False


async def _fetch_channel_public_playlists_api(
    ref: Dict[str, str],
    api_key: str,
    client: httpx.AsyncClient,
    max_playlists: int,
) -> Dict[str, Any]:
    """Fetch a channel's public playlists via the YouTube Data API v3 (honest API_HEADERS)."""
    sem = _outbound_semaphore()

    async def lookup_channel(params: Dict[str, str]) -> Optional[Dict[str, Any]]:
        try:
            async with sem:
                resp = await client.get(
                    YOUTUBE_API_CHANNELS_URL,
                    params={**params, "part": "snippet", "key": api_key},
                    headers=API_HEADERS,
                )
        except httpx.HTTPError as exc:
            logger.warning("YouTube Data API channels.list failed: %s", type(exc).__name__)
            raise httpx.HTTPError("YouTube could not be reached") from None

        if resp.status_code == 200:
            items = resp.json().get("items") or []
            return items[0] if items and isinstance(items[0], dict) else None
        logger.warning("YouTube Data API channels.list failed with HTTP %s", resp.status_code)
        if resp.status_code in (429, 500, 502, 503, 504):
            raise httpx.HTTPError("YouTube returned a temporary error")
        raise ValueError("YouTube did not return that channel's playlists right now.")

    channel_item: Optional[Dict[str, Any]] = None
    kind, val = ref["kind"], ref["value"]
    if kind == "channel_id":
        channel_item = await lookup_channel({"id": val})
    elif kind == "handle":
        channel_item = await lookup_channel({"forHandle": val})
    elif kind == "user":
        channel_item = await lookup_channel({"forUsername": val})
        if channel_item is None:
            channel_item = await lookup_channel({"forHandle": f"@{val}"})
    else:
        channel_item = await lookup_channel({"forHandle": f"@{val}"})
        if channel_item is None:
            channel_item = await lookup_channel({"forUsername": val})

    if not channel_item or not isinstance(channel_item.get("id"), str):
        raise ValueError("Could not find that YouTube channel. Check the link and try again.")

    channel_id = channel_item["id"]
    snippet = channel_item.get("snippet") or {}
    channel_title = _clean_text(snippet.get("title")) or val
    channel_url = (
        f"https://www.youtube.com/channel/{urllib.parse.quote(channel_id, safe='')}"
        if kind != "handle"
        else ref["canonical_url"]
    )

    playlists: List[Dict[str, Any]] = []
    seen = set()
    page_token = ""
    for _ in range(3):
        remaining = max_playlists - len(playlists)
        if remaining <= 0:
            break
        params: Dict[str, str] = {
            "part": "snippet,contentDetails,status",
            "channelId": channel_id,
            "maxResults": str(min(50, remaining)),
            "key": api_key,
        }
        if page_token:
            params["pageToken"] = page_token
        try:
            async with sem:
                resp = await client.get(YOUTUBE_API_PLAYLISTS_URL, params=params, headers=API_HEADERS)
        except httpx.HTTPError as exc:
            logger.warning("YouTube Data API playlists.list failed: %s", type(exc).__name__)
            if playlists:
                break
            raise httpx.HTTPError("YouTube could not be reached") from None

        if resp.status_code != 200:
            logger.warning("YouTube Data API playlists.list failed with HTTP %s", resp.status_code)
            if playlists:
                break
            if resp.status_code in (429, 500, 502, 503, 504):
                raise httpx.HTTPError("YouTube returned a temporary error")
            raise ValueError("YouTube did not return that channel's playlists right now.")

        payload = resp.json()
        for item in payload.get("items") or []:
            if not isinstance(item, dict):
                continue
            pid = item.get("id")
            if not isinstance(pid, str) or not _CHANNEL_PLAYLIST_ID_PATTERN.fullmatch(pid) or pid in seen:
                continue
            privacy = (item.get("status") or {}).get("privacyStatus", "public")
            if privacy and privacy != "public":
                continue
            seen.add(pid)
            psnip = item.get("snippet") or {}
            details = item.get("contentDetails") or {}
            thumbs = psnip.get("thumbnails") or {}
            raw_thumb = ""
            for size in ("high", "medium", "standard", "default"):
                t = thumbs.get(size)
                if isinstance(t, dict) and t.get("url"):
                    raw_thumb = t["url"]
                    break
            raw_count = details.get("itemCount")
            item_count = int(raw_count) if isinstance(raw_count, int) and raw_count >= 0 else None
            playlists.append(
                {
                    "id": pid,
                    "title": _clean_text(psnip.get("title")) or f"Playlist ({pid})",
                    "item_count": item_count,
                    "thumbnail_url": _safe_playlist_thumbnail(raw_thumb),
                    "url": "https://www.youtube.com/playlist?" + urllib.parse.urlencode({"list": pid}),
                }
            )
        page_token = payload.get("nextPageToken") or ""
        if not page_token:
            break

    return {
        "channel_id": channel_id,
        "channel_title": channel_title,
        "channel_url": channel_url,
        "playlists": playlists[:max_playlists],
    }


async def _fetch_channel_public_playlists_scrape(
    ref: Dict[str, str],
    client: httpx.AsyncClient,
    max_playlists: int,
) -> Dict[str, Any]:
    """Fetch public playlists by loading https://www.youtube.com/<channel>/playlists HTML."""
    url = f"https://www.youtube.com{ref['playlists_path']}"
    async with _outbound_semaphore():
        resp = await client.get(url, headers=DEFAULT_HEADERS)

    if resp.status_code == 404:
        raise ValueError("Could not find that YouTube channel. Check the link and try again.")
    if resp.status_code == 429 or resp.status_code >= 500:
        raise httpx.HTTPError(f"YouTube returned HTTP {resp.status_code}")
    if resp.status_code != 200:
        raise ValueError("Could not find that YouTube channel. Check the link and try again.")

    data = _extract_yt_initial_data(resp.text)
    if not data:
        raise ValueError("Could not read playlists from that YouTube channel.")

    if _channel_error_from_initial_data(data):
        raise ValueError("Could not find that YouTube channel. Check the link and try again.")

    meta = (data.get("metadata") or {}).get("channelMetadataRenderer") or {}
    header = data.get("header") or {}
    header_title = (
        (header.get("pageHeaderRenderer") or {}).get("pageTitle")
        or (header.get("c4TabbedHeaderRenderer") or {}).get("title")
        or ""
    )
    channel_title = _clean_text(meta.get("title")) or _clean_text(header_title)
    channel_id = meta.get("externalId") if isinstance(meta.get("externalId"), str) else ""

    playlists, continuation = _extract_channel_playlists_from_initial_data(data)

    if not channel_title and not channel_id and not playlists:
        raise ValueError("Could not find that YouTube channel. Check the link and try again.")

    # Paginate additional public playlists if the page supplied an InnerTube continuation.
    if continuation and len(playlists) < max_playlists:
        innertube_key, client_ver = _extract_ytcfg_values(resp.text)
        seen = {p["id"] for p in playlists}
        pages = 0
        while continuation and innertube_key and len(playlists) < max_playlists and pages < 3:
            pages += 1
            try:
                async with _outbound_semaphore():
                    c_resp = await client.post(
                        YOUTUBE_BROWSE_URL,
                        params={"key": innertube_key},
                        headers={**DEFAULT_HEADERS, "Content-Type": "application/json"},
                        json={
                            "context": {"client": {"clientName": "WEB", "clientVersion": client_ver}},
                            "continuation": continuation,
                        },
                    )
                if c_resp.status_code != 200:
                    break
                c_data = c_resp.json()
                more, continuation = _extract_channel_playlists_from_initial_data(c_data)
                added_any = False
                for pl in more:
                    if pl["id"] not in seen:
                        seen.add(pl["id"])
                        playlists.append(pl)
                        added_any = True
                if not added_any:
                    break
            except Exception:
                break

    channel_url = ref["canonical_url"]
    if _CHANNEL_ID_PATTERN.fullmatch(channel_id) and ref["kind"] == "channel_id":
        channel_url = f"https://www.youtube.com/channel/{channel_id}"

    return {
        "channel_id": channel_id,
        "channel_title": channel_title or ref["value"],
        "channel_url": channel_url,
        "playlists": playlists[:max_playlists],
    }


async def fetch_channel_public_playlists(
    channel_input: str,
    max_playlists: int = MAX_CHANNEL_PLAYLISTS,
) -> Dict[str, Any]:
    """Resolve a YouTube channel link and return its public playlists."""
    ref = extract_channel_ref(channel_input)
    if not ref:
        raise ValueError("Please provide a valid YouTube channel link.")

    cap = max(1, min(int(max_playlists), 150))
    api_key = os.environ.get("YOUTUBE_API_KEY", "").strip()
    cache_key = ("api" if api_key else "scrape", ref["canonical_url"].lower(), cap)
    cached = _CHANNEL_PLAYLISTS_CACHE.get(cache_key)
    if cached is not None:
        return cached

    async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
        if api_key:
            result = await _fetch_channel_public_playlists_api(ref, api_key, client, cap)
        else:
            result = await _fetch_channel_public_playlists_scrape(ref, client, cap)

    _CHANNEL_PLAYLISTS_CACHE.set(cache_key, result)
    return result


def _extract_playlist_items_from_initial_data(data: Any) -> List[Dict[str, Any]]:
    """
    Walk ytInitialData to extract ordered playlist tracks from either
    YouTube's modern `lockupViewModel` or classic `playlistVideoRenderer`.
    """
    items: List[Dict[str, Any]] = []
    seen = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if "lockupViewModel" in node and isinstance(node["lockupViewModel"], dict):
                lvm = node["lockupViewModel"]
                vid = lvm.get("contentId")
                ctype = lvm.get("contentType", "")
                if is_valid_video_id(vid) and (not ctype or "VIDEO" in ctype):
                    meta_vm = lvm.get("metadata", {}).get("lockupMetadataViewModel", {})
                    title = meta_vm.get("title", {}).get("content") or ""
                    channel = ""
                    rows = (
                        meta_vm.get("metadata", {})
                        .get("contentMetadataViewModel", {})
                        .get("metadataRows", [])
                    )
                    if rows and isinstance(rows, list):
                        parts = rows[0].get("metadataParts", [])
                        if parts and isinstance(parts, list):
                            channel = parts[0].get("text", {}).get("content") or ""
                    if vid not in seen:
                        seen.add(vid)
                        items.append(
                            {
                                "video_id": vid,
                                "title": _clean_text(title) or f"YouTube Track ({vid})",
                                "channel_title": _clean_text(channel) or "YouTube Artist",
                                "start_seconds": None,
                                "end_seconds": None,
                            }
                        )
            elif "playlistVideoRenderer" in node and isinstance(node["playlistVideoRenderer"], dict):
                pvr = node["playlistVideoRenderer"]
                vid = pvr.get("videoId")
                if is_valid_video_id(vid):
                    title_runs = pvr.get("title", {}).get("runs", [])
                    title = (
                        title_runs[0].get("text")
                        if title_runs
                        else pvr.get("title", {}).get("simpleText", "")
                    )
                    byline_runs = pvr.get("shortBylineText", {}).get("runs", [])
                    channel = byline_runs[0].get("text") if byline_runs else ""
                    if vid not in seen:
                        seen.add(vid)
                        items.append(
                            {
                                "video_id": vid,
                                "title": _clean_text(title) or f"YouTube Track ({vid})",
                                "channel_title": _clean_text(channel) or "YouTube Artist",
                                "start_seconds": None,
                                "end_seconds": None,
                            }
                        )
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for elem in node:
                walk(elem)

    walk(data)
    return items


async def inspect_youtube_playlist_or_urls(
    source_input: str, max_tracks: int = 30
) -> Dict[str, Any]:
    """
    Parse a YouTube playlist URL/ID, a YouTube channel link, or a batch of
    YouTube video URLs/IDs:
      - If a channel link is given, fetch and return its public playlists.
      - Otherwise, verify embeddability for each track in parallel and return
        an inspection report ready for the Import sheet.
    """
    raw = (source_input or "")[:MAX_PARSE_CHARS].strip()
    if not raw:
        raise ValueError("Please provide a YouTube playlist URL, channel link, or list of video links.")

    playlist_id = extract_playlist_id(raw)
    if not playlist_id:
        channel_ref = extract_channel_ref(raw)
        if channel_ref:
            channel_data = await fetch_channel_public_playlists(raw)
            playlists = channel_data.get("playlists") or []
            if not playlists:
                who = channel_data.get("channel_title") or channel_ref["value"]
                raise ValueError(
                    f"No public playlists were found for {who}. "
                    "Make sure the channel has playlists set to Public."
                )
            return {
                "source_type": "youtube_channel",
                "channel_id": channel_data.get("channel_id") or "",
                "channel_title": channel_data.get("channel_title") or channel_ref["value"],
                "channel_url": channel_data.get("channel_url") or channel_ref["canonical_url"],
                "title": channel_data.get("channel_title") or channel_ref["value"],
                "total_playlists": len(playlists),
                "playlists": playlists,
                "tracks": [],
            }

    playlist_title = ""
    playlist_description = ""
    raw_tracks: List[Dict[str, Any]] = []

    async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
        if playlist_id:
            pl_url = "https://www.youtube.com/playlist?" + urllib.parse.urlencode({"list": playlist_id})
            async with _outbound_semaphore():
                resp = await client.get(pl_url, headers=DEFAULT_HEADERS)
            if resp.status_code == 200:
                data = _extract_yt_initial_data(resp.text)
                if data:
                    meta = data.get("metadata", {}).get("playlistMetadataRenderer", {})
                    playlist_title = _clean_text(meta.get("title"))
                    playlist_description = meta.get("description") or ""
                    if not isinstance(playlist_description, str):
                        playlist_description = ""
                    raw_tracks = _extract_playlist_items_from_initial_data(data)

                if not raw_tracks:
                    seen_ids = set()
                    for match in re.finditer(r'"videoId":"([A-Za-z0-9_-]{11})"', resp.text):
                        vid = match.group(1)
                        if vid not in seen_ids:
                            seen_ids.add(vid)
                            raw_tracks.append(
                                {
                                    "video_id": vid,
                                    "title": "",
                                    "channel_title": "",
                                    "start_seconds": None,
                                    "end_seconds": None,
                                }
                            )
                            if len(raw_tracks) >= MAX_PARSED_ENTRIES:
                                break

        if not raw_tracks:
            entries = extract_video_entries(raw)
            for e in entries:
                raw_tracks.append(
                    {
                        "video_id": e["video_id"],
                        "title": "",
                        "channel_title": "",
                        "start_seconds": e.get("start_seconds"),
                        "end_seconds": e.get("end_seconds"),
                    }
                )

        if not raw_tracks:
            raise ValueError(
                "Could not find any public tracks in that YouTube playlist, channel, or link input. "
                "Make sure the playlist visibility is Public or Unlisted."
            )

        capped_tracks = raw_tracks[: max(1, min(max_tracks, 50))]
        sem = asyncio.Semaphore(10)

        async def verify_one(item: Dict[str, Any]) -> Dict[str, Any]:
            async with sem:
                info = await check_video_embeddability(item["video_id"], client=client)
                # Preserve scraped playlist title/channel if oEmbed returned a generic fallback
                title = info.get("title") or ""
                if (not title or title.startswith("YouTube Track (")) and item.get("title"):
                    title = item["title"]
                channel = info.get("channel_title") or ""
                if (not channel or channel == "YouTube Artist") and item.get("channel_title"):
                    channel = item["channel_title"]
                return {
                    "video_id": item["video_id"],
                    "title": title or f"YouTube Track ({item['video_id']})",
                    "channel_title": channel or "YouTube Artist",
                    "thumbnail_url": info.get("thumbnail_url") or _default_thumbnail(item["video_id"]),
                    "embeddable": bool(info.get("embeddable")),
                    "status": info.get("status", "UNKNOWN"),
                    "reason": info.get("reason"),
                    "start_seconds": item.get("start_seconds"),
                    "end_seconds": item.get("end_seconds"),
                    "suggested_query": clean_migration_query(
                        title or item.get("title") or item["video_id"],
                        channel or item.get("channel_title") or "",
                    ),
                }

        verified_tracks = await asyncio.gather(*(verify_one(t) for t in capped_tracks))

    embeddable_count = sum(1 for t in verified_tracks if t["embeddable"])
    non_embeddable_count = len(verified_tracks) - embeddable_count

    return {
        "source_type": "youtube_playlist" if playlist_id else "url_list",
        "youtube_playlist_id": playlist_id,
        "title": playlist_title or ("Imported YouTube Playlist" if playlist_id else "Imported Crate"),
        "description": playlist_description
        or (f"Imported from YouTube playlist {playlist_id}" if playlist_id else "Imported into Webjam."),
        "total_tracks": len(verified_tracks),
        "embeddable_count": embeddable_count,
        "non_embeddable_count": non_embeddable_count,
        "tracks": list(verified_tracks),
    }
