Touchline 4.4 — Player Leaderboard JSON/Render Fix

What was wrong:
Opening Player Leaderboard made the HTTP handler fetch the Draft bootstrap,
GW live data, and sometimes fixtures. Slow upstream responses could outlast
Render request limits, resulting in an incomplete JSON body in the browser.

Fix:
- Reuse in-memory bootstrap and per-GW live data already collected by the existing worker.
- Never make remote Draft calls inside /api/player-leaderboard.
- If data has not loaded yet, return a quick, complete JSON error and show Retry.
- A single automatic retry runs after six seconds while the tab remains open.
- Preserve the GW selector, all-player rankings, opponent filters, trade analyzer,
  free agents, archives (including last-place manager), and all other features.

Install all files at repository root; overwrite existing server.py and index.html.
Render start command: python server.py.
Verify at /api/version (version 4.4) and /api/player-leaderboard?gw=16.
Historic Gameweeks become available when the existing worker has fetched their data.
- Fix missing parse_qs/urlparse imports, which caused a connection-close error for the leaderboard route.
