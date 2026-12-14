"""jobfinder <command>

  serve                  web UI + API (port $PORT, default 8080) and the scan scheduler (the container's default)
  scan                   run one scan now and print the summary
  signin <site>          sign in to linkedin | indeed | dice from the terminal (asks for email, password, code)
  cookies <site> <file>  import cookies exported from your own browser (file, or - for stdin)
  check-login <site>     report whether the saved session still works
  gmail-auth             connect Gmail read-only (prints a link; you paste back the address you land on)
  telegram-test          send a test message with the current bot settings
  telegram-chats         list chats that have messaged your bot (to find chat IDs)
  init-db                create tables and default settings
  dbcheck                test the database connection step by step (DNS, TCP, login, schema)
  users                  list accounts
  adduser <name> [--admin]   create an account (asks for the password)
  passwd <name>          set an account's password (signs out its sessions)
  unlock [name]          clear failed-login lockouts (all accounts, or one)
  import <file|->        import the JSON exported from the Claude-hosted Job Finder page into an account
  migrate-data [--dry-run]   move every account's files into DATA/accounts/<username> (safe to run again)

  Commands that work on one account's data (scan, signin, cookies, check-login, gmail-auth, telegram-*)
  take --user <name>; without it they use ADMIN_USER.
"""
from __future__ import annotations

import getpass
import json
import logging
import re
import os
import sys
import threading

from . import db, users


def _wait_for_db():
    import time

    log = logging.getLogger("jobfinder")
    last = None
    for attempt in range(30):
        try:
            db.init_all()
            if attempt:
                log.info("connected to the database at %s", db.redacted_url())
            return
        except Exception as e:
            text = str(e).strip().replace("\n", " ")
            if text != last:  # log each distinct error once, in full, with a hint
                log.warning("can't reach the database at %s: %s: %s -> %s",
                            db.redacted_url(), e.__class__.__name__, text, db.explain(e))
                last = text
            time.sleep(5)
    try:
        db.init_all()
    except Exception as e:
        raise SystemExit(f"Giving up on the database at {db.redacted_url()}: {e} -> {db.explain(e)}")


def dbcheck() -> int:
    """Step-by-step connection test: settings, DNS, TCP, then login and schema."""
    import socket

    from psycopg.conninfo import conninfo_to_dict

    info = conninfo_to_dict(db.DATABASE_URL)
    host, port = info.get("host") or os.environ.get("PGHOST", "localhost"), int(info.get("port") or 5432)
    user, dbname = info.get("user") or os.environ.get("PGUSER"), info.get("dbname")
    has_pw = bool(info.get("password") or os.environ.get("PGPASSWORD"))
    print(f"DATABASE_URL  {db.redacted_url()}")
    print(f"target        host={host} port={port} user={user} db={dbname} password={'set' if has_pw else 'MISSING'}")
    if host.startswith("/"):
        print("socket        Unix socket path, skipping DNS/TCP checks")
    else:
        try:
            addrs = sorted({a[4][0] for a in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)})
            print(f"dns       OK  {host} -> {', '.join(addrs)}")
        except OSError as e:
            print(f"dns     FAIL  {host}: {e}\n  -> run with the container on Postgres's docker network (PgNetwork), "
                  f"and use Postgres's container name as the host (PgContainer)")
            return 1
        try:
            socket.create_connection((host, port), timeout=5).close()
            print(f"tcp       OK  {host}:{port} accepts connections")
        except OSError as e:
            print(f"tcp     FAIL  {host}:{port}: {e}\n  -> wrong PgPort, Postgres not listening on its network "
                  f"interface (listen_addresses), or a firewall")
            return 1
    try:
        with db.connect() as c:
            ver = c.execute("SHOW server_version").fetchone()["server_version"]
        print(f"login     OK  as {user} to {dbname} (PostgreSQL {ver})")
    except Exception as e:
        print(f"login   FAIL  {e.__class__.__name__}: {str(e).strip()}\n  -> {db.explain(e)}")
        return 1
    try:
        db.init_all()
        print("schema    OK  tables are ready")
    except Exception as e:
        print(f"schema  FAIL  {e.__class__.__name__}: {str(e).strip()}\n  -> the jobfinder user needs to own the "
              f"database (./JobFinder.sh createdb sets that up)")
        return 1
    return 0


def serve() -> int:
    import uvicorn

    from . import worker

    _wait_for_db()
    threading.Thread(target=worker.main, name="scheduler", daemon=True).start()
    uvicorn.run("jobfinder.web.main:app", host=os.environ.get("BIND_HOST") or "0.0.0.0", port=int(os.environ.get("PORT", "8080")),
                log_level="info", proxy_headers=True, forwarded_allow_ips="*")
    return 0


def signin(site: str) -> int:
    from .logins import credentials, manager

    env_email, env_pw = credentials(site)
    email = input(f"{site} email [{env_email or ''}]: ").strip() or env_email
    password = getpass.getpass("password (empty = use .env or an emailed code): ") or env_pw
    result = manager.start(site, email, password)
    while result["state"] in ("code_required", "password_required", "approval_required"):
        print(result["message"])
        if result["state"] == "approval_required":
            input("Press Enter after approving in the app... ")
            result = manager.check(site)
        elif result["state"] == "password_required":
            result = manager.password(site, getpass.getpass("password: "))
        else:
            result = manager.code(site, input("code: "))
    print(f"{result['state']}: {result['message']}")
    return 0 if result["state"] == "signed_in" else 1


class _HideSecrets(logging.Filter):
    """Telegram puts the bot token in every request address; never let it reach the log."""
    BOT = re.compile(r"(api\.telegram\.org/bot)[0-9]+:[A-Za-z0-9_-]+")

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if "telegram.org/bot" in msg:
            record.msg, record.args = self.BOT.sub(r"\1<token>", msg), ()
        return True


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for h in logging.getLogger().handlers:
        h.addFilter(_HideSecrets())
    # httpx logs every request at INFO, Telegram polling included (every 20 seconds, token in the address).
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    argv = list(argv)
    who = None
    for flag in ("--user", "-u"):
        if flag in argv:
            i = argv.index(flag)
            if i + 1 >= len(argv):
                print(f"{flag} needs a username")
                return 2
            who = argv[i + 1]
            del argv[i:i + 2]
    if not argv:
        print(__doc__)
        return 2
    cmd, args = argv[0], argv[1:]
    if cmd == "serve":
        return serve()
    if cmd == "dbcheck":
        return dbcheck()
    _wait_for_db()
    if cmd == "init-db":
        print("Database ready.")
        return 0
    if cmd == "unlock":
        n = users.clear_failures(args[0] if args else None)
        print(f"Cleared {n} failed login attempt(s).")
        return 0
    if cmd in ("users", "adduser", "passwd"):
        return account_command(cmd, args)
    if cmd == "migrate-data":
        dry = "--dry-run" in args
        steps = users.migrate_data(dry_run=dry)
        for s in steps:
            print(s)
        print(("Nothing to move: every account already uses accounts/<username>." if not steps else
               f"{len(steps)} item(s) {'would be' if dry else 'were'} moved or skipped.") +
              (" (dry run: nothing changed)" if dry else ""))
        return 0
    user = users.get_user(who) if who else users.default_user()
    if user is None:
        print(f"No account called {who}." if who else
              "No accounts yet: set ADMIN_USER and ADMIN_PASSWORD (JobFinder.env) or run: jobfinder adduser <name> --admin")
        return 2
    with users.use(user):
        return user_command(cmd, args)


def account_command(cmd: str, args: list[str]) -> int:
    if cmd == "users":
        for u in users.list_users():
            flags = ", ".join(f for f, on in (("admin", u["is_admin"]), ("disabled", u["disabled"])) if on)
            print(f"{u['username']:<24} {flags or 'user':<16} folder=accounts/{users.folder_name(u['username']):<20} "
                  f"last login {u['last_login_at']:%Y-%m-%d %H:%M}" if u["last_login_at"] else
                  f"{u['username']:<24} {flags or 'user':<16} schema={u['schema_name']:<10} never logged in")
        return 0
    if not args:
        print(__doc__)
        return 2
    password = getpass.getpass(f"password for {args[0]}: ")
    if getpass.getpass("again: ") != password:
        print("The passwords don't match.")
        return 1
    try:
        if cmd == "adduser":
            u = users.create_user(args[0], password, is_admin="--admin" in args)
            print(f"Created {u['username']}{' (admin)' if u['is_admin'] else ''}.")
        else:
            u = users.get_user(args[0])
            if not u:
                print(f"No account called {args[0]}.")
                return 1
            users.set_password(u["id"], password)
            print(f"Password changed for {u['username']}; its sessions were signed out.")
    except ValueError as e:
        print(e)
        return 1
    return 0


def user_command(cmd: str, args: list[str]) -> int:
    if cmd == "import" and args:
        from . import importer

        text = sys.stdin.read() if args[0] == "-" else open(args[0], encoding="utf-8").read()
        try:
            result = importer.run(importer.load(text))
        except ValueError as e:
            print(e)
            return 1
        print(f"Into {users.current.get()['username']}: {importer.summary(result)}")
        return 0
    if cmd == "scan":
        from .scanner import run_scan

        result = run_scan("cli")
        print(json.dumps({k: v for k, v in result.items() if k not in ("new_jobs", "watched", "new_followups")},
                         indent=2, default=str))
        return 0
    if cmd == "signin" and args:
        return signin(args[0])
    if cmd == "cookies" and len(args) == 2:
        from .logins import manager

        text = sys.stdin.read() if args[1] == "-" else open(args[1]).read()
        result = manager.import_cookies(args[0], text)
        print(f"{result['state']}: {result['message']}")
        return 0 if result["state"] == "signed_in" else 1
    if cmd == "check-login" and args:
        from .logins import manager

        result = manager.check(args[0])
        print(f"{result['state']}: {result['message']}")
        return 0 if result["state"] == "signed_in" else 1
    if cmd == "gmail-auth":
        from .gmail import authorize

        return authorize()
    if cmd == "telegram-test":
        from .notify import send_now

        send_now("✅ Job Finder test message. Notifications are working.")
        print("Sent.")
        return 0
    if cmd == "telegram-chats":
        from .notify import _call, config

        for u in _call(config()["botToken"], "getUpdates", timeout=0):
            chat = (u.get("message") or u.get("channel_post") or {}).get("chat", {})
            print(chat.get("id"), chat.get("type"), chat.get("title") or chat.get("username") or chat.get("first_name"))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
