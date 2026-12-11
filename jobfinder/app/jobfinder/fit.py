"""How well a job fits you, 0-100, with the reasons.

  Title   40  the job title against your target titles (Profile) and search phrases (Settings -> Criteria)
  Skills  35  how many of your Profile skills the title and description mention (8 or more gets full marks)
  Remote  10  remote roles, when Settings -> Criteria asks for remote only (otherwise everyone gets the 10)
  Pay     15  meets your pay floor (Profile -> Pay); unknown pay gets 7, below the floor 0

Scores are stored with each job. They are recomputed for every job when your profile, criteria or pay floor change.
"""
from __future__ import annotations

import hashlib
import json
import re

from . import db, pay

SYNONYMS = [
    (r"\bsre\b", "site reliability engineer"),
    (r"\bdev\s*sec\s*ops\b", "devsecops"),
    (r"\bdev\s*ops\b", "devops"),
    (r"\bsr\.?\b", "senior"),
    (r"\bmgr\b", "manager"),
    (r"\beng\b", "engineer"),
    (r"\bengineering\b", "engineer"),
    (r"\binfra\b", "infrastructure"),
]
STOP = {"and", "or", "the", "of", "a", "an", "for", "with", "to", "in", "i", "ii", "iii", "iv", "-", "/", "&"}
SENIORITY = {"senior", "lead", "principal", "staff", "junior", "associate", "head", "chief"}
SKILLS_FOR_FULL_MARKS = 8


def _norm(text: str) -> str:
    t = (text or "").lower()
    for pat, rep in SYNONYMS:
        t = re.sub(pat, rep, t)
    return re.sub(r"[^a-z0-9+#.]+", " ", t).strip()


def _words(text: str) -> set[str]:
    return {w for w in _norm(text).split() if w not in STOP}


def _skill_re(skill: str) -> re.Pattern:
    s = re.escape(skill.lower().strip())
    return re.compile(rf"(?<![a-z0-9]){s}(?![a-z0-9])", re.I)


def context() -> dict:
    """Everything a score depends on, read once."""
    from .documents import get_profile

    prof = get_profile()
    crit = db.get_setting("criteria")
    titles = [t for t in (prof.get("targetTitles") or []) if isinstance(t, str) and t.strip()]
    titles += [q for q in crit.get("queries") or [] if q.strip()]
    skills: list[str] = []
    for s in prof.get("skills") or []:
        if isinstance(s, str):
            skills.append(s)
    for g in prof.get("skillGroups") or []:
        if isinstance(g, dict):
            skills += [i for i in g.get("items") or [] if isinstance(i, str)]
    seen, uniq = set(), []
    for s in skills:
        k = s.strip().lower()
        if 1 < len(k) <= 40 and k not in seen:
            seen.add(k)
            uniq.append(s.strip())
    ps = pay.settings(prof)
    ctx = {"titles": titles, "skills": uniq, "remote_only": bool(crit.get("remoteOnly", True)),
           "pay": {"base": ps["base"], "maxBelowPct": ps["maxBelowPct"], "noPay": ps["noPay"]}}
    ctx["signature"] = hashlib.sha1(json.dumps(ctx, sort_keys=True, default=str).encode()).hexdigest()
    ctx["_title_words"] = [(t, _words(t)) for t in titles]
    ctx["_skill_res"] = [(s, _skill_re(s)) for s in uniq]
    ctx["_floor"] = pay.floor(ps)
    return ctx


def _title_points(title: str, ctx: dict) -> tuple[float, str | None]:
    jt = _norm(title)
    jw = _words(title)
    best, label = 0.0, None
    for t, tw in ctx["_title_words"]:
        core = tw - SENIORITY
        if not core:
            continue
        if _norm(t) in jt:
            ratio = 1.0
        else:
            ratio = len(core & jw) / len(core)
        if ratio > best:
            best, label = ratio, t
    if best >= 1:
        return 40, f"Title matches “{label}”"
    if best >= 0.5:
        return round(40 * best * 0.8), f"Title is close to “{label}”"
    return round(40 * best * 0.5), None


def score(job: dict, ctx: dict) -> tuple[int, list[str]]:
    """job: a row (or Job.__dict__) with title, description, remote, min/max_salary, salary_period."""
    why: list[str] = []
    pts, reason = _title_points(job.get("title") or "", ctx)
    total = pts
    if reason:
        why.append(reason)
    else:
        why.append("Title doesn't match your target titles")

    text = f"{job.get('title') or ''}\n{job.get('description') or ''}"
    if ctx["_skill_res"]:
        hits = [s for s, rx in ctx["_skill_res"] if rx.search(text)]
        total += round(35 * min(1.0, len(hits) / SKILLS_FOR_FULL_MARKS))
        if hits:
            shown = ", ".join(hits[:6]) + ("…" if len(hits) > 6 else "")
            why.append(f"{len(hits)} of your skills: {shown}")
        else:
            why.append("None of your Profile skills are mentioned")
        if job.get("partial") and len(job.get("description") or "") < 1200:
            why.append("Only a short description was read, so skills may be undercounted")
    else:
        total += 17
        why.append("Add skills to your Profile to score them")

    if not ctx["remote_only"] or job.get("remote"):
        total += 10
        if job.get("remote"):
            why.append("Remote")
    else:
        why.append("Not marked remote")

    top = job.get("max_salary") if job.get("max_salary") is not None else job.get("min_salary")
    if top is None:
        total += 7
        why.append("Pay not listed")
    else:
        annual = float(top) * pay.HOURS_PER_YEAR if job.get("salary_period") == "hourly" else float(top)
        floor = ctx["_floor"]
        if floor is None:
            total += 12
        elif annual >= (ctx["pay"]["base"] or floor):
            total += 15
            why.append("Pay meets your base salary")
        elif annual >= floor:
            total += 11
            why.append("Pay is a little under your base salary")
        else:
            why.append("Pay is below your floor")
    return max(0, min(100, int(total))), why


def fill(job, ctx: dict | None = None) -> None:
    """Sets fit and fit_why on a Job object before it's stored."""
    ctx = ctx or context()
    job.fit, job.fit_why = score(job.__dict__, ctx)


def refresh(force: bool = False) -> int:
    """Scores jobs that have no score, or every job when the profile, criteria or pay floor changed."""
    ctx = context()
    changed = force or db.get_setting("fitSignature") != ctx["signature"]
    where = "TRUE" if changed else "fit IS NULL"
    rows = db.query(f"SELECT id, title, description, partial, remote, min_salary, max_salary, salary_period "
                    f"FROM jobs WHERE {where}")
    if rows:
        with db.connect() as c:
            for r in rows:
                f, why = score(r, ctx)
                c.execute("UPDATE jobs SET fit=%s, fit_why=%s WHERE id=%s", (f, why, r["id"]))
    if changed:
        db.set_setting("fitSignature", ctx["signature"])
    return len(rows)


def rescore(job_id: str) -> None:
    """After a manual change to one job (its pay, say)."""
    r = db.query_one("SELECT id, title, description, partial, remote, min_salary, max_salary, salary_period "
                     "FROM jobs WHERE id=%s", (job_id,))
    if r:
        f, why = score(r, context())
        db.execute("UPDATE jobs SET fit=%s, fit_why=%s WHERE id=%s", (f, why, job_id))


def label(fit: int | None) -> tuple[str, str]:
    """('Great fit', 'ok') style label and pill class."""
    if fit is None:
        return "", ""
    if fit >= 80:
        return "Great fit", "ok"
    if fit >= 60:
        return "Good fit", "ok"
    if fit >= 40:
        return "Fair fit", "warn"
    return "Weak fit", ""
