"""Playwright browsers. Each site gets its own persistent profile, so a sign-in made once through the
API (see logins.py) is reused by every scan."""
from __future__ import annotations

import contextlib
import fcntl
import os
import pathlib
import re

from .sources.base import UA, SiteBlocked, log

DATA = pathlib.Path(os.environ.get("DATA_DIR", "/data"))


def profiles() -> pathlib.Path:
    """The current account's browser profiles (one per site)."""
    from .users import data_dir

    return data_dir() / "browser"

SITES = {
    "linkedin": {
        "home": "https://www.linkedin.com",
        "login": "https://www.linkedin.com/login",
        "check": "https://www.linkedin.com/feed/",
        "login_url": re.compile(r"/(login|authwall|uas/login|checkpoint/lg)", re.I),
        "cookie": "li_at",
    },
    "indeed": {
        "home": "https://www.indeed.com",
        "login": "https://secure.indeed.com/auth",
        "check": "https://profile.indeed.com/",
        "login_url": re.compile(r"secure\.indeed\.com/(auth|account/login)", re.I),
        "cookie": None,
    },
    "himalayas": {
        "home": "https://himalayas.app",
        "login": "https://himalayas.app/login",
        "check": "https://himalayas.app/settings",          # redirects to /login when signed out
        "login_url": re.compile(r"himalayas\.app/(login|signup)", re.I),
        "cookie": None,
    },
    "dice": {
        "home": "https://www.dice.com",
        "login": "https://www.dice.com/dashboard/login",
        "check": "https://www.dice.com/dashboard/profiles",
        "login_url": re.compile(r"/(dashboard/login|login)", re.I),
        "cookie": None,
    },
}

# Only wording that asks you to do something counts. Sign-in pages often carry fine print like "This site is
# protected by reCAPTCHA", which is not a check, so the bare word "captcha" doesn't count.
CHALLENGE = re.compile(
    r"verify you are (a )?human|are you a robot|i'?m not a robot|press (and|&) hold|complete the (security )?(check|captcha)|"
    r"solve (the|this) (captcha|puzzle)|prove you'?re (a )?human|just a moment\.\.\.|"
    r"security check|unusual activity|checkpoint/challenge|additional verification required",
    re.I,
)


def challenge_on(page) -> str | None:
    """Returns a short description if the page is a human check or sign-in wall."""
    url = page.url
    if "/checkpoint/" in url or "captcha" in url.lower():
        return f"verification page ({url.split('?')[0]})"
    try:
        title = page.title() or ""
        body = page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 3000)")
    except Exception:  # page navigated while reading
        return None
    body = re.sub(r"(this site is )?protected by (re)?captcha[^.]*\.?", " ", body, flags=re.I)
    if CHALLENGE.search(title) or CHALLENGE.search(body):
        return "a human check"
    return None


KEEP_SESSION_DAYS = 30


def keep_session_cookies(context, days: int = KEEP_SESSION_DAYS) -> int:
    """Gives "session" cookies (no expiry date) an expiry before the browser closes.

    A normal browser keeps those while it stays open; Job Finder's browser closes after every scan and sign-in, and
    Chromium deletes session cookies when it closes. Sites like Indeed and Dice keep part of your sign-in in them,
    so without this every scan found you signed out. Returns how many were kept."""
    import time

    try:
        cookies = context.cookies()
    except Exception:
        return 0
    keep = [{**{k: c[k] for k in ("name", "value", "domain", "path", "httpOnly", "secure", "sameSite") if k in c},
             "expires": int(time.time()) + days * 86400}
            for c in cookies if c.get("expires", -1) in (-1, None) or c.get("expires", 0) < 0]
    if keep:
        try:
            context.add_cookies(keep)
        except Exception as e:
            log.info("couldn't keep session cookies: %s", e)
            return 0
    return len(keep)


class LoginInProgress(Exception):
    pass


@contextlib.contextmanager
def profile_lock(site: str, wait: bool = False):
    """The login browser and the scanner must not open the same profile at once."""
    folder = profiles()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{site}.lock"
    with open(path, "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LoginInProgress(site)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


class Browsers:
    """Opens at most one persistent context per site and an anonymous one for public pages."""

    def __init__(self, headless: bool = True):
        self.headless = headless
        self._pw = None
        self._browser = None
        self._anon = None
        self._contexts: dict[str, object] = {}
        self._locks: dict[str, object] = {}
        self._stack = contextlib.ExitStack()

    def __enter__(self):
        from playwright.sync_api import sync_playwright

        self._pw = self._stack.enter_context(sync_playwright())
        return self

    def __exit__(self, *exc):
        for site in list(self._contexts):
            self.release(site)
        if self._browser:
            with contextlib.suppress(Exception):
                self._browser.close()
        self._stack.close()

    def anonymous(self):
        if self._anon is None:
            self._browser = self._pw.chromium.launch(headless=self.headless)
            self._anon = self._browser.new_context(user_agent=UA, locale="en-US", viewport={"width": 1366, "height": 900})
        return self._anon

    def signed_in(self, site: str, wait_for_lock: bool = False):
        """Persistent context with the saved sign-in for `site`."""
        if site not in self._contexts:
            lock = profile_lock(site, wait=wait_for_lock)
            lock.__enter__()
            try:
                self._contexts[site] = self._pw.chromium.launch_persistent_context(
                    str(profiles() / site), headless=self.headless, user_agent=UA, locale="en-US",
                    viewport={"width": 1366, "height": 900},
                )
            except Exception:
                lock.__exit__(None, None, None)
                raise
            self._locks[site] = lock
        return self._contexts[site]

    def release(self, site: str) -> None:
        """Done with a site's saved sign-in: keep its cookies, close it, and let the sign-in page use it again."""
        ctx = self._contexts.pop(site, None)
        if ctx is not None:
            keep_session_cookies(ctx)      # or the sign-in is gone next time
            with contextlib.suppress(Exception):
                ctx.close()
        lock = self._locks.pop(site, None)
        if lock is not None:
            with contextlib.suppress(Exception):
                lock.__exit__(None, None, None)

    def page(self, site: str | None, use_login: bool):
        ctx = self.signed_in(site) if (use_login and site) else self.anonymous()
        return ctx.new_page()


LAST_SEEN: dict[tuple[str, str], dict] = {}     # (account folder, site) -> what the last check saw


def _site_domain(site: str) -> str:
    import urllib.parse

    return (urllib.parse.urlsplit(SITES[site]["home"]).hostname or "").removeprefix("www.")


def snapshot(context, site: str, page=None) -> dict:
    """What a sign-in rests on, without any secret: cookie names with their expiry, and the names of the site's
    local and session storage entries. Used to see what changes between a sign-in and the next check."""
    import datetime as dt

    dom = _site_domain(site)
    cookies = []
    try:
        for c in context.cookies():
            if c.get("domain", "").lstrip(".").endswith(dom):
                exp = c.get("expires", -1)
                cookies.append({"name": c["name"], "domain": c.get("domain", ""),
                                "expires": "session" if exp in (-1, None) or exp < 0
                                else dt.datetime.fromtimestamp(exp, dt.timezone.utc).strftime("%Y-%m-%d")})
    except Exception:
        pass
    storage = {}
    if page is not None:
        try:
            storage = page.evaluate("() => ({local: Object.keys(localStorage), session: Object.keys(sessionStorage)})")
        except Exception:
            storage = {}
    return {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "url": page.url if page else "",
            "cookies": sorted(cookies, key=lambda c: c["name"]), "local": sorted(storage.get("local", []))[:60],
            "session": sorted(storage.get("session", []))[:60]}


def is_signed_in(context, site: str) -> tuple[bool, str]:
    """Opens the site's account page in the given context and reports whether it stayed signed in."""
    ok, why, page = False, "", None
    try:
        ok, why = _is_signed_in(context, site)
    finally:
        LAST_SEEN[(str(profiles()), site)] = {**LAST_SEEN.pop(("_pending", site), {}), "ok": ok, "why": why}
    return ok, why


def last_seen(site: str) -> dict:
    return LAST_SEEN.get((str(profiles()), site), {})


SIGN_IN_GRACE_MS = 10000


def _is_signed_in(context, site: str) -> tuple[bool, str]:
    info = SITES[site]
    if info["cookie"]:
        names = {c["name"] for c in context.cookies()}
        if info["cookie"] not in names:
            LAST_SEEN[("_pending", site)] = snapshot(context, site)
            return False, "no session cookie"
    page = context.new_page()
    try:
        page.goto(info["check"], wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(2500)
        # Sites like Dice keep the sign-in in the page's storage and restore it with their own script a moment
        # after loading, starting from the login page. Give that time before deciding you're signed out.
        waited = 0
        while info["login_url"].search(page.url) and waited < SIGN_IN_GRACE_MS:
            page.wait_for_timeout(1000)
            waited += 1000
        if not info["login_url"].search(page.url) and waited:
            page.wait_for_timeout(1000)     # let it settle on the page it went back to
        LAST_SEEN[("_pending", site)] = snapshot(context, site, page)
        problem = challenge_on(page)
        if problem:
            return False, f"the site showed {problem}"
        if info["login_url"].search(page.url):
            return False, "the site asked to sign in again"
        return True, ""
    finally:
        page.close()


def goto(page, url: str, timeout: int = 45000):
    page.goto(url, wait_until="domcontentloaded", timeout=timeout)
    page.wait_for_timeout(1800)
    problem = challenge_on(page)
    if problem:
        raise SiteBlocked(f"{url.split('/')[2]} showed {problem}")


def scroll_to_bottom(page, rounds: int = 6):
    for _ in range(rounds):
        page.mouse.wheel(0, 2500)
        page.wait_for_timeout(700)
    log.debug("scrolled %s", page.url)
