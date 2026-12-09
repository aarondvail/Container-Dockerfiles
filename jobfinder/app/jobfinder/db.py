"""Small PostgreSQL helper built on psycopg 3."""
from __future__ import annotations

import contextlib
import copy
import os
import pathlib

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .defaults import DEFAULT_SETTINGS

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://jobfinder:jobfinder@db:5432/jobfinder")
SCHEMA = pathlib.Path(__file__).resolve().parent / "schema.sql"


@contextlib.contextmanager
def connect():
    with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
        yield conn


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
    with connect() as c:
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


def get_setting(key: str):
    row = query_one("SELECT value FROM settings WHERE key = %s", (key,))
    default = DEFAULT_SETTINGS.get(key)
    if row is None:
        return copy.deepcopy(default)
    return _merge(default, row["value"]) if default is not None else row["value"]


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
