"""Indeed search result pages, read in a real browser (plain HTTP requests are refused).
With a saved sign-in, the same code runs your saved searches as you."""
from __future__ import annotations

import re
import urllib.parse

from ..browser import goto
from ..rules import extract_pay, normalize_type, parse_pay, slug
from .base import Job, clean_logo, log

FAKE_JK = re.compile(r"^0*123456789abcdef|^(?:0123456789abcdef|cdef0123456789ab|89abcdef01234567)$", re.I)

_CARDS_JS = r"""
() => Array.from(document.querySelectorAll('.job_seen_beacon')).map(c => {
  const a = c.querySelector('a[data-jk]');
  const t = c.querySelector('h2 span[title], h3 span[title]');
  const q = s => { const e = c.querySelector(s); return e ? e.innerText.trim() : ''; };
  const text = c.innerText.replace(/\s+/g, ' ');
  const meta = Array.from(c.querySelectorAll('[data-testid="attribute_snippet_testid"], .metadata, .salary-snippet-container'))
                    .map(e => e.innerText.trim());
  return {jk: a ? a.getAttribute('data-jk') : null, title: t ? t.getAttribute('title') : '',
          company: q('[data-testid="company-name"]'), location: q('[data-testid="text-location"]'),
          meta, snippet: q('[data-testid="jobsnippet_footer"], .job-snippet, [data-testid="belowJobSnippet"]'),
          logo: (c.querySelector('img[src^="https"][src*="logo"], img[src^="https"][alt*="logo" i]') || {}).src || '',
          text};
})
"""


def phrase_url(phrase: str, criteria: dict) -> str:
    days = int(criteria.get("maxAgeDays") or 7)
    loc = "Remote" if criteria.get("remoteOnly", True) else "United States"
    return f"https://www.indeed.com/jobs?q={urllib.parse.quote_plus(phrase)}&l={loc}&fromage={days}&sort=date"


def with_sort_date(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    q = dict(urllib.parse.parse_qsl(parts.query))
    q["sort"] = "date"
    q.pop("vjk", None)
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q)))


def _job(c: dict) -> Job | None:
    if not c.get("title"):
        return None
    jk = c.get("jk")
    if jk and FAKE_JK.search(jk):
        jk = None
    meta = " | ".join(c.get("meta") or [])
    pay_text = next((m for m in (c.get("meta") or []) if "$" in m), "")
    mn, mx, per = parse_pay(pay_text)
    loc = c.get("location") or ""
    url = (f"https://www.indeed.com/viewjob?jk={jk}" if jk else
           "https://www.indeed.com/jobs?q=" + urllib.parse.quote_plus(f"{c['title']} {c['company']}"))
    return Job(
        id=f"indeed--{slug(c['company'])}--{slug(c['title'])}", site_ref=jk, title=c["title"],
        company=c["company"], url=url, source="Indeed", location=[loc] if loc else [],
        remote="remote" in loc.lower(), min_salary=mn, max_salary=mx, currency="USD" if mn else None,
        salary_period=per, employment_type=normalize_type(meta or c.get("text")),
        description=(c.get("snippet") or "")[:1000], partial=True, logo_url=clean_logo(c.get("logo")),
    )


def search_page(page, url: str, pages: int = 2) -> list[Job]:
    jobs: dict[str, Job] = {}
    for n in range(pages):
        sep = "&" if "?" in url else "?"
        goto(page, url if n == 0 else f"{url}{sep}start={n * 10}")
        cards = page.evaluate(_CARDS_JS)
        for c in cards:
            j = _job(c)
            if j and j.id not in jobs:
                jobs[j.id] = j
        log.info("Indeed %s page %d: %d cards", url.split("?")[-1][:40], n + 1, len(cards))
        if len(cards) < 10:
            break
    return list(jobs.values())


def fetch_details(page, job: Job, desc_limit: int = 7000) -> None:
    if not job.site_ref:
        return
    goto(page, f"https://www.indeed.com/viewjob?jk={job.site_ref}")
    text = page.evaluate("() => { const e = document.querySelector('#jobDescriptionText'); return e ? e.innerText : ''; }")
    if text:
        job.description = text.strip()[:desc_limit]
        job.partial = False
    if not job.logo_url:
        job.logo_url = clean_logo(page.evaluate(
            "() => { const i = document.querySelector('[data-testid*=\"logo\" i] img, img[src*=\"squarelogo\"], "
            "img[src^=\"https\"][alt*=\"logo\" i]'); return i ? i.src : ''; }"))
    body = page.evaluate("() => document.body.innerText.slice(0, 4000)")
    if re.search(r"this job has expired|no longer available", body, re.I):
        job.closed = True
    if job.min_salary is None:
        pay_box = page.evaluate("() => { const e = document.querySelector('#salaryInfoAndJobType, "
                                "[data-testid=\"jobsearch-OtherJobDetailsContainer\"]'); return e ? e.innerText : ''; }")
        found = (extract_pay(pay_box, card=True) if pay_box else None) or extract_pay(body) or extract_pay(job.description or "")
        if found:
            job.min_salary, job.max_salary, job.salary_period = found
            job.currency = "USD"
