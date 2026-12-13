import hashlib
import io
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.request
import uuid
from collections import defaultdict
from contextlib import ExitStack
from urllib.parse import urlparse

import docker
from dotenv import load_dotenv

from engines import Engine, get_all_engines
from tournament import save_tournament_result

load_dotenv()

# Tournament settings (override via .env)
FASTCHESS_BIN = os.getenv("FASTCHESS_BIN", "fastchess")
TIME_CONTROL = os.getenv("TIME_CONTROL", "10+0.1")  # seconds+increment
ROUNDS = int(os.getenv("ROUNDS", "10"))  # each round = 2 games per pair (colors swapped)
CONCURRENCY = int(os.getenv("CONCURRENCY", "1"))  # simultaneous games
OPENINGS_FILE = os.getenv("OPENINGS_FILE")  # optional .epd/.pgn opening book
OPENINGS_FORMAT = os.getenv("OPENINGS_FORMAT", "epd")
PGN_OUT = os.getenv("PGN_OUT", "tournament.pgn")
SANDBOX_DIR = "/tmp/engine"
# relay.py freezes a bot while it waits for its opponent (runner.py only: main.py
# runs several games in one container, so freezing it would stop the others too).
RELAY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "relay.py")
FREEZE_FILE = re.compile(r"/sys/fs/cgroup(/[\w.@:-]+)+/cgroup\.freeze")

log = logging.getLogger("sandbox")

DEFAULT_IMAGE = "python:3.12-slim"
IMAGE_BY_LANGUAGE = {
    "python": "python:3.12-slim",
    "java": "eclipse-temurin:21-jre",
    "node": "node:22-slim",
    "javascript": "node:22-slim",
    "cpp": "gcc:14",
    "c++": "gcc:14",
    "c": "gcc:14",
}


# --------------------------------------------------------------------------- #
# Sandbox
# --------------------------------------------------------------------------- #

def fetch_binary(path: str) -> bytes:
    """Download (http/https) or read (local path) the engine binary."""
    if path.startswith(("http://", "https://")):
        with urllib.request.urlopen(path, timeout=60) as resp:
            return resp.read()
    with open(path, "rb") as f:
        return f.read()


def make_tar(name: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(name=name)
        info.size = len(data)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(data))
    buf.seek(0)
    return buf.read()


class Sandbox:
    """One locked-down container per engine.

    No network, dropped capabilities, CPU/mem/pid limits. The binary is
    downloaded on the host, SHA-verified, then copied into the container.
    """

    def __init__(self, client: docker.DockerClient, engine: Engine, freeze_idle: bool = False):
        self.client = client
        self.engine = engine
        self.container = None
        self.freeze_idle = freeze_idle
        self.freeze_path = None  # the container's cgroup.freeze, once it is ours to write
        self.binary_name = (
            os.path.basename(urlparse(engine.binary_path).path) or "engine"
        )

    def __enter__(self) -> "Sandbox":
        image = IMAGE_BY_LANGUAGE.get((self.engine.language or "").lower(), DEFAULT_IMAGE)
        name = f"rr-{self.engine.id}-{uuid.uuid4().hex[:8]}"
        self.container = self.client.containers.run(
            image,
            command=["sleep", "infinity"],
            name=name,
            detach=True,
            network_disabled=True,
            user="nobody",
            mem_limit="1g" if CONCURRENCY == 1 else f"{CONCURRENCY}g",
            nano_cpus=CONCURRENCY * 1_000_000_000,  # 1 CPU per concurrent game
            pids_limit=128,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges"],
        )
        self._install_binary()
        if self.freeze_idle:
            self.freeze_path = self._take_freezer()
        return self

    def __exit__(self, *exc):
        if self.container is not None:
            try:
                self.container.remove(force=True)
            except docker.errors.APIError:
                pass

    def _take_freezer(self) -> str | None:
        """Make the container's cgroup.freeze ours to write, for relay.py.

        Only root can write it, so this asks sudo once per sandbox. None if that
        can't be done: the game is then played without freezing.
        """
        try:
            self.container.reload()
            pid = self.container.attrs["State"]["Pid"]
            with open(f"/proc/{pid}/cgroup") as f:
                cgroup = next(line[3:].strip() for line in f if line.startswith("0::"))
            path = f"/sys/fs/cgroup{cgroup}/cgroup.freeze"
            if not FREEZE_FILE.fullmatch(path) or ".." in path.split("/"):
                raise ValueError(f"unexpected cgroup {cgroup!r}")
            subprocess.run(["sudo", "-n", "chown", str(os.getuid()), path], check=True, capture_output=True,
                           stdin=subprocess.DEVNULL, timeout=30)
            return path
        except (OSError, KeyError, StopIteration, ValueError, subprocess.SubprocessError,
                docker.errors.APIError) as exc:
            log.warning("%s plays without freezing: %s", self.engine.engine_name, exc)
            return None

    def thaw(self) -> None:
        """Undo a freeze relay.py left behind, say if fastchess killed it."""
        if self.freeze_path:
            try:
                with open(self.freeze_path, "w") as f:
                    f.write("0")
            except OSError:
                pass

    def _install_binary(self):
        data = fetch_binary(self.engine.binary_path)

        if self.engine.binary_sha:
            digest = hashlib.sha256(data).hexdigest()
            if digest.lower() != self.engine.binary_sha.lower():
                raise ValueError(
                    f"SHA mismatch for {self.engine.engine_name}: "
                    f"expected {self.engine.binary_sha}, got {digest}"
                )

        self.container.exec_run(["mkdir", "-p", SANDBOX_DIR], user="root")
        self.container.put_archive(SANDBOX_DIR, make_tar(self.binary_name, data))

    def inner_command(self) -> list[str]:
        """Command run inside the container."""
        target = f"{SANDBOX_DIR}/{self.binary_name}"
        lang = (self.engine.language or "").lower()
        if lang == "python":
            inner = ["python", target]
        elif lang == "java":
            inner = ["java", "-jar", target]
        elif lang in ("node", "javascript"):
            inner = ["node", target]
        else:
            inner = [target]
        return [*inner, *self.engine.args]

    def fastchess_args(self) -> list[str]:
        """The `-engine ...` arguments fastchess needs to drive this sandbox."""
        # -w /tmp: the directory bots run in when they are checked at upload, and the
        # only kind nobody can write to. Anywhere else, a bot that opens a log file crashes.
        docker_args = ["exec", "-i", "-w", "/tmp", self.container.name, *self.inner_command()]
        cmd = "docker"
        if self.freeze_path:
            cmd, docker_args = sys.executable, [RELAY, self.freeze_path, "docker", *docker_args]
        return [
            "-engine",
            f"name={display_name(self.engine)}",
            f"cmd={cmd}",
            "args=" + " ".join(docker_args),
            "proto=uci",
        ]


def display_name(engine: Engine) -> str:
    return f"{engine.team_name}-{engine.engine_name}".replace(" ", "_")


# --------------------------------------------------------------------------- #
# fastchess
# --------------------------------------------------------------------------- #

def build_fastchess_command(sandboxes: list[Sandbox]) -> list[str]:
    cmd = [FASTCHESS_BIN]
    for sb in sandboxes:
        cmd += sb.fastchess_args()

    cmd += [
        "-each", f"tc={TIME_CONTROL}",
        "-tournament", "roundrobin",
        "-rounds", str(ROUNDS),
        "-games", "2",  # colors swapped within each round
        "-concurrency", str(CONCURRENCY),
        "-pgnout", f"file={PGN_OUT}",
    ]
    if OPENINGS_FILE:
        cmd += [
            "-openings", f"file={OPENINGS_FILE}", f"format={OPENINGS_FORMAT}",
            "order=random",
        ]
        # With a book, both colors of a pair replay the same opening
        cmd += ["-repeat"]
    return cmd


import os
import re
from collections import defaultdict


def print_standings(pgn_path: str) -> str:
    """Summarise results from the PGN fastchess wrote."""
    if not os.path.exists(pgn_path):
        return "No PGN found; skipping standings."

    stats = defaultdict(lambda: {"pts": 0.0, "w": 0, "d": 0, "l": 0})
    white = black = None
    with open(pgn_path) as f:
        for line in f:
            m = re.match(r'\[(White|Black|Result) "(.*)"\]', line)
            if not m:
                continue
            tag, val = m.groups()
            if tag == "White":
                white = val
            elif tag == "Black":
                black = val
            elif white and black:
                if val == "1-0":
                    stats[white]["pts"] += 1; stats[white]["w"] += 1; stats[black]["l"] += 1
                elif val == "0-1":
                    stats[black]["pts"] += 1; stats[black]["w"] += 1; stats[white]["l"] += 1
                elif val == "1/2-1/2":
                    for p in (white, black):
                        stats[p]["pts"] += 0.5; stats[p]["d"] += 1
                white = black = None

    lines = [
        "",
        "=== Final standings ===",
        f"{'#':<3}{'Engine':<40}{'Pts':>7}{'W':>5}{'D':>5}{'L':>5}",
    ]
    ranked = sorted(stats.items(), key=lambda kv: kv[1]["pts"], reverse=True)
    for i, (name, s) in enumerate(ranked, 1):
        lines.append(
            f"{i:<3}{name:<40}{s['pts']:>7.1f}{s['w']:>5}{s['d']:>5}{s['l']:>5}"
        )
    return "\n".join(lines)


def main():
    if shutil.which(FASTCHESS_BIN) is None:
        raise SystemExit(
            f"fastchess not found ('{FASTCHESS_BIN}'). Install it or set FASTCHESS_BIN."
        )

    engines = get_all_engines()
    if len(engines) < 2:
        print("Need at least 2 engines in the database to run a tournament.")
        return

    client = docker.from_env()
    client.ping()  # fail fast if Docker isn't running

    with ExitStack() as stack:
        sandboxes: list[Sandbox] = []
        for eng in engines:
            try:
                sb = stack.enter_context(Sandbox(client, eng))
                sandboxes.append(sb)
                print(f"Ready: {display_name(eng)} in {sb.container.name}")
            except Exception as e:  # skip engines that fail to start/verify
                print(f"Skipping {display_name(eng)}: {e}")

        if len(sandboxes) < 2:
            print("Fewer than 2 engines set up successfully; aborting.")
            return

        # Start fresh so standings only reflect this run
        if os.path.exists(PGN_OUT):
            os.remove(PGN_OUT)

        cmd = build_fastchess_command(sandboxes)
        print("\nRunning:", " ".join(cmd), "\n")
        try:
            subprocess.run(cmd, check=False)
        except KeyboardInterrupt:
            print("\nInterrupted; cleaning up containers.")

        standings = print_standings(PGN_OUT)
        tournament_id = save_tournament_result(
           PGN_OUT,
            standings,
            [sb.engine.id for sb in sandboxes],
            TIME_CONTROL,
            ROUNDS,
        )
        print(standings)
        print(f"Saved tournament {tournament_id}")


if __name__ == "__main__":
    main()