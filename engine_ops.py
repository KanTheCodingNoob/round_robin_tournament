import psycopg, os
from dotenv import load_dotenv
from psycopg.rows import class_row
from dataclasses import dataclass
from datetime import datetime

load_dotenv()

DB_URI = os.getenv("DB_URI")

@dataclass
class Engine:
    id: int
    team_name: str
    engine_name: str
    binary_path: str
    binary_sha: str | None
    language: str | None
    args: list[str]
    created_at: datetime

def get_all_engines() -> list[Engine]:
    query = "SELECT * FROM engines"

    with psycopg.connect(DB_URI, row_factory=class_row(Engine)) as conn:
        with conn.cursor() as cur:
            cur.execute(query)
            return cur.fetchall()  # Returns a dict like {'id': 1, 'name': 'Alice'} or None