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
    """A pay line from a job card or alert ('$120,000 - $150,000 a year', '$85/hr', '$140K/yr - $160K/yr')
    -> (min, max, period). Falls back to (None, None, 'annual')."""
    found = extract_pay(text or "", card=True)
    return found if found else (None, None, "annual")


_N = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_SUF = r"[kK](?![a-zA-Z])|[mM]illion|[mM](?![a-zA-Z])"
_RANGE = re.compile(
    rf"(?P<d1>\$|USD\s?)?\s*(?P<a>{_N})\s*(?P<ak>{_SUF})?\s*(?:/\s*(?:yr|year|hr|hour)\s*)?"
    rf"(?:-|–|—|\bto\b)\s*(?P<d2>\$|USD\s?)?\s*(?P<b>{_N})\s*(?P<bk>{_SUF})?")
_SINGLE = re.compile(rf"(?P<d1>\$|USD\s?)\s*(?P<a>{_N})\s*(?P<ak>{_SUF})?")
_PAY_WORDS = re.compile(r"salary|pay\b|pay range|compensation|base|wage|rate|ote|on-target|earning|annual|hourly|"
                        r"per hour|/hr|/hour|per year|/yr|a year|an hour|range|\bdoe\b|w2|1099|c2c", re.I)
_NOT_PAY = re.compile(r"bonus|allowance|stipend|reimburs|sign[- ]?on|401|match|per month|/mo\b|monthly|month\b|"
                      r"funding|raised|revenue|valuation|billion|million|budget|\bmrr\b|\barr\b|per week|weekly|"
                      r"tuition|relocation|referral|gift|per day|daily", re.I)
_HOURLY = re.compile(r"/\s*h(ou)?r|per\s+hour|an\s+hour|hourly|/hour|\bhr\b|p/h|ph\b", re.I)
_ANNUAL = re.compile(r"/\s*y(ea)?r|per\s+(year|annum)|a\s+year|annual|annually|yearly|\bp\.?a\.?\b|salary", re.I)


def _amount(num: str, suffix: str | None) -> float | None:
    try:
        v = float(num.replace(",", ""))
    except ValueError:
        return None
    suf = (suffix or "").lower()
    if suf.startswith("m"):
        return None            # millions are funding or revenue, not pay
    if suf == "k" and v < 2000:
        v *= 1000
    return v


def extract_pay(text: str, card: bool = False):
    """Finds the pay in free text (a posting's description, a card, an email) -> (min, max, period) or None.

    Looks for dollar amounts and ranges, scores each by nearby words ('salary', 'pay range', 'per hour'...)
    and skips bonuses, allowances, funding and similar. Several location-based ranges (pay tables) are
    combined into one span. card=True is for short pay lines, where any dollar figure counts."""
    if not text:
        return None
    text = text.replace("\u00a0", " ").replace("\u2009", " ")
    cands = []
    taken: list[tuple[int, int]] = []
    for kind, rx in (("range", _RANGE), ("single", _SINGLE)):
        for m in rx.finditer(text):
            if any(s <= m.start() < e for s, e in taken):
                continue
            g = m.groupdict()
            a = _amount(g["a"], g.get("ak"))
            b = _amount(g["b"], g.get("bk")) if kind == "range" else a
            if a is None or b is None:
                continue
            has_dollar = bool(g.get("d1") or g.get("d2"))
            before = text[max(0, m.start() - 90): m.start()]
            after = text[m.end(): m.end() + 40]
            near = before[-60:] + " " + after
            if not has_dollar:
                # bare numbers count only next to a pay word, with a unit or in thousands ('175,000-195,000 Salary')
                worded = _PAY_WORDS.search(before[-40:]) or _PAY_WORDS.search(after[:20])
                sized = (_HOURLY.search(after[:25]) or _ANNUAL.search(after[:25])
                         or "k" in ((g.get("ak") or "") + (g.get("bk") or "")).lower() or "," in g["a"])
                if not (worded and sized):
                    continue
            lead = re.split(r"[.;!?\n]\s", before[-30:])[-1]     # same sentence only
            tail = re.split(r"[.;!?\n]\s", after[:25])[0]
            if re.match(r"\s*(?:/\s*\w+\s*)?(?:USD\s*)?(?:plus|\+|and|with|,|\(|DOE)", tail, re.I):
                tail = ""            # '$150k-$165k plus bonus' is still the salary
            if _NOT_PAY.search(lead + " " + tail):
                continue
            lo, hi = min(a, b), max(a, b)
            if kind == "range" and "k" in ((g.get("ak") or "") + (g.get("bk") or "")).lower() and lo < 2000 <= hi:
                lo *= 1000         # '$140-180k'
            hourly = bool(_HOURLY.search(after[:25])) or (not _ANNUAL.search(after[:25]) and hi < 300)
            if not hourly and hi < 1000:
                if _ANNUAL.search(after[:25]) and lo >= 20:
                    lo, hi = lo * 1000, hi * 1000     # '$140-$180/yr' means thousands
                else:
                    continue
            if hourly and not (7 <= lo <= hi <= 500):
                continue
            if not hourly and not (15000 <= lo <= hi <= 1500000):
                continue
            if hi > lo * 4:
                continue           # two unrelated numbers
            score = (3 if kind == "range" else 1) + (2 if _PAY_WORDS.search(near) else 0) + (1 if has_dollar else 0)
            if card:
                score += 2
            cands.append((score, m.start(), lo, hi, "hourly" if hourly else "annual"))
            taken.append((m.start(), m.end()))
    if not cands:
        return None
    best = max(c[0] for c in cands)
    if best < 3 and not card:
        return None                # a stray single dollar figure without any pay words
    top = [c for c in cands if c[0] == best]
    period = top[0][4]
    same = [c for c in top if c[4] == period]
    if len(same) >= 3:             # a table of ranges by location or level: keep the whole span
        return round(min(c[2] for c in same)), round(max(c[3] for c in same)), period
    first = min(same, key=lambda c: c[1])
    return round(first[2]), round(first[3]), period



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


def business_days_due(received: dt.datetime, days: int = 2, tz: str | None = None) -> dt.datetime:
    """Two business days after receipt, at 5pm in the given zone (default: the server's, from TIMEZONE)."""
    from . import clock

    zone = clock.parse(tz) if tz else clock.zone()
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
