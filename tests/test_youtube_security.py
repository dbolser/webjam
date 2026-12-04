"""Security regressions for app/youtube.py (Phase 0 items #5, #6, #8, #19).

All outbound HTTP is mocked with httpx.MockTransport; nothing touches the network.
"""
import asyncio
import json
import time

import httpx
import pytest

from app import youtube

VID = "dQw4w9WgXcQ"
VID2 = "0PsOJ_fRckg"
VID3 = "TNsSBhl_2LI"
HONEST_UA = "Webjam/0.1 (+https://github.com/dbolser/webjam)"


@pytest.fixture(autouse=True)
def _fresh_caches(monkeypatch):
    youtube.clear_youtube_caches()
    monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)
    yield
    youtube.clear_youtube_caches()


def _embed_html(status="OK", reason=None):
    inner = json.dumps({"previewPlayabilityStatus": {"status": status, "reason": reason}})
    escaped = json.dumps(inner)[1:-1]
    return f'<html><script>var x = {{"embedded_player_response":"{escaped}"}};</script></html>'


class FakeYouTube:
    """Records every request and answers like oEmbed / embed / Data API would."""

    def __init__(self, oembed_status=200, embed_status="OK", delay=0.0, api_status=200, videos=None):
        self.requests = []
        self.oembed_status = oembed_status
        self.embed_status = embed_status
        self.delay = delay
        self.api_status = api_status
        self.videos = videos or {}
        self.in_flight_oembed = 0
        self.max_in_flight_oembed = 0

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if host == "www.youtube.com" and path == "/oembed":
            self.in_flight_oembed += 1
            self.max_in_flight_oembed = max(self.max_in_flight_oembed, self.in_flight_oembed)
            try:
                if self.delay:
                    await asyncio.sleep(self.delay)
                if self.oembed_status != 200:
                    return httpx.Response(self.oembed_status, text="nope")
                return httpx.Response(
                    200,
                    json={
                        "title": "Real Title",
                        "author_name": "Real Channel",
                        "thumbnail_url": "https://i.ytimg.com/vi/x/hqdefault.jpg",
                    },
                )
            finally:
                self.in_flight_oembed -= 1
        if host == "www.youtube.com" and path.startswith("/embed/"):
            return httpx.Response(200, text=_embed_html(self.embed_status))
        if host == "www.youtube.com" and path == "/results":
            body = "".join(f'"videoId":"{v}",' for v in (VID, VID2))
            return httpx.Response(200, text=body)
        if host == "www.googleapis.com" and path == "/youtube/v3/search":
            if self.api_status != 200:
                return httpx.Response(self.api_status, json={"error": {"message": "quotaExceeded"}})
            items = [{"id": {"kind": "youtube#video", "videoId": v}} for v in self.videos]
            items.append({"id": {"videoId": "bad id with spaces"}})
            return httpx.Response(200, json={"items": items})
        if host == "www.googleapis.com" and path == "/youtube/v3/videos":
            ids = request.url.params["id"].split(",")
            return httpx.Response(200, json={"items": [self.videos[i] for i in ids if i in self.videos]})
        if host == "www.googleapis.com" and path == "/youtube/v3/channels":
            if self.api_status != 200:
                return httpx.Response(self.api_status, json={"error": {"message": "quotaExceeded"}})
            handle = request.url.params.get("forHandle")
            cid = request.url.params.get("id")
            uname = request.url.params.get("forUsername")
            if cid == "UC3I2GFN_F8WudD_2jUZbojA" or handle in ("@KEXP", "@kexp") or uname == "kexpradio":
                return httpx.Response(200, json={"items": [{"id": "UC3I2GFN_F8WudD_2jUZbojA", "snippet": {"title": "KEXP"}}]})
            if handle == "@empty":
                return httpx.Response(200, json={"items": [{"id": "UC0000000000000000000000", "snippet": {"title": "Empty Chan"}}]})
            return httpx.Response(200, json={"items": []})
        if host == "www.googleapis.com" and path == "/youtube/v3/playlists":
            if self.api_status != 200:
                return httpx.Response(self.api_status, json={"error": {"message": "quotaExceeded"}})
            cid = request.url.params.get("channelId")
            if cid == "UC0000000000000000000000":
                return httpx.Response(200, json={"items": []})
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "PL11111111111",
                            "snippet": {
                                "title": "Public API Mix",
                                "thumbnails": {"high": {"url": f"https://i.ytimg.com/vi/{VID}/hqdefault.jpg"}},
                            },
                            "contentDetails": {"itemCount": 12},
                            "status": {"privacyStatus": "public"},
                        },
                        {
                            "id": "PL22222222222",
                            "snippet": {
                                "title": "Secret Mix",
                                "thumbnails": {"high": {"url": "https://evil.example/thumb.jpg"}},
                            },
                            "contentDetails": {"itemCount": 4},
                            "status": {"privacyStatus": "private"},
                        },
                        {
                            "id": "PL33333333333",
                            "snippet": {
                                "title": "Untrusted Thumb Mix",
                                "thumbnails": {"high": {"url": "https://evil.example/thumb.jpg"}},
                            },
                            "contentDetails": {"itemCount": 7},
                            "status": {"privacyStatus": "public"},
                        },
                    ]
                },
            )
        if host == "www.youtube.com" and path.startswith("/playlist"):
            pl_id = request.url.params.get("list")
            if pl_id == "PLVkZCaO56dXU":
                init = {
                    "metadata": {"playlistMetadataRenderer": {"title": "AXEAN Festival 2026", "description": "Live sessions"}},
                    "contents": {
                        "twoColumnBrowseResultsRenderer": {
                            "tabs": [
                                {
                                    "tabRenderer": {
                                        "selected": True,
                                        "content": {
                                            "sectionListRenderer": {
                                                "contents": [
                                                    {
                                                        "playlistVideoRenderer": {
                                                            "videoId": VID,
                                                            "title": {"runs": [{"text": "Track 1"}]},
                                                            "shortBylineText": {"runs": [{"text": "Artist 1"}]},
                                                        }
                                                    }
                                                ]
                                            }
                                        },
                                    }
                                }
                            ]
                        }
                    },
                }
                return httpx.Response(200, text=f"<html><script>var ytInitialData = {json.dumps(init)};</script></html>")
            return httpx.Response(404, text="not found")
        if host == "www.youtube.com" and path.endswith("/playlists"):
            if path in ("/@missing/playlists", "/c/missing/playlists"):
                return httpx.Response(404, text="not found")
            if path == "/channel/UC25uH5w1iX-7W0n9X_iX5wQ/playlists":
                init = {
                    "alerts": [{"alertRenderer": {"type": "ERROR", "text": {"simpleText": "This channel does not exist."}}}]
                }
                return httpx.Response(200, text=f"<html><script>var ytInitialData = {json.dumps(init)};</script></html>")
            if path == "/@empty/playlists":
                init = {
                    "metadata": {"channelMetadataRenderer": {"title": "Empty Chan", "externalId": "UC0000000000000000000000"}},
                    "contents": {"twoColumnBrowseResultsRenderer": {"tabs": [{"tabRenderer": {"title": "Playlists", "selected": True, "content": {}}}]}},
                }
                return httpx.Response(200, text=f"<html><script>var ytInitialData = {json.dumps(init)};</script></html>")
            init = {
                "metadata": {
                    "channelMetadataRenderer": {
                        "title": "KEXP",
                        "externalId": "UC3I2GFN_F8WudD_2jUZbojA",
                        "vanityChannelUrl": "http://www.youtube.com/@kexp",
                    }
                },
                "contents": {
                    "twoColumnBrowseResultsRenderer": {
                        "tabs": [
                            {"tabRenderer": {"title": "Home", "selected": False}},
                            {
                                "tabRenderer": {
                                    "title": "Playlists",
                                    "selected": True,
                                    "content": {
                                        "items": [
                                            {
                                                "lockupViewModel": {
                                                    "contentId": "PLVkZCaO56dXU",
                                                    "contentType": "LOCKUP_CONTENT_TYPE_PLAYLIST",
                                                    "metadata": {"lockupMetadataViewModel": {"title": {"content": "AXEAN Festival 2026"}}},
                                                    "contentImage": {
                                                        "collectionThumbnailViewModel": {
                                                            "primaryThumbnail": {
                                                                "thumbnailViewModel": {
                                                                    "image": {"sources": [{"url": f"https://i.ytimg.com/vi/{VID}/hqdefault.jpg"}]},
                                                                    "overlays": [
                                                                        {
                                                                            "thumbnailOverlayBadgeViewModel": {
                                                                                "thumbnailBadges": [
                                                                                    {"thumbnailBadgeViewModel": {"text": "12 videos"}}
                                                                                ]
                                                                            }
                                                                        }
                                                                    ],
                                                                }
                                                            }
                                                        }
                                                    },
                                                }
                                            },
                                            {
                                                "gridPlaylistRenderer": {
                                                    "playlistId": "PLClassic12345",
                                                    "title": {"runs": [{"text": "Classic Grid Mix"}]},
                                                    "videoCountText": {"runs": [{"text": "1 video"}]},
                                                    "thumbnail": {"thumbnails": [{"url": "https://evil.example/bad.jpg"}]},
                                                }
                                            },
                                            {
                                                "lockupViewModel": {
                                                    "contentId": VID,
                                                    "contentType": "LOCKUP_CONTENT_TYPE_VIDEO",
                                                    "metadata": {"lockupMetadataViewModel": {"title": {"content": "Not a playlist"}}},
                                                }
                                            },
                                            {
                                                "continuationItemRenderer": {
                                                    "continuationEndpoint": {
                                                        "continuationCommand": {"token": "PAGE2_TOK"}
                                                    }
                                                }
                                            },
                                        ]
                                    },
                                }
                            },
                        ]
                    }
                },
            }
            cfg = {"INNERTUBE_API_KEY": "innertube_test_key_12345", "INNERTUBE_CLIENT_VERSION": "2.20260101.00.00"}
            return httpx.Response(
                200,
                text=f"<html><script>ytcfg.set({json.dumps(cfg)}); var ytInitialData = {json.dumps(init)};</script></html>",
            )
        if host == "www.youtube.com" and path == "/youtubei/v1/browse":
            return httpx.Response(
                200,
                json={
                    "onResponseReceivedActions": [
                        {
                            "appendContinuationItemsAction": {
                                "continuationItems": [
                                    {
                                        "playlistRenderer": {
                                            "playlistId": "PLPageTwo67890",
                                            "title": {"simpleText": "Page Two Sessions"},
                                            "videoCount": "24",
                                            "thumbnails": [{"thumbnails": [{"url": f"https://i.ytimg.com/vi/{VID2}/hqdefault.jpg"}]}],
                                        }
                                    }
                                ]
                            }
                        }
                    ]
                },
            )
        return httpx.Response(599, text="unexpected request in test")


@pytest.fixture
def fake(monkeypatch):
    fy = FakeYouTube()
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(fy.handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    return fy


def _api_video(vid, embeddable=True, privacy="public", age=False, title="T"):
    details = {"duration": "PT3M"}
    if age:
        details["contentRating"] = {"ytRating": "ytAgeRestricted"}
    return {
        "id": vid,
        "snippet": {
            "title": title,
            "channelTitle": "Chan",
            "thumbnails": {"high": {"url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"}},
        },
        "status": {"embeddable": embeddable, "privacyStatus": privacy, "uploadStatus": "processed"},
        "contentDetails": details,
    }


# ---------------------------------------------------------------------------
# #5 ReDoS: linear URL parsing with input caps
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "payload",
    [
        "youtube.com/watch?&" * 55_000,  # one ~1 MB token (old pattern was O(n^2))
        "https://www.youtube.com/watch?" + "&" * 1_000_000 + "v=" + VID,
        ("youtube.com/watch?&" * 50 + " ") * 1_100,  # many medium tokens
        "https://youtu.be/" + "a" * 1_000_000,
        "x" * 1_000_000,
    ],
)
def test_adversarial_megabyte_input_parses_fast(payload):
    assert len(payload) >= 1_000_000
    t0 = time.perf_counter()
    youtube.extract_video_entries(payload)
    youtube.extract_video_ids(payload)
    youtube.extract_playlist_id(payload)
    youtube.extract_channel_ref(payload)
    youtube._parse_youtube_channel_url(payload)
    assert time.perf_counter() - t0 < 0.5


def test_embed_player_regex_has_no_catastrophic_backtracking():
    html = '"embedded_player_response":"' + "\\" * 200_001
    t0 = time.perf_counter()
    result = youtube._parse_embed_playability(html)
    assert time.perf_counter() - t0 < 0.5
    assert result["embeddable"] is False


def test_old_quadratic_patterns_are_gone():
    assert not hasattr(youtube, "YOUTUBE_URL_PATTERN")
    assert not hasattr(youtube, "YOUTUBE_FULL_URL_PATTERN")


@pytest.mark.parametrize(
    "text,expected",
    [
        (f"https://www.youtube.com/watch?v={VID}", (VID, None, None)),
        (f"https://www.youtube.com/watch?feature=share&v={VID}&t=1m15s&end=4m05s", (VID, 75, 245)),
        (f"youtube.com/watch?v={VID}&start=30", (VID, 30, None)),
        (f"https://youtu.be/{VID}?t=90", (VID, 90, None)),
        (f"https://m.youtube.com/watch?v={VID}", (VID, None, None)),
        (f"https://music.youtube.com/watch?v={VID}&list=RDAMVM", (VID, None, None)),
        (f"https://www.youtube.com/shorts/{VID}", (VID, None, None)),
        (f"https://www.youtube.com/embed/{VID}?start=5", (VID, 5, None)),
        (f"https://www.youtube.com/v/{VID}", (VID, None, None)),
        (f"Check this out: https://youtu.be/{VID}.", (VID, None, None)),
        (VID, (VID, None, None)),
    ],
)
def test_url_parsing_still_supports_known_forms(text, expected):
    entries = youtube.extract_video_entries(text)
    assert [(e["video_id"], e["start_seconds"], e["end_seconds"]) for e in entries] == [expected]


@pytest.mark.parametrize(
    "text",
    [
        f"https://evil.example/watch?v={VID}",
        f"https://evil.example/?u=youtube.com/watch?v={VID}",
        f"https://www.youtube.com/watch?v={VID}EXTRA",  # longer than an id
        "https://www.youtube.com/watch?v=short",
    ],
)
def test_url_parsing_rejects_non_youtube_or_bad_ids(text):
    assert youtube.extract_video_ids(text) == []


def test_entry_count_and_input_size_are_capped():
    ids = [f"{i:011d}" for i in range(300)]
    text = "\n".join(f"https://youtu.be/{v}" for v in ids)
    assert len(youtube.extract_video_entries(text)) == youtube.MAX_PARSED_ENTRIES
    raw_ids = " ".join(ids)
    assert len(youtube.extract_video_ids(raw_ids)) == youtube.MAX_PARSED_ENTRIES

    late = "x " * (youtube.MAX_PARSE_CHARS // 2) + f"https://youtu.be/{VID}"
    assert youtube.extract_video_ids(late) == []


# ---------------------------------------------------------------------------
# #19 video id validation, encoded URLs, generic error reasons
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad", ["abc?x=1&y=2", "../../etc/pass", "dQw4w9WgXcQ\n", "", "a" * 12, "dQw4w9WgX%3F"])
def test_invalid_video_id_never_reaches_network(fake, bad):
    result = asyncio.run(youtube.check_video_embeddability(bad))
    assert result["status"] == "INVALID_ID"
    assert result["embeddable"] is False
    assert result["video_id"] == ""
    assert fake.requests == []

    meta = asyncio.run(youtube.fetch_youtube_metadata(bad, custom_title="x"))
    assert meta["embeddable"] is False
    assert fake.requests == []


def test_valid_video_id_builds_encoded_urls_with_honest_api_headers(fake):
    result = asyncio.run(youtube.check_video_embeddability(VID))
    assert result["embeddable"] is True and result["status"] == "OK"
    oembed = [r for r in fake.requests if r.url.path == "/oembed"]
    embed = [r for r in fake.requests if r.url.path.startswith("/embed/")]
    assert len(oembed) == 1 and len(embed) == 1
    assert oembed[0].url.params["url"] == f"https://www.youtube.com/watch?v={VID}"
    assert oembed[0].url.params["format"] == "json"
    assert embed[0].url.path == f"/embed/{VID}"
    # oEmbed is an API call: honest UA, no forged consent cookie or Referer
    assert oembed[0].headers["user-agent"] == HONEST_UA
    assert "cookie" not in oembed[0].headers
    assert "referer" not in oembed[0].headers


def test_parse_error_reason_does_not_leak_exception_text():
    html = '"embedded_player_response":"{not valid json'  # truncated
    result = youtube._parse_embed_playability(html + '"')
    assert result["status"] == "PARSE_ERROR"
    assert result["reason"] == "Could not read embed status"
    assert "Expecting" not in (result["reason"] or "")


def test_untrusted_oembed_thumbnail_host_is_replaced(fake, monkeypatch):
    async def handler(request):
        fake.requests.append(request)
        if request.url.path == "/oembed":
            return httpx.Response(200, json={"title": "t", "author_name": "a", "thumbnail_url": "https://evil.example/x.png"})
        return httpx.Response(200, text=_embed_html("OK"))

    monkeypatch.setattr(fake, "handler", handler)
    result = asyncio.run(youtube.check_video_embeddability(VID))
    assert result["thumbnail_url"] == f"https://i.ytimg.com/vi/{VID}/hqdefault.jpg"


# ---------------------------------------------------------------------------
# #8 search uses the Data API (only) when a key is configured
# ---------------------------------------------------------------------------
def test_search_with_api_key_uses_data_api_and_never_scrapes(fake, monkeypatch):
    monkeypatch.setenv("YOUTUBE_API_KEY", "test-key")
    fake.videos = {
        VID: _api_video(VID, title="Good &amp; plain"),
        VID2: _api_video(VID2, embeddable=False),
        VID3: _api_video(VID3, age=True),
    }
    results = asyncio.run(youtube.search_embeddable_youtube_songs("never gonna", max_results=8))

    assert [r["video_id"] for r in results] == [VID]
    assert results[0]["embeddable"] is True
    assert results[0]["title"] == "Good &amp; plain"  # passed through as data, not re-parsed
    hosts_paths = [(r.url.host, r.url.path) for r in fake.requests]
    assert hosts_paths == [
        ("www.googleapis.com", "/youtube/v3/search"),
        ("www.googleapis.com", "/youtube/v3/videos"),
    ]
    search_req, videos_req = fake.requests
    assert search_req.url.params["q"] == "never gonna"
    assert search_req.url.params["videoEmbeddable"] == "true"
    assert set(videos_req.url.params["part"].split(",")) >= {"status", "contentDetails"}
    assert videos_req.url.params["id"].split(",") == [VID, VID2, VID3]  # bad id dropped
    for req in fake.requests:
        assert req.headers["user-agent"] == HONEST_UA
        assert "cookie" not in req.headers
        assert "referer" not in req.headers


def test_search_api_failure_does_not_fall_back_to_scraping(fake, monkeypatch):
    monkeypatch.setenv("YOUTUBE_API_KEY", "test-key")
    fake.api_status = 403
    results = asyncio.run(youtube.search_embeddable_youtube_songs("anything"))
    assert results == []
    assert all(r.url.host == "www.googleapis.com" for r in fake.requests)


def test_search_without_api_key_uses_dev_only_fallback(fake):
    results = asyncio.run(youtube.search_embeddable_youtube_songs("anything", max_results=2))
    assert {r["video_id"] for r in results} == {VID, VID2}
    assert any(r.url.path == "/results" for r in fake.requests)
    assert not any(r.url.host == "www.googleapis.com" for r in fake.requests)


def test_search_query_is_capped_at_200_chars(fake, monkeypatch):
    monkeypatch.setenv("YOUTUBE_API_KEY", "test-key")
    fake.videos = {VID: _api_video(VID)}
    asyncio.run(youtube.search_embeddable_youtube_songs("q" * 5000))
    assert len(fake.requests[0].url.params["q"]) == youtube.MAX_SEARCH_QUERY_CHARS == 200


# ---------------------------------------------------------------------------
# #6 TTL cache and bounded outbound concurrency
# ---------------------------------------------------------------------------
def test_embeddability_result_is_cached(fake):
    first = asyncio.run(youtube.check_video_embeddability(VID))
    n = len(fake.requests)
    second = asyncio.run(youtube.check_video_embeddability(VID))
    assert second == first
    assert len(fake.requests) == n


def test_custom_title_does_not_poison_cache(fake):
    meta = asyncio.run(youtube.fetch_youtube_metadata(VID, custom_title="Attacker title"))
    assert meta["title"] == "Attacker title"
    again = asyncio.run(youtube.check_video_embeddability(VID))
    assert again["title"] == "Real Title"


def test_transient_failures_are_not_cached(fake):
    fake.oembed_status = 503
    assert asyncio.run(youtube.check_video_embeddability(VID))["embeddable"] is False
    fake.oembed_status = 200
    assert asyncio.run(youtube.check_video_embeddability(VID))["embeddable"] is True


def test_search_results_are_cached(fake, monkeypatch):
    monkeypatch.setenv("YOUTUBE_API_KEY", "test-key")
    fake.videos = {VID: _api_video(VID)}
    asyncio.run(youtube.search_embeddable_youtube_songs("cached query"))
    n = len(fake.requests)
    again = asyncio.run(youtube.search_embeddable_youtube_songs("cached query"))
    assert [r["video_id"] for r in again] == [VID]
    assert len(fake.requests) == n


def test_outbound_checks_are_bounded_by_semaphore(fake):
    fake.delay = 0.02
    ids = [f"{i:011d}" for i in range(12)]

    async def run():
        async with httpx.AsyncClient() as client:  # shared client, like audit/inspect
            return await asyncio.gather(*(youtube.check_video_embeddability(v, client=client) for v in ids))

    results = asyncio.run(run())
    assert len(results) == 12
    assert 1 <= fake.max_in_flight_oembed <= youtube.MAX_CONCURRENT_OUTBOUND == 4


def test_semaphore_works_across_event_loops(fake):
    # TestClient and asyncio.run create fresh loops; a module-level Semaphore bound to
    # an old loop would raise. Run contended work on two separate loops.
    fake.delay = 0.01
    for _ in range(2):
        youtube.clear_youtube_caches()

        async def run():
            return await asyncio.gather(*(youtube.check_video_embeddability(f"{i:011d}") for i in range(6)))

        assert len(asyncio.run(run())) == 6


def test_ttl_cache_expiry_and_size_bound():
    cache = youtube._TTLCache(ttl_seconds=60, max_entries=3)
    cache.set("gone", {"v": 1}, ttl_seconds=0)
    assert cache.get("gone") is None
    for i in range(5):
        cache.set(i, {"v": i})
    assert len(cache) == 3
    assert cache.get(0) is None and cache.get(4) == {"v": 4}
    got = cache.get(4)
    got["v"] = "mutated"
    assert cache.get(4) == {"v": 4}


# ---------------------------------------------------------------------------
# Channel link parsing and public playlists import
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "text,expected_kind,expected_val,expected_path",
    [
        ("https://www.youtube.com/@KEXP", "handle", "@KEXP", "/@KEXP/playlists"),
        ("https://www.youtube.com/@KEXP/playlists", "handle", "@KEXP", "/@KEXP/playlists"),
        ("https://www.youtube.com/@KEXP/videos?si=abc123", "handle", "@KEXP", "/@KEXP/playlists"),
        ("youtube.com/@LoFi.Girl-01", "handle", "@LoFi.Girl-01", "/@LoFi.Girl-01/playlists"),
        ("https://m.youtube.com/@KEXP", "handle", "@KEXP", "/@KEXP/playlists"),
        ("https://music.youtube.com/channel/UC3I2GFN_F8WudD_2jUZbojA", "channel_id", "UC3I2GFN_F8WudD_2jUZbojA", "/channel/UC3I2GFN_F8WudD_2jUZbojA/playlists"),
        ("https://www.youtube.com/channel/UC3I2GFN_F8WudD_2jUZbojA/playlists", "channel_id", "UC3I2GFN_F8WudD_2jUZbojA", "/channel/UC3I2GFN_F8WudD_2jUZbojA/playlists"),
        ("https://www.youtube.com/c/KEXPRadio/playlists", "custom", "KEXPRadio", "/c/KEXPRadio/playlists"),
        ("https://www.youtube.com/user/kexpradio", "user", "kexpradio", "/user/kexpradio/playlists"),
        ("@KEXP", "handle", "@KEXP", "/@KEXP/playlists"),
        ("UC3I2GFN_F8WudD_2jUZbojA", "channel_id", "UC3I2GFN_F8WudD_2jUZbojA", "/channel/UC3I2GFN_F8WudD_2jUZbojA/playlists"),
    ],
)
def test_extract_channel_ref_supports_known_forms(text, expected_kind, expected_val, expected_path):
    ref = youtube.extract_channel_ref(text)
    assert ref is not None
    assert ref["kind"] == expected_kind
    assert ref["value"] == expected_val
    assert ref["playlists_path"] == expected_path


@pytest.mark.parametrize(
    "text",
    [
        f"https://www.youtube.com/watch?v={VID}",
        "https://www.youtube.com/playlist?list=PLVkZCaO56dXU",
        f"https://www.youtube.com/shorts/{VID}",
        "https://www.youtube.com/results?search_query=kexp",
        "https://www.youtube.com/feed/subscriptions",
        "https://www.youtube.com/kexpradio",  # legacy bare slugs are not accepted
        "https://www.youtube.com/trending",
        "https://www.youtube.com/@KEXP?list=PLVkZCaO56dXU",
        "https://evil.example/@KEXP",
        "https://evil.example/?u=youtube.com/@KEXP",
        "https://www.youtube.com/channel/../../etc/passwd",
        "https://www.youtube.com/@KEXP\nhttps://www.youtube.com/@nprmusic",
        "javascript:alert(1)",
        VID,
        "PLVkZCaO56dXU",
        "just some random words",
    ],
)
def test_extract_channel_ref_rejects_non_channels_and_foreign_hosts(text):
    assert youtube.extract_channel_ref(text) is None
    assert youtube._parse_youtube_channel_url(text) is None


def test_fetch_channel_playlists_scrape_parses_all_renderers_and_continuation(fake):
    res = asyncio.run(youtube.fetch_channel_public_playlists("https://www.youtube.com/@KEXP"))
    assert res["channel_title"] == "KEXP"
    assert res["channel_id"] == "UC3I2GFN_F8WudD_2jUZbojA"
    pls = res["playlists"]
    assert [p["id"] for p in pls] == ["PLVkZCaO56dXU", "PLClassic12345", "PLPageTwo67890"]
    assert pls[0]["title"] == "AXEAN Festival 2026"
    assert pls[0]["item_count"] == 12
    assert pls[0]["thumbnail_url"].startswith("https://i.ytimg.com/")
    assert pls[1]["item_count"] == 1
    assert pls[1]["thumbnail_url"] == ""  # untrusted evil.example thumbnail stripped
    assert pls[2]["item_count"] == 24
    # Second call hits TTL cache with no extra network traffic.
    n = len(fake.requests)
    again = asyncio.run(youtube.fetch_channel_public_playlists("https://www.youtube.com/@KEXP"))
    assert again == res
    assert len(fake.requests) == n


def test_fetch_channel_playlists_with_api_key_uses_data_api_and_never_scrapes(fake, monkeypatch):
    monkeypatch.setenv("YOUTUBE_API_KEY", "secret-yt-key")
    res = asyncio.run(youtube.fetch_channel_public_playlists("https://www.youtube.com/@KEXP"))
    assert res["channel_title"] == "KEXP"
    assert [p["id"] for p in res["playlists"]] == ["PL11111111111", "PL33333333333"]  # private playlist filtered out
    assert res["playlists"][0]["item_count"] == 12
    assert res["playlists"][1]["thumbnail_url"] == ""  # evil thumbnail stripped
    assert [(r.url.host, r.url.path) for r in fake.requests] == [
        ("www.googleapis.com", "/youtube/v3/channels"),
        ("www.googleapis.com", "/youtube/v3/playlists"),
    ]
    for req in fake.requests:
        assert req.headers["user-agent"] == HONEST_UA
        assert "cookie" not in req.headers
        assert "referer" not in req.headers


def test_fetch_channel_api_failure_never_scrapes_or_leaks_key(fake, monkeypatch):
    monkeypatch.setenv("YOUTUBE_API_KEY", "super-secret-api-key")
    fake.api_status = 403
    with pytest.raises(ValueError) as exc:
        asyncio.run(youtube.fetch_channel_public_playlists("https://www.youtube.com/@KEXP"))
    assert "super-secret-api-key" not in str(exc.value)
    assert all(r.url.host == "www.googleapis.com" for r in fake.requests)


@pytest.mark.parametrize(
    "bad_channel",
    [
        "https://www.youtube.com/@missing",
        "https://www.youtube.com/channel/UC25uH5w1iX-7W0n9X_iX5wQ",
    ],
)
def test_fetch_missing_channel_raises_value_error(fake, bad_channel):
    with pytest.raises(ValueError, match="channel"):
        asyncio.run(youtube.fetch_channel_public_playlists(bad_channel))


def test_inspect_channel_vs_playlist_flow(fake):
    ch_report = asyncio.run(youtube.inspect_youtube_playlist_or_urls("https://www.youtube.com/@KEXP"))
    assert ch_report["source_type"] == "youtube_channel"
    assert ch_report["channel_title"] == "KEXP"
    assert len(ch_report["playlists"]) == 3
    assert ch_report["tracks"] == []

    # Empty public playlists channel raises helpful ValueError during inspect.
    empty_data = asyncio.run(youtube.fetch_channel_public_playlists("https://www.youtube.com/@empty"))
    assert empty_data["playlists"] == []
    with pytest.raises(ValueError, match="No public playlists"):
        asyncio.run(youtube.inspect_youtube_playlist_or_urls("https://www.youtube.com/@empty"))

    # Picking one of those playlists still inspects its tracks as youtube_playlist.
    pl_report = asyncio.run(youtube.inspect_youtube_playlist_or_urls(ch_report["playlists"][0]["url"]))
    assert pl_report["source_type"] == "youtube_playlist"
    assert pl_report["youtube_playlist_id"] == "PLVkZCaO56dXU"
    assert [t["video_id"] for t in pl_report["tracks"]] == [VID]


def _wrap(fake, override):
    """Answer some requests with `override(request)`; anything it returns None for goes to the fake."""
    base = fake.handler

    async def handler(request):
        fake.requests.append(request)
        res = override(request)
        if res is not None:
            return res
        fake.requests.pop()
        return await base(request)

    fake.handler = handler


def test_channel_without_playlists_tab_ignores_home_shelves(fake):
    init = {
        "metadata": {"channelMetadataRenderer": {"title": "Home Only", "externalId": "UC1111111111111111111111"}},
        "contents": {"twoColumnBrowseResultsRenderer": {"tabs": [
            {"tabRenderer": {"title": "Home", "selected": True, "content": {"items": [
                {"lockupViewModel": {"contentId": "PLsomeoneElse123", "contentType": "LOCKUP_CONTENT_TYPE_PLAYLIST"}},
                {"continuationCommand": {"token": "HOME_TOK"}},
            ]}}},
            {"tabRenderer": {"title": "Videos", "selected": False}},
        ]}},
    }
    _wrap(fake, lambda r: httpx.Response(200, text=f"<script>var ytInitialData = {json.dumps(init)};</script>")
          if r.url.path == "/@homeonly/playlists" else None)
    res = asyncio.run(youtube.fetch_channel_public_playlists("https://www.youtube.com/@homeonly"))
    assert res["playlists"] == []
    assert [r.url.path for r in fake.requests] == ["/@homeonly/playlists"]  # no browse POST for Home's token


def test_channel_cache_keeps_channel_id_case(fake):
    a = asyncio.run(youtube.fetch_channel_public_playlists("https://www.youtube.com/channel/UCabcdefghijklmnopqrstuv"))
    n = len(fake.requests)
    asyncio.run(youtube.fetch_channel_public_playlists("https://www.youtube.com/channel/UCABCDEFGHIJKLMNOPQRSTUV"))
    assert a["playlists"] and len(fake.requests) > n  # a different channel, so not a cache hit


def test_failed_continuation_is_returned_but_not_cached(fake):
    _wrap(fake, lambda r: httpx.Response(503) if r.url.path == "/youtubei/v1/browse" else None)
    res = asyncio.run(youtube.fetch_channel_public_playlists("https://www.youtube.com/@KEXP"))
    assert [p["id"] for p in res["playlists"]] == ["PLVkZCaO56dXU", "PLClassic12345"]
    n = len(fake.requests)
    asyncio.run(youtube.fetch_channel_public_playlists("https://www.youtube.com/@KEXP"))
    assert len(fake.requests) > n


def test_api_mode_does_not_guess_custom_urls_as_handles(fake, monkeypatch):
    monkeypatch.setenv("YOUTUBE_API_KEY", "k")
    with pytest.raises(ValueError, match="@handle"):
        asyncio.run(youtube.fetch_channel_public_playlists("https://www.youtube.com/c/KEXP"))
    assert fake.requests == []


def test_api_mode_user_links_use_username_only(fake, monkeypatch):
    monkeypatch.setenv("YOUTUBE_API_KEY", "k")
    with pytest.raises(ValueError, match="Could not find"):
        asyncio.run(youtube.fetch_channel_public_playlists("https://www.youtube.com/user/KEXP"))
    assert [dict(r.url.params).get("forHandle") for r in fake.requests] == [None]


def test_playlist_with_malformed_metadata_falls_back_to_video_ids(fake):
    init = json.dumps({"metadata": None, "x": {"videoId": VID}}, separators=(",", ":"))  # compact, like YouTube
    _wrap(fake, lambda r: httpx.Response(200, text=f"<script>var ytInitialData = {init};</script>")
          if r.url.path == "/playlist" and r.url.params.get("list") == "PLbrokenMeta1" else None)
    report = asyncio.run(youtube.inspect_youtube_playlist_or_urls("https://www.youtube.com/playlist?list=PLbrokenMeta1"))
    assert [t["video_id"] for t in report["tracks"]] == [VID]


def test_continuation_without_innertube_key_is_not_cached(fake):
    base = fake.handler

    async def no_cfg(request):
        res = await base(request)
        if request.url.path == "/@KEXP/playlists":
            res = httpx.Response(200, text=res.text.replace("INNERTUBE_API_KEY", "NO_KEY"))
        return res

    fake.handler = no_cfg
    asyncio.run(youtube.fetch_channel_public_playlists("https://www.youtube.com/@KEXP"))
    n = len(fake.requests)
    asyncio.run(youtube.fetch_channel_public_playlists("https://www.youtube.com/@KEXP"))
    assert len(fake.requests) > n


def test_empty_channel_result_is_not_cached(fake):
    asyncio.run(youtube.fetch_channel_public_playlists("https://www.youtube.com/@empty"))
    n = len(fake.requests)
    asyncio.run(youtube.fetch_channel_public_playlists("https://www.youtube.com/@empty"))
    assert len(fake.requests) > n  # the owner may have just made a playlist public
