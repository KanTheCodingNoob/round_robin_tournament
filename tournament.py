import psycopg, os
from dotenv import load_dotenv
from psycopg.rows import class_row
from dataclasses import dataclass
from datetime import datetime
from psycopg.types.json import Jsonb

load_dotenv()

DB_URI = os.getenv("DB_URI")


def save_tournament_result(
    pgn_path: str,
    result: dict,
    engine_ids: list[int],
    time_control: str,
    rounds: int,
) -> int:
    if DB_URI is None:
        raise RuntimeError("DB_URI is not set")

    with psycopg.connect(DB_URI) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO tournaments
                    (status, tc, rounds, result, pgn_path, finished_at)
                VALUES ('done', %s, %s, %s, %s, now())
                RETURNING id
                """,
                (time_control, rounds, Jsonb(result), pgn_path),
            )
            tournament_id = cur.fetchone()[0]

            cur.executemany(
                """
                INSERT INTO tournament_engines (tournament_id, engine_id)
                VALUES (%s, %s)
                """,
                [(tournament_id, engine_id) for engine_id in engine_ids],
            )

    return tournament_id