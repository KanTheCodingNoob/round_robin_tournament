"""Per-game runner for the Antler chess tournament.

`main.py` plays a whole round robin in one fastchess run and saves one
`tournaments` row. The event needs one database row per game instead: the
backend decides who plays whom and with which colour (round robin, then the
knockout finals with replays after draws), the frontend replays each game, and
the Stockfish grader analyses each game. So this loop:

    1. claims the oldest `scheduled` row in `games`
    2. looks up both players' bots in `engines`
    3. starts one sandbox per bot (the same `Sandbox` as main.py)
    4. runs fastchess for exactly that game, colours as scheduled (referee.py
       decides who won: a bot that crashes, hangs or floods its output loses)
    5. writes result, termination and PGN back, status `played`

`--parallel N` plays N games at once, one thread per game slot. Each game
still gets its own two sandboxes and one fastchess process, and claiming is
safe across threads and across separate runner processes or machines.

    uv run runner.py --parallel 16   # the event: 1140 round robin games in ~40 min
    uv run runner.py                 # one game at a time
    uv run runner.py --once          # each slot plays at most one game, then exit

Settings (.env): DB_URI, FASTCHESS_BIN, TIME_CONTROL, OPENINGS_FILE (default
openings.epd; empty for the normal starting position), plus PARALLEL (default
1), GAME_TIMEOUT (seconds, default 900), STALE_MINUTES (default 30),
POLL_SECONDS (default 2) and ONLY_RUNNER. Set ONLY_RUNNER=1 when no other
runner uses the database: after a crash or a restart, the games that were
being played start again at once instead of after STALE_MINUTES.
"""

import argparse
import functools
import logging
import os
import random
import shutil
import tempfile
import threading
import time
from contextlib import ExitStack

import chess
import docker
import psycopg

import games
from engines import Engine
from main import FASTCHESS_BIN, TIME_CONTROL, Sandbox, display_name
from referee import LOSS, GameError, Record, StartupFailure, decide, follow, write_pgn

GAME_TIMEOUT = int(os.getenv("GAME_TIMEOUT", "900"))
STALE_MINUTES = int(os.getenv("STALE_MINUTES", "30"))
POLL_SECONDS = float(os.getenv("POLL_SECONDS", "2"))
ONLY_RUNNER = os.getenv("ONLY_RUNNER", "") == "1"
# Freeze each bot while its opponent thinks (relay.py). FREEZE_IDLE=0 turns it off.
FREEZE_IDLE = os.getenv("FREEZE_IDLE", "1") == "1"
TRIES = 3          # how often to try a game that can't be run
RETRY_SECONDS = 5  # and how long to wait in between
OPENINGS_FILE = os.getenv("OPENINGS_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "openings.epd"))

log = logging.getLogger("runner")


# --------------------------------------------------------------------------- #
# openings
# --------------------------------------------------------------------------- #

@functools.cache
def load_openings(path: str) -> list[str]:
    """The FENs in an EPD file, one position per line. [] for no file."""
    if not path:
        return []
    with open(path, encoding="utf-8") as f:
        boards = [chess.Board.from_epd(line)[0] for line in f if line.strip()]
    if not boards:
        raise ValueError(f"no openings in {path}")
    for board in boards:
        if not board.is_valid():
            raise ValueError(f"invalid opening in {path}: {board.fen()}")
    return [board.fen() for board in boards]


def opening_for(fens: list[str], stage: str, slot: int, game_no: int) -> str | None:
    """Which position a game starts from.

    Without this, two bots that always pick the same move replay the same game
    every time they meet. A match's games 1 and 2 share an opening with colours
    swapped, 3 and 4 share the next, and so on, so neither bot gets the better
    side of one. It depends only on the match and the game number, so a game
    that is rerun starts from the same position. (fastchess's own order=random
    would draw again for every game, because each game is its own process.)
    """
    if not fens:
        return None
    order = random.Random(f"{stage} {slot}").sample(fens, len(fens))
    return order[(game_no - 1) // 2 % len(order)]


# --------------------------------------------------------------------------- #
# fastchess
# --------------------------------------------------------------------------- #

def engine_args(sandbox: Sandbox, colour: str) -> list[str]:
    """The sandbox's `-engine ...` arguments, with the bot named after its colour.

    referee.py finds out from that name which bot failed to start.
    """
    return [f"name={colour}" if arg.startswith("name=") else arg for arg in sandbox.fastchess_args()]


def fastchess_command(fastchess: str, white_args: list[str], black_args: list[str], events_path: str,
                      opening_path: str | None = None) -> list[str]:
    """One game. The first engine plays white; -noswap keeps it that way."""
    cmd = [
        fastchess, *white_args, *black_args,
        "-each", f"tc={TIME_CONTROL}",
        "-rounds", "1",
        "-games", "1",
        "-noswap",
        "-concurrency", "1",
        "-events", f"file={events_path}",
        "-startup-ms", "20000", "-ucinewgame-ms", "10000", "-ping-ms", "10000",
    ]
    if opening_path:
        cmd += ["-openings", f"file={opening_path}", "format=epd"]
    return cmd


# --------------------------------------------------------------------------- #
# one game
# --------------------------------------------------------------------------- #

def play_once(client: docker.DockerClient, white: Engine, black: Engine, fen: str | None) -> tuple[str, str, str]:
    fastchess = shutil.which(FASTCHESS_BIN)
    if fastchess is None:
        raise GameError(f"fastchess not found ('{FASTCHESS_BIN}')")
    with ExitStack() as stack, tempfile.TemporaryDirectory(prefix="game-") as tmp:
        try:
            sandboxes = [stack.enter_context(Sandbox(client, e, freeze_idle=FREEZE_IDLE)) for e in (white, black)]
        except Exception as exc:  # missing binary, SHA mismatch, Docker error
            raise GameError(f"sandbox failed: {exc}") from exc
        opening_path = None
        if fen:
            opening_path = os.path.join(tmp, "opening.epd")
            with open(opening_path, "w") as f:
                f.write(fen + "\n")
        events_path = os.path.join(tmp, "events.jsonl")
        cmd = fastchess_command(fastchess, engine_args(sandboxes[0], "white"), engine_args(sandboxes[1], "black"),
                                events_path, opening_path)
        log.info("running: %s", " ".join(cmd))
        # cwd=tmp so fastchess's autosaved config.json doesn't pile up here.
        record, why, output = follow(cmd, tmp, events_path, GAME_TIMEOUT)
        for sandbox in sandboxes:
            sandbox.thaw()
        check_alive(sandboxes)
    result, how, reason = decide(record, why, output)
    shown, pgn = write_pgn(record, display_name(white), display_name(black), result, how, reason)
    return result, shown, pgn


def check_alive(sandboxes: list[Sandbox]) -> None:
    """A container that stopped takes its bot down with it. That is our fault, not the bot's."""
    for sandbox in sandboxes:
        try:
            sandbox.container.reload()
        except Exception as exc:
            raise GameError(f"lost the sandbox: {exc}") from exc
        if sandbox.container.status != "running":
            raise GameError(f"the sandbox stopped ({sandbox.container.status})")


def play(client: docker.DockerClient, white: Engine, black: Engine, fen: str | None = None) -> tuple[str, str, str]:
    """Play white v black in two sandboxes, from `fen` if given. Returns (result, termination, pgn).

    A bot that doesn't start gets one more chance in a new sandbox, in case the
    machine was busy, and then loses.
    """
    try:
        return play_once(client, white, black, fen)
    except StartupFailure as exc:
        log.warning("%s, trying again", exc)
    try:
        return play_once(client, white, black, fen)
    except StartupFailure as exc:
        result = LOSS[exc.colour]
        record = Record(fen=fen or chess.STARTING_FEN)
        shown, pgn = write_pgn(record, display_name(white), display_name(black), result, "disconnect", str(exc))
        return result, shown, pgn


def keep_trying(play_fn, white: Engine, black: Engine, fen: str | None) -> tuple[str, str, str]:
    """Play the game, starting it again if something of ours breaks. An `error` needs an admin, so it's the last resort."""
    for left in reversed(range(TRIES)):
        try:
            return play_fn(white, black, fen)
        except Exception as exc:
            if not left:
                raise
            log.warning("could not run the game, trying again in %s s: %s", RETRY_SECONDS, exc)
            time.sleep(RETRY_SECONDS)


def in_database(conn, action, *args):
    """Run `action(conn, ...)`, waiting for the database if it goes down.

    A game that has been claimed stays `running` until its result is saved, so
    giving up here would hold up the round until STALE_MINUTES have passed.
    """
    while True:
        try:
            if conn:
                return action(conn, *args)
            with games.connect() as fresh:
                return action(fresh, *args)
        except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
            log.warning("database error, trying again in %s s: %s", RETRY_SECONDS, exc)
            time.sleep(RETRY_SECONDS)
            conn = None


def run_once(conn, play_fn) -> bool:
    """Play at most one game. Returns False when nothing was waiting."""
    claimed = games.claim_next(conn)
    if claimed is None:
        return False
    game_id, white_id, black_id = claimed.id, claimed.white_id, claimed.black_id
    log.info("game %s: claimed", game_id)
    try:
        white, black = (in_database(conn, games.engine_for, pid) for pid in (white_id, black_id))
        missing = [str(pid) for pid, e in ((white_id, white), (black_id, black)) if e is None]
        if missing:
            raise GameError(f"no engine for participant {', '.join(missing)}")
        fen = opening_for(load_openings(OPENINGS_FILE), claimed.stage, claimed.slot, claimed.game_no)
        result, how, pgn = keep_trying(play_fn, white, black, fen)
    except GameError as exc:
        log.warning("game %s: error: %s", game_id, exc)
        in_database(conn, games.save_error, game_id, str(exc))
        return True
    except Exception as exc:
        log.exception("game %s: crashed", game_id)
        in_database(conn, games.save_error, game_id, f"runner crashed: {exc}")
        return True
    in_database(conn, games.save_played, game_id, result, how, pgn)
    log.info("game %s: %s (%s)", game_id, result, how)
    return True


def run_worker(play_fn, once: bool, stop: threading.Event) -> None:
    """One game slot: claim, play, repeat. Reconnects if the database drops."""
    while not stop.is_set():
        try:
            with games.connect() as conn:
                while not stop.is_set():
                    # Games left `running` by a runner that died go back in the queue.
                    requeued = games.requeue_stale(conn, STALE_MINUTES)
                    if requeued:
                        log.info("put %s stale game(s) back in the queue", requeued)
                    played = run_once(conn, play_fn)
                    if once:
                        return
                    if not played:
                        stop.wait(POLL_SECONDS)
        except psycopg.Error:
            log.exception("database error, reconnecting in 5 s")
            stop.wait(5)
        except Exception:
            log.exception("slot failed, starting again in 5 s")  # a dead slot would go unnoticed
            stop.wait(5)


def run_pool(parallel: int, once: bool, make_play) -> None:
    """Play up to `parallel` games at once, one thread per game slot.

    Every slot claims its own game, so the knockout still goes one game at a
    time: the backend only schedules the next game once a result is in.
    """
    stop = threading.Event()
    threads = [
        threading.Thread(target=run_worker, args=(make_play(), once, stop), name=f"slot-{i + 1}", daemon=True)
        for i in range(parallel)
    ]
    for t in threads:
        t.start()
    try:
        while any(t.is_alive() for t in threads):
            for t in threads:
                t.join(timeout=0.5)
    except KeyboardInterrupt:
        log.info("stopping; games in progress go back in the queue after %s min", STALE_MINUTES)
        stop.set()


def docker_play():
    """A play function with its own Docker client, one per game slot."""
    client = docker.from_env()
    return lambda white, black, fen: play(client, white, black, fen)


def clean_up(client: docker.DockerClient) -> None:
    """Put right what a runner that was killed left behind: games marked `running` and their sandboxes."""
    left = client.containers.list(all=True, filters={"name": "^/?rr-"})
    for container in left:
        container.remove(force=True)
    with games.connect() as conn:
        requeued = games.requeue_stale(conn, 0)
    if left or requeued:
        log.info("cleaned up after the last run: %s sandbox(es), %s game(s) back in the queue", len(left), requeued)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true", help="each slot plays at most one game, then exits")
    parser.add_argument("--parallel", type=int, default=int(os.getenv("PARALLEL", "1")),
                        help="games to play at once (default 1, or PARALLEL in .env)")
    args = parser.parse_args()
    if args.parallel < 1:
        parser.error("--parallel must be 1 or more")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(threadName)s %(levelname)s %(message)s")

    client = docker.from_env()
    client.ping()  # fail fast if Docker isn't running
    if ONLY_RUNNER:
        clean_up(client)
    log.info("%s opening(s) from %s", len(load_openings(OPENINGS_FILE)), OPENINGS_FILE or "nowhere")
    log.info("playing up to %s game(s) at once", args.parallel)
    run_pool(args.parallel, args.once, docker_play)


if __name__ == "__main__":
    main()
