"""Per-game runner for the Antler chess tournament.

`main.py` plays a whole round robin in one fastchess run and saves one
`tournaments` row. The event needs one database row per game instead: the
backend decides who plays whom and with which colour (round robin, then the
knockout finals with replays after draws), the frontend replays each game, and
the Stockfish grader analyses each game. So this loop:

    1. claims the oldest `scheduled` row in `games`
    2. looks up both players' bots in `engines`
    3. starts one sandbox per bot (the same `Sandbox` as main.py)
    4. runs fastchess for exactly that game, colours as scheduled
    5. writes result, termination and PGN back, status `played`

`--parallel N` plays N games at once, one thread per game slot. Each game
still gets its own two sandboxes and one fastchess process, and claiming is
safe across threads and across separate runner processes or machines.

    uv run runner.py --parallel 16   # the event: 1140 round robin games in ~40 min
    uv run runner.py                 # one game at a time
    uv run runner.py --once          # each slot plays at most one game, then exit

Settings (.env): DB_URI, FASTCHESS_BIN, TIME_CONTROL, OPENINGS_FILE (default
openings.epd; empty for the normal starting position), plus PARALLEL (default
1), GAME_TIMEOUT (seconds, default 900), STALE_MINUTES (default 30) and
POLL_SECONDS (default 2).
"""

import argparse
import functools
import io
import logging
import os
import random
import re
import shutil
import subprocess
import tempfile
import threading
from contextlib import ExitStack

import chess
import chess.pgn
import docker
import psycopg

import games
from engines import Engine
from main import FASTCHESS_BIN, TIME_CONTROL, Sandbox, display_name

GAME_TIMEOUT = int(os.getenv("GAME_TIMEOUT", "900"))
STALE_MINUTES = int(os.getenv("STALE_MINUTES", "30"))
POLL_SECONDS = float(os.getenv("POLL_SECONDS", "2"))
OPENINGS_FILE = os.getenv("OPENINGS_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "openings.epd"))

log = logging.getLogger("runner")


class GameError(Exception):
    """The game could not be run. Not the bots' fault; the game is marked `error`."""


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

def fastchess_command(fastchess: str, white_args: list[str], black_args: list[str], pgn_path: str,
                      opening_path: str | None = None) -> list[str]:
    """One game. The first engine plays white; -noswap keeps it that way."""
    cmd = [
        fastchess, *white_args, *black_args,
        "-each", f"tc={TIME_CONTROL}",
        "-rounds", "1",
        "-games", "1",
        "-noswap",
        "-concurrency", "1",
        "-pgnout", f"file={pgn_path}", "timeleft=true",
    ]
    if opening_path:
        cmd += ["-openings", f"file={opening_path}", "format=epd"]
    return cmd


# fastchess [Termination] tag -> what the site shows.
TERMINATIONS = {
    "time forfeit": "timeout",
    "illegal move": "illegal move",
    "abandoned": "crashed or stopped responding",
    "adjudication": "adjudication",
}


def termination(tag: str, board: chess.Board) -> str:
    tag = tag.strip().lower()
    if tag in TERMINATIONS:
        return TERMINATIONS[tag]
    if board.is_checkmate():
        return "checkmate"
    if board.is_stalemate():
        return "stalemate"
    if board.is_insufficient_material():
        return "insufficient material"
    if board.is_repetition(3):
        return "threefold repetition"
    if board.halfmove_clock >= 100:
        return "fifty-move rule"
    return tag or "unknown"


TIME_LEFT = re.compile(r"\btl=(\d+(?:\.\d+)?)s\b")


def clock(seconds: float) -> str:
    """[%clk] value, H:MM:SS.s"""
    tenths = round(seconds * 10)
    h, rest = divmod(tenths, 36000)
    m, rest = divmod(rest, 600)
    s, t = divmod(rest, 10)
    return f"{h}:{m:02d}:{s:02d}.{t}"


def add_clocks(game: chess.pgn.Game) -> None:
    """Turn fastchess's `tl=9.488s` into `[%clk 0:00:09.5]`, which the replay reads."""
    for node in game.mainline():
        m = TIME_LEFT.search(node.comment)
        if m:
            node.comment = f"[%clk {clock(float(m.group(1)))}] {node.comment}".strip()


def read_result(pgn_text: str, white_name: str, black_name: str) -> tuple[str, str, str]:
    """(result, termination, pgn) from fastchess's PGN for one game."""
    game = chess.pgn.read_game(io.StringIO(pgn_text))
    if game is None:
        raise GameError("fastchess wrote no game")
    white, black = game.headers.get("White"), game.headers.get("Black")
    if (white, black) != (white_name, black_name):
        raise GameError(f"colours came out wrong: {white} v {black}")
    result = game.headers.get("Result", "*")
    if result not in ("1-0", "0-1", "1/2-1/2"):
        raise GameError(f"game did not finish ({game.headers.get('Termination', 'no result')})")
    board = game.end().board()
    add_clocks(game)
    exported = game.accept(chess.pgn.StringExporter(headers=True, variations=False, comments=True))
    return result, termination(game.headers.get("Termination", ""), board), exported


# --------------------------------------------------------------------------- #
# one game
# --------------------------------------------------------------------------- #

def play(client: docker.DockerClient, white: Engine, black: Engine, fen: str | None = None) -> tuple[str, str, str]:
    """Play white v black in two sandboxes, from `fen` if given. Returns (result, termination, pgn)."""
    fastchess = shutil.which(FASTCHESS_BIN)
    if fastchess is None:
        raise GameError(f"fastchess not found ('{FASTCHESS_BIN}')")
    if display_name(white) == display_name(black):
        raise GameError("both players have the same engine name")
    with ExitStack() as stack, tempfile.TemporaryDirectory(prefix="game-") as tmp:
        try:
            sandboxes = [stack.enter_context(Sandbox(client, e)) for e in (white, black)]
        except Exception as exc:  # missing binary, SHA mismatch, Docker error
            raise GameError(f"sandbox failed: {exc}") from exc
        pgn_path = os.path.join(tmp, "game.pgn")
        opening_path = None
        if fen:
            opening_path = os.path.join(tmp, "opening.epd")
            with open(opening_path, "w") as f:
                f.write(fen + "\n")
        cmd = fastchess_command(fastchess, sandboxes[0].fastchess_args(), sandboxes[1].fastchess_args(), pgn_path,
                                opening_path)
        log.info("running: %s", " ".join(cmd))
        try:
            # cwd=tmp so fastchess's autosaved config.json doesn't pile up here.
            proc = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True, timeout=GAME_TIMEOUT, check=False)
        except subprocess.TimeoutExpired as exc:
            raise GameError(f"fastchess took longer than {GAME_TIMEOUT}s") from exc
        if not os.path.exists(pgn_path):
            tail = (proc.stdout + proc.stderr).strip()[-300:]
            raise GameError(f"fastchess exited {proc.returncode} without a game: {tail}")
        with open(pgn_path) as f:
            pgn_text = f.read()
    return read_result(pgn_text, display_name(white), display_name(black))


def run_once(conn, play_fn) -> bool:
    """Play at most one game. Returns False when nothing was waiting."""
    claimed = games.claim_next(conn)
    if claimed is None:
        return False
    game_id, white_id, black_id = claimed.id, claimed.white_id, claimed.black_id
    log.info("game %s: claimed", game_id)
    try:
        white, black = games.engine_for(conn, white_id), games.engine_for(conn, black_id)
        missing = [str(pid) for pid, e in ((white_id, white), (black_id, black)) if e is None]
        if missing:
            raise GameError(f"no engine for participant {', '.join(missing)}")
        fen = opening_for(load_openings(OPENINGS_FILE), claimed.stage, claimed.slot, claimed.game_no)
        result, how, pgn = play_fn(white, black, fen)
    except GameError as exc:
        log.warning("game %s: error: %s", game_id, exc)
        games.save_error(conn, game_id, str(exc))
        return True
    except Exception as exc:
        log.exception("game %s: crashed", game_id)
        games.save_error(conn, game_id, f"runner crashed: {exc}")
        return True
    games.save_played(conn, game_id, result, how, pgn)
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true", help="each slot plays at most one game, then exits")
    parser.add_argument("--parallel", type=int, default=int(os.getenv("PARALLEL", "1")),
                        help="games to play at once (default 1, or PARALLEL in .env)")
    args = parser.parse_args()
    if args.parallel < 1:
        parser.error("--parallel must be 1 or more")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(threadName)s %(levelname)s %(message)s")

    docker.from_env().ping()  # fail fast if Docker isn't running
    log.info("%s opening(s) from %s", len(load_openings(OPENINGS_FILE)), OPENINGS_FILE or "nowhere")
    log.info("playing up to %s game(s) at once", args.parallel)
    run_pool(args.parallel, args.once, docker_play)


if __name__ == "__main__":
    main()
