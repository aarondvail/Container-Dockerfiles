"""Parsers for job-alert emails from LinkedIn, Indeed and Dice (plain-text bodies)."""
from __future__ import annotations

import datetime as dt
import re

from .rules import age_to_datetime, parse_pay, slug
from .sources.base import Job
from .sources.dice import UUID

LI_VIEW = re.compile(r"View job:\s*https?://\S*/jobs/view/(\d{6,})", re.I)
LI_ANY = re.compile(r"linkedin\.com/(?:comm/)?jobs/view/(\d{6,})", re.I)
JK = re.compile(r"[?&]jk=([0-9a-f]{12,20})", re.I)
AGE = re.compile(r"^(just posted|today|active today|\d+\+?\s*(minute|hour|day|week|month)s?\s+ago|posted \d+\+? days? ago)$", re.I)
TAGS = re.compile(r"^(easily apply|responsive employer|urgently hiring|hiring multiple candidates|new|employer active)", re.I)
SKIP = re.compile(r"see all jobs|manage (your )?job alerts|unsubscribe|application was sent|premium|try for free|"
                  r"help center|this email was intended", re.I)
HEADER = re.compile(r"your job alert|new jobs? (match|for)|jobs? match(es)? your|you may be a fit|"
                    r"new jobs from your other alerts|^\d+\+? new jobs?|company alum|^linkedin$", re.I)


def alert_name(subject: str, body: str = "") -> str:
    s = subject or ""
    for pat in (r"job alert for (.+?)$", r"\d+\+? more (.+?) jobs?(?: in (.+))?$", r"new jobs? for (.+?)$",
                r"^[\"“](.+?)[\"”]", r"jobs? matching (.+?)$"):
        m = re.search(pat, s, re.I)
        if m:
            name = m.group(1).strip()
            if m.lastindex and m.lastindex >= 2 and m.group(2):
                name = f"{name} in {m.group(2).strip()}"
            return name.strip(" .")
    m = re.search(r"Your job alert for (.+)", body, re.I)
    return (m.group(1).strip() if m else s)[:120]


def parse_linkedin(body: str, name: str) -> list[Job]:
    jobs: list[Job] = []
    blocks = re.split(r"\n\s*-{5,}\s*\n", body)
    for block in blocks:
        m = LI_VIEW.search(block) or LI_ANY.search(block)
        if not m or SKIP.search(block.split("View job")[0][:80]):
            continue
        lines = [l.strip() for l in block.split("\n") if l.strip()]
        head = []
        for l in lines:
            if re.match(r"view job", l, re.I) or "linkedin.com/" in l:
                break
            if not SKIP.search(l) and not HEADER.search(l):
                head.append(l)
        if len(head) < 2:
            continue
        title, company = head[0], head[1]
        location = head[2] if len(head) >= 3 else ""
        jid = m.group(1)
        jobs.append(Job(
            id=f"linkedin--{jid}", site_ref=jid, title=title, company=company,
            url=f"https://www.linkedin.com/jobs/view/{jid}", source="LinkedIn",
            location=[location] if location else [], alert_name=name, origin="alert",
            remote="remote" in location.lower() or location == "United States",
        ))
    seen, out = set(), []
    for j in jobs:
        if j.id not in seen:
            seen.add(j.id)
            out.append(j)
    return out


def parse_indeed(body: str, name: str, sent: dt.datetime) -> list[Job]:
    lines = [l.strip() for l in body.split("\n") if l.strip()]
    jobs: list[Job] = []
    start = 0
    for i, line in enumerate(lines):
        if "indeed.com" not in line or not ("jk=" in line or "/rc/clk" in line or "/pagead/" in line):
            continue
        block = [l for l in lines[start:i] if not l.startswith("http")]
        start = i + 1
        j = next((k for k in range(1, len(block)) if " - " in block[k] and "$" not in block[k]), None)
        if j is None:
            continue
        title = block[j - 1]
        company, _, location = block[j].rpartition(" - ")
        rest = block[j + 1:]
        pay = next((l for l in rest if "$" in l), None)
        age = next((l for l in rest if AGE.match(l)), None)
        snippet = next((l for l in rest if l not in (pay, age) and not TAGS.match(l)), "")
        jk = JK.search(line)
        jk = jk.group(1) if jk else None
        mn, mx, per = parse_pay(pay)
        url = f"https://www.indeed.com/viewjob?jk={jk}" if jk else \
            "https://www.indeed.com/jobs?q=" + re.sub(r"\s+", "+", f"{title} {company}")
        jobs.append(Job(
            id=f"indeed--{slug(company)}--{slug(title)}", site_ref=jk, title=title, company=company.strip(),
            url=url, source="Indeed", location=[location.strip()], min_salary=mn, max_salary=mx,
            currency="USD" if mn else None, salary_period=per, description=snippet[:1000],
            posted_at=age_to_datetime(age, sent), alert_name=name, origin="alert",
            remote="remote" in location.lower() or location.strip() == "United States",
        ))
    seen, out = set(), []
    for job in jobs:
        if job.id not in seen:
            seen.add(job.id)
            out.append(job)
    return out


def parse_dice(body: str, name: str, sent: dt.datetime) -> list[Job]:
    lines = [l.strip() for l in body.split("\n") if l.strip()]
    jobs: dict[str, Job] = {}
    start = 0
    for i, line in enumerate(lines):
        m = UUID.search(line)
        if not m:
            continue
        block = [l for l in lines[start:i]
                 if not l.startswith("http") and not SKIP.search(l) and not HEADER.search(l)]
        start = i + 1
        if not block:
            continue
        title = block[0]
        company = block[1] if len(block) >= 2 else ""
        location = block[2] if len(block) >= 3 else ""
        uid = m.group(1)
        pay = next((l for l in block if "$" in l), None)
        mn, mx, per = parse_pay(pay)
        jobs.setdefault(uid, Job(
            id=f"dice--{uid}", site_ref=uid, title=title, company=company,
            url=f"https://www.dice.com/job-detail/{uid}", source="Dice", location=[location] if location else [],
            min_salary=mn, max_salary=mx, currency="USD" if mn else None, salary_period=per,
            posted_at=sent, alert_name=name, origin="alert", remote="remote" in location.lower(),
        ))
    return list(jobs.values())
