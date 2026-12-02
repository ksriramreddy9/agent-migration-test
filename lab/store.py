"""The lab's own database: Postgres when DATABASE_URL (or POSTGRES_URL) is set - what Vercel needs, since its disk is
temporary - else SQLite at <data dir>/lab.db. The same SQL runs on both. What it keeps:

- `definitions` (+ `definition_versions`): agents saved from an organisation, a bundle or the code spec. This is
  method 3, "keep the agents in a database and push them from there" - in Madison it would be a Postgres table.
- `created`: every agent the lab created, by organisation and id. Clean-up deletes only these, never an agent
  someone else made.
- `id_map`: which id each agent got in each organisation - what Madison's registry needs after a migration.
- `runs`: one row per migration, with its outcome.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from .config import DATA_DIR, setting

DB = DATA_DIR / "lab.db"


def database_url() -> str:
    return setting("DATABASE_URL") or setting("POSTGRES_URL")

SCHEMA = """
create table if not exists definitions (
  name text primary key, registry_key text, definition text not null, fingerprint text not null,
  version integer not null, source text not null, saved_at text not null);
create table if not exists definition_versions (
  name text not null, version integer not null, definition text not null, fingerprint text not null,
  source text not null, saved_at text not null, primary key (name, version));
create table if not exists created (
  org text not null, agent_id text not null, name text not null, method text not null, run_id text,
  created_at text not null, deleted_at text, primary key (org, agent_id));
create table if not exists id_map (
  org text not null, name text not null, agent_id text not null, source_id text, run_id text, at text not null,
  primary key (org, name));
create table if not exists runs (
  run_id text primary key, method text not null, source text not null, target text not null,
  started_at text not null, finished_at text, outcome text);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class _Postgres:
    """Gives a psycopg connection sqlite3's `execute(sql with ?, params)`, rows readable by column name."""

    def __init__(self, con):
        self.con = con

    def execute(self, sql: str, params: tuple = ()):
        return self.con.execute(sql.replace("?", "%s"), params)


_schema_ready: set[str] = set()


@contextmanager
def db():
    url = database_url()
    if url:
        import psycopg  # noqa: PLC0415 - only needed with Postgres
        from psycopg.rows import dict_row  # noqa: PLC0415

        raw = psycopg.connect(url, row_factory=dict_row, connect_timeout=10)
        con, close = _Postgres(raw), raw
        if "pg" not in _schema_ready:
            for statement in filter(str.strip, SCHEMA.split(";")):
                raw.execute(statement)
            _schema_ready.add("pg")
    else:
        DB.parent.mkdir(parents=True, exist_ok=True)
        con = close = sqlite3.connect(DB)
        con.row_factory = sqlite3.Row
        con.executescript(SCHEMA)
    try:
        yield con
        close.commit()
    finally:
        close.close()


# ---- definitions (method 3)

def save_definition(name: str, definition: dict, fingerprint: str, source: str, registry_key: str | None = None) -> int:
    """Keep a definition; a changed one becomes a new version, an unchanged one stays as it is."""
    with db() as con:
        row = con.execute("select version, fingerprint from definitions where name = ?", (name,)).fetchone()
        if row and row["fingerprint"] == fingerprint:
            return row["version"]
        version = (row["version"] + 1) if row else 1
        at = now()
        body = json.dumps(definition, sort_keys=True)
        con.execute(
            "insert into definitions values (?,?,?,?,?,?,?) on conflict(name) do update set registry_key=excluded.registry_key,"
            " definition=excluded.definition, fingerprint=excluded.fingerprint, version=excluded.version,"
            " source=excluded.source, saved_at=excluded.saved_at",
            (name, registry_key, body, fingerprint, version, source, at),
        )
        con.execute("insert into definition_versions values (?,?,?,?,?,?)", (name, version, body, fingerprint, source, at))
        return version


def definitions() -> list[dict]:
    with db() as con:
        rows = con.execute("select * from definitions order by name").fetchall()
    return [{**dict(r), "definition": json.loads(r["definition"])} for r in rows]


def clear_definitions() -> None:
    with db() as con:
        con.execute("delete from definitions")
        con.execute("delete from definition_versions")


# ---- the ledger

def start_run(method: str, source: str, target: str) -> str:
    run_id = uuid.uuid4().hex[:10]
    with db() as con:
        con.execute("insert into runs (run_id, method, source, target, started_at) values (?,?,?,?,?)",
                    (run_id, method, source, target, now()))
    return run_id


def finish_run(run_id: str, outcome: dict) -> None:
    with db() as con:
        con.execute("update runs set finished_at = ?, outcome = ? where run_id = ?", (now(), json.dumps(outcome), run_id))


def runs(limit: int = 30) -> list[dict]:
    with db() as con:
        rows = con.execute("select * from runs order by started_at desc limit ?", (limit,)).fetchall()
    return [{**dict(r), "outcome": json.loads(r["outcome"]) if r["outcome"] else None} for r in rows]


def record_created(org: str, agent_id: str, name: str, method: str, run_id: str | None) -> None:
    with db() as con:
        con.execute("insert into created values (?,?,?,?,?,?,null) on conflict(org, agent_id) do update set"
                    " name=excluded.name, method=excluded.method, run_id=excluded.run_id,"
                    " created_at=excluded.created_at, deleted_at=null", (org, agent_id, name, method, run_id, now()))


def created_by_lab(org: str) -> list[dict]:
    with db() as con:
        rows = con.execute("select * from created where org = ? and deleted_at is null order by created_at", (org,)).fetchall()
    return [dict(r) for r in rows]


def mark_deleted(org: str, agent_id: str) -> None:
    with db() as con:
        con.execute("update created set deleted_at = ? where org = ? and agent_id = ?", (now(), org, agent_id))
        con.execute("delete from id_map where org = ? and agent_id = ?", (org, agent_id))


def map_id(org: str, name: str, agent_id: str, source_id: str | None, run_id: str | None) -> None:
    with db() as con:
        con.execute("insert into id_map values (?,?,?,?,?,?) on conflict(org, name) do update set"
                    " agent_id=excluded.agent_id, source_id=excluded.source_id, run_id=excluded.run_id, at=excluded.at",
                    (org, name, agent_id, source_id, run_id, now()))


def id_map(org: str) -> list[dict]:
    with db() as con:
        rows = con.execute("select * from id_map where org = ? order by name", (org,)).fetchall()
    return [dict(r) for r in rows]
