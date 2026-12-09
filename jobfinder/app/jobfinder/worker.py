"""Long-running worker: runs scans on the schedule from Settings, on 'Run now', and on the Telegram /scan
command; answers bot commands and releases notifications held during quiet hours."""
from __future__ import annotations

import datetime as dt
import logging
import time
from zoneinfo import ZoneInfo

from croniter import croniter

from . import db, notify
from .rules import now
from .scanner import run_scan

log = logging.getLogger("jobfinder")


def request_scan(source: str = "web") -> None:
    db.set_setting("run_request", {"at": now().isoformat(), "by": source})


def _next_run(sched: dict, after: dt.datetime) -> dt.datetime:
    tz = ZoneInfo(sched.get("timezone") or "UTC")
    return croniter(sched.get("cron") or "31 7,12,18 * * *", after.astimezone(tz)).get_next(dt.datetime)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for attempt in range(30):
        try:
            db.init_schema()
            break
        except Exception as e:
            log.info("waiting for database (%s)", e.__class__.__name__)
            time.sleep(5)
    sched = db.get_setting("schedule")
    next_at = _next_run(sched, now())
    log.info("next scheduled scan at %s", next_at)
    while True:
        try:
            current = db.get_setting("schedule")
            if current != sched:
                sched = current
                next_at = _next_run(sched, now())
                log.info("schedule changed; next scan at %s", next_at)
            req = db.get_setting("run_request")
            trigger = None
            if req and req.get("at"):
                trigger = req.get("by", "web")
                db.set_setting("run_request", {})
            elif now() >= next_at:
                trigger = "schedule"
                next_at = _next_run(sched, now())
            if trigger:
                log.info("scan starting (%s)", trigger)
                result = run_scan(trigger)
                log.info("scan done: %d new, %d problems", result["new"], len(result["problems"]))
                if trigger == "telegram" and notify.config().get("enabled"):
                    notify.send_now(notify._status_text())
            notify.poll_commands(request_scan)
            notify.flush_pending()
        except Exception:
            log.exception("worker loop error")
        time.sleep(20)


if __name__ == "__main__":
    main()
