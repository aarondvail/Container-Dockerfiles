"""Overnight preparation: while you sleep, writes the résumé and cover letter for well-fitting jobs you haven't
applied to yet, so Auto apply can start right away in the morning (Profile -> Overnight preparation).

The scheduler calls tick() for each account every 20 seconds. Inside the hours you set (default 6 PM to 6 AM), it
starts one job at a time, best fit first, and only jobs that show on your Jobs list (pay floor and commute radius
apply). A job whose writing fails isn't retried until the next night.
"""
from __future__ import annotations

import datetime as dt
import logging

from . import clock, db, documents, geo, pay, users

log = logging.getLogger("jobfinder")

_tried: dict[str, tuple[str, set]] = {}     # account schema -> (night, job ids tried that night)


def settings(p: dict | None = None) -> dict:
    o = ((p if p is not None else documents.get_profile()).get("overnight")) or {}

    def hhmm(v, default):
        v = str(v or default)
        try:
            h, m = v.split(":")
            return f"{int(h) % 24:02d}:{int(m) % 60:02d}"
        except ValueError:
            return default
    try:
        min_fit = max(0, min(100, int(o.get("minFit", 80))))
    except (TypeError, ValueError):
        min_fit = 80
    return {"enabled": o.get("enabled", True) is not False, "minFit": min_fit,
            "start": hhmm(o.get("start"), "18:00"), "end": hhmm(o.get("end"), "06:00")}


def in_window(s: dict, when: dt.datetime | None = None) -> bool:
    t = clock.local(when or clock.now()).strftime("%H:%M")
    start, end = s["start"], s["end"]
    return (start <= t < end) if start < end else (t >= start or t < end)


def _night(when: dt.datetime | None = None) -> str:
    """The date the night started on (so 1 AM belongs to the evening before)."""
    local = clock.local(when or clock.now())
    return (local - dt.timedelta(hours=12)).date().isoformat()


def candidates(s: dict, limit: int = 50) -> list[dict]:
    """Jobs that still need documents, best fit first."""
    d = documents.doc_defaults()
    need_cover = d["cover"] == "ai"
    where = ["j.status IN ('new','saved')", "NOT j.paused", "j.fit >= %s",
             "(r.job_id IS NULL" + (" OR r.cover_letter = ''" if need_cover else "") + ")"]
    params: list = [s["minFit"]]
    for clause, extra in (pay.sql_filter(), geo.sql_filter()):
        where.append(clause)          # its columns are only on jobs, so they need no table name
        params += extra
    return db.query(f"SELECT j.id, j.title, j.company, j.fit FROM jobs j LEFT JOIN resumes r ON r.job_id = j.id "
                    f"WHERE {' AND '.join(where)} ORDER BY j.fit DESC, j.found_at DESC LIMIT %s", (*params, limit))


def busy() -> bool:
    """Any writing in progress for this account (yours or overnight)."""
    schema = users.schema()
    return any(k[0] == schema and t.get("state") == "running" for k, t in list(documents._tasks.items()))


def tick(when: dt.datetime | None = None) -> str | None:
    """Starts the next job's documents when it's time. Returns the job id it started, if any."""
    s = settings()
    if not s["enabled"] or not in_window(s, when) or not documents.has_profile() or busy():
        return None
    night = _night(when)
    schema = users.schema()
    if _tried.get(schema, ("", set()))[0] != night:
        _tried[schema] = (night, set())
    tried = _tried[schema][1]
    for job in candidates(s):
        if job["id"] in tried:
            continue
        tried.add(job["id"])
        log.info("[%s] overnight: writing documents for %s at %s (fit %s)", users.current.get()["username"],
                 job["title"], job["company"], job["fit"])
        documents.start(job["id"], "package")
        return job["id"]
    return None


def status() -> dict:
    s = settings()
    waiting = candidates(s, limit=500) if s["enabled"] else []
    ready = db.query_one("SELECT count(*) n FROM jobs j JOIN resumes r ON r.job_id = j.id "
                         "WHERE j.status IN ('new','saved') AND j.fit >= %s", (s["minFit"],))["n"]
    return {"waiting": len(waiting), "ready": ready, "now": in_window(s)}
