"""Long-running worker: runs scans on the schedule from Settings, on 'Run now', and on the Telegram /scan
command; answers bot commands and releases notifications held during quiet hours."""
from __future__ import annotations

import datetime as dt
import logging
import time
from zoneinfo import ZoneInfo

from croniter import croniter

from . import clock

from . import db, notify, users
from .rules import now
from .scanner import run_scan

log = logging.getLogger("jobfinder")


def request_scan(source: str = "web") -> None:
    db.set_setting("run_request", {"at": now().isoformat(), "by": source})


def _next_run(sched: dict, after: dt.datetime) -> dt.datetime:
    tz = clock.schedule_zone(sched.get("timezone"))
    return croniter(sched.get("cron") or "31 7,12,18 * * *", after.astimezone(tz)).get_next(dt.datetime)


class _UserSchedule:
    def __init__(self):
        self.sched = db.get_setting("schedule")
        self.next_at = _next_run(self.sched, now())
        log.info("[%s] next scheduled scan at %s", users.current.get()["username"], self.next_at)


def _tick(state: _UserSchedule) -> None:
    """One pass of the loop for the current user."""
    name = users.current.get()["username"]
    current = db.get_setting("schedule")
    if current != state.sched:
        state.sched = current
        state.next_at = _next_run(state.sched, now())
        log.info("[%s] schedule changed; next scan at %s", name, state.next_at)
    req = db.get_setting("run_request")
    trigger = None
    if req and req.get("at"):
        trigger = req.get("by", "web")
        db.set_setting("run_request", {})
    elif now() >= state.next_at:
        trigger = "schedule"
        state.next_at = _next_run(state.sched, now())
    if trigger:
        log.info("[%s] scan starting (%s)", name, trigger)
        result = run_scan(trigger)
        log.info("[%s] scan done: %d new, %d problems", name, result["new"], len(result["problems"]))
        if trigger == "telegram" and notify.config().get("enabled"):
            notify.send_now(notify._status_text())
    notify.poll_commands(request_scan)
    notify.flush_pending()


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
