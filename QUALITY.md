# Quality debt

## tests/test_lane_c.py

- `test_import_inspect_youtube_channel_in_demo` monkeypatches the inspect
  function it should exercise, so it only checks the endpoint echoes a fake.
  Fix: run the real inspect against the FakeYouTube fixture (#12).

## tests/js/lane_c_smoke.mjs

- The channel-import additions only check action registration and the URL
  detector. Fix: drive crate paste → pick a playlist → Back (#12).

## static/js/import/import-sheet.js

- `applyPlaylistReport`'s `fallbackTitle` never applies: the server always
  sends a placeholder title. Fix: have inspect return "" for an unknown title
  and apply the placeholder at display time (#12).

## app/youtube.py

- Channel parsing carries small redundancies: the no-op channel_id URL rewrite
  in the scrape path, the duplicate playlist-ID guard in `extract_channel_ref`,
  and the `;</script>` slice before `raw_decode` in `_extract_yt_initial_data`.
  Fix: delete them (#12).
