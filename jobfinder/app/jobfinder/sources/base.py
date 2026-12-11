from __future__ import annotations

import re

import dataclasses
import datetime as dt
import logging
import time

import httpx

from ..rules import dedupe_key, slug

log = logging.getLogger("jobfinder")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")


class SiteBlocked(Exception):
    """The site showed a human check, sign-in wall or repeated rate limits; skip it for this run."""


@dataclasses.dataclass
class Job:
    id: str
    title: str
    company: str
    url: str
    source: str
    location: list[str] = dataclasses.field(default_factory=list)
    remote: bool = False
    min_salary: float | None = None
    max_salary: float | None = None
    currency: str | None = None
    salary_period: str = "annual"
    seniority: list[str] = dataclasses.field(default_factory=list)
    employment_type: str = "Full Time"
    posted_at: dt.datetime | None = None
    categories: list[str] = dataclasses.field(default_factory=list)
    description: str = ""
    partial: bool = True
    alert_name: str | None = None
    search_name: str | None = None
    watched_company: str | None = None
    paused: bool = False
    closed: bool = False
    # how it was found: "phrase" | "watch" | "saved" | "alert"
    origin: str = "phrase"
    site_ref: str | None = None   # numeric LinkedIn id, Indeed jk or Dice uuid
    logo_url: str | None = None   # company logo, linked from the site (never downloaded)
    fit: int | None = None        # 0-100, from fit.py
    fit_why: list[str] = dataclasses.field(default_factory=list)

    @property
    def company_slug(self) -> str:
        return slug(self.company)

    @property
    def dedupe(self) -> str:
        return dedupe_key(self.company, self.title)


class Throttle:
    """Keeps requests to one host at least `spacing` seconds apart and backs off on HTTP 429."""

    def __init__(self, spacing: float = 1.0):
        self.spacing = spacing
        self._last = 0.0

    def wait(self):
        gap = time.monotonic() - self._last
        if gap < self.spacing:
            time.sleep(self.spacing - gap)
        self._last = time.monotonic()


def http_client() -> httpx.Client:
    return httpx.Client(headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
                        timeout=30, follow_redirects=True)


def get_with_backoff(client: httpx.Client, url: str, throttle: Throttle, tries: int = 4,
                     **kw) -> httpx.Response:
    delay = 5.0
    for attempt in range(tries):
        throttle.wait()
        r = client.get(url, **kw)
        if r.status_code != 429:
            return r
        log.info("429 from %s, waiting %.0fs", url.split("?")[0], delay)
        time.sleep(delay)
        delay *= 2
    raise SiteBlocked(f"rate-limited by {httpx.URL(url).host}")


def clean_logo(url) -> str | None:
    """Keeps only plain https image links (no data: or tracking pixels)."""
    url = (url or "").strip()
    if not url.startswith("https://") or len(url) > 1500 or " " in url:
        return None
    if re.search(r"ghost|placeholder|spacer|1x1|blank\.gif", url, re.I):
        return None
    return url
