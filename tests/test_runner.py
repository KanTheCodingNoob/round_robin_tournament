"""Tests for the parts of runner.py that don't need Docker, fastchess or a database.

    uv run --with pytest pytest
"""

import sys
from pathlib import Path

import chess
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import runner  # noqa: E402

# Shaped like fastchess's output with `-pgnout timeleft=true`.
FOOLS_MATE = """[Event "Fastchess Tournament"]
[Site "?"]
[Date "2026.12.03"]
[Round "1"]
[White "ana-ana_bot"]
[Black "ben-ben_bot"]
[Result "0-1"]
[GameDuration "00:00:01"]
[PlyCount "4"]
[Termination "normal"]
[TimeControl "10+0.1"]

1. f3 {+0.10/5 0.120s, tl=9.980s} e5 {-0.20/6 0.130s, tl=9.970s}
2. g4 {+0.00/4 0.100s, tl=9.980s} Qh4# {+M1/1 0.010s, tl=10.090s, Black mates} 0-1
"""


def test_reads_result_and_termination():
    result, how, pgn = runner.read_result(FOOLS_MATE, "ana-ana_bot", "ben-ben_bot")
    assert result == "0-1"
    assert how == "checkmate"
    assert "Qh4#" in pgn


def test_time_left_becomes_clk_comments():
    _, _, pgn = runner.read_result(FOOLS_MATE, "ana-ana_bot", "ben-ben_bot")
    assert "{ [%clk 0:00:10.0] +0.10/5 0.120s, tl=9.980s }" in pgn
    assert "{ [%clk 0:00:10.1] +M1/1 0.010s, tl=10.090s, Black mates }" in pgn
    assert pgn.count("[%clk ") == 4


def test_clock_format():
    assert runner.clock(9.488) == "0:00:09.5"
    assert runner.clock(75.0) == "0:01:15.0"
    assert runner.clock(3725.3) == "1:02:05.3"


@pytest.mark.parametrize(("tag", "expected"), [
    ("time forfeit", "timeout"),
    ("illegal move", "illegal move"),
    ("abandoned", "crashed or stopped responding"),
    ("adjudication", "adjudication"),
])
def test_fastchess_terminations(tag, expected):
    assert runner.termination(tag, chess.Board()) == expected


def test_draw_terminations_come_from_the_board():
    stalemate = chess.Board("7k/5Q2/6K1/8/8/8/8/8 b - - 0 1")
    assert runner.termination("normal", stalemate) == "stalemate"
    bare_kings = chess.Board("8/8/8/4k3/8/8/8/4K3 w - - 0 1")
    assert runner.termination("normal", bare_kings) == "insufficient material"
    fifty = chess.Board("8/8/8/4k3/8/8/3R4/4K3 w - - 100 80")
    assert runner.termination("normal", fifty) == "fifty-move rule"


def test_wrong_colours_are_an_error():
    with pytest.raises(runner.GameError, match="colours"):
        runner.read_result(FOOLS_MATE, "ben-ben_bot", "ana-ana_bot")


def test_unfinished_game_is_an_error():
    unfinished = FOOLS_MATE.replace('[Result "0-1"]', '[Result "*"]').replace(" 0-1\n", " *\n")
    unfinished = unfinished.replace('"normal"', '"unterminated"')
    with pytest.raises(runner.GameError, match="did not finish"):
        runner.read_result(unfinished, "ana-ana_bot", "ben-ben_bot")


def test_empty_pgn_is_an_error():
    with pytest.raises(runner.GameError):
        runner.read_result("", "a", "b")


def test_command_plays_one_game_with_fixed_colours():
    cmd = runner.fastchess_command("fastchess", ["-engine", "name=w"], ["-engine", "name=b"], "/tmp/g.pgn")
    assert cmd[:5] == ["fastchess", "-engine", "name=w", "-engine", "name=b"]
    for flag, value in (("-rounds", "1"), ("-games", "1")):
        assert cmd[cmd.index(flag) + 1] == value
    assert "-noswap" in cmd
    assert "timeleft=true" in cmd


def test_command_uses_the_opening_when_there_is_one():
    assert "-openings" not in runner.fastchess_command("fastchess", [], [], "/tmp/g.pgn")
    cmd = runner.fastchess_command("fastchess", [], [], "/tmp/g.pgn", "/tmp/opening.epd")
    assert cmd[cmd.index("-openings") + 1:] == ["file=/tmp/opening.epd", "format=epd"]


def test_bundled_openings_are_distinct_and_white_moves_first():
    fens = runner.load_openings(str(Path(runner.__file__).with_name("openings.epd")))
    assert len({fen.split()[0] for fen in fens}) == len(fens) >= 20
    for fen in fens:
        board = chess.Board(fen)
        assert board.is_valid() and not board.is_check() and not board.is_game_over()
        assert (board.turn, board.fullmove_number) == (chess.WHITE, 5)


def test_no_openings_file_means_the_normal_start():
    assert runner.load_openings("") == []
    assert runner.opening_for([], "round_robin", 1, 1) is None


@pytest.mark.parametrize(("text", "error"), [("", "no openings"), ("8/8/8/8/8/8/8/8 w - -\n", "invalid opening")])
def test_bad_openings_file_is_refused(tmp_path, text, error):
    path = tmp_path / "bad.epd"
    path.write_text(text)
    with pytest.raises(ValueError, match=error):
        runner.load_openings(str(path))


def test_each_opening_is_played_once_with_each_colour():
    fens = [f"fen{i}" for i in range(31)]
    for slot in range(1, 67):  # 12 players, 6 games a pair
        picks = [runner.opening_for(fens, "round_robin", slot, n) for n in range(1, 7)]
        assert picks[0] == picks[1] and picks[2] == picks[3] and picks[4] == picks[5]
        assert len(set(picks)) == 3
        assert picks == [runner.opening_for(fens, "round_robin", slot, n) for n in range(1, 7)]  # a rerun is the same
    first = {runner.opening_for(fens, "round_robin", slot, 1) for slot in range(1, 67)}
    assert len(first) > 15  # the pairs don't all get the same one


def test_openings_wrap_round_when_there_are_more_games_than_openings():
    assert {runner.opening_for(["a", "b"], "final", 1, n) for n in range(1, 21)} == {"a", "b"}


def test_reads_a_game_that_started_from_an_opening():
    pgn = FOOLS_MATE.replace("1. f3", "5. f3").replace("2. g4", "6. g4").replace(
        '[Termination', '[SetUp "1"]\n[FEN "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 5"]\n[Termination')
    result, how, out = runner.read_result(pgn, "ana-ana_bot", "ben-ben_bot")
    assert (result, how) == ("0-1", "checkmate")
    assert '[SetUp "1"]' in out and "KQkq - 0 5" in out and "5. f3" in out


class FakeConn:
    """Stands in for the games module's DB calls."""


@pytest.fixture
def db(monkeypatch):
    state = {"queue": [runner.games.Claimed(7, 1, 2, "round_robin", 4, 3)], "engines": {}, "saved": None, "error": None}
    monkeypatch.setattr(runner.games, "claim_next", lambda conn: state["queue"].pop(0) if state["queue"] else None)
    monkeypatch.setattr(runner.games, "engine_for", lambda conn, pid: state["engines"].get(pid))
    monkeypatch.setattr(runner.games, "save_played", lambda conn, gid, *row: state.update(saved=(gid, *row)))
    monkeypatch.setattr(runner.games, "save_error", lambda conn, gid, why: state.update(error=(gid, why)))
    return state


def test_run_once_saves_a_played_game(db):
    db["engines"] = {1: "white bot", 2: "black bot"}
    assert runner.run_once(FakeConn(), lambda w, b, fen: ("1-0", "checkmate", f"{w} v {b} from {fen}")) is True
    fen = runner.opening_for(runner.load_openings(runner.OPENINGS_FILE), "round_robin", 4, 3)
    assert db["saved"] == (7, "1-0", "checkmate", f"white bot v black bot from {fen}")
    assert runner.run_once(FakeConn(), lambda w, b, fen: None) is False


def test_run_once_missing_engine_is_an_error(db):
    db["engines"] = {1: "white bot"}
    runner.run_once(FakeConn(), lambda w, b, fen: pytest.fail("should not play"))
    assert db["error"] == (7, "no engine for participant 2")


def test_run_once_runner_crash_is_an_error(db):
    db["engines"] = {1: "w", 2: "b"}

    def boom(w, b, fen):
        raise OSError("docker went away")

    runner.run_once(FakeConn(), boom)
    assert db["saved"] is None
    assert db["error"] == (7, "runner crashed: docker went away")


def test_pool_plays_games_at_the_same_time(monkeypatch):
    import contextlib
    import threading
    import time

    queue = [runner.games.Claimed(i, 1, 2, "round_robin", i, 1) for i in range(1, 9)]
    lock = threading.Lock()
    saved, live, peak = [], [0], [0]

    def claim(conn):
        with lock:
            return queue.pop(0) if queue else None

    monkeypatch.setattr(runner.games, "connect", lambda: contextlib.nullcontext("conn"))
    monkeypatch.setattr(runner.games, "requeue_stale", lambda conn, minutes: 0)
    monkeypatch.setattr(runner.games, "claim_next", claim)
    monkeypatch.setattr(runner.games, "engine_for", lambda conn, pid: f"bot{pid}")
    monkeypatch.setattr(runner.games, "save_played", lambda conn, gid, *row: saved.append(gid))

    def make_play():
        def play(w, b, fen):
            with lock:
                live[0] += 1
                peak[0] = max(peak[0], live[0])
            time.sleep(0.2)
            with lock:
                live[0] -= 1
            return "1-0", "checkmate", "pgn"
        return play

    started = time.monotonic()
    # once=True: every slot plays one game and stops, so two rounds of the pool
    # play all eight games.
    runner.run_pool(4, True, make_play)
    runner.run_pool(4, True, make_play)
    assert sorted(saved) == list(range(1, 9))
    assert peak[0] == 4
    assert time.monotonic() - started < 1.5  # 8 x 0.2 s one at a time would be 1.6 s
