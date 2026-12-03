## Per-game runner (runner.py)

For the Antler event the backend (antler-chess-platform/backend) decides the
pairings: round robin, then the knockout finals with replays after draws. It
writes one `games` row per game. `runner.py` plays those rows one at a time,
reusing the `Sandbox` from `main.py`:

1. claim the oldest `scheduled` game (`FOR UPDATE SKIP LOCKED`, so several
   runners can run side by side)
2. find both bots in `engines` (`team_name` = the participant's first name)
3. run fastchess for that one game, colours as scheduled (`-noswap`)
4. write `result`, `termination` and `pgn` back and set `status = 'played'`;
   the Stockfish grader then picks it up

A bot that crashes, times out or plays an illegal move just loses. `error` is
only for games that could not be run (missing bot, Docker or fastchess
failure); an admin can rerun those from the dashboard. Games left `running` by
a runner that died go back in the queue after `STALE_MINUTES`.

```
uv run runner.py          # loop forever
uv run runner.py --once   # one game
uv run --with pytest pytest
```

Needs `DB_URI` pointing at the backend's Postgres, and must run on the same
machine as the backend's build worker, because `engines.binary_path` is a
local path. Other settings: `FASTCHESS_BIN`, `TIME_CONTROL`, `OPENINGS_FILE`,
`GAME_TIMEOUT` (default 900 s), `STALE_MINUTES` (30), `POLL_SECONDS` (2).

`sql_files/tournament.sql` no longer drops tables, so it is safe to run after
bots have been uploaded.
