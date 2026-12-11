"""Imports the JSON from the Claude-hosted Job Finder page (Settings -> "Export everything (.json)") into the
current account: jobs, applications, follow-ups, watched companies, search criteria, saved searches, your profile
(base résumé and standard answers), tailored résumés with cover letters, and application kits.

Safe to run again: rows that already exist are kept, except that a job still marked "new" here takes the status
(saved / applied / dismissed / removed) it had in the export.
"""
from __future__ import annotations

import datetime as dt
import json

from psycopg.types.json import Jsonb

from . import db
from .sources.base import clean_logo
from .rules import dedupe_key, slug

STATUS = {"new": "new", "saved": "saved", "applied": "applied", "dismissed": "hidden", "hidden": "hidden",
          "removed": "removed"}
KINDS = {"interview", "recruiter", "info", "rejection"}
STAGES = {"applied", "screen", "interview", "offer", "rejected", "withdrawn"}

JOB_SQL = """
INSERT INTO jobs (id, title, company, company_slug, location, remote, min_salary, max_salary, currency, salary_period,
  seniority, employment_type, posted_at, found_at, url, categories, description, partial, source, status, status_at,
  prev_status, removed_at, paused, paused_at, last_checked_at, alert_name, dedupe_key, notes, logo_url)
VALUES (%(id)s, %(title)s, %(company)s, %(company_slug)s, %(location)s, %(remote)s, %(min_salary)s, %(max_salary)s,
  %(currency)s, %(salary_period)s, %(seniority)s, %(employment_type)s, %(posted_at)s, %(found_at)s, %(url)s,
  %(categories)s, %(description)s, %(partial)s, %(source)s, %(status)s, %(status_at)s, %(prev_status)s, %(removed_at)s,
  %(paused)s, %(paused_at)s, %(last_checked_at)s, %(alert_name)s, %(dedupe)s, %(notes)s, %(logo_url)s)
ON CONFLICT (id) DO UPDATE SET
  logo_url  = COALESCE(jobs.logo_url, EXCLUDED.logo_url),
  status    = CASE WHEN jobs.status = 'new' THEN EXCLUDED.status ELSE jobs.status END,
  status_at = CASE WHEN jobs.status = 'new' THEN EXCLUDED.status_at ELSE jobs.status_at END,
  notes     = CASE WHEN jobs.notes = '' THEN EXCLUDED.notes ELSE jobs.notes END
RETURNING (xmax = 0) AS inserted
"""


def _ts(ms) -> dt.datetime | None:
    """Milliseconds since the epoch (as the page stores them) -> aware datetime."""
    if ms in (None, "", 0):
        return None
    try:
        v = float(ms)
        if v > 1e14:      # microseconds
            v /= 1000
        if v < 1e11:      # seconds
            v *= 1000
        return dt.datetime.fromtimestamp(v / 1000, dt.timezone.utc)
    except (TypeError, ValueError):
        try:
            return dt.datetime.fromisoformat(str(ms).replace("Z", "+00:00"))
        except ValueError:
            return None


def _num(v):
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None


def _list(v) -> list[str]:
    if isinstance(v, list):
        return [str(x) for x in v if x not in (None, "")]
    return [str(v)] if v else []


def _job_row(jid: str, j: dict) -> dict | None:
    title, company = (j.get("title") or "").strip(), (j.get("company") or "").strip()
    if not (title and company and j.get("url")):
        return None
    return {
        "id": jid, "title": title, "company": company, "company_slug": j.get("companySlug") or slug(company),
        "location": _list(j.get("location")), "remote": bool(j.get("remote")),
        "min_salary": _num(j.get("minSalary")), "max_salary": _num(j.get("maxSalary")), "currency": j.get("currency"),
        "salary_period": j.get("salaryPeriod") or "annual", "seniority": _list(j.get("seniority")),
        "employment_type": j.get("employmentType") or "Full Time", "posted_at": _ts(j.get("postedAt")),
        "found_at": _ts(j.get("foundAt")) or dt.datetime.now(dt.timezone.utc), "url": j["url"],
        "categories": _list(j.get("categories")), "description": j.get("description") or "",
        "partial": bool(j.get("partial", not j.get("description"))), "source": j.get("source") or "Imported",
        "status": STATUS.get(j.get("status") or "new", "new"), "status_at": _ts(j.get("statusAt")),
        "prev_status": STATUS.get(j.get("prevStatus") or "", None), "removed_at": _ts(j.get("removedAt")),
        "paused": bool(j.get("paused")), "paused_at": _ts(j.get("pausedAt")),
        "last_checked_at": _ts(j.get("lastCheckedAt")), "alert_name": j.get("alertName"),
        "dedupe": dedupe_key(company, title), "notes": j.get("notes") or "",
        "logo_url": clean_logo(j.get("companyLogo") or j.get("logo") or j.get("logoUrl")),
    }


def load(text: str) -> dict:
    data = json.loads(text)
    if not isinstance(data, dict) or not ({"jobs", "applications", "criteria"} & set(data)):
        raise ValueError("That isn't a Job Finder export (expected the file from Settings -> Export everything).")
    return data


def run(data: dict) -> dict:
    """Imports into the current account. Returns counts and notes on what was skipped."""
    out = {"jobs_new": 0, "jobs_updated": 0, "jobs_skipped": 0, "applications": 0, "followups": 0, "watch": 0,
           "saved_searches": 0, "criteria": False, "profile": False, "resumes": 0, "kits": 0, "notes": []}
    jobs = data.get("jobs") or {}
    job_ids = set()
    with db.connect() as c:
        with c.transaction():
            for jid, j in jobs.items():
                row = _job_row(jid, j or {})
                if not row:
                    out["jobs_skipped"] += 1
                    continue
                inserted = c.execute(JOB_SQL, row).fetchone()["inserted"]
                out["jobs_new" if inserted else "jobs_updated"] += 1
                job_ids.add(jid)
            existing = {r["id"] for r in c.execute("SELECT id FROM jobs").fetchall()}

            for aid, a in (data.get("applications") or {}).items():
                a = a or {}
                if not (a.get("company") and a.get("title")):
                    continue
                job_id = a.get("jobId") if a.get("jobId") in existing else None
                n = c.execute(
                    "INSERT INTO apps (id, job_id, company, title, stage, stage_at, applied_at, notes) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (id) DO NOTHING",
                    (aid, job_id, a["company"], a["title"], a.get("stage") if a.get("stage") in STAGES else "applied",
                     _ts(a.get("stageAt")), _ts(a.get("appliedAt")) or dt.datetime.now(dt.timezone.utc),
                     a.get("notes") or "")).rowcount
                out["applications"] += n

            for fid, f in (data.get("followups") or {}).items():
                f = f or {}
                if f.get("kind") not in KINDS or not _ts(f.get("receivedAt")):
                    continue
                n = c.execute(
                    "INSERT INTO followups (id, thread_id, job_id, company, title, kind, sender, summary, action, "
                    "received_at, due_at, email_url, status, found_at, done_at, done_by) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (id) DO NOTHING",
                    (fid, f.get("threadId") or fid.removeprefix("gm-"), f.get("jobId") or "", f.get("company") or "",
                     f.get("title") or "", f["kind"], f.get("from") or "", f.get("summary") or "",
                     f.get("action") or "", _ts(f.get("receivedAt")), _ts(f.get("dueAt")), f.get("emailUrl") or "",
                     "done" if f.get("status") == "done" else "open",
                     _ts(f.get("foundAt")) or dt.datetime.now(dt.timezone.utc), _ts(f.get("doneAt")),
                     f.get("doneBy"))).rowcount
                out["followups"] += n

            for wid, w in (data.get("watching") or {}).items():
                w = w or {}
                if not w.get("name"):
                    continue
                n = c.execute("INSERT INTO watch (id, name, careers_url, added_at) VALUES (%s,%s,%s,%s) "
                              "ON CONFLICT (id) DO NOTHING",
                              (wid, w["name"], w.get("careersUrl") or "",
                               _ts(w.get("addedAt")) or dt.datetime.now(dt.timezone.utc))).rowcount
                out["watch"] += n

            crit_in = data.get("criteria") or {}
            have = {(r["site"], r["url"]) for r in c.execute("SELECT site, url FROM saved_searches").fetchall()}
            for s in crit_in.get("searches") or []:
                site, url = (s.get("site") or "").lower(), s.get("url") or ""
                if site in ("linkedin", "indeed", "dice") and url and (site, url) not in have:
                    c.execute("INSERT INTO saved_searches (site, name, url) VALUES (%s,%s,%s)",
                              (site, s.get("name") or f"{site} search", url))
                    out["saved_searches"] += 1

            prof = data.get("profile")
            if isinstance(prof, dict) and prof:
                have_profile = c.execute("SELECT data <> '{}'::jsonb AS filled FROM profile WHERE id=1").fetchone()
                if not (have_profile and have_profile["filled"]):
                    c.execute("INSERT INTO profile (id, data) VALUES (1, %s) ON CONFLICT (id) DO UPDATE SET "
                              "data=EXCLUDED.data, updated_at=now()", (Jsonb(prof),))
                    out["profile"] = True
                else:
                    out["notes"].append("Your profile here already had content, so the exported one wasn't applied "
                                        "(clear it under Profile -> Edit as JSON to import it).")

            for rid, r in (data.get("resumes") or {}).items():
                r = r or {}
                if not isinstance(r.get("resume"), dict):
                    continue
                out["resumes"] += c.execute(
                    "INSERT INTO resumes (job_id, resume, cover_letter, job_title, company, source, created_at, updated_at) "
                    "VALUES (%s,%s,%s,%s,%s,'import',%s,%s) ON CONFLICT (job_id) DO NOTHING",
                    (rid, Jsonb(r["resume"]), r.get("coverLetter") or "", r.get("jobTitle") or "", r.get("company") or "",
                     _ts(r.get("createdAt")) or dt.datetime.now(dt.timezone.utc),
                     _ts(r.get("updatedAt")) or dt.datetime.now(dt.timezone.utc))).rowcount

            for kid, k in (data.get("applicationKits") or {}).items():
                k = k or {}
                qa = [{"q": str(x.get("q")), "a": str(x.get("a"))} for x in k.get("qa") or []
                      if isinstance(x, dict) and x.get("q")]
                if not (qa or k.get("questions")):
                    continue
                out["kits"] += c.execute(
                    "INSERT INTO kits (job_id, questions, qa, updated_at) VALUES (%s,%s,%s,%s) ON CONFLICT (job_id) DO NOTHING",
                    (kid, k.get("questions") or "", Jsonb(qa), _ts(k.get("updatedAt")) or dt.datetime.now(dt.timezone.utc))).rowcount

            last = data.get("lastRun") or {}
            if _ts(last.get("lastRunAt")):
                c.execute("INSERT INTO runs (started_at, finished_at, trigger, found, new_jobs, from_alerts, removed, "
                          "paused, reopened, by_source, problems) VALUES (%s,%s,'import',%s,%s,%s,%s,%s,%s,%s,%s)",
                          (_ts(last["lastRunAt"]), _ts(last["lastRunAt"]), int(last.get("lastFound") or 0),
                           int(last.get("lastNew") or 0), int(last.get("fromAlerts") or 0),
                           int(last.get("lastRemoved") or 0), int(last.get("lastPaused") or 0),
                           int(last.get("lastReopened") or 0), Jsonb(last.get("bySource") or {}),
                           Jsonb(list(last.get("lastProblems") or []))))

    from . import pay

    pay.backfill()    # read pay out of the imported descriptions

    if crit_in:
        crit = db.get_setting("criteria")
        for key in ("queries", "excludeWords", "excludeCompanies", "types"):
            if isinstance(crit_in.get(key), list) and crit_in[key]:
                crit[key] = crit_in[key]
        if crit_in.get("country"):
            crit["country"] = crit_in["country"]
        if isinstance(crit_in.get("sources"), dict):
            crit["sources"] = {**crit.get("sources", {}), **{k: bool(v) for k, v in crit_in["sources"].items()}}
        db.set_setting("criteria", crit)
        out["criteria"] = True

    return out


def summary(r: dict) -> str:
    s = (f"{r['jobs_new']} new jobs, {r['jobs_updated']} already here, {r['applications']} applications, "
         f"{r['followups']} follow-ups, {r['watch']} watched companies, {r['saved_searches']} saved searches, "
         f"{r['resumes']} tailored résumés, {r['kits']} application kits"
         f"{', your profile' if r['profile'] else ''}{', search criteria' if r['criteria'] else ''} imported.")
    if r["jobs_skipped"]:
        s += f" {r['jobs_skipped']} jobs had no title, company or link and were skipped."
    return " ".join([s, *r["notes"]])
