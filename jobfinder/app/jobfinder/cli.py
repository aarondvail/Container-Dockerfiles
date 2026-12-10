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
"""
from __future__ import annotations

import getpass
import json
import logging
import os
import sys
import threading

from . import db


def _wait_for_db():
    import time

    for _ in range(30):
        try:
            db.init_schema()
            return
        except Exception as e:
            logging.getLogger("jobfinder").info("waiting for the database (%s)", e.__class__.__name__)
            time.sleep(5)
    db.init_schema()


def serve() -> int:
    import uvicorn

    from . import worker

    _wait_for_db()
    threading.Thread(target=worker.main, name="scheduler", daemon=True).start()
    uvicorn.run("jobfinder.web.main:app", host="0.0.0.0", port=int(os.environ.get("PORT", "8080")),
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


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    cmd, args = argv[0], argv[1:]
    if cmd == "serve":
        return serve()
    _wait_for_db()
    if cmd == "init-db":
        print("Database ready.")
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
