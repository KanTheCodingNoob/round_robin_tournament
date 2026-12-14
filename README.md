## Per-game runner (runner.py)

For the Antler event the backend (antler-chess-platform/backend) decides the
pairings: round robin, then the knockout finals with replays after draws. It
writes one `games` row per game. `runner.py` plays those rows one at a time,
reusing the `Sandbox` from `main.py`:

1. claim the oldest `scheduled` game (`FOR UPDATE SKIP LOCKED`, so several
   runners can run side by side)
2. find both bots in `engines` (`team_name` = the participant's first name)
3. run fastchess for that one game, colours as scheduled (`-noswap`), from one
   of the positions in `openings.epd`
4. write `result`, `termination` and `pgn` back and set `status = 'played'`;
   the Stockfish grader then picks it up

A bot that crashes, hangs, floods its output, times out or plays an illegal move
just loses. `error` is only for games that could not be run (missing bot, Docker
or fastchess failure), and only after three tries; an admin can rerun those from
the dashboard. Games left `running` by a runner that died go back in the queue
after `STALE_MINUTES`, or as soon as it starts again with `ONLY_RUNNER=1`, which
also removes the sandboxes it left behind. Only set that when no other runner
uses the same database or machine.

### Who won (referee.py)

The result comes from fastchess's event stream (`-events`), not its PGN. When a
bot crashes or hangs, fastchess stops without writing that game to the PGN at
all, and a bot that keeps printing without moving is never timed out. So
`referee.py` follows the stream, stops a game whose bot is stuck or has made
fastchess use too much memory, and writes the PGN itself, with the clocks for the
replay. `OVERTIME_S` (default 60) is how long past its clock a bot may go on, and
`MAX_FASTCHESS_MB` (512) is the memory limit.

```
uv run runner.py --parallel 16   # 16 games at once (the event's round robin)
uv run runner.py                 # one game at a time
uv run runner.py --once          # each slot plays one game, then exits
uv run --with pytest pytest
```

`--parallel N` (or `PARALLEL` in .env) runs N game slots as threads in one
process. Each game still gets two sandboxes and its own fastchess. The finals
stay one game at a time on their own, because the backend only schedules the
next knockout game once the previous result is in. For 1140 games in ~40 min,
16 slots need about 16 free cores (only one bot thinks at a time).

Needs `DB_URI` pointing at the backend's Postgres, and must run on the same
machine as the backend's build worker, because `engines.binary_path` is a
local path. Other settings: `PARALLEL`, `FASTCHESS_BIN`, `TIME_CONTROL`, `OPENINGS_FILE`,
`GAME_TIMEOUT` (default 900 s), `STALE_MINUTES` (30), `POLL_SECONDS` (2),
`ONLY_RUNNER` (off).

### Freezing a bot while it waits (relay.py)

A bot could keep searching after it sends `bestmove`, on its opponent's time:
free thinking time for it, and with 16 games on 16 cores, CPU taken from the
other games. So each bot runs behind `relay.py`, which freezes the bot's whole
container (the cgroup freezer) as soon as it has answered what fastchess asked
(`bestmove` to `go`, `readyok` to `isready`, `uciok` to `uci`) and thaws it
before passing on anything else. Each write takes microseconds, so it costs
the bot nothing on its clock, and everything else passes through unchanged.

Only root can write a container's `cgroup.freeze`, so the runner runs
`sudo -n chown <its uid>` on it once per sandbox. Without passwordless sudo (or
with `FREEZE_IDLE=0`) the game is played without the relay, as before, and the
log says so. `main.py` never freezes: it runs several games in one container.

### Openings

`openings.epd` has 31 well known openings, four moves in, White to move. They are
all close to level: Stockfish gives White between 0.0 and +0.6. Without them, two
bots that always pick the same move play the same game every time they meet.

A match's games 1 and 2 use the same opening with colours swapped, games 3 and 4
the next one, and so on, so neither bot gets the better side. The choice depends
only on the match and game number, so a rerun game starts from the same position.

Bots get `position fen <fen> moves ...` instead of `position startpos moves ...`.
To use another list, point `OPENINGS_FILE` at an EPD file. To start from the
normal position, set it to nothing (`OPENINGS_FILE=`). `main.py` is separate: it
only uses openings if `OPENINGS_FILE` is set.

`sql_files/tournament.sql` no longer drops tables, so it is safe to run after
bots have been uploaded.
