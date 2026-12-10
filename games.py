"""Database side of the per-game runner: the `games` table.

The backend (antler-chess-platform/backend) creates and schedules `games` rows;
this runner plays them one at a time; Saif's Stockfish grader then analyses
them. Column meanings are in backend/README.md, "The games table".

    status: scheduled -> running -> played | error

`error` is only for games that could not be run at all (missing engine,
Docker failure, fastchess crash). A bot that crashes, hangs or plays an
illegal move just loses (see referee.py), and the game is `played`. An admin
can rerun `error` games from the dashboard.

The backend stores naive UTC timestamps, so every time written here is
`now() at time zone 'utc'`, never plain `now()`.
"""

import os
from typing import NamedTuple

import psycopg
from dotenv import load_dotenv
from psycopg.rows import class_row

from engines import Engine

load_dotenv()

DB_URI = os.getenv("DB_URI")
UTC_NOW = "(now() at time zone 'utc')"


def connect() -> psycopg.Connection:
    if DB_URI is None:
        raise RuntimeError("DB_URI is not set")
    return psycopg.connect(DB_URI)


class Claimed(NamedTuple):
    """A game this runner has taken. stage, slot and game_no say which match it
    belongs to and which game of that match it is (see `opening_for` in runner.py)."""

    id: int
    white_id: int
    black_id: int
    stage: str
    slot: int
    game_no: int


def claim_next(conn: psycopg.Connection) -> Claimed | None:
    """Take the oldest scheduled game. Safe with several runners at once.

    Returns None if nothing is waiting.
    """
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(
            f"""
            UPDATE games SET status = 'running', started_at = {UTC_NOW}
            WHERE id = (SELECT id FROM games WHERE status = 'scheduled'
                        ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)
            RETURNING id, white_id, black_id, stage, slot, game_no
            """
        )
        row = cur.fetchone()
    return Claimed(*row) if row else None


def engine_for(conn: psycopg.Connection, participant_id: int) -> Engine | None:
    """The participant's bot. engines.team_name is the participant's first name."""
    with conn.cursor(row_factory=class_row(Engine)) as cur:
        cur.execute(
            """
            SELECT e.* FROM engines e
            JOIN participants p ON e.team_name = p.first_name
            WHERE p.id = %s
            ORDER BY e.id LIMIT 1
            """,
            (participant_id,),
        )
        row = cur.fetchone()
    conn.commit()
    return row


def save_played(conn: psycopg.Connection, game_id: int, result: str, termination: str, pgn: str) -> None:
    """Record a finished game and queue it for the grader."""
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(
            f"""
            UPDATE games
            SET status = 'played', result = %s, termination = %s, pgn = %s,
                analysis_status = 'pending', analysis_json = NULL, finished_at = {UTC_NOW}
            WHERE id = %s AND status = 'running'
            """,
            (result, termination, pgn, game_id),
        )


def save_error(conn: psycopg.Connection, game_id: int, reason: str) -> None:
    """The game could not be run. The reason is shown to admins as the termination."""
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(
            f"""
            UPDATE games SET status = 'error', termination = %s, finished_at = {UTC_NOW}
            WHERE id = %s AND status = 'running'
            """,
            (reason[:500], game_id),
        )


def requeue_stale(conn: psycopg.Connection, minutes: int) -> int:
    """Put back games left `running` by a runner that died. Returns how many."""
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(
            f"""
            UPDATE games SET status = 'scheduled', started_at = NULL
            WHERE status = 'running' AND started_at < {UTC_NOW} - make_interval(mins => %s)
            """,
            (minutes,),
        )
        return cur.rowcount
