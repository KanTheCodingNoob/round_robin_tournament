-- Safe to run more than once: nothing is dropped. The backend's upload worker
-- fills `engines` as bots pass their checks, so dropping it would wipe every
-- uploaded bot. To start from scratch on purpose, drop the tables by hand.
--
-- The `games` and `participants` tables the per-game runner (runner.py) uses
-- are created by the backend (antler-chess-platform/backend), not here.

create table if not exists engines (
  id           bigserial primary key,
  team_name    text not null,
  engine_name  text not null,
  binary_path  text not null,              -- absolute path to the executable (or object store key)
  binary_sha   text,                       -- optional: sha256 of the binary, to detect changes
  language     text,                       -- optional, informational only (rust | go | cpp | ...)
  args         text[] not null default '{}',  -- optional fixed CLI args passed on launch
  created_at   timestamptz not null default now(),

  unique (team_name, engine_name)
);

create table if not exists tournaments (
  id         bigserial primary key,
  status     text not null default 'queued',      -- queued | building | running | done | failed
  tc         text not null default '10+0.1',
  rounds     int  not null default 10,
  error      text,
  result     jsonb,                               -- standings + crosstable
  pgn_path   text,
  created_at timestamptz default now(),
  started_at timestamptz,
  finished_at timestamptz
);

create table if not exists tournament_engines (
  tournament_id bigint references tournaments(id),
  engine_id     bigint references engines(id),
  primary key (tournament_id, engine_id)
);
create index if not exists tournaments_status_created_at_idx on tournaments (status, created_at);
