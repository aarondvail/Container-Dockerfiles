"""Telegram notifications and bot commands. Every option lives in the `telegram` setting."""
from __future__ import annotations

import datetime as dt
import html
import os
import re
from zoneinfo import ZoneInfo

from . import clock

import httpx

from . import db, users
from .rules import now
from .sources.base import log

API = "https://api.telegram.org/bot{token}/{method}"
MAX = 4000


def config() -> dict:
    cfg = db.get_setting("telegram")
    env_token = os.environ.get("TELEGRAM_BOT_TOKEN") if users.is_env_owner() else None
    cfg["botToken"] = env_token or cfg.get("botToken") or ""
    return cfg


def esc(s) -> str:
    return html.escape(str(s or ""), quote=False)


def _call(token: str, method: str, **params) -> dict:
    r = httpx.post(API.format(token=token, method=method), json=params, timeout=40)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(data.get("description") or f"HTTP {r.status_code}")
    return data["result"]


def _chunks(text: str) -> list[str]:
    parts, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > MAX:
            parts.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        parts.append(cur)
    return parts


def in_quiet_hours(cfg: dict, when: dt.datetime | None = None) -> bool:
    q = cfg.get("quietHours") or {}
    if not q.get("enabled"):
        return False
    tz = clock.schedule_zone(db.get_setting("schedule").get("timezone"))
    t = (when or now()).astimezone(tz).strftime("%H:%M")
    start, end = q.get("start", "22:00"), q.get("end", "07:00")
    return (start <= t < end) if start < end else (t >= start or t < end)


def muted(cfg: dict) -> bool:
    until = cfg.get("mutedUntil")
    return bool(until and dt.datetime.fromisoformat(until) > now())


def send_now(text: str, cfg: dict | None = None, silent: bool | None = None, chat_ids=None) -> None:
    cfg = cfg or config()
    if not cfg["botToken"]:
        raise RuntimeError("No bot token. Add it on the Settings page or set TELEGRAM_BOT_TOKEN.")
    targets = chat_ids or cfg.get("chatIds") or []
    if not targets:
        raise RuntimeError("No chat IDs configured.")
    if cfg.get("parseMode") != "HTML":  # messages are written in HTML; send plain text otherwise
        text = html.unescape(re.sub(r"<a href=\"([^\"]+)\">([^<]*)</a>", r"\2 (\1)", text))
        text = re.sub(r"</?(b|i|u|code|pre)>", "", text)
    for chat in targets:
        for part in _chunks(text):
            params = {"chat_id": chat, "text": part, "disable_web_page_preview": bool(cfg.get("disablePreview", True)),
                      "disable_notification": bool(cfg.get("silent") if silent is None else silent)}
            if cfg.get("parseMode") == "HTML":
                params["parse_mode"] = "HTML"
            _call(cfg["botToken"], "sendMessage", **params)


def notify(kind: str, text: str) -> None:
    """Queues a message for an event kind; it is sent now, sent silently, or held until quiet hours end."""
    cfg = config()
    if not cfg.get("enabled") or not cfg.get("events", {}).get(kind, False):
        return
    nid = db.query_one("INSERT INTO notifications (kind, text) VALUES (%s, %s) RETURNING id", (kind, text))["id"]
    quiet = in_quiet_hours(cfg)
    if muted(cfg) or (quiet and cfg["quietHours"].get("mode", "defer") == "defer"):
        return  # flush_pending sends it later
    _deliver(nid, text, cfg, silent=True if quiet else None)


def _deliver(nid: int, text: str, cfg: dict, silent=None) -> None:
    try:
        send_now(text, cfg, silent=silent)
        db.execute("UPDATE notifications SET status='sent', sent_at=now() WHERE id=%s", (nid,))
    except Exception as e:
        log.warning("Telegram send failed: %s", e)
        db.execute("UPDATE notifications SET status='failed', error=%s WHERE id=%s", (str(e)[:500], nid))


def flush_pending() -> None:
    cfg = config()
    if not cfg.get("enabled") or muted(cfg) or in_quiet_hours(cfg):
        return
    rows = db.query("SELECT id, text FROM notifications WHERE status='pending' ORDER BY id")
    if not rows:
        return
    if len(rows) > 1:
        text = "<b>While you were away</b>\n\n" + "\n\n".join(r["text"] for r in rows)
        try:
            send_now(text, cfg)
            db.execute("UPDATE notifications SET status='sent', sent_at=now() WHERE id = ANY(%s)", ([r["id"] for r in rows],))
        except Exception as e:
            db.execute("UPDATE notifications SET status='failed', error=%s WHERE id = ANY(%s)", (str(e)[:500], [r["id"] for r in rows]))
    else:
        _deliver(rows[0]["id"], rows[0]["text"], cfg)


# ---- bot commands ---------------------------------------------------------------------------------

HELP = ("/status - last run and open follow-ups\n/scan - run a scan now\n/followups - open follow-ups\n"
        "/jobs [n] - newest roles (default 10)\n/mute [hours] - hold notifications (default 8)\n/unmute\n"
        "/signin linkedin|indeed|dice|himalayas - sign in with your saved email and password\n"
        "/code <site> <code> - send the code the site emailed or texted you\n/check <site> - check the sign-in\n/help")


def _status_text() -> str:
    run = db.query_one("SELECT * FROM runs ORDER BY id DESC LIMIT 1")
    open_f = db.query_one("SELECT count(*) n, count(*) FILTER (WHERE due_at < now()) overdue FROM followups WHERE status='open' AND kind <> 'rejection'")
    if not run:
        return "No runs yet."
    return (f"Last run {clock.fmt(run['started_at'])}: {run['new_jobs']} new roles "
            f"({run['from_alerts']} from alerts), {run['removed']} no longer listed.\n"
            f"Open follow-ups: {open_f['n']} ({open_f['overdue']} overdue).")


def _jobs_text(n: int) -> str:
    from . import geo, pay

    clause, params = pay.sql_filter()
    near, near_params = geo.sql_filter()
    rows = db.query("SELECT title, company, url, max_salary, salary_period FROM jobs WHERE status='new' AND NOT paused "
                    f"AND {clause} AND {near} ORDER BY found_at DESC LIMIT %s", (*params, *near_params, n))
    return "\n".join(f"• <a href=\"{esc(r['url'])}\">{esc(r['title'])}</a> – {esc(r['company'])}" for r in rows) or "No new roles."


def _followups_text() -> str:
    rows = db.query("SELECT company, kind, summary, action, due_at FROM followups WHERE status='open' AND kind <> 'rejection' ORDER BY due_at NULLS LAST")
    if not rows:
        return "No open follow-ups."
    return "\n\n".join(f"<b>{esc(r['company'])}</b> ({r['kind']}) – {esc(r['action'] or r['summary'])}"
                       + (f"\nDue {r['due_at']:%a %b %d}" if r["due_at"] else "") for r in rows)


def _signin_command(cmd: str, args: list[str]) -> str:
    from .browser import SITES
    from .logins import manager

    if not args or args[0].lower() not in SITES:
        return "Use /signin linkedin|indeed|dice|himalayas, or /code <site> <code>."
    site = args[0].lower()
    try:
        if cmd == "/signin":
            r = manager.start(site)
        elif cmd == "/check":
            r = manager.check(site)
        elif len(args) < 2:
            return f"Use /code {site} 123456"
        else:
            r = manager.code(site, args[1])
    except Exception as e:
        return f"{site.title()} sign-in: {esc(e)}"
    hint = {"code_required": f"\nReply /code {site} &lt;code&gt;.",
            "check_required": f"\nImport cookies at /logins/{site} instead.",
            "approval_required": f"\nApprove it in the app, then send /check {site}."}.get(r["state"], "")
    return f"{site.title()}: <b>{r['state'].replace('_', ' ')}</b>. {esc(r.get('message', ''))}{hint}"


def poll_commands(request_scan) -> None:
    """Reads new bot messages (no webhook needed). Only chats listed in chatIds are answered."""
    cfg = config()
    if not (cfg.get("enabled") and cfg.get("commandsEnabled") and cfg["botToken"]):
        return
    allowed = {str(c) for c in cfg.get("chatIds", [])}
    try:
        updates = _call(cfg["botToken"], "getUpdates", offset=int(cfg.get("updateOffset") or 0), timeout=0)
    except Exception as e:
        log.debug("getUpdates failed: %s", e)
        return
    offset = int(cfg.get("updateOffset") or 0)
    for u in updates:
        offset = max(offset, u["update_id"] + 1)
        msg = u.get("message") or u.get("channel_post") or {}
        chat = msg.get("chat", {})
        if str(chat.get("id")) not in allowed and ("@" + str(chat.get("username", ""))) not in allowed:
            continue
        cmd, *args = (msg.get("text") or "").strip().split()
        cmd = cmd.split("@")[0].lower() if cmd else ""
        reply = None
        if cmd == "/status":
            reply = _status_text()
        elif cmd == "/scan":
            request_scan("telegram")
            reply = "Scan requested. I'll report back if there's anything new."
        elif cmd == "/followups":
            reply = _followups_text()
        elif cmd == "/jobs":
            reply = _jobs_text(int(args[0]) if args and args[0].isdigit() else 10)
        elif cmd == "/mute":
            hours = float(args[0]) if args else 8
            db.update_setting("telegram", mutedUntil=(now() + dt.timedelta(hours=hours)).isoformat())
            reply = f"Muted for {hours:g} hours. Messages are held, not dropped."
        elif cmd == "/unmute":
            db.update_setting("telegram", mutedUntil=None)
            reply = "Unmuted."
        elif cmd in ("/signin", "/code", "/check"):
            reply = _signin_command(cmd, args)
        elif cmd in ("/help", "/start"):
            reply = HELP
        if reply:
            try:
                send_now(reply, cfg, chat_ids=[chat["id"]], silent=False)
            except Exception as e:
                log.warning("reply failed: %s", e)
    db.update_setting("telegram", updateOffset=offset)
