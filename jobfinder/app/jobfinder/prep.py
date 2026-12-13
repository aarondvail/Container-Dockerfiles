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
_now: dict[str, set] = {}                    # account schema -> job ids tried in a "Prepare now" run (present = running)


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


def running() -> list[str]:
    """Job ids with writing in progress for this account (yours or preparation)."""
    schema = users.schema()
    return [k[1] for k, t in list(documents._tasks.items()) if k[0] == schema and t.get("state") == "running"]


def busy() -> bool:
    """No room for another job: one at a time normally, one per working node with Run on Kubernetes."""
    from . import ai

    return len(running()) >= ai.capacity()


def start_now() -> None:
    """'Prepare now' on the Jobs list: the same queue as overnight, at any hour, until it's empty or you stop it."""
    _now[users.schema()] = set()


def stop_now() -> None:
    _now.pop(users.schema(), None)


def running_now() -> bool:
    return users.schema() in _now


def tick(when: dt.datetime | None = None) -> list[str]:
    """Starts the next jobs' documents when it's time, as many as there's room for. Returns the job ids started."""
    started = []
    while True:
        got = _tick_one(when)
        if not got:
            return started
        started.append(got)


def _tick_one(when: dt.datetime | None = None) -> str | None:
    s = settings()
    schema = users.schema()
    forced = schema in _now
    if not forced and (not s["enabled"] or not in_window(s, when)):
        return None
    if not documents.has_profile() or busy():
        return None
    if forced:
        tried = _now[schema]
    else:
        night = _night(when)
        if _tried.get(schema, ("", set()))[0] != night:
            _tried[schema] = (night, set())
        tried = _tried[schema][1]
    for job in candidates(s):
        if job["id"] in tried:
            continue
        tried.add(job["id"])
        log.info("[%s] %s: writing documents for %s at %s (fit %s)", users.current.get()["username"],
                 "prepare now" if forced else "overnight", job["title"], job["company"], job["fit"])
        documents.start(job["id"], "package")
        return job["id"]
    if forced:
        stop_now()                     # queue done
    return None


def record_duration(seconds: float) -> None:
    """Keeps the last 20 successful preparations' times for the average shown on the Jobs list."""
    times = (db.get_setting("prepTimes") or [])[-19:] + [round(seconds, 1)]
    db.set_setting("prepTimes", times)


def average_seconds() -> float | None:
    times = db.get_setting("prepTimes") or []
    return sum(times) / len(times) if times else None


def status() -> dict:
    s = settings()
    waiting = len(candidates(s, limit=2000))
    where = ["j.status IN ('new','saved')", "NOT j.paused", "j.fit >= %s"]
    params: list = [s["minFit"]]
    for clause, extra in (pay.sql_filter(), geo.sql_filter()):
        where.append(clause)
        params += extra
    total = db.query_one(f"SELECT count(*) n FROM jobs j WHERE {' AND '.join(where)}", params)["n"]
    avg = average_seconds()
    schema = users.schema()
    from . import ai

    current = []
    for jid in running():
        t = documents.task(jid, "package")
        if not t or t.get("state") != "running":
            continue
        job = db.query_one("SELECT title, company FROM jobs WHERE id=%s", (jid,)) or {}
        current.append({"id": jid, "title": job.get("title", ""), "company": job.get("company", ""), "step": t.get("step", "")})
    at_once = ai.capacity()
    return {"total": total, "waiting": waiting, "ready": max(0, total - waiting), "now": in_window(s),
            "enabled": s["enabled"], "minFit": s["minFit"], "start": s["start"], "end": s["end"],
            "avg": avg, "eta": (avg * waiting / max(1, at_once)) if avg else None, "running": running_now(),
            "current": current, "at_once": at_once, "k8s": ai.cluster_on()}
