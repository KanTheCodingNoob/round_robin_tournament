"""Sits between fastchess and one bot, and freezes the bot while it waits.

A bot can keep searching after it sends `bestmove`, on its opponent's time.
That gives it extra thinking time, and with 16 games on 16 cores it takes CPU
from the other games. So once the bot has answered what fastchess asked
(`bestmove` to `go`, `readyok` to `isready`, `uciok` to `uci`), its whole
container is frozen through the cgroup freezer, and it is thawed before
anything else reaches it. A frozen bot uses no CPU and can't tell it was
frozen. Freezing and thawing are one write each, a few microseconds, so they
cost the bot nothing on its clock.

Everything else passes through untouched, byte for byte.

    python relay.py <cgroup.freeze path, or -> <command...>

With `-` nothing is frozen. If writing the freeze file ever fails, the relay
stops freezing and carries on, so the game is still played.
"""

import os
import sys
import threading

# What fastchess sends -> the answer after which the bot has nothing to do.
ANSWERS = {b"go": b"bestmove", b"isready": b"readyok", b"uci": b"uciok"}
CHUNK = 65536


class Lines:
    """The first word of each complete line in a byte stream, however it is chunked.

    Only the start of each line is kept, so a bot that never ends a line can't
    make this grow.
    """

    def __init__(self):
        self.head = b""  # the current line so far, from its first non-space byte, at most 32 bytes

    def feed(self, chunk: bytes) -> list[bytes]:
        words = []
        *done, rest = chunk.split(b"\n")
        for part in done:
            words.append(first_word(grow(self.head, part)))
            self.head = b""
        self.head = grow(self.head, rest)
        return words

    def ends_line_starting(self, chunk: bytes, word: bytes) -> bool:
        """Whether a line that starts with `word` ends in this chunk.

        A bot can print a lot, so the chunk is only split into lines when `word`
        is in it somewhere. Otherwise only the start of its last line is kept.
        """
        if word not in self.head + chunk:
            self.skip(chunk)
            return False
        return word in self.feed(chunk)

    def skip(self, chunk: bytes) -> None:
        """Keep track of where lines start without looking at them."""
        end = chunk.rfind(b"\n")
        self.head = grow(self.head, chunk) if end < 0 else grow(b"", chunk[end + 1:])


def grow(head: bytes, part: bytes) -> bytes:
    # Leading spaces are skipped however many there are, so padding can't hide a word.
    return (head + (part if head else part.lstrip()))[:32]


def first_word(line: bytes) -> bytes:
    parts = line.split(None, 1)
    return parts[0] if parts else b""


class Relay:
    def __init__(self, freeze_path: str | None, to_bot, to_fastchess):
        self.freeze_path = freeze_path
        self.to_bot = to_bot  # callable(bytes)
        self.to_fastchess = to_fastchess  # callable(bytes)
        self.lock = threading.Lock()
        self.frozen = False
        self.asked = b""  # the last command fastchess sent
        self.inbound, self.outbound = Lines(), Lines()

    def _set(self, frozen: bool) -> None:
        if self.freeze_path is None or self.frozen == frozen:
            return
        try:
            with open(self.freeze_path, "w") as f:
                f.write("1" if frozen else "0")
            self.frozen = frozen
        except OSError as exc:
            print(f"relay: can't {'freeze' if frozen else 'thaw'} the bot, carrying on without: {exc}",
                  file=sys.stderr, flush=True)
            self.freeze_path = None
            self.frozen = False

    def from_fastchess(self, chunk: bytes) -> None:
        """Anything for the bot thaws it first."""
        with self.lock:
            for word in self.inbound.feed(chunk):
                self.asked = word
            self._set(False)
            self.to_bot(chunk)

    def from_bot(self, chunk: bytes) -> None:
        """Freeze before passing on the answer, so fastchess can't reply to it while the bot is still running."""
        with self.lock:
            answer = ANSWERS.get(self.asked)
            if answer is None:
                self.outbound.skip(chunk)
            elif self.outbound.ends_line_starting(chunk, answer):
                self._set(True)
            self.to_fastchess(chunk)

    def thaw(self) -> None:
        with self.lock:
            self._set(False)


def main(argv: list[str]) -> int:
    import subprocess

    if len(argv) < 2:
        print("usage: relay.py <cgroup.freeze path, or -> <command...>", file=sys.stderr)
        return 2
    freeze_path = None if argv[0] == "-" else argv[0]
    bot = subprocess.Popen(argv[1:], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
    out = sys.stdout.fileno()

    def write_all(fd: int, data: bytes) -> None:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]

    relay = Relay(freeze_path, lambda b: write_all(bot.stdin.fileno(), b), lambda b: write_all(out, b))

    def pump_in():
        try:
            while chunk := os.read(sys.stdin.fileno(), CHUNK):
                relay.from_fastchess(chunk)
        except OSError:
            pass
        finally:  # fastchess is gone or done: let the bot run to see its stdin close
            relay.thaw()
            try:
                bot.stdin.close()
            except OSError:
                pass

    threading.Thread(target=pump_in, daemon=True).start()
    try:
        while chunk := os.read(bot.stdout.fileno(), CHUNK):
            relay.from_bot(chunk)
    except OSError:
        pass
    finally:
        relay.thaw()
    return bot.wait()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
