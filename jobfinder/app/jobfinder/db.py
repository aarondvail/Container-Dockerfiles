"""Small PostgreSQL helper built on psycopg 3."""
from __future__ import annotations

import contextlib
import copy
import os
import pathlib

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from . import users
from .defaults import DEFAULT_SETTINGS

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://jobfinder:jobfinder@db:5432/jobfinder")
SCHEMA = pathlib.Path(__file__).resolve().parent / "schema.sql"


def redacted_url(url: str | None = None) -> str:
    """DATABASE_URL with any password replaced by ***, safe to log."""
    import re

    return re.sub(r"(://[^:/@]+):[^@]*@", r"\1:***@", url or DATABASE_URL)


def explain(error: Exception) -> str:
    """One-line hint for the usual reasons a connection to Postgres fails."""
    msg = str(error).lower()
    hints = [
        ("could not translate host name", "the Postgres host name doesn't resolve: the container must be on the same "
         "docker network as Postgres (PgNetwork / PgContainer in JobFinder.sh)"),
        ("name or service not known", "the Postgres host name doesn't resolve: check PgContainer and PgNetwork"),
        ("connection refused", "nothing is listening on that host and port: check PgPort, and that Postgres "
         "listens on its network interface (listen_addresses = '*')"),
        ("timeout expired", "the connection timed out: wrong network, or a firewall between the containers"),
        ("no pg_hba.conf entry", "Postgres refuses this client: add a pg_hba.conf line for the docker network, "
         "e.g. 'host jobfinder jobfinder 172.16.0.0/12 scram-sha-256', then reload Postgres"),
        ("password authentication failed", "wrong password for the jobfinder user: run './JobFinder.sh createdb' "
         "to set it to JOBFINDER_DB_PASSWORD"),
        ("does not exist", "the role or database is missing: run './JobFinder.sh createdb'"),
        ("no password supplied", "no password reached the container: set JOBFINDER_DB_PASSWORD in /root/.secrets/JobFinder.env"),
        ("ssl", "SSL negotiation failed: add ?sslmode=disable (or require) to DATABASE_URL to match the server"),
    ]
    for needle, hint in hints:
        if needle in msg:
            return hint
    return "see the error above"


@contextlib.contextmanager
def connect(schema: str | None = None):
    """A connection whose search_path is the current user's schema only, so one user's queries can never
    read or write another user's tables."""
    with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
        conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema or users.schema())))
        yield conn


# ---- account tables (schema auth); names in these queries are always schema-qualified ----------------
def run_global(text: str) -> None:
    with psycopg.connect(DATABASE_URL, row_factory=dict_row) as c:
        c.execute(text)


def global_query(q: str, params=None) -> list[dict]:
    with psycopg.connect(DATABASE_URL, row_factory=dict_row) as c:
        return c.execute(q, params).fetchall()


def global_one(q: str, params=None) -> dict | None:
    with psycopg.connect(DATABASE_URL, row_factory=dict_row) as c:
        cur = c.execute(q, params)
        return cur.fetchone() if cur.description else None


def global_exec(q: str, params=None) -> int:
    with psycopg.connect(DATABASE_URL, row_factory=dict_row) as c:
        return c.execute(q, params).rowcount


def drop_schema(name: str) -> None:
    if name in ("public", "auth") or not name.startswith("u_"):
        raise ValueError(f"refusing to drop schema {name}")
    with psycopg.connect(DATABASE_URL) as c:
        c.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(name)))


def query(sql: str, params=None) -> list[dict]:
    with connect() as c:
        return c.execute(sql, params).fetchall()


def query_one(sql: str, params=None) -> dict | None:
    with connect() as c:
        return c.execute(sql, params).fetchone()


def execute(sql: str, params=None) -> int:
    with connect() as c:
        cur = c.execute(sql, params)
        return cur.rowcount


def init_schema() -> None:
    """Creates the current user's tables (and their schema) if missing; safe to run again."""
    name = users.schema()
    with psycopg.connect(DATABASE_URL) as c:
        c.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(name)))
    with connect(name) as c:
        c.execute(SCHEMA.read_text())
        for key, value in DEFAULT_SETTINGS.items():
            c.execute("INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT DO NOTHING", (key, Jsonb(value)))


def _merge(defaults, value):
    """Fill keys added in newer versions without overwriting saved values."""
    if isinstance(defaults, dict) and isinstance(value, dict):
        out = copy.deepcopy(defaults)
        for k, v in value.items():
            out[k] = _merge(defaults.get(k), v) if k in defaults else v
        return out
    return value if value is not None else copy.deepcopy(defaults)


def init_all() -> None:
    """Account tables, the env admin, then every account's tables (run at start-up)."""
    users.init_auth()
    users.ensure_env_admin()
    accounts = users.list_users()
    if not accounts:
        init_schema()   # no accounts yet: keep the original tables ready in public
    for u in accounts:
        with users.use(u):
            init_schema()


def get_setting(key: str):
    row = query_one("SELECT value FROM settings WHERE key = %s", (key,))
    default = DEFAULT_SETTINGS.get(key)
    if row is None:
        return copy.deepcopy(default)
    return _merge(default, row["value"]) if default is not None else row["value"]


def get_server_setting(key: str) -> dict:
    """A setting for the whole server (admins change it), e.g. "ai". Before these existed, the AI choices were the
    original account's own, so those are carried over the first time."""
    row = global_one("SELECT value FROM auth.server_settings WHERE key=%s", (key,))
    if row is not None:
        return row["value"] or {}
    legacy = {}
    try:
        with connect("public") as c:
            r = c.execute("SELECT value FROM settings WHERE key=%s", (key,)).fetchone()
            legacy = (r or {}).get("value") or {}
    except Exception:
        pass
    set_server_setting(key, legacy)
    return legacy


def set_server_setting(key: str, value: dict) -> None:
    global_exec("INSERT INTO auth.server_settings (key, value, updated_at) VALUES (%s, %s, now()) "
                "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=now()", (key, Jsonb(value)))


def update_server_setting(key: str, **changes) -> dict:
    value = {**get_server_setting(key), **changes}
    set_server_setting(key, value)
    return value


def set_setting(key: str, value) -> None:
    execute(
        "INSERT INTO settings (key, value, updated_at) VALUES (%s, %s, now()) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
        (key, Jsonb(value)),
    )


def update_setting(key: str, **changes) -> dict:
    value = get_setting(key) or {}
    value.update(changes)
    set_setting(key, value)
    return value


Json = Jsonb
