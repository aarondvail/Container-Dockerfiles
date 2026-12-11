"""LinkedIn: public guest endpoints for phrase searches and job details, and your signed-in session
for saved searches (and deeper pagination)."""
from __future__ import annotations

import datetime as dt
import re
import urllib.parse

from bs4 import BeautifulSoup

from ..browser import goto, scroll_to_bottom
from ..rules import extract_pay, normalize_type, parse_pay
from .base import Job, SiteBlocked, Throttle, get_with_backoff, log, clean_logo

GUEST_SEARCH = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
GUEST_POSTING = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{id}"
ID_RE = re.compile(r"/jobs/view/(?:[^/?]*-)?(\d{6,})")


def view_url(job_id: str) -> str:
    return f"https://www.linkedin.com/jobs/view/{job_id}"


def _cards_from_html(text: str) -> list[dict]:
    soup = BeautifulSoup(text, "html.parser")
    out = []
    for li in soup.select("li"):
        a = li.select_one('a[href*="/jobs/view/"]')
        if not a:
            continue
        m = ID_RE.search(a.get("href", ""))
        if not m:
            continue

        def txt(sel):
            el = li.select_one(sel)
            return el.get_text(" ", strip=True) if el else ""

        t = li.select_one("time")
        img = li.select_one("img")
        out.append({
            "logo": (img.get("data-delayed-url") or img.get("src") or "") if img else "",
            "id": m.group(1),
            "title": txt(".base-search-card__title") or a.get_text(" ", strip=True),
            "company": txt(".base-search-card__subtitle"),
            "location": txt(".job-search-card__location"),
            "date": t.get("datetime") if t else "",
            "pay": txt(".job-search-card__salary-info"),
        })
    return out


def _job_from_card(c: dict, remote_query: bool) -> Job:
    posted = None
    if c.get("date"):
        try:
            posted = dt.datetime.fromisoformat(c["date"]).replace(tzinfo=dt.timezone.utc)
        except ValueError:
            posted = None
    mn, mx, per = parse_pay(c.get("pay"))
    loc = c.get("location") or ""
    return Job(
        id=f"linkedin--{c['id']}", site_ref=c["id"], title=c["title"], company=c["company"],
        url=view_url(c["id"]), source="LinkedIn", location=[loc] if loc else [],
        remote=remote_query or "remote" in loc.lower() or loc.strip() == "United States",
        min_salary=mn, max_salary=mx, currency="USD" if mn else None, salary_period=per, posted_at=posted,
        logo_url=clean_logo(c.get("logo")),
    )


def guest_search(client, params: dict, throttle: Throttle, pages: int = 1) -> list[Job]:
    jobs = []
    remote = params.get("f_WT") == "2"
    for page in range(pages):
        p = dict(params, start=str(page * 25))
        p.pop("currentJobId", None)
        r = get_with_backoff(client, f"{GUEST_SEARCH}?{urllib.parse.urlencode(p)}", throttle)
        if r.status_code != 200:
            raise SiteBlocked(f"LinkedIn search answered {r.status_code}")
        cards = _cards_from_html(r.text)
        jobs += [_job_from_card(c, remote) for c in cards]
        if len(cards) < 10:
            break
    return jobs


def phrase_params(phrase: str, criteria: dict) -> dict:
    days = int(criteria.get("maxAgeDays") or 7)
    p = {"keywords": phrase, "location": "United States", "f_TPR": f"r{days * 86400}"}
    if criteria.get("remoteOnly", True):
        p["f_WT"] = "2"
    return p


def params_from_url(url: str) -> dict:
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    q.pop("currentJobId", None)
    q.pop("savedSearchId", None)
    q.pop("origin", None)
    return q


def fetch_posting(client, job_id: str, throttle: Throttle, desc_limit: int = 7000) -> dict:
    """Details from the public posting page: description, criteria, pay and open/paused/closed state."""
    r = get_with_backoff(client, GUEST_POSTING.format(id=job_id), throttle)
    if r.status_code == 404:
        return {"state": "gone"}
    if r.status_code != 200:
        return {"state": "unknown"}
    soup = BeautifulSoup(r.text, "html.parser")
    text = soup.get_text(" ", strip=True)
    state = "open"
    if re.search(r"No longer accepting applications", text, re.I):
        state = "gone"
    elif re.search(r"Not currently accepting applications", text, re.I):
        state = "paused"
    crit = {}
    for item in soup.select(".description__job-criteria-item"):
        h = item.select_one("h3")
        v = item.select_one("span")
        if h and v:
            crit[h.get_text(strip=True)] = v.get_text(strip=True)
    desc_el = soup.select_one(".show-more-less-html__markup")
    desc = desc_el.get_text("\n", strip=True) if desc_el else ""
    pay_el = soup.select_one(".compensation__salary, .salary")
    logo_el = soup.select_one(".top-card-layout__entity-image, img.artdeco-entity-image")
    return {
        "logo": (logo_el.get("data-delayed-url") or logo_el.get("src") or "") if logo_el else "",
        "state": state,
        "description": desc[:desc_limit],
        "seniority": crit.get("Seniority level", ""),
        "employment_type": crit.get("Employment type", ""),
        "pay": pay_el.get_text(" ", strip=True) if pay_el else "",
        "page_text": soup.get_text(" ", strip=True)[:20000],
    }


def apply_posting(job: Job, info: dict) -> None:
    if info.get("state") == "paused":
        job.paused = True
    if info.get("state") == "gone":
        job.closed = True
    if not job.logo_url and info.get("logo"):
        job.logo_url = clean_logo(info["logo"])
    if info.get("description"):
        job.description = info["description"]
        job.partial = False
    if info.get("seniority"):
        job.seniority = [info["seniority"]]
    if info.get("employment_type"):
        job.employment_type = normalize_type(info["employment_type"])
    if job.min_salary is None:
        found = extract_pay(info["pay"], card=True) if info.get("pay") else None
        found = found or extract_pay(info.get("page_text") or "")    # 'Base pay range' or pay in the text
        if found:
            job.min_salary, job.max_salary, job.salary_period = found
            job.currency = "USD"


# ---- signed-in -------------------------------------------------------------------------------

_CARD_JS = r"""
() => {
  const seen = new Set(); const out = [];
  const links = document.querySelectorAll('a[href*="/jobs/view/"], [data-job-id], [data-occludable-job-id]');
  for (const el of links) {
    let id = el.getAttribute('data-job-id') || el.getAttribute('data-occludable-job-id');
    if (!id) { const m = (el.getAttribute('href') || '').match(/\/jobs\/view\/(?:[^\/?]*-)?(\d{6,})/); id = m && m[1]; }
    if (!id || seen.has(id)) continue; seen.add(id);
    const card = el.closest('li') || el.closest('[data-job-id]') || el.parentElement;
    const lines = (card ? card.innerText : el.innerText).split('\n').map(s => s.trim()).filter(Boolean);
    const a = card && card.querySelector('a[href*="/jobs/view/"]');
    const title = (a && (a.getAttribute('aria-label') || a.innerText) || lines[0] || '').split('\n')[0].trim();
    const rest = lines.filter(l => l !== title && !/^(with verification|promoted|easy apply|viewed|actively reviewing)/i.test(l));
    const img = card && card.querySelector('img[src^="https"]');
    out.push({id, title, company: rest[0] || '', location: rest[1] || '',
              pay: (lines.find(l => l.includes('$')) || ''), logo: img ? img.src : ''});
  }
  return out;
}
"""


def signed_in_search(page, url: str, pages: int = 3) -> list[Job]:
    """Runs a LinkedIn search URL (for example one of your saved searches) with your session."""
    jobs: dict[str, Job] = {}
    base = re.sub(r"([?&])start=\d+&?", r"\1", url)
    for n in range(pages):
        sep = "&" if "?" in base else "?"
        goto(page, f"{base}{sep}start={n * 25}" if n else url)
        scroll_list = page.locator(".jobs-search-results-list, .scaffold-layout__list > div").first
        try:
            for _ in range(8):
                scroll_list.evaluate("el => el.scrollBy(0, 1500)")
                page.wait_for_timeout(500)
        except Exception:
            scroll_to_bottom(page)
        cards = page.evaluate(_CARD_JS)
        new = 0
        for c in cards:
            if c["id"] not in jobs:
                jobs[c["id"]] = _job_from_card(c, remote_query="f_WT=2" in url)
                new += 1
        log.info("LinkedIn signed-in page %d: %d cards", n + 1, new)
        if new < 5:
            break
    return list(jobs.values())
