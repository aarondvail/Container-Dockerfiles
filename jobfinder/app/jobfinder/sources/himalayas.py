"""Himalayas public JSON search API."""
from __future__ import annotations

import datetime as dt
import re
import urllib.parse

from ..rules import html_to_text, normalize_type, slug
from .base import Job, SiteBlocked, Throttle, clean_logo, get_with_backoff, http_client, log

API = "https://himalayas.app/jobs/api/search"


def _to_job(x: dict, desc_limit: int) -> Job | None:
    link = (x.get("applicationLink") or "").split("?")[0]
    if not link:
        return None
    restrictions = x.get("locationRestrictions") or []
    if restrictions and "United States" not in restrictions:
        return None
    company_slug = x.get("companySlug") or slug(x.get("companyName", ""))
    job_slug = slug(link.rstrip("/").split("/")[-1])
    posted = x.get("pubDate")
    return Job(
        id=f"{company_slug}--{job_slug}",
        title=x.get("title", "").strip(),
        company=x.get("companyName", "").strip(),
        url=link,
        source="Himalayas",
        location=restrictions or ["United States"],
        remote=True,
        min_salary=x.get("minSalary"),
        max_salary=x.get("maxSalary"),
        currency=x.get("currency") or (x.get("minSalary") and "USD") or None,
        salary_period="hourly" if (x.get("maxSalary") or 0) and x["maxSalary"] < 500 else "annual",
        seniority=list(x.get("seniority") or []),
        employment_type=normalize_type(x.get("employmentType")),
        posted_at=dt.datetime.fromtimestamp(posted, dt.timezone.utc) if posted else None,
        categories=list(x.get("categories") or [])[:10],
        description=html_to_text(x.get("description") or "", desc_limit),
        partial=False,
        logo_url=clean_logo(x.get("companyLogo")),
    )


def search(phrases: list[str], country: str, desc_limit: int = 7000) -> tuple[list[Job], int]:
    """Returns (jobs, results seen)."""
    jobs: list[Job] = []
    seen = 0
    throttle = Throttle(0.8)
    with http_client() as client:
        for phrase in phrases:
            url = f"{API}?q={urllib.parse.quote(phrase)}&country={country}&sort=recent"
            r = get_with_backoff(client, url, throttle)
            if r.status_code in (403, 503) or "json" not in r.headers.get("content-type", ""):
                raise SiteBlocked(f"Himalayas answered {r.status_code} without JSON (likely a human check)")
            data = r.json()
            for x in data.get("jobs", []):
                seen += 1
                j = _to_job(x, desc_limit)
                if j:
                    j.search_name = phrase
                    jobs.append(j)
            log.info("Himalayas '%s': %d results", phrase, len(data.get("jobs", [])))
    return jobs, seen


def check_posting(client, url: str, throttle: Throttle) -> str:
    """'open' | 'gone' | 'unknown'."""
    r = get_with_backoff(client, url, throttle)
    if r.status_code == 404:
        return "gone"
    if r.status_code != 200:
        return "unknown"
    final = str(r.url).split("?")[0].rstrip("/")
    if "/jobs/" not in final or final != url.split("?")[0].rstrip("/"):
        return "gone"
    text = r.text.lower()
    if "verify you are human" in text or "just a moment" in text:
        raise SiteBlocked("Himalayas job pages showed a human check")
    if "no longer accepting" in text or "this job has expired" in text or "job is closed" in text:
        return "gone"
    return "open"


# ---- the employer's own application link ----------------------------------------------------------------------
# The API's applicationLink is the Himalayas page. Himalayas only shows where to apply to someone signed in to
# Himalayas (signed out, "Apply now" goes to its sign-up page), so this reads it with your saved Himalayas sign-in.
_LINKS_JS = r"""
() => [...document.querySelectorAll('a[href]')].map(a => {
  let host = ''; try { host = new URL(a.href).hostname } catch (e) {}
  return {href: a.href, host, text: (a.innerText || a.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim(),
          dialog: !!a.closest('[role="dialog"], dialog, [class*="modal" i]')};
})
"""
_SOCIAL = re.compile(r"(^|\.)(twitter|x|facebook|instagram|youtube|tiktok|glassdoor|crunchbase)\.com$|"
                     r"linkedin\.com$|(^|\.)himalayas\.app$|google\.com$|apple\.com$", re.I)
SIGNUP = re.compile(r"himalayas\.app/(signup|login)", re.I)


CHECK = re.compile(r"just a moment|verify you are (a )?human|challenges\.cloudflare\.com|cf-challenge|attention required",
                   re.I)


def _modal_url(board_url: str) -> str:
    sep = "&" if "?" in board_url else "?"
    return board_url.split("#")[0] + f"{sep}showModal=true"


# Himalayas sometimes shows a sales pop-up ("Are you ready to apply?") for its paid AI tools; its buttons aren't
# the employer's link.
_UPSELL_HOST = re.compile(r"stripe\.com|paddle\.com|lemonsqueezy|checkout|billing|chromewebstore|apps\.apple\.com|"
                          r"play\.google\.com|calendly\.com|intercom", re.I)
_UPSELL_TEXT = re.compile(r"upgrade|premium|\bpro\b|subscribe|free trial|try (it|now|free)|\bplan(s)?\b|"
                          r"\bai\b|copilot|auto.?apply|get started|pricing|unlock", re.I)
_EMPLOYER_TEXT = re.compile(r"company('s)? (site|website|career)|employer|apply (on|at|via)|external", re.I)


def _pick(links: list[dict]) -> str | None:
    links = [l for l in links if l["host"] and not _SOCIAL.search(l["host"]) and l["href"].startswith("http")
             and not _UPSELL_HOST.search(l["href"])
             and (not _UPSELL_TEXT.search(l["text"]) or _EMPLOYER_TEXT.search(l["text"]))]
    pick = (next((l for l in links if _EMPLOYER_TEXT.search(l["text"])), None)
            or next((l for l in links if l["dialog"] and re.search(r"apply", l["text"], re.I)), None)
            or next((l for l in links if re.search(r"apply|company (site|website)|application", l["text"], re.I)), None)
            or next((l for l in links if l["dialog"]), None))
    return pick["href"] if pick else None


def employer_link_http(board_url: str, cookies: list[dict]) -> tuple[str | None, str]:
    """The same lookup as a plain web request with your saved Himalayas sign-in's cookies (no browser).
    why is 'signed_out', 'blocked' (Himalayas answered with its human check: Job Finder stops there), 'none' or ''."""
    from bs4 import BeautifulSoup

    jar = {c["name"]: c["value"] for c in cookies or [] if "himalayas" in (c.get("domain") or "")}
    try:
        with http_client() as client:
            r = client.get(_modal_url(board_url), cookies=jar, follow_redirects=True)
    except Exception as e:
        log.info("Himalayas link lookup failed: %s", e)
        return None, "none"
    if SIGNUP.search(str(r.url)):
        return None, "signed_out"
    if r.status_code in (403, 429, 503) or CHECK.search(r.text[:20000]):
        return None, "blocked"
    soup = BeautifulSoup(r.text, "html.parser")
    links = []
    for a in soup.select("a[href]"):
        href = urllib.parse.urljoin(str(r.url), a["href"])
        host = urllib.parse.urlsplit(href).hostname or ""
        links.append({"href": href, "host": host, "text": a.get_text(" ", strip=True),
                      "dialog": bool(a.find_parent(attrs={"role": "dialog"}) or a.find_parent("dialog")
                                     or a.find_parent(class_=re.compile("modal", re.I)))})
    link = _pick(links)
    return (link, "") if link else (None, "none")


def employer_link(page, board_url: str) -> tuple[str | None, str]:
    """(link, why) from a Himalayas job page in a signed-in browser. why is 'signed_out', 'blocked', 'none' or ''."""
    page.goto(_modal_url(board_url), wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2500)
    if SIGNUP.search(page.url):
        return None, "signed_out"
    try:
        title = page.title() or ""
        body = page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 3000)")
    except Exception:
        title, body = "", ""
    if CHECK.search(title) or CHECK.search(body) or any("challenges.cloudflare.com" in (f.url or "") for f in page.frames):
        return None, "blocked"
    link = _pick(page.evaluate(_LINKS_JS))
    return (link, "") if link else (None, "none")


def is_board_link(url: str) -> bool:
    return "himalayas.app/" in (url or "")
