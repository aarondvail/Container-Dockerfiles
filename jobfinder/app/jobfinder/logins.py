"""Site sign-ins for LinkedIn, Indeed and Dice, driven over the API (no remote desktop).

Ways to sign in (all end up in the site's saved browser profile under /data/browser/<site>):

  1. Step by step:  POST /api/logins/<site>/start {"email", "password"}
                    -> {"state": "signed_in" | "code_required" | "check_required" | "failed" | "busy", ...}
                    POST /api/logins/<site>/code {"code": "123456"}   when the site emailed/texted a code
                    GET  /api/logins/<site>/screenshot                to see the page at any step
     The same steps exist on the web page /logins/<site> and as Telegram commands (/signin, /code).
  2. Cookie import: sign in with your own browser, export the site's cookies (Cookie-Editor JSON,
                    a cookies.txt file, or a "name=value; ..." header) and POST them to
                    /api/logins/<site>/cookies. Use this when a site shows a CAPTCHA.
  3. Automatic:     with mode "password", scans sign in again from <SITE>_EMAIL / <SITE>_PASSWORD when
                    a session ends. If the site wants a code or a check, the scan stops and Telegram asks you.

Passwords are only held in memory for the request that uses them. Nothing here tries to get past a
CAPTCHA or human check: those are reported as "check_required".
"""
from __future__ import annotations

import concurrent.futures
import contextvars
import json
import os
import queue
import re
import threading
import time

from . import clock, db, users
from .browser import SITES, profiles, Browsers, LoginInProgress, challenge_on, is_signed_in, keep_session_cookies, profile_lock
from .rules import now
from .sources.base import UA, log

CODE_INPUT = ('input[autocomplete="one-time-code"], input[name*="pin" i], input[id*="pin" i], '
              'input[name*="code" i], input[id*="code" i], input[name*="otp" i], input[inputmode="numeric"]')
EMAIL_INPUT = ('input#username, input[name="session_key"], input[type="email"], input[name="email"], '
               'input[name="__email"], input[autocomplete="username"]')
_NOT_SOCIAL = ':not(:has-text("Google")):not(:has-text("Apple")):not(:has-text("Facebook")):not(:has-text("Microsoft"))'
# "Continue with Google" also says Continue: Job Finder signs in with your email, never through Google or Apple
# (Google turns automated browsers away), so those buttons are never clicked.
SUBMIT = ", ".join(f"{sel}{_NOT_SOCIAL}" for sel in (
    'button[data-tn-element="auth-page-email-submit-button"]', 'button[type="submit"]', 'button:has-text("Continue")',
    'button:has-text("Sign in")', 'button:has-text("Verify")', 'button:has-text("Submit")'))
CODE_INSTEAD = ('a:has-text("code instead"), button:has-text("code instead"), a:has-text("with a code"), '
                'button:has-text("with a code"), a:has-text("email me a code"), button:has-text("send a code")')
IDLE_SECONDS = 600


# ---- status in the database ---------------------------------------------------------------------
def set_status(site: str, status: str, detail: str = "") -> None:
    db.execute(
        "UPDATE site_logins SET status=%s, status_detail=%s, last_checked_at=now(), "
        "last_ok_at = CASE WHEN %s = 'signed in' THEN now() ELSE last_ok_at END WHERE site=%s",
        (status, detail, status, site),
    )


def save_diag(site: str, label: str) -> None:
    """Keeps what the last check saw under a label ('after sign-in', 'scan check', 'manual check')."""
    from .browser import last_seen

    seen = last_seen(site)
    if not seen:
        return
    db.execute("UPDATE site_logins SET diag = diag || jsonb_build_object(%s::text, %s::jsonb) WHERE site=%s",
               (label, json.dumps(seen), site))
    log.info("%s sign-in %s: %s at %s; cookies %s", site, label, "ok" if seen.get("ok") else f"not ok ({seen.get('why')})",
             seen.get("url"), ", ".join(f"{c['name']}({c['expires']})" for c in seen.get("cookies", [])) or "none")


def login_rows() -> dict[str, dict]:
    return {r["site"]: r for r in db.query("SELECT * FROM site_logins ORDER BY site")}


def credentials(site: str) -> tuple[str | None, str | None]:
    """Email and password for automatic sign-in: the account's saved ones first; for the ADMIN_USER account,
    <SITE>_EMAIL / <SITE>_PASSWORD from the environment fill in what isn't saved."""
    from . import vault

    email = password = None
    row = db.query_one("SELECT email, password_enc FROM site_credentials WHERE site=%s", (site,))
    if row:
        email = row["email"] or None
        if row["password_enc"]:
            try:
                password = vault.decrypt(row["password_enc"])
            except vault.VaultError as e:
                log.warning("%s: %s", site, e)
    if users.is_env_owner():
        p = site.upper()
        email = email or os.environ.get(f"{p}_EMAIL")
        password = password or os.environ.get(f"{p}_PASSWORD")
    return email, password


def save_credentials(site: str, email: str, password: str | None = None) -> None:
    """Saves the email, and the password when one is given (encrypted). An empty password keeps the saved one."""
    from . import vault

    email = (email or "").strip()
    if not email:
        raise ValueError("Enter the email (or username) you sign in with.")
    if password:
        enc = vault.encrypt(password)   # raises VaultError without JOBFINDER_SECRET_KEY
        db.execute("INSERT INTO site_credentials (site, email, password_enc, updated_at) VALUES (%s,%s,%s,now()) "
                   "ON CONFLICT (site) DO UPDATE SET email=EXCLUDED.email, password_enc=EXCLUDED.password_enc, "
                   "updated_at=now()", (site, email, enc))
    else:
        db.execute("INSERT INTO site_credentials (site, email, updated_at) VALUES (%s,%s,now()) "
                   "ON CONFLICT (site) DO UPDATE SET email=EXCLUDED.email, updated_at=now()", (site, email))


def forget_credentials(site: str) -> None:
    db.execute("DELETE FROM site_credentials WHERE site=%s", (site,))
    db.execute("UPDATE site_logins SET mode='session' WHERE site=%s", (site,))


def saved_credentials() -> dict[str, dict]:
    """What's saved per site, without passwords: {site: {email, has_password, updated_at}}."""
    return {r["site"]: {"email": r["email"], "has_password": bool(r["password_enc"]), "updated_at": r["updated_at"]}
            for r in db.query("SELECT site, email, password_enc <> '' AS password_enc, updated_at FROM site_credentials")}


# ---- form steps shared by the API and the scanner -----------------------------------------------------
def _visible(page, selector: str):
    loc = page.locator(selector)
    for i in range(min(loc.count(), 8)):
        el = loc.nth(i)
        try:
            if el.is_visible():
                return el
        except Exception:
            continue
    return None


def _click_submit(page) -> None:
    btn = _visible(page, SUBMIT)
    if btn:
        btn.click()
    else:
        page.keyboard.press("Enter")
    page.wait_for_timeout(3500)


def _state(page, ctx, site: str) -> tuple[str, str]:
    """Where the sign-in stands, without navigating away from the sign-in page."""
    problem = challenge_on(page)
    if problem:
        return "check_required", f"The site showed {problem}. Finish it in your own browser and import cookies instead."
    if _visible(page, CODE_INPUT):
        return "code_required", "The site sent you a code. Send it with /code."
    if _visible(page, 'input[type="password"]'):
        err = page.evaluate("() => (document.querySelector('[role=alert], .form__label--error, .alert-content, "
                            "[id*=error], [class*=error]') || {}).innerText || ''")
        return "password_required", (err or "").strip()[:200] or "The site is asking for the password."
    if SITES[site]["login_url"].search(page.url) or "/checkpoint/" in page.url:
        body = page.evaluate("() => document.body.innerText.slice(0, 600)")
        if re.search(r"app|approve|notification", body, re.I) and re.search(r"verif|confirm|approve", body, re.I):
            return "approval_required", "Approve the sign-in in the site's mobile app, then call /check."
        return "failed", re.sub(r"\s+", " ", body)[:200]
    ok, why = is_signed_in(ctx, site)
    return ("signed_in", "") if ok else ("failed", why)


def fill_credentials(page, ctx, site: str, email: str, password: str | None) -> tuple[str, str]:
    page.goto(SITES[site]["login"], wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2000)
    if challenge_on(page):
        return _state(page, ctx, site)
    box = _visible(page, EMAIL_INPUT)
    if box:
        box.fill(email)
    pw = _visible(page, 'input[type="password"]')
    if not pw:
        _click_submit(page)
        if password and not _visible(page, 'input[type="password"]'):
            # Indeed and Dice sometimes default to an emailed code; prefer the password when one is given
            link = _visible(page, 'a:has-text("password"), button:has-text("password")')
            if link:
                link.click()
                page.wait_for_timeout(2500)
        pw = _visible(page, 'input[type="password"]')
        if not pw and not _visible(page, CODE_INPUT):
            # Accounts that sign in with Google (Indeed calls it "securely powered by Google") have no password:
            # ask the site to email a code instead.
            link = _visible(page, CODE_INSTEAD)
            if link:
                link.click()
                page.wait_for_timeout(3000)
    if pw and password:
        pw.fill(password)
        _click_submit(page)
        page.wait_for_timeout(2500)
    return _state(page, ctx, site)


def enter_code(page, ctx, site: str, code: str) -> tuple[str, str]:
    code = re.sub(r"\s+", "", code)
    boxes = page.locator(CODE_INPUT)
    singles = [boxes.nth(i) for i in range(boxes.count())
               if boxes.nth(i).is_visible() and (boxes.nth(i).get_attribute("maxlength") or "") == "1"]
    if len(singles) >= len(code) > 1:            # one box per digit
        singles[0].click()
        page.keyboard.type(code, delay=80)
    else:
        box = _visible(page, CODE_INPUT)
        if not box:
            return _state(page, ctx, site)
        box.fill(code)
    _click_submit(page)
    page.wait_for_timeout(2500)
    return _state(page, ctx, site)


# ---- cookie import ------------------------------------------------------------------------------------
def _keep_until() -> int:
    """Expiry for imported session cookies, so they survive Job Finder's browser closing (see keep_session_cookies)."""
    from .browser import KEEP_SESSION_DAYS

    return int(time.time()) + KEEP_SESSION_DAYS * 86400


def parse_cookies(text: str, site: str) -> list[dict]:
    """Accepts Cookie-Editor/EditThisCookie JSON, Netscape cookies.txt, or a 'name=value; ...' header."""
    import urllib.parse

    domain = "." + (urllib.parse.urlsplit(SITES[site]["home"]).hostname or "").removeprefix("www.")
    text = (text or "").strip()
    out: list[dict] = []
    if text.startswith("[") or text.startswith("{"):
        data = json.loads(text)
        items = data if isinstance(data, list) else data.get("cookies", [])
        for c in items:
            same = str(c.get("sameSite") or "Lax").lower()
            same = {"no_restriction": "None", "none": "None", "strict": "Strict"}.get(same, "Lax")
            exp = c.get("expirationDate", c.get("expires"))
            out.append({"name": c["name"], "value": c["value"], "domain": c.get("domain") or domain,
                        "path": c.get("path") or "/", "expires": int(exp) if exp and float(exp) > 0 else _keep_until(),
                        "httpOnly": bool(c.get("httpOnly")), "secure": bool(c.get("secure", False)), "sameSite": same})
    elif "\t" in text:
        for line in text.splitlines():
            http_only = line.startswith("#HttpOnly_")
            line = line.removeprefix("#HttpOnly_")
            if not line.strip() or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 7:
                continue
            dom, _, path, secure, exp, name, value = parts[:7]
            out.append({"name": name, "value": value.strip(), "domain": dom, "path": path or "/",
                        "expires": int(exp) if exp.isdigit() and int(exp) > 0 else _keep_until(), "httpOnly": http_only,
                        "secure": secure.upper() == "TRUE", "sameSite": "Lax"})
    else:
        for pair in text.removeprefix("Cookie:").split(";"):
            if "=" in pair:
                name, value = pair.strip().split("=", 1)
                out.append({"name": name, "value": value, "domain": domain, "path": "/", "expires": _keep_until(),
                            "httpOnly": False, "secure": True, "sameSite": "Lax"})
    site_host = domain.lstrip(".")
    out = [c for c in out if c["domain"].lstrip(".").endswith(site_host)]
    if not out:
        raise ValueError(f"No {site} cookies found in what was sent.")
    return out


# ---- the API's own browser thread ----------------------------------------------------------------------
class LoginManager:
    """Playwright objects belong to the thread that made them, so every sign-in step runs on this one thread.
    A sign-in in progress keeps the site's profile locked; scans skip that site until it finishes or idles out."""

    def __init__(self):
        self._q: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._pw = None
        self._sessions: dict[str, dict[str, dict]] = {}   # account schema -> site -> open sign-in
        self._last: dict[str, dict[str, dict]] = {}
        self._start_lock = threading.Lock()

    # Each account has its own sign-ins and browser profiles; these resolve to the account of the call.
    @property
    def sessions(self) -> dict[str, dict]:
        return self._sessions.setdefault(users.schema(), {})

    @property
    def last(self) -> dict[str, dict]:
        return self._last.setdefault(users.schema(), {})

    def _ensure(self):
        with self._start_lock:
            if not self._thread or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name="login-browser", daemon=True)
                self._thread.start()

    def call(self, fn, *args, timeout: int = 180):
        self._ensure()
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self._q.put((contextvars.copy_context(), fn, args, fut))   # runs as the calling account
        return fut.result(timeout=timeout)

    def _loop(self):
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        while True:
            try:
                cv, fn, args, fut = self._q.get(timeout=30)
            except queue.Empty:
                self._expire()
                continue
            try:
                fut.set_result(cv.run(fn, *args))
            except Exception as e:  # report to the caller
                fut.set_exception(e)

    # -- helpers that run on the login thread --
    def _open(self, site: str) -> dict:
        s = self.sessions.get(site)
        if s:
            s["touched"] = time.time()
            return s
        lock = profile_lock(site)
        lock.__enter__()   # raises LoginInProgress when a scan is using this profile
        try:
            ctx = self._pw.chromium.launch_persistent_context(
                str(profiles() / site), headless=True, user_agent=UA, locale="en-US", viewport={"width": 1280, "height": 900})
        except Exception:
            lock.__exit__(None, None, None)
            raise
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        s = {"ctx": ctx, "page": page, "lock": lock, "touched": time.time(), "state": "open", "message": "", "shot": b""}
        self.sessions[site] = s
        return s

    def _close(self, site: str):
        s = self.sessions.pop(site, None)
        if not s:
            return
        try:
            keep_session_cookies(s["ctx"])
            s["ctx"].close()
        finally:
            s["lock"].__exit__(None, None, None)

    def _expire(self):
        for schema, sessions in list(self._sessions.items()):
            for site, s in list(sessions.items()):
                if time.time() - s["touched"] > IDLE_SECONDS:
                    log.info("closing idle %s sign-in (%s)", site, schema)
                    with users.use({"schema_name": schema, "username": schema}):
                        self._close(site)

    def _finish(self, site: str, state: str, message: str) -> dict:
        s = self.sessions.get(site)
        if s:
            s["state"], s["message"] = state, message
            try:
                s["shot"] = s["page"].screenshot(type="png")
            except Exception:
                s["shot"] = b""
        if state == "signed_in":
            save_diag(site, "after sign-in")
            db.execute("UPDATE site_logins SET enabled = TRUE WHERE site=%s", (site,))
            set_status(site, "signed in", f"signed in through the API at {clock.fmt(now(), '%Y-%m-%d %H:%M')}")
            self._close(site)
            if s:
                self.last[site] = {"state": state, "message": message, "shot": s["shot"]}
        elif state == "check_required":
            set_status(site, "blocked", message)
        return {"site": site, "state": state, "message": message, "screenshot": bool(s and s["shot"])}

    def _start(self, site, email, password):
        try:
            s = self._open(site)
        except LoginInProgress:
            return {"site": site, "state": "busy", "message": "A scan is using this site right now. Try again in a few minutes."}
        state, message = fill_credentials(s["page"], s["ctx"], site, email, password)
        return self._finish(site, state, message)

    def _code(self, site, code):
        s = self.sessions.get(site)
        if not s:
            return {"site": site, "state": "none", "message": "No sign-in in progress. Start one first."}
        s["touched"] = time.time()
        state, message = enter_code(s["page"], s["ctx"], site, code)
        return self._finish(site, state, message)

    def _password(self, site, password):
        s = self.sessions.get(site)
        if not s:
            return {"site": site, "state": "none", "message": "No sign-in in progress. Start one first."}
        s["touched"] = time.time()
        box = _visible(s["page"], 'input[type="password"]')
        if box:
            box.fill(password)
            _click_submit(s["page"])
        state, message = _state(s["page"], s["ctx"], site)
        return self._finish(site, state, message)

    def _check(self, site):
        s = self.sessions.get(site)
        if s:
            s["touched"] = time.time()
            state, message = _state(s["page"], s["ctx"], site)
            return self._finish(site, state, message)
        try:
            s = self._open(site)
        except LoginInProgress:
            return {"site": site, "state": "busy", "message": "A scan is using this site right now."}
        try:
            ok, why = is_signed_in(s["ctx"], site)
            save_diag(site, "manual check")
        finally:
            self._close(site)
        set_status(site, "signed in" if ok else "needs sign-in", why)
        return {"site": site, "state": "signed_in" if ok else "signed_out", "message": why}

    def _import(self, site, cookies):
        try:
            s = self._open(site)
        except LoginInProgress:
            return {"site": site, "state": "busy", "message": "A scan is using this site right now. Try again in a few minutes."}
        s["ctx"].add_cookies(cookies)
        ok, why = is_signed_in(s["ctx"], site)
        return self._finish(site, "signed_in" if ok else "failed",
                            "" if ok else f"Cookies were saved but the site still isn't signed in ({why}).")

    def _status(self, site):
        s = self.sessions.get(site) or self.last.get(site)
        row = login_rows().get(site, {})
        return {"site": site, "in_progress": site in self.sessions, "state": s["state"] if s else None,
                "message": s["message"] if s else "", "saved_status": row.get("status"),
                "detail": row.get("status_detail"), "enabled": row.get("enabled"), "mode": row.get("mode")}

    def _screenshot(self, site):
        s = self.sessions.get(site)
        if s:
            try:
                s["shot"] = s["page"].screenshot(type="png")
            except Exception:
                pass
            return s["shot"]
        last = self.last.get(site)
        return last["shot"] if last else b""

    # -- public API (any thread) --
    def start(self, site: str, email: str | None = None, password: str | None = None) -> dict:
        env_email, env_pw = credentials(site)
        email, password = email or env_email, password or env_pw
        if not email:
            raise ValueError("Send an email address, or save one for this site under Settings -> Site sign-ins.")
        return self.call(self._start, site, email, password)

    def code(self, site: str, code: str) -> dict:
        return self.call(self._code, site, code)

    def password(self, site: str, password: str) -> dict:
        return self.call(self._password, site, password)

    def check(self, site: str) -> dict:
        return self.call(self._check, site)

    def import_cookies(self, site: str, text: str) -> dict:
        return self.call(self._import, site, parse_cookies(text, site))

    def status(self, site: str) -> dict:
        return self.call(self._status, site, timeout=30)

    def screenshot(self, site: str) -> bytes:
        return self.call(self._screenshot, site, timeout=30)

    def cancel(self, site: str) -> dict:
        self.call(self._close, site, timeout=30)
        return {"site": site, "state": "cancelled"}


manager = LoginManager()


# ---- used by the scanner --------------------------------------------------------------------------
def ensure_session(browsers: Browsers, site: str) -> tuple[bool, str]:
    """Checks the saved session before signed-in work. In password mode it signs in again from .env.
    Never gets past checks: anything beyond email + password is reported back."""
    row = login_rows().get(site)
    if not row or not row["enabled"]:
        return False, "sign-in is turned off"
    ctx = browsers.signed_in(site)
    ok, why = is_signed_in(ctx, site)
    save_diag(site, "scan check")
    if ok:
        set_status(site, "signed in")
        return True, ""
    email, password = credentials(site)
    if row["mode"] == "password" and email and password:
        page = ctx.new_page()
        try:
            state, message = fill_credentials(page, ctx, site, email, password)
        finally:
            page.close()
        if state == "signed_in":
            set_status(site, "signed in", "signed in again with the saved email and password")
            return True, ""
        why = f"{why}; signing in again needs you: {state.replace('_', ' ')}"
    status = "blocked" if "check" in why else "needs sign-in"
    set_status(site, status, why)
    return False, why
