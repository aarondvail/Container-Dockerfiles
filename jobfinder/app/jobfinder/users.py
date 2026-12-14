"""User accounts, web sessions and API keys.

Each user's data lives in its own PostgreSQL schema (same tables as schema.sql): jobs, applications,
follow-ups, saved searches, job-board sign-ins, Telegram and Gmail settings. Their browser profiles and
Gmail token live in their own folder under DATA_DIR. Accounts, sessions and API keys live in the `auth`
schema. The account from ADMIN_USER / ADMIN_PASSWORD is created on start; it keeps the data that was in
`public` before accounts existed, and it is the only account that uses the <SITE>_EMAIL/_PASSWORD,
TELEGRAM_BOT_TOKEN and JOBFINDER_API_KEY values from the environment.
"""
from __future__ import annotations

import base64
import contextlib
import contextvars
import hashlib
import hmac
import logging
import os
import pathlib
import re
import secrets
import shutil

log = logging.getLogger("jobfinder")

DATA = pathlib.Path(os.environ.get("DATA_DIR", "/data"))
SESSION_DAYS = int(os.environ.get("SESSION_DAYS", "14"))
USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{1,63}$")
MIN_PASSWORD = 10

# The user a request, scan or CLI command is working for. None means the legacy single-user setup.
current: contextvars.ContextVar[dict | None] = contextvars.ContextVar("jobfinder_user", default=None)


def env_admin() -> tuple[str | None, str | None]:
    """ADMIN_USER / ADMIN_PASSWORD, falling back to the older WEB_USER / WEB_PASSWORD."""
    user = os.environ.get("ADMIN_USER") or os.environ.get("WEB_USER") or ("admin" if os.environ.get("WEB_PASSWORD") else None)
    return user, os.environ.get("ADMIN_PASSWORD") or os.environ.get("WEB_PASSWORD")


def schema() -> str:
    u = current.get()
    return u["schema_name"] if u else "public"


# Each account's files: DATA/accounts/<username>/ (browser profiles, Gmail key and token, documents, apply files).
# Before that layout, the original account used the top of DATA and others DATA/users/u_<id>; an account whose files
# haven't been moved yet (JobFinder.sh migrate) keeps using its old folder, so nothing breaks in between.
ACCOUNT_ITEMS = ("browser", "documents", "apply", "gmail_credentials.json", "gmail_token.json")
_names: dict[str, str] = {}      # schema -> username


def _username_for(schema_name: str) -> str | None:
    if schema_name not in _names:
        row = _db().global_one("SELECT username FROM auth.users WHERE schema_name=%s", (schema_name,))
        if not row:
            return None
        _names[schema_name] = row["username"]
    return _names[schema_name]


def folder_name(username: str) -> str:
    return re.sub(r"[^a-z0-9._@-]+", "_", (username or "").strip().lower()) or "_"


def legacy_dir(schema_name: str) -> pathlib.Path:
    return DATA if schema_name == "public" else DATA / "users" / schema_name


def _has_legacy(schema_name: str) -> bool:
    old = legacy_dir(schema_name)
    return any((old / i).exists() for i in ACCOUNT_ITEMS) if schema_name == "public" else old.is_dir()


def data_dir() -> pathlib.Path:
    """This account's folder: DATA/accounts/<username> (or its old folder until it has been moved)."""
    s = schema()
    if current.get() is None:
        return DATA                                  # the single-user setup from before accounts
    name = _username_for(s)
    if not name:
        return legacy_dir(s)
    new = DATA / "accounts" / folder_name(name)
    if new.exists() or not _has_legacy(s):
        return new
    return legacy_dir(s)


def migrate_data(dry_run: bool = False) -> list[str]:
    """Moves every account's files into DATA/accounts/<username>. Safe to run again; never overwrites."""
    done = []
    for u in _db().global_query("SELECT username, schema_name FROM auth.users ORDER BY id"):
        old, new = legacy_dir(u["schema_name"]), DATA / "accounts" / folder_name(u["username"])
        items = ACCOUNT_ITEMS if u["schema_name"] == "public" else (
            sorted(p.name for p in old.iterdir()) if old.is_dir() else [])
        for item in items:
            src, dst = old / item, new / item
            if not src.exists():
                continue
            if dst.exists():
                done.append(f"skipped {src} (already in {new})")
                continue
            done.append(f"{'would move' if dry_run else 'moved'} {src} -> {dst}")
            if not dry_run:
                new.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
        if not dry_run and u["schema_name"] != "public" and old.is_dir() and not any(old.iterdir()):
            old.rmdir()
        if not dry_run:
            new.mkdir(parents=True, exist_ok=True)
    users_dir = DATA / "users"
    if not dry_run and users_dir.is_dir() and not any(users_dir.iterdir()):
        users_dir.rmdir()
    return done


def is_env_owner() -> bool:
    """True for the account the environment's site passwords, Telegram token and API key belong to."""
    u = current.get()
    if u is None:
        return True
    name, _ = env_admin()
    return bool(name) and u["username"].lower() == name.lower()


@contextlib.contextmanager
def use(user: dict | None):
    token = current.set(user)
    try:
        yield user
    finally:
        current.reset(token)


# ---- passwords and tokens --------------------------------------------------------------------------------
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    n, r, p = 2 ** 14, 8, 1
    digest = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, digest = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=32)
        return hmac.compare_digest(got, base64.b64decode(digest))
    except Exception:
        return False


# A real hash to compare against when the username doesn't exist, so timing doesn't reveal valid names.
_DUMMY_HASH = hash_password(secrets.token_hex(8))


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def check_new_password(password: str) -> None:
    if len(password or "") < MIN_PASSWORD:
        raise ValueError(f"Passwords need at least {MIN_PASSWORD} characters.")


# ---- schema setup ------------------------------------------------------------------------------------------
AUTH_SQL = """
CREATE SCHEMA IF NOT EXISTS auth;
CREATE TABLE IF NOT EXISTS auth.users (
    id            SERIAL PRIMARY KEY,
    username      TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    is_admin      BOOLEAN NOT NULL DEFAULT FALSE,
    disabled      BOOLEAN NOT NULL DEFAULT FALSE,
    schema_name   TEXT NOT NULL UNIQUE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login_at TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS users_username_idx ON auth.users (lower(username));
CREATE TABLE IF NOT EXISTS auth.sessions (
    token_hash   TEXT PRIMARY KEY,
    user_id      INTEGER NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at   TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS auth.api_keys (
    id           SERIAL PRIMARY KEY,
    user_id      INTEGER NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    name         TEXT NOT NULL,
    prefix       TEXT NOT NULL,
    key_hash     TEXT NOT NULL UNIQUE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at TIMESTAMPTZ,
    revoked_at   TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS auth.login_failures (
    id        SERIAL PRIMARY KEY,
    username  TEXT NOT NULL,
    ip        TEXT NOT NULL,
    at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS login_failures_at_idx ON auth.login_failures (at);
-- Settings for the whole server (admins only): the AI models and the Kubernetes nodes
CREATE TABLE IF NOT EXISTS auth.server_settings (
    key        TEXT PRIMARY KEY,
    value      JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS auth.signups (
    id        SERIAL PRIMARY KEY,
    username  TEXT NOT NULL,
    ip        TEXT NOT NULL,
    at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

USER_COLS = "id, username, is_admin, disabled, schema_name, created_at, last_login_at"


def _db():
    from . import db  # late import: db imports this module

    return db


def init_auth() -> None:
    _db().run_global(AUTH_SQL)


def ensure_env_admin() -> dict | None:
    """Creates (or re-syncs) the account named by ADMIN_USER with ADMIN_PASSWORD. The env password always wins,
    so changing it in JobFinder.env and redeploying is also how you recover a lost admin password."""
    db = _db()
    name, password = env_admin()
    if not (name and password):
        if not db.global_one("SELECT 1 FROM auth.users LIMIT 1"):
            log.warning("No accounts yet: set ADMIN_USER and ADMIN_PASSWORD in JobFinder.env and redeploy.")
        return None
    row = db.global_one(f"SELECT {USER_COLS}, password_hash FROM auth.users WHERE lower(username)=lower(%s)", (name,))
    if row is None:
        # The first account adopts whatever is already in `public` (data from before accounts existed).
        taken = db.global_one("SELECT 1 FROM auth.users WHERE schema_name='public'")
        if taken:
            return create_user(name, password, is_admin=True, check_strength=False)
        db.global_exec("INSERT INTO auth.users (username, password_hash, is_admin, schema_name) VALUES (%s,%s,TRUE,'public')",
                       (name, hash_password(password)))
        log.info("created admin account %s (keeps the existing data)", name)
        return get_user(name)
    changes = []
    if not verify_password(password, row["password_hash"]):
        db.global_exec("UPDATE auth.users SET password_hash=%s WHERE id=%s", (hash_password(password), row["id"]))
        db.global_exec("DELETE FROM auth.sessions WHERE user_id=%s", (row["id"],))
        changes.append("password reset from ADMIN_PASSWORD")
    if not row["is_admin"] or row["disabled"]:
        db.global_exec("UPDATE auth.users SET is_admin=TRUE, disabled=FALSE WHERE id=%s", (row["id"],))
        changes.append("admin rights restored")
    if changes:
        log.info("account %s: %s", name, ", ".join(changes))
        clear_failures(name)
    log.info("admin account from ADMIN_USER: %s (ADMIN_PASSWORD is %d characters)", name, len(password))
    return get_user(name)


def create_user(username: str, password: str, is_admin: bool = False, check_strength: bool = True) -> dict:
    db = _db()
    username = (username or "").strip()
    if not USERNAME_RE.match(username):
        raise ValueError("Usernames are 2-64 letters, digits, dots, dashes, underscores or @.")
    if check_strength:
        check_new_password(password)
    if db.global_one("SELECT 1 FROM auth.users WHERE lower(username)=lower(%s)", (username,)):
        raise ValueError(f"There is already an account called {username}.")
    row = db.global_one("INSERT INTO auth.users (username, password_hash, is_admin, schema_name) "
                        "VALUES (%s,%s,%s,'pending-' || md5(random()::text)) RETURNING id",
                        (username, hash_password(password), is_admin))
    schema_name = f"u_{row['id']}"
    db.global_exec("UPDATE auth.users SET schema_name=%s WHERE id=%s", (schema_name, row["id"]))
    user = get_user(username)
    with use(user):
        db.init_schema()
    log.info("created account %s (schema %s)", username, schema_name)
    return user


def get_user(username: str) -> dict | None:
    return _db().global_one(f"SELECT {USER_COLS} FROM auth.users WHERE lower(username)=lower(%s)", (username,))


def get_user_by_id(uid: int) -> dict | None:
    return _db().global_one(f"SELECT {USER_COLS} FROM auth.users WHERE id=%s", (uid,))


def list_users() -> list[dict]:
    return _db().global_query(f"SELECT {USER_COLS} FROM auth.users ORDER BY lower(username)")


def active_users() -> list[dict]:
    return _db().global_query(f"SELECT {USER_COLS} FROM auth.users WHERE NOT disabled ORDER BY id")


def default_user() -> dict | None:
    """For CLI commands without --user: the env admin, else the first admin."""
    name, _ = env_admin()
    if name:
        u = get_user(name)
        if u:
            return u
    return _db().global_one(f"SELECT {USER_COLS} FROM auth.users WHERE is_admin AND NOT disabled ORDER BY id LIMIT 1")


def set_password(uid: int, password: str) -> None:
    check_new_password(password)
    db = _db()
    db.global_exec("UPDATE auth.users SET password_hash=%s WHERE id=%s", (hash_password(password), uid))
    db.global_exec("DELETE FROM auth.sessions WHERE user_id=%s", (uid,))


def set_flags(uid: int, is_admin: bool | None = None, disabled: bool | None = None) -> None:
    db = _db()
    if is_admin is not None:
        db.global_exec("UPDATE auth.users SET is_admin=%s WHERE id=%s", (is_admin, uid))
    if disabled is not None:
        db.global_exec("UPDATE auth.users SET disabled=%s WHERE id=%s", (disabled, uid))
        if disabled:
            db.global_exec("DELETE FROM auth.sessions WHERE user_id=%s", (uid,))


def delete_user(uid: int) -> None:
    """Removes the account, its schema (all its jobs, follow-ups, settings) and its data folder."""
    db = _db()
    user = get_user_by_id(uid)
    if not user:
        return
    if user["schema_name"] == "public":
        raise ValueError("This account holds the original data (schema public) and can't be deleted.")
    with use(user):
        folder = data_dir()
    db.drop_schema(user["schema_name"])
    db.global_exec("DELETE FROM auth.users WHERE id=%s", (uid,))
    shutil.rmtree(folder, ignore_errors=True)
    log.info("deleted account %s", user["username"])


# ---- logins ------------------------------------------------------------------------------------------------
def clear_failures(username: str | None = None) -> int:
    if username:
        return _db().global_exec("DELETE FROM auth.login_failures WHERE lower(username)=lower(%s)", (username,))
    return _db().global_exec("DELETE FROM auth.login_failures")


def signups_open() -> bool:
    """ALLOW_SIGNUP=true in JobFinder.env lets anyone who can reach the login page make an ordinary account."""
    return os.environ.get("ALLOW_SIGNUP", "").strip().lower() in ("1", "true", "yes", "on")


SIGNUPS_PER_HOUR = int(os.environ.get("SIGNUPS_PER_HOUR", "3") or 3)


def too_many_signups(ip: str) -> bool:
    row = _db().global_one("SELECT count(*) n FROM auth.signups WHERE ip=%s AND at > now() - interval '1 hour'", (ip,))
    return row["n"] >= SIGNUPS_PER_HOUR


def record_signup(ip: str, username: str) -> None:
    _db().global_exec("INSERT INTO auth.signups (username, ip) VALUES (%s,%s)", (username, ip))
    log.info("new account %s signed up from %s", username, ip or "?")


def too_many_failures(username: str, ip: str) -> bool:
    db = _db()
    db.global_exec("DELETE FROM auth.login_failures WHERE at < now() - interval '1 day'")
    row = db.global_one("SELECT count(*) FILTER (WHERE lower(username)=lower(%s)) by_user, "
                        "count(*) FILTER (WHERE ip=%s) by_ip FROM auth.login_failures "
                        "WHERE at > now() - interval '15 minutes'", (username, ip))
    return row["by_user"] >= 5 or row["by_ip"] >= 20


def authenticate(username: str, password: str, ip: str = "") -> dict | None:
    db = _db()
    row = db.global_one(f"SELECT {USER_COLS}, password_hash FROM auth.users WHERE lower(username)=lower(%s)",
                        ((username or "").strip(),))
    ok = verify_password(password or "", row["password_hash"] if row else _DUMMY_HASH)
    if not (row and ok and not row["disabled"]):
        why = "no such account" if not row else ("account is disabled" if row["disabled"] and ok else "wrong password")
        log.warning("login failed for %r from %s: %s", (username or "")[:100], ip or "?", why)
        db.global_exec("INSERT INTO auth.login_failures (username, ip) VALUES (%s,%s)", ((username or "")[:100], ip))
        return None
    db.global_exec("UPDATE auth.users SET last_login_at=now() WHERE id=%s", (row["id"],))
    row.pop("password_hash")
    return row


def new_session(uid: int) -> str:
    token = secrets.token_urlsafe(32)
    _db().global_exec("INSERT INTO auth.sessions (token_hash, user_id, expires_at) "
                      "VALUES (%s,%s, now() + make_interval(days => %s))", (token_hash(token), uid, SESSION_DAYS))
    return token


def session_user(token: str | None) -> dict | None:
    if not token:
        return None
    db = _db()
    row = db.global_one(f"SELECT {', '.join('u.' + c.strip() for c in USER_COLS.split(','))}, s.last_seen_at "
                        "FROM auth.sessions s JOIN auth.users u ON u.id=s.user_id "
                        "WHERE s.token_hash=%s AND s.expires_at > now() AND NOT u.disabled", (token_hash(token),))
    if row:
        # sliding expiry, written at most every few minutes
        db.global_exec("UPDATE auth.sessions SET last_seen_at=now(), expires_at=now() + make_interval(days => %s) "
                       "WHERE token_hash=%s AND last_seen_at < now() - interval '5 minutes'", (SESSION_DAYS, token_hash(token)))
        row.pop("last_seen_at")
    return row


def end_session(token: str | None) -> None:
    if token:
        _db().global_exec("DELETE FROM auth.sessions WHERE token_hash=%s", (token_hash(token),))


# ---- API keys ------------------------------------------------------------------------------------------------
def create_api_key(uid: int, name: str) -> str:
    """Returns the key once; only its hash is stored."""
    name = (name or "").strip()[:80] or "API key"
    key = "jf_" + secrets.token_urlsafe(30)
    _db().global_exec("INSERT INTO auth.api_keys (user_id, name, prefix, key_hash) VALUES (%s,%s,%s,%s)",
                      (uid, name, key[:10], token_hash(key)))
    return key


def list_api_keys(uid: int) -> list[dict]:
    return _db().global_query("SELECT id, name, prefix, created_at, last_used_at, revoked_at FROM auth.api_keys "
                              "WHERE user_id=%s ORDER BY revoked_at NULLS FIRST, created_at DESC", (uid,))


def revoke_api_key(uid: int, key_id: int) -> None:
    _db().global_exec("UPDATE auth.api_keys SET revoked_at=now() WHERE id=%s AND user_id=%s AND revoked_at IS NULL",
                      (key_id, uid))


def api_key_user(key: str | None) -> dict | None:
    if not key:
        return None
    env_key = os.environ.get("JOBFINDER_API_KEY")
    if env_key and hmac.compare_digest(key, env_key):
        u = default_user()
        return u if u and not u["disabled"] else None
    db = _db()
    row = db.global_one(f"SELECT {', '.join('u.' + c.strip() for c in USER_COLS.split(','))}, k.id key_id "
                        "FROM auth.api_keys k JOIN auth.users u ON u.id=k.user_id "
                        "WHERE k.key_hash=%s AND k.revoked_at IS NULL AND NOT u.disabled", (token_hash(key),))
    if row:
        db.global_exec("UPDATE auth.api_keys SET last_used_at=now() WHERE id=%s", (row.pop("key_id"),))
    return row
