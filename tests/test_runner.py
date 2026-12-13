"""Tests for the parts of runner.py that don't need Docker, fastchess or a database.

    uv run --with pytest pytest
"""

import contextlib
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import chess
import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import runner  # noqa: E402
from referee import Record  # noqa: E402

def test_command_plays_one_game_with_fixed_colours():
    cmd = runner.fastchess_command("fastchess", ["-engine", "name=w"], ["-engine", "name=b"], "/tmp/e.jsonl")
    assert cmd[:5] == ["fastchess", "-engine", "name=w", "-engine", "name=b"]
    for flag, value in (("-rounds", "1"), ("-games", "1")):
        assert cmd[cmd.index(flag) + 1] == value
    assert "-noswap" in cmd
    assert cmd[cmd.index("-events") + 1] == "file=/tmp/e.jsonl"


def test_command_uses_the_opening_when_there_is_one():
    assert "-openings" not in runner.fastchess_command("fastchess", [], [], "/tmp/e.jsonl")
    cmd = runner.fastchess_command("fastchess", [], [], "/tmp/e.jsonl", "/tmp/opening.epd")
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


class FakeSandbox:
    """A sandbox whose container is in `status`."""

    def __init__(self, client, engine, freeze_idle=False):
        self.status = client
        self.container = self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def reload(self):
        pass

    def thaw(self):
        pass

    def fastchess_args(self):
        return ["-engine", "name=Zoe-bot", "cmd=docker"]


def test_bots_are_named_after_their_colour():
    assert runner.engine_args(FakeSandbox("running", None), "black") == ["-engine", "name=black", "cmd=docker"]


@pytest.fixture
def play(monkeypatch):
    """runner.play with no Docker and no fastchess: each game ends the way `ends` says next."""
    ends = []
    bots = [SimpleNamespace(team_name=name, engine_name="bot") for name in ("Ana", "Ben")]

    def go(status="running"):
        return runner.play(status, *bots)

    monkeypatch.setattr(runner.shutil, "which", lambda name: "fastchess")
    monkeypatch.setattr(runner, "Sandbox", FakeSandbox)
    monkeypatch.setattr(runner, "follow", lambda *args: ends.pop(0))
    go.ends = ends
    return go


BLACK_FAILED = (Record(), "exited", 'Fatal; black engine startup failure: "no uciok"')
WHITE_LOST = (Record(finished={"result": "0-1", "termination": "disconnect", "reason": "White disconnects"}),
              "finished", "")


def test_a_bot_that_crashes_loses(play):
    play.ends[:] = [WHITE_LOST]
    result, how, pgn = play()
    assert (result, how) == ("0-1", "crashed or stopped responding")
    assert '[White "Ana-bot"]' in pgn and "White disconnects" in pgn


def test_a_bot_that_does_not_start_gets_another_chance(play):
    play.ends[:] = [BLACK_FAILED, WHITE_LOST]
    assert play()[0] == "0-1"


def test_a_bot_that_never_starts_loses(play):
    play.ends[:] = [BLACK_FAILED, BLACK_FAILED]
    result, how, pgn = play()
    assert (result, how) == ("1-0", "crashed or stopped responding")
    assert '[Result "1-0"]' in pgn


def test_a_lost_sandbox_is_not_the_bots_fault(play):
    play.ends[:] = [WHITE_LOST]
    with pytest.raises(runner.GameError, match="sandbox stopped"):
        play("exited")


class FakeConn:
    """Stands in for the games module's DB calls."""


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(runner, "RETRY_SECONDS", 0)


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


def test_run_once_tries_again_before_giving_up(db):
    db["engines"] = {1: "w", 2: "b"}
    goes = [runner.GameError("docker is busy"), OSError("docker is busy"), ("1-0", "checkmate", "pgn")]

    def flaky(w, b, fen):
        go = goes.pop(0)
        if isinstance(go, Exception):
            raise go
        return go

    runner.run_once(FakeConn(), flaky)
    assert db["saved"] == (7, "1-0", "checkmate", "pgn")
    assert db["error"] is None


def test_a_result_is_not_lost_when_the_database_restarts(db, monkeypatch):
    db["engines"] = {1: "w", 2: "b"}
    down = [psycopg.errors.AdminShutdown("shutting down"), psycopg.OperationalError("still starting")]
    connections = []

    def connect():
        connections.append("new")
        if len(connections) == 1:
            raise down[1]
        return contextlib.nullcontext("new connection")

    def save(conn, *row):
        if conn != "new connection":
            raise down[0]
        db["saved"] = row

    monkeypatch.setattr(runner.games, "connect", connect)
    monkeypatch.setattr(runner.games, "save_played", save)
    runner.run_once(FakeConn(), lambda w, b, fen: ("1-0", "checkmate", "pgn"))
    assert db["saved"] == (7, "1-0", "checkmate", "pgn")
    assert db["error"] is None


def test_a_slot_outlives_an_error_nobody_expected(monkeypatch):
    stop = threading.Event()
    calls = []

    def claim(conn):
        calls.append(conn)
        if len(calls) == 1:
            raise RuntimeError("surprise")
        stop.set()

    monkeypatch.setattr(stop, "wait", lambda seconds: None)
    monkeypatch.setattr(runner.games, "connect", lambda: contextlib.nullcontext("conn"))
    monkeypatch.setattr(runner.games, "requeue_stale", lambda conn, minutes: 0)
    monkeypatch.setattr(runner.games, "claim_next", claim)
    runner.run_worker(None, False, stop)
    assert len(calls) == 2


def test_clean_up_requeues_every_running_game(monkeypatch):
    removed, minutes = [], []
    box = SimpleNamespace(remove=lambda force: removed.append(force))
    client = SimpleNamespace(containers=SimpleNamespace(list=lambda **kw: [box, box]))
    monkeypatch.setattr(runner.games, "connect", lambda: contextlib.nullcontext("conn"))
    monkeypatch.setattr(runner.games, "requeue_stale", lambda conn, m: minutes.append(m) or 2)
    runner.clean_up(client)
    assert (removed, minutes) == ([True, True], [0])


def test_pool_plays_games_at_the_same_time(monkeypatch):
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
