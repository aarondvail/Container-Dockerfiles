"""Dice search pages, read in a real browser. Dice job links look like /job-detail/<uuid>.
Dice changes its markup often, so card reading falls back to the visible text around each link."""
from __future__ import annotations

import datetime as dt
import re
import urllib.parse

from ..browser import goto, scroll_to_bottom
from ..rules import age_to_datetime, extract_pay, normalize_type, parse_pay, now
from .base import Job, clean_logo, log

UUID = re.compile(r"/job-detail/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.I)

_CARDS_JS = r"""
() => {
  const out = []; const seen = new Set();
  for (const a of document.querySelectorAll('a[href*="/job-detail/"]')) {
    const m = a.href.match(/\/job-detail\/([0-9a-f-]{36})/i); if (!m || seen.has(m[1])) continue; seen.add(m[1]);
    let card = a.closest('[data-testid="job-card"], [data-testid*="search-card"], dhi-search-card, article, li');
    if (!card) { card = a; for (let i = 0; i < 6 && card.parentElement; i++) { card = card.parentElement; if (card.innerText.split('\n').length > 5) break; } }
    const lines = card.innerText.split('\n').map(s => s.trim()).filter(Boolean);
    const title = (a.innerText || a.getAttribute('aria-label') || '').trim() || lines[0] || '';
    const companyEl = card.querySelector('[data-testid*="company"], a[href*="/company-profile/"], [data-cy*="company"]');
    const img = card.querySelector('img[src^="https"]');
    out.push({uuid: m[1], title, company: companyEl ? companyEl.innerText.trim() : '', lines: lines.slice(0, 14),
              logo: img ? img.src : ''});
  }
  return out;
}
"""

AGE = re.compile(r"(today|yesterday|just posted|\d+\+?\s*(minute|hour|day|week|month)s?\s*ago)", re.I)
TYPES = re.compile(r"\b(full[- ]?time|contract(?:\s*(?:to|-)\s*hire)?|third party|part[- ]?time|c2h|w2)\b", re.I)


def phrase_url(phrase: str, criteria: dict, page: int = 1) -> str:
    q = {"q": phrase, "countryCode": "US", "radiusUnit": "mi", "page": str(page), "pageSize": "20",
         "filters.postedDate": "SEVEN" if int(criteria.get("maxAgeDays") or 7) >= 7 else "THREE",
         "language": "en"}
    if criteria.get("remoteOnly", True):
        q["filters.workplaceTypes"] = "Remote"
    return "https://www.dice.com/jobs?" + urllib.parse.urlencode(q)


def _job(c: dict) -> Job | None:
    title = c.get("title", "").strip()
    if not title:
        return None
    lines = [l for l in c.get("lines", []) if l != title]
    company = c.get("company") or (lines[0] if lines else "")
    rest = [l for l in lines if l != company]
    location = next((l for l in rest if re.search(r",\s*[A-Z]{2}\b|remote|united states", l, re.I)), "")
    age = next((l for l in rest if AGE.search(l)), "")
    typ = next((l for l in rest if TYPES.search(l)), "")
    pay = next((l for l in rest if "$" in l or re.search(r"\bUSD\b", l)), "")
    mn, mx, per = parse_pay(pay)
    posted = age_to_datetime("1 day ago" if "yesterday" in age.lower() else age, now())
    return Job(
        id=f"dice--{c['uuid']}", site_ref=c["uuid"], title=title, company=company,
        url=f"https://www.dice.com/job-detail/{c['uuid']}", source="Dice", location=[location] if location else [],
        remote=bool(re.search(r"remote", " ".join(rest), re.I)), min_salary=mn, max_salary=mx,
        currency="USD" if mn else None, salary_period=per, employment_type=normalize_type(typ),
        posted_at=posted, partial=True, logo_url=clean_logo(c.get("logo")),
    )


def search_page(page, url: str, pages: int = 2) -> list[Job]:
    jobs: dict[str, Job] = {}
    for n in range(pages):
        if n:
            parts = urllib.parse.urlsplit(url)
            q = dict(urllib.parse.parse_qsl(parts.query))
            q["page"] = str(int(q.get("page", "1")) + n)
            target = urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q)))
        else:
            target = url
        goto(page, target)
        page.wait_for_timeout(1500)
        scroll_to_bottom(page, 4)
        cards = page.evaluate(_CARDS_JS)
        for c in cards:
            j = _job(c)
            if j and j.id not in jobs:
                jobs[j.id] = j
        log.info("Dice page %d: %d cards", n + 1, len(cards))
        if len(cards) < 10:
            break
    return list(jobs.values())


def fetch_details(page, job: Job, desc_limit: int = 7000) -> None:
    goto(page, job.url)
    text = page.evaluate(
        "() => { const e = document.querySelector('[data-testid=\"jobDescriptionHtml\"], #jobDescription, "
        "[class*=\"job-description\"]'); return e ? e.innerText : ''; }")
    body = page.evaluate("() => document.body.innerText.slice(0, 5000)")
    if re.search(r"no longer available|this job (has been|is) (closed|filled|expired)", body, re.I):
        job.closed = True
    if text:
        job.description = text.strip()[:desc_limit]
        job.partial = False
    if job.min_salary is None:
        found = extract_pay(body) or extract_pay(job.description or "")
        if found:
            job.min_salary, job.max_salary, job.salary_period = found
            job.currency = "USD"


def check_posting(page, url: str) -> str:
    try:
        goto(page, url)
    except Exception:
        return "unknown"
    body = page.evaluate("() => document.body.innerText.slice(0, 5000)")
    if re.search(r"no longer available|page not found|this job (has been|is) (closed|filled|expired)", body, re.I):
        return "gone"
    return "open" if UUID.search(page.url) else "gone"


__all__ = ["phrase_url", "search_page", "fetch_details", "check_posting", "dt"]
