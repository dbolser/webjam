# Webjam to-do

## Next

- Invite Dan's friend: they sign in, press Request access, and Dan approves at
  /admin. While the OAuth consent screen is in Testing, they must also be added
  there as a test user, or Google blocks the sign-in before webjam sees it.
- Close the obsolete Webjay restyle PR (#8) if Dan agrees.

## Bugs

- The last track of a queue that has an end time finishes as "paused" instead
  of "ended": YouTube pauses itself at `endSeconds`, the 250 ms tick stops
  before it sees the end, so `handleEnd()` never runs. Fix: treat a pause
  within 0.5 s of `item.end` as the end (static/js/player/player.js, the
  `YT_PAUSED` branch).
- YouTube fetches (channel and playlist import, app/youtube.py) follow
  redirects without re-checking the host, read whole bodies with no size cap,
  and have only per-read timeouts, so a slow answer can hold one of the four
  outbound slots. Fix: check redirect hosts, cap bytes, add an overall
  deadline (#12).
- The single-playlist fallback scans the whole page for `"videoId"`, so it can
  pick up recommended videos (app/youtube.py, inspect_youtube_playlist_or_urls)
  (#12).
- `thumbSrc` (static/js/format.js) accepts lookalike hosts such as
  `evilytimg.com`: require a dot before `ytimg.com`, as
  `_safe_playlist_thumbnail` in app/youtube.py does (#12).

## Chores

- Plain `pytest` fails to import `app`. Add `pythonpath = ["."]` under
  `[tool.pytest.ini_options]` in pyproject.toml.
- Gemini Carbon reviews fail: the `iuk-pipelines` service account needs
  `roles/aiplatform.user` on project `gemini-github-pr-agent`.
- Track titles on desktop stop short because the hidden hover actions keep
  their columns (Sunny pop QA nit, declined as a bigger change).
