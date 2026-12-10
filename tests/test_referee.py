"""Tests for referee.py. A small script stands in for fastchess.

    uv run --with pytest pytest
"""

import json
import sys
import textwrap
import time
from pathlib import Path

import chess
import chess.pgn
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import referee  # noqa: E402
from referee import CRASHED, GameError, Record, StartupFailure, decide, write_pgn  # noqa: E402

STARTED = {"event": "game_started", "start_fen": chess.STARTING_FEN, "wtime": 10100, "btime": 10100}


def move(uci, side="white", wtime=9900, btime=10100, **more):
    return {"event": "move", "side": side, "move": uci, "legal": True, "fen": "x", "wtime": wtime, "btime": btime, **more}


def finished(result, how, reason=""):
    return {"event": "game_finished", "result": result, "termination": how, "reason": reason}


def record(*events):
    r = Record()
    for event in (STARTED, *events):
        r.add(event)
    return r


# --- whose fault it was -------------------------------------------------------

def test_fastchess_decides_when_it_can():
    assert decide(record(finished("1/2-1/2", "normal", "Draw")), "finished", "") == ("1/2-1/2", "normal", "Draw")


@pytest.mark.parametrize("why", ["exited", "memory", "stuck"])
def test_the_bot_to_move_loses_when_fastchess_gives_no_result(why):
    assert decide(record(move("e2e4")), why, "")[0] == "1-0"  # black's move
    assert decide(record(move("e2e4"), move("e7e5", "black")), why, "")[0] == "0-1"


def test_stuck_shows_as_a_timeout_and_the_rest_as_a_crash():
    shown = {why: write_pgn(record(), "a", "b", *decide(record(move("e2e4")), why, ""))[0]
             for why in ("stuck", "memory", "exited")}
    assert shown == {"stuck": "timeout", "memory": CRASHED, "exited": CRASHED}


def test_black_can_move_first():
    r = Record()
    r.add({**STARTED, "start_fen": "4k3/8/8/8/8/8/4P3/4K3 b - - 0 1"})
    assert r.to_move == "black"
    r.add(move("e8d8", "black"))
    assert r.to_move == "white"


def test_a_bot_that_does_not_start_is_named():
    with pytest.raises(StartupFailure) as failed:
        decide(record(), "exited", 'Fatal; black engine startup failure: "no uciok"\nFinished match\n')
    assert failed.value.colour == "black"


@pytest.mark.parametrize(("events", "why"), [
    ((), "exited"),                                          # nothing happened: can't tell whose fault
    ((move("e2e4"),), "too long"),
    ((finished("*", "interrupted"),), "finished"),
])
def test_otherwise_nobody_loses(events, why):
    with pytest.raises(GameError):
        decide(record(*events), why, "")


def test_a_move_that_was_not_played_does_not_count():
    late = {k: v for k, v in move("e7e5", "black").items() if k != "fen"}
    r = record(move("e2e4"), late)
    assert [uci for uci, _ in r.moves] == ["e2e4"]


# --- the PGN ------------------------------------------------------------------

FOOLS_MATE = (move("f2f3", wtime=9980), move("e7e5", "black", btime=9970), move("g2g4", wtime=9980),
              move("d8h4", "black", btime=10090))


def test_pgn_has_the_moves_result_and_clocks():
    how, pgn = write_pgn(record(*FOOLS_MATE), "ana-bot", "ben-bot", "0-1", "normal", "Black mates")
    assert how == "checkmate"
    for part in ('[White "ana-bot"]', '[Black "ben-bot"]', '[Result "0-1"]', '[Termination "checkmate"]',
                 "Qh4#", "{ [%clk 0:00:10.1] }"):
        assert part in pgn
    assert pgn.count("[%clk ") == 4
    assert "Black mates" not in pgn


def test_pgn_from_an_opening():
    fen = "r1bqkb1r/1ppp1ppp/p1n2n2/4p3/B3P3/5N2/PPPP1PPP/RNBQK2R w KQkq - 2 5"
    r = Record()
    r.add({**STARTED, "start_fen": fen})
    r.add(move("e1g1"))
    _, pgn = write_pgn(r, "a", "b", "1-0", "illegal_move", "Black makes an illegal move: a1a1")
    assert f'[FEN "{fen}"]' in pgn and '[SetUp "1"]' in pgn
    assert "5. O-O" in pgn and "Black makes an illegal move" in pgn


def test_a_name_cannot_add_tags_to_the_pgn():
    _, pgn = write_pgn(record(), 'x"]\n[Result "1-0', "b", "0-1", "disconnect", "")
    game = chess.pgn.read_game(__import__("io").StringIO(pgn))
    assert game.headers["Result"] == "0-1"


def test_a_needless_promotion_letter_is_dropped():
    _, pgn = write_pgn(record(move("e2e4q")), "a", "b", "1-0", "disconnect", "")
    assert "1. e4" in pgn


def test_draws_are_named_from_the_board():
    stalemate = chess.Board("7k/5Q2/6K1/8/8/8/8/8 b - - 0 1")
    assert referee.termination("normal", stalemate) == "stalemate"
    bare_kings = chess.Board("8/8/8/4k3/8/8/8/4K3 w - - 0 1")
    assert referee.termination("normal", bare_kings) == "insufficient material"
    fifty = chess.Board("8/8/8/4k3/8/8/3R4/4K3 w - - 100 80")
    assert referee.termination("normal", fifty) == "fifty-move rule"


@pytest.mark.parametrize(("how", "shown"), [
    ("time_forfeit", "timeout"), ("illegal_move", "illegal move"), ("disconnect", CRASHED), ("stall", CRASHED)])
def test_terminations(how, shown):
    assert referee.termination(how, chess.Board()) == shown


def test_clock_format():
    assert referee.clock(9488) == "0:00:09.5"
    assert referee.clock(75000) == "0:01:15.0"
    assert referee.clock(3725300) == "1:02:05.3"


# --- watching fastchess -------------------------------------------------------

@pytest.fixture
def watch(tmp_path):
    """Run `body` as fastchess: say(event) writes an event."""
    def go(body, timeout_s=10):
        script, events = tmp_path / "fastchess.py", tmp_path / "events.jsonl"
        script.write_text("import json, sys, time\nout = open(sys.argv[1], 'w')\n"
                          "def say(e):\n    out.write(json.dumps(e) + '\\n'); out.flush()\n"
                          f"START = {STARTED!r}\nE4 = {move('e2e4')!r}\n" + textwrap.dedent(body))
        started = time.monotonic()
        result = referee.follow([sys.executable, str(script), str(events)], str(tmp_path), str(events), timeout_s)
        assert time.monotonic() - started < 8
        return result
    return go


def test_stops_as_soon_as_the_score_is_in(watch):
    end = json.dumps(finished("1-0", "stall"))
    r, why, _ = watch(f"say(START); say(E4); say({end!s}); time.sleep(60)")
    assert why == "finished"
    assert decide(r, why, "")[0] == "1-0"


def test_sees_a_result_written_just_before_the_end(watch):
    end = json.dumps(finished("1-0", "normal"))
    assert watch(f"say(START); say({end!s})")[0].finished["result"] == "1-0"


def test_keeps_what_fastchess_said_when_it_gives_up(watch):
    _, why, output = watch("say(START); print('Fatal; white engine startup failure: x'); sys.exit(1)")
    assert why == "exited"
    assert "white engine startup failure" in output


def test_a_bot_that_prints_for_ever_is_stuck(watch, monkeypatch):
    monkeypatch.setattr(referee, "OVERTIME_S", 0.5)
    r, why, _ = watch("START['wtime'] = E4['btime'] = 500\nsay(START); say(E4)\nwhile True: print('info depth 1'); time.sleep(.01)")
    assert why == "stuck"
    assert decide(r, why, "")[:2] == ("1-0", "time_forfeit")


def test_a_bot_that_fills_the_memory_is_stopped(watch, monkeypatch):
    monkeypatch.setattr(referee, "memory_mb", lambda pid: 9999)
    r, why, _ = watch("say(START); say(E4); time.sleep(60)")
    assert why == "memory"


def test_a_game_has_a_time_limit(watch):
    assert watch("say(START); say(E4); time.sleep(60)", timeout_s=1)[1] == "too long"
