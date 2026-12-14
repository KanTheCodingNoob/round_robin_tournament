"""relay.py: the bot is frozen exactly while it waits, and nothing it says is changed.

    uv run --with pytest pytest
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import relay  # noqa: E402

RELAY = str(Path(relay.__file__))


class Game:
    """A Relay wired to a freeze file, noting whether the bot was frozen as each message got through."""

    def __init__(self, tmp_path, freeze=True):
        self.path = tmp_path / "cgroup.freeze"
        self.path.write_text("0")
        self.to_bot, self.to_fastchess = [], []
        self.relay = relay.Relay(str(self.path) if freeze else None,
                                 lambda b: self.to_bot.append((b, self.frozen())),
                                 lambda b: self.to_fastchess.append((b, self.frozen())))

    def frozen(self):
        return self.path.read_text() == "1"

    def send(self, text):
        self.relay.from_fastchess(text.encode())

    def answer(self, text):
        self.relay.from_bot(text.encode())


def test_the_bot_is_frozen_after_each_answer_and_thawed_before_each_command(tmp_path):
    g = Game(tmp_path)
    g.send("uci\n")
    g.answer("id name bot\nuciok\n")
    assert g.frozen()
    g.send("isready\n")
    g.answer("readyok\n")
    assert g.frozen()
    g.send("position startpos\ngo wtime 10000 btime 10000 winc 100 binc 100\n")
    g.answer("info depth 1 score cp 20\n")
    assert not g.frozen()  # still thinking on its own time
    g.answer("bestmove e2e4\n")
    assert g.frozen()
    # It never hears a command while frozen, and fastchess only ever hears an answer once it is frozen.
    assert [frozen for _, frozen in g.to_bot] == [False, False, False]
    assert [frozen for _, frozen in g.to_fastchess] == [True, True, False, True]


def test_everything_passes_through_unchanged(tmp_path):
    g = Game(tmp_path)
    chunks = ["uci\n", "setoption name Hash value 16\n", "isready\n", "go movetime 50\n", "quit\n"]
    for c in chunks:
        g.send(c)
    answers = ["id name x\r\n", "uciok\n", "readyok\n", "info string \xe9\n", "bestmove a7a8q ponder e2e4\n"]
    for a in answers:
        g.answer(a)
    assert [b for b, _ in g.to_bot] == [c.encode() for c in chunks]
    assert [b for b, _ in g.to_fastchess] == [a.encode() for a in answers]


def test_an_answer_split_across_reads_still_freezes(tmp_path):
    g = Game(tmp_path)
    g.send("go wtime 1000 btime 1000\n")
    g.answer("info depth 3\nbest")
    assert not g.frozen()
    g.answer("move e2e4")
    assert not g.frozen()  # fastchess can't act on it until the line ends
    g.answer("\n")
    assert g.frozen()


@pytest.mark.parametrize("line", ["   bestmove e2e4", " " * 100 + "bestmove e2e4", "\tbestmove e2e4\r"])
def test_padding_does_not_hide_an_answer(tmp_path, line):
    g = Game(tmp_path)
    g.send("go wtime 1000 btime 1000\n")
    g.answer(line + "\n")
    assert g.frozen()


def test_only_the_answer_to_what_was_asked_freezes(tmp_path):
    g = Game(tmp_path)
    g.send("go wtime 1000 btime 1000\n")
    g.answer("readyok\n")  # nobody asked
    g.answer("info string bestmove e2e4\n")
    assert not g.frozen()
    # fastchess asks again before the move comes: wait for that answer too.
    g.send("isready\n")
    g.answer("bestmove e2e4\n")
    assert not g.frozen()
    g.answer("readyok\n")
    assert g.frozen()


def test_a_line_that_never_ends_uses_no_memory(tmp_path):
    g = Game(tmp_path)
    g.send("go wtime 1000 btime 1000\n")
    for _ in range(100):
        g.answer("x" * 65536)
    assert len(g.relay.outbound.head) <= 32


def test_a_freeze_file_that_cannot_be_written_means_no_freezing(tmp_path, capsys):
    g = Game(tmp_path)
    g.relay.freeze_path = str(tmp_path / "missing" / "cgroup.freeze")
    g.send("go wtime 1000 btime 1000\n")
    g.answer("bestmove e2e4\n")
    g.send("quit\n")
    assert len(g.to_fastchess) == 1 and len(g.to_bot) == 2
    assert g.relay.freeze_path is None
    assert "carrying on without" in capsys.readouterr().err


def test_without_a_freeze_file_it_only_passes_messages(tmp_path):
    g = Game(tmp_path, freeze=False)
    g.send("go wtime 1000 btime 1000\n")
    g.answer("bestmove e2e4\n")
    assert not g.frozen() and len(g.to_fastchess) == 1


BOT = """
import sys
for line in sys.stdin:
    word = line.split()[0] if line.split() else ""
    if word == "uci": print("id name fake\\nuciok", flush=True)
    elif word == "isready": print("readyok", flush=True)
    elif word == "go": print("info depth 1\\nbestmove e2e4", flush=True)
    elif word == "quit": break
"""


def test_end_to_end_with_a_real_process(tmp_path):
    bot = tmp_path / "bot.py"
    bot.write_text(BOT)
    freeze = tmp_path / "cgroup.freeze"
    freeze.write_text("0")
    proc = subprocess.Popen([sys.executable, RELAY, str(freeze), sys.executable, str(bot)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)

    def ask(command, until):
        proc.stdin.write(command + "\n")
        proc.stdin.flush()
        lines = []
        while not lines or lines[-1] != until:
            lines.append(proc.stdout.readline().rstrip("\n"))
        return lines

    assert ask("uci", "uciok") == ["id name fake", "uciok"] and freeze.read_text() == "1"
    assert ask("isready", "readyok") == ["readyok"] and freeze.read_text() == "1"
    assert ask("go movetime 10", "bestmove e2e4") == ["info depth 1", "bestmove e2e4"]
    assert freeze.read_text() == "1"
    proc.stdin.write("quit\n")
    proc.stdin.close()
    assert proc.wait(timeout=10) == 0
    assert freeze.read_text() == "0"  # left thawed


def test_the_bots_exit_code_comes_through(tmp_path):
    code = subprocess.run([sys.executable, RELAY, "-", sys.executable, "-c", "import sys; sys.exit(3)"],
                          stdin=subprocess.DEVNULL, timeout=10, check=False).returncode
    assert code == 3


@pytest.mark.skipif(not os.path.exists("/sys/fs/cgroup/cgroup.controllers"), reason="needs cgroup v2")
def test_the_freeze_file_pattern_matches_a_docker_scope():
    import main

    assert main.FREEZE_FILE.fullmatch("/sys/fs/cgroup/system.slice/docker-" + "a" * 64 + ".scope/cgroup.freeze")
    assert not main.FREEZE_FILE.fullmatch("/sys/fs/cgroup/system.slice/x;rm -rf/cgroup.freeze")


def test_a_flood_of_output_passes_quickly(tmp_path):
    import time

    g = Game(tmp_path)
    g.to_fastchess = []
    g.relay.to_fastchess = lambda b: None
    g.send("go wtime 1000 btime 1000\n")
    chunk = b"info depth 1 score cp 0 nodes 1\n" * 2048  # 64 KB of short lines
    start = time.perf_counter()
    for _ in range(320):  # 20 MB
        g.relay.from_bot(chunk)
    assert time.perf_counter() - start < 2
    assert not g.frozen()
    g.relay.from_bot(b"bestm")
    g.relay.from_bot(b"ove e2e4\n")
    assert g.frozen()
