"""Pay: filling in salaries a source didn't list, and the "minimum pay" floor from each account's profile."""
from __future__ import annotations

from . import db
from .rules import extract_pay

HOURS_PER_YEAR = 2080


def fill(job) -> str:
    """Sets min/max salary from the job's description when the source didn't list them. Returns pay_source."""
    if job.min_salary is not None or job.max_salary is not None:
        return "listed"
    found = extract_pay(job.description or "")
    if not found:
        return "none"
    job.min_salary, job.max_salary, job.salary_period = found
    job.currency = job.currency or "USD"
    return "description"


def backfill(limit: int = 20000) -> int:
    """Reads the descriptions of stored jobs that have no pay yet (once each). Returns how many got pay."""
    rows = db.query("SELECT id, description FROM jobs WHERE min_salary IS NULL AND max_salary IS NULL "
                    "AND pay_source IS NULL LIMIT %s", (limit,))
    found = 0
    with db.connect() as c:
        for r in rows:
            got = extract_pay(r["description"] or "")
            if got:
                c.execute("UPDATE jobs SET min_salary=%s, max_salary=%s, salary_period=%s, currency=COALESCE(currency,'USD'), "
                          "pay_source='description' WHERE id=%s", (*got, r["id"]))
                found += 1
            else:
                c.execute("UPDATE jobs SET pay_source='none' WHERE id=%s", (r["id"],))
    return found


# ---- the pay floor (Profile -> Pay) ---------------------------------------------------------------------
def settings(profile: dict | None = None) -> dict:
    if profile is None:
        from .documents import get_profile

        profile = get_profile()
    p = profile.get("pay") or {}
    base = p.get("base")
    try:
        base = float(base) if base not in (None, "") else None
    except (TypeError, ValueError):
        base = None
    try:
        pct = max(0.0, min(100.0, float(p.get("maxBelowPct") if p.get("maxBelowPct") not in (None, "") else 10)))
    except (TypeError, ValueError):
        pct = 10.0
    return {"base": base, "maxBelowPct": pct, "noPay": p.get("noPay") or "show"}


def floor(s: dict | None = None) -> float | None:
    """The lowest annual pay that still shows, or None when no base salary is set."""
    s = s or settings()
    return None if not s["base"] else s["base"] * (1 - s["maxBelowPct"] / 100)


def sql_filter(s: dict | None = None) -> tuple[str, list]:
    """WHERE clause keeping jobs whose top of range (hourly x 2080) reaches the floor."""
    s = s or settings()
    f = floor(s)
    if f is None:
        return "TRUE", []
    annual = f"(CASE WHEN salary_period='hourly' THEN COALESCE(max_salary, min_salary) * {HOURS_PER_YEAR} " \
             f"ELSE COALESCE(max_salary, min_salary) END)"
    no_pay = "TRUE" if s["noPay"] == "show" else "FALSE"
    return f"(CASE WHEN COALESCE(max_salary, min_salary) IS NULL THEN {no_pay} ELSE {annual} >= %s END)", [f]


def passes(job, s: dict | None = None) -> bool:
    """Same rule for a Job object (used for notifications)."""
    s = s or settings()
    f = floor(s)
    if f is None:
        return True
    top = job.max_salary if job.max_salary is not None else job.min_salary
    if top is None:
        return s["noPay"] == "show"
    return (top * HOURS_PER_YEAR if job.salary_period == "hourly" else top) >= f
