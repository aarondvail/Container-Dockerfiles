"""Matching rules shared by every source: ids, de-duplication and which results to keep."""
from __future__ import annotations

import datetime as dt
import html
import re
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

FAMILY = re.compile(
    r"(devops|devsecops|dev\s*sec\s*ops|site reliability|\bsre\b|platform|cloud|infrastructure|release|build|"
    r"automation|kubernetes|openshift|ci\s*/\s*cd|ci-cd|cicd)"
    r".*\b(engineer|engineering|architect|manager|lead|director|coordinator|head)\b",
    re.I,
)
NON_TECH = re.compile(r"\b(qa|quality assurance|tester|test engineer|sales|account executive|recruiter|marketing)\b", re.I)


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:90]


def base_title(title: str) -> str:
    t = title or ""
    for sep in (" - ", " – ", " ("):
        if sep in t:
            t = t.split(sep, 1)[0]
    return t.strip()


def dedupe_key(company: str, title: str) -> str:
    return f"{(company or '').strip().lower()}|{base_title(title).lower()}"


def normalize_type(text: str | None) -> str:
    t = (text or "").lower()
    if "contract" in t or "temporary" in t or "freelance" in t:
        return "Contractor"
    if "part" in t:
        return "Part Time"
    if "intern" in t:
        return "Intern"
    return "Full Time"


def keep(job, criteria: dict, require_family: bool) -> tuple[bool, str]:
    title = job.title or ""
    lt = title.lower()
    for w in criteria.get("excludeWords", []):
        if w and w.lower() in lt:
            return False, f"title has '{w}'"
    lc = (job.company or "").lower()
    for c in criteria.get("excludeCompanies", []):
        if c and c.lower() in lc:
            return False, f"company '{c}' excluded"
    types = criteria.get("types") or ["Full Time", "Contractor", "Part Time"]
    if job.employment_type not in types:
        return False, f"type {job.employment_type}"
    if require_family:
        if not FAMILY.search(title):
            return False, "not a DevOps-family title"
        if NON_TECH.search(title):
            return False, "non-technical or QA title"
    return True, ""


class _Text(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "tr", "section"}

    def __init__(self):
        super().__init__()
        self.out: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        self.out.append(data)


def html_to_text(markup: str, limit: int = 7000) -> str:
    p = _Text()
    p.feed(markup or "")
    text = html.unescape("".join(p.out))
    text = re.sub(r"[ \t ]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    return text[:limit]


def parse_pay(text: str | None):
    """'$120,000 - $150,000 a year' / '$85/hr' / '$140K/yr - $160K/yr' -> (min, max, period)."""
    if not text or "$" not in text:
        return None, None, "annual"
    nums = []
    for m in re.finditer(r"\$\s*([\d,]+(?:\.\d+)?)\s*([kK])?", text):
        n = float(m.group(1).replace(",", ""))
        if m.group(2):
            n *= 1000
        nums.append(round(n))
    if not nums:
        return None, None, "annual"
    hourly = bool(re.search(r"hour|/hr|hourly", text, re.I)) or max(nums) < 500
    return min(nums), max(nums), "hourly" if hourly else "annual"


def age_to_datetime(age: str | None, ref: dt.datetime) -> dt.datetime:
    """'Just posted' / 'Today' / '3 days ago' / '5 hours ago' / '30+ days ago' -> ref minus that age."""
    if not age:
        return ref
    a = age.lower()
    m = re.search(r"(\d+)\+?\s*(minute|hour|day|week|month)", a)
    if not m:
        return ref
    n = int(m.group(1))
    unit = m.group(2)
    delta = {
        "minute": dt.timedelta(minutes=n), "hour": dt.timedelta(hours=n), "day": dt.timedelta(days=n),
        "week": dt.timedelta(weeks=n), "month": dt.timedelta(days=30 * n),
    }[unit]
    return ref - delta


def business_days_due(received: dt.datetime, days: int = 2, tz: str = "America/New_York") -> dt.datetime:
    """Two business days after receipt, at 5pm in the given zone."""
    zone = ZoneInfo(tz)
    local = received.astimezone(zone)
    d = local.date()
    added = 0
    while added < days:
        d += dt.timedelta(days=1)
        if d.weekday() < 5:
            added += 1
    return dt.datetime(d.year, d.month, d.day, 17, 0, tzinfo=zone)


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)
