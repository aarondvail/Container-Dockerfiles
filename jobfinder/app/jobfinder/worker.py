"""Long-running worker: runs scans on the schedule from Settings, on 'Run now', and on the Telegram /scan
command; answers bot commands and releases notifications held during quiet hours."""
from __future__ import annotations

import datetime as dt
import logging
import time
from zoneinfo import ZoneInfo

from croniter import croniter

from . import clock

from . import db, notify, prep, users
from .rules import now
from .scanner import run_scan

log = logging.getLogger("jobfinder")


def request_scan(source: str = "web", kind: str = "all") -> None:
    db.set_setting("run_request", {"at": now().isoformat(), "by": source, "kind": kind})


def _next_run(sched: dict, after: dt.datetime, key: str = "cron") -> dt.datetime:
    tz = clock.schedule_zone(sched.get("timezone"))
    default = "47 7,12,18 * * *" if key == "emailCron" else "31 7,12,18 * * *"
    return croniter(sched.get(key) or default, after.astimezone(tz)).get_next(dt.datetime)


class _UserSchedule:
    """Job sites and Gmail run on their own schedules, so job scans can run often without using Gmail's quota."""

    def __init__(self):
        self.sched = db.get_setting("schedule")
        self.next_at = _next_run(self.sched, now())
        self.next_email = _next_run(self.sched, now(), "emailCron")
        log.info("[%s] next job scan at %s, next Gmail check at %s", users.current.get()["username"],
                 self.next_at, self.next_email)


def _tick(state: _UserSchedule) -> None:
    """One pass of the loop for the current user."""
    name = users.current.get()["username"]
    current = db.get_setting("schedule")
    if current != state.sched:
        state.sched = current
        state.next_at = _next_run(state.sched, now())
        state.next_email = _next_run(state.sched, now(), "emailCron")
        log.info("[%s] schedule changed; next job scan at %s, next Gmail check at %s", name, state.next_at, state.next_email)
    req = db.get_setting("run_request")
    trigger, kind = None, "all"
    if req and req.get("at"):
        trigger, kind = req.get("by", "web"), req.get("kind") or "all"
        db.set_setting("run_request", {})
    else:
        jobs_due, email_due = now() >= state.next_at, now() >= state.next_email
        if jobs_due:
            state.next_at = _next_run(state.sched, now())
        if email_due:
            state.next_email = _next_run(state.sched, now(), "emailCron")
        if jobs_due or email_due:
            trigger, kind = "schedule", ("all" if jobs_due and email_due else "jobs" if jobs_due else "email")
    if trigger:
        log.info("[%s] scan starting (%s, %s)", name, trigger, kind)
        result = run_scan(trigger, kind)
        log.info("[%s] scan done: %d new, %d problems", name, result["new"], len(result["problems"]))
        if trigger == "telegram" and notify.config().get("enabled"):
            notify.send_now(notify._status_text())
    notify.poll_commands(request_scan)
    notify.flush_pending()
    try:
        prep.tick()            # overnight résumés and cover letters (Profile -> Overnight preparation)
    except Exception:
        log.exception("overnight preparation failed")


def main() -> None:
    """Every enabled account gets its own schedule; scans run one at a time, account by account."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for attempt in range(30):
        try:
            db.init_all()
            break
        except Exception as e:
            log.info("waiting for database (%s: %s)", e.__class__.__name__, str(e).strip()[:200])
            time.sleep(5)
    states: dict[int, _UserSchedule] = {}
    while True:
        try:
            accounts = users.active_users()
        except Exception:
            log.exception("couldn't list accounts")
            accounts = []
        for u in accounts:
            with users.use(u):
                try:
                    if u["id"] not in states:
                        states[u["id"]] = _UserSchedule()
                    _tick(states[u["id"]])
                except Exception:
                    log.exception("worker loop error for %s", u["username"])
        for uid in set(states) - {u["id"] for u in accounts}:
            states.pop(uid, None)   # deleted or disabled
        time.sleep(20)


if __name__ == "__main__":
    main()
