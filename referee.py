"""Play one game with fastchess and decide who won.

fastchess keeps the clocks and checks the moves, but three kinds of bot get past it:

  * One that crashes or hangs. fastchess stops without writing the game to its
    PGN, so there is nothing to read a result from.
  * One that keeps printing but never moves. Its wait for a move starts again
    with every line, so the bot never runs out of time, and it holds every line
    in memory until the machine has none left.
  * One whose `id name` holds quotes or control characters, which go into the
    PGN's tags as they are.

So the result is read from fastchess's event stream (`-events`, one JSON object
per line), which has the score and every move as they happen, and the PGN is
written here. `follow` watches the stream while the game runs and stops it when
a bot is stuck.

A bot that breaks loses. Only a fault of ours (Docker, fastchess itself) is a
GameError.
"""

import json
import os
import re
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field

import chess
import chess.pgn

RESULTS = ("1-0", "0-1", "1/2-1/2")
LOSS = {"white": "0-1", "black": "1-0"}
CRASHED = "crashed or stopped responding"

# fastchess's termination -> what the site shows. "normal" comes from the board.
TERMINATIONS = {
    "time_forfeit": "timeout",
    "illegal_move": "illegal move",
    "disconnect": CRASHED,
    "stall": CRASHED,
    "adjudication": "adjudication",
}

# How long a bot may go without moving after its clock has run out. fastchess
# ends the game itself well before this unless the bot keeps printing.
OVERTIME_S = float(os.getenv("OVERTIME_S", "60"))
# fastchess normally needs a few MB.
MAX_FASTCHESS_MB = int(os.getenv("MAX_FASTCHESS_MB", "512"))
POLL_S = 0.1

STARTUP_FAILURE = re.compile(r"Fatal; (white|black) engine startup failure")


class GameError(Exception):
    """The game could not be run. Not the bots' fault; the game is marked `error`."""


class StartupFailure(Exception):
    """A bot didn't start. `colour` says which."""

    def __init__(self, colour: str):
        super().__init__(f"{colour}'s bot did not start")
        self.colour = colour


@dataclass
class Record:
    """What the event stream has said about the game so far."""

    fen: str = chess.STARTING_FEN
    moves: list[tuple[str, int | None]] = field(default_factory=list)  # (uci, the mover's clock after it, ms)
    clocks: dict[str, int | None] = field(default_factory=dict)
    finished: dict | None = None
    aborted: bool = False

    def add(self, event: dict) -> None:
        kind = event.get("event")
        if kind == "game_started":
            self.fen = event.get("start_fen") or chess.STARTING_FEN
        elif kind == "move" and "fen" in event:  # no fen: illegal or too late, so it wasn't played
            self.moves.append((event["move"], event.get("wtime" if event["side"] == "white" else "btime")))
        elif kind == "game_finished":
            self.finished = event
        elif kind == "game_aborted":
            self.aborted = True
        if "wtime" in event:
            self.clocks = {"white": event["wtime"], "black": event.get("btime")}

    @property
    def to_move(self) -> str:
        white_starts = self.fen.split()[1] == "w"
        return "white" if white_starts == (len(self.moves) % 2 == 0) else "black"

    @property
    def patience_s(self) -> float:
        """How long the bot to move may take before something must be wrong."""
        return (self.clocks.get(self.to_move) or 0) / 1000 + OVERTIME_S


# --------------------------------------------------------------------------- #
# running fastchess
# --------------------------------------------------------------------------- #

def memory_mb(pid: int) -> float:
    """Memory a process is using. 0 where /proc doesn't say."""
    try:
        with open(f"/proc/{pid}/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1e6
    except (OSError, ValueError, IndexError):
        return 0


def follow(cmd: list[str], cwd: str, events_path: str, timeout_s: float) -> tuple[Record, str, str]:
    """Run fastchess until the game is over. Returns (record, why it ended, its last output).

    Why: "finished", "exited" (fastchess stopped without a result), "stuck" (a
    bot is past its time and fastchess hasn't noticed), "memory" or "too long".
    """
    # The bots' stderr comes out of fastchess's. Nobody reads it, and a bot could
    # fill our memory with it.
    proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, errors="replace")
    tail: deque[str] = deque(maxlen=20)

    def pump():
        for line in proc.stdout:
            tail.append(line[:300])

    pumping = threading.Thread(target=pump, daemon=True)
    pumping.start()

    record, seen, partial = Record(), 0, b""
    started = moved = time.monotonic()
    try:
        while True:
            exited = proc.poll() is not None  # before reading, so nothing it wrote last is missed
            if os.path.exists(events_path):
                with open(events_path, "rb") as f:
                    f.seek(seen)
                    chunk = f.read()
                seen += len(chunk)
                *lines, partial = (partial + chunk).split(b"\n")
                for line in lines:
                    record.add(json.loads(line))
                    moved = time.monotonic()
            now = time.monotonic()
            if record.finished:
                why = "finished"
            elif exited or record.aborted:
                why = "exited"
            elif memory_mb(proc.pid) > MAX_FASTCHESS_MB:
                why = "memory"
            elif now - moved > record.patience_s:
                why = "stuck"
            elif now - started > timeout_s:
                why = "too long"
            else:
                time.sleep(POLL_S)
                continue
            break
        if why == "exited":
            try:
                proc.wait(timeout=5)  # an aborted game: let it print why
            except subprocess.TimeoutExpired:
                pass
    finally:
        # Once the score is in, fastchess only waits for the bots to quit, up to
        # a minute for one that hangs. Removing the sandboxes sees to that.
        proc.kill()
        proc.wait()
        pumping.join(timeout=5)
    return record, why, "".join(tail)


def decide(record: Record, why: str, output: str) -> tuple[str, str, str]:
    """(result, fastchess termination, reason) for a game that has ended."""
    if record.finished:
        result, how = record.finished.get("result"), record.finished.get("termination", "")
        if result in RESULTS and how != "interrupted":
            return result, how, record.finished.get("reason", "")
    failed = STARTUP_FAILURE.search(output)
    if failed:
        raise StartupFailure(failed.group(1))
    if not record.moves or why == "too long":
        raise GameError(f"no result ({why}): {output.strip()[-300:]}")
    # Something went wrong on this bot's move.
    loser = record.to_move
    if why == "stuck":
        return LOSS[loser], "time_forfeit", f"{loser.capitalize()} never moved"
    return LOSS[loser], "disconnect", f"{loser.capitalize()} {CRASHED}"


# --------------------------------------------------------------------------- #
# the PGN
# --------------------------------------------------------------------------- #

def termination(how: str, board: chess.Board) -> str:
    """What the site shows for how the game ended."""
    if how in TERMINATIONS:
        return TERMINATIONS[how]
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
    return how or "unknown"


def clock(ms: int) -> str:
    """[%clk] value, H:MM:SS.s"""
    tenths = round(ms / 100)
    h, rest = divmod(tenths, 36000)
    m, rest = divmod(rest, 600)
    s, t = divmod(rest, 10)
    return f"{h}:{m:02d}:{s:02d}.{t}"


def header(text: str) -> str:
    """Text that can't end a PGN tag early."""
    return re.sub(r'["\\\r\n]', "'", text)


def push(board: chess.Board, uci: str) -> chess.Move:
    """The move fastchess accepted, as python-chess has it."""
    for text in (uci, uci[:4]):  # fastchess ignores a promotion letter on a move that isn't one
        try:
            return board.push_uci(text)
        except ValueError:
            pass
    raise GameError(f"fastchess played {uci} in {board.fen()}")


def write_pgn(record: Record, white: str, black: str, result: str, how: str, reason: str) -> tuple[str, str]:
    """(termination for the site, PGN). The clocks are what the replay shows."""
    board = chess.Board(record.fen)
    game = chess.pgn.Game()
    game.setup(board)
    game.headers.update({"Event": "Antler x MDN", "White": header(white), "Black": header(black), "Result": result})
    node = game
    for uci, ms in record.moves:
        node = node.add_variation(push(board, uci))
        if ms is not None:
            node.comment = f"[%clk {clock(ms)}]"
    shown = termination(how, board)
    game.headers["Termination"] = shown
    if how != "normal" and reason:
        node.comment = f"{node.comment} {header(reason)}".strip()
    return shown, game.accept(chess.pgn.StringExporter(headers=True, variations=False, comments=True))
