TOUCHLINE 4.2 · Player leaderboard + Gameweek opponent filters

INSTALL ON EXISTING RENDER PROJECT:
1. Extract this ZIP.
2. Upload index.html, server.py, projection_model.py, and companion JSON files to the root of your existing GitHub repository, replacing matching files.
3. Wait for Render deployment. Ensure start command is python server.py.
4. Verify /api/version returns version 4.2.
5. Open the Player Leaderboard tab. Select any past/current Gameweek using < > or dropdown and choose an opponent club.

HOW THE DATA WORKS:
- This page requests /api/player-leaderboard?gw=16 or another GW 1..current.
- GW points come from official Draft's per-GW live feed. Missing GW data is reported, not invented.
- All-player 0-100 ratings use the Touchline Trade Analyzer six-factor approach. They are CURRENT-SEASON ratings even for older GW choices; not historical backtested values.
- Projection column is the CURRENT-week projection, not a historical forecast.
- Owner/free-agent label is inferred from tracked squad snapshots. Verify official Draft transactions before waiver claims.
- The leaderboard can take longer on first load for an uncached GW; past GW results are cached server-side for one hour.
- Existing 4.1 trade, free agent, and other pages are retained.

TRAILER REQUEST:
The third supplied Discord image is inaccessible via the provided expired media URL. No trailer media was embedded. Provide the video or re-upload the reference to add the correct trailer.
