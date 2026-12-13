"""Auto apply: fills in a job application in Job Finder's own browser while you watch from the web page.

How a run goes (one at a time per account, on its own browser thread):
  1. Makes the résumé and cover letter the way Profile -> Résumé and cover letter defaults say (if the job has none).
  2. Opens the posting (signed in, for LinkedIn / Indeed / Dice when you are) and clicks its Apply button.
  3. On every page of the form, fills what it knows from your Profile (contact details, links, work authorization,
     salary, start date, voluntary questions...), your saved answers and this job's Application questions,
     and attaches the résumé and cover letter.
  4. Stops and asks you when a required question has no answer yet, when the site wants a sign-in, an account or
     a human check, or when it can't find the way forward. You answer on the page (and can save the answer for
     next time), or click and type straight into the browser view, then press Continue.
  5. Never presses the final Submit itself: it stops on the last page and you press "Submit application".
     If the site then confirms, the job is marked Applied.

It never types passwords or tries to get past a CAPTCHA; those are always yours to do in the browser view.
"""
from __future__ import annotations

import concurrent.futures
import contextvars
import datetime as dt
import logging
import pathlib
import queue
import re
import threading
import time

from . import db, documents, users
from .browser import UA, LoginInProgress, challenge_on, profile_lock, profiles

log = logging.getLogger("jobfinder")

IDLE_SECONDS = 30 * 60
MAX_PAGES_PER_RUN = 12
VIEWPORT = {"width": 1280, "height": 900}

ENTRY = re.compile(r"^\s*(easy apply|apply now|apply|apply for (this )?(job|position|role)|apply on (the )?company (site|website)|"
                   r"i'?m interested|start (your |my )?application|apply to this job|apply with (resume|cv|linkedin|indeed))\b", re.I)
NEXT = re.compile(r"^\s*(next( step| page)?|continue( to next step)?|save (and|&) continue|review( (your )?application)?|proceed|"
                  r"save and next|go to next step)\s*[›»>→]?\s*$", re.I)
SUBMIT = re.compile(r"^\s*(submit( (my |your )?application)?|send( (my )?application)?|finish( application)?|complete( application)?|"
                    r"apply|apply now|submit and finish)\s*$", re.I)
DONE = re.compile(r"thank you for (applying|your application|your interest)|application (has been |was )?(submitted|received|sent|complete)|"
                  r"we('ve| have) received your application|your application (is|was) (submitted|on its way|in)|successfully applied|"
                  r"application submitted", re.I)
CONSENT = re.compile(r"\b(agree|consent|terms|privacy|certify|acknowledge|attest|authori[sz]e (the )?(company|us|background))\b", re.I)
SKIP_LABEL = re.compile(r"\bsearch\b|keywords?|job title, keywords|newsletter|subscribe|captcha", re.I)

_FIELDS_JS = r"""
() => {
  const vis = el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return (r.width > 0 || r.height > 0) && s.visibility !== 'hidden' && s.display !== 'none'; };
  const txt = el => (el ? (el.innerText || el.textContent || '') : '').replace(/\s+/g, ' ').trim();
  const labelOf = el => {
    let t = '';
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) t = txt(l); }
    if (!t && el.getAttribute('aria-labelledby'))
      t = el.getAttribute('aria-labelledby').split(/\s+/).map(i => txt(document.getElementById(i))).join(' ');
    if (!t && el.getAttribute('aria-label')) t = el.getAttribute('aria-label');
    if (!t) { const l = el.closest('label'); if (l) t = txt(l); }
    if (!t) { let c = el.parentElement;
      for (let i = 0; i < 4 && c && !t; i++, c = c.parentElement) {
        const l = c.querySelector('label, legend, [class*="label"], [class*="question"]'); if (l && !l.contains(el)) t = txt(l); } }
    if (!t) t = el.placeholder || el.name || '';
    return t.slice(0, 300);
  };
  const out = [], groups = {}; let n = document.querySelectorAll('[data-jf]').length;
  for (const el of document.querySelectorAll('input, select, textarea')) {
    const type = el.tagName === 'SELECT' ? 'select' : el.tagName === 'TEXTAREA' ? 'textarea' : (el.type || 'text').toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset'].includes(type) || el.disabled) continue;
    if (type !== 'file' && !vis(el)) continue;
    let id = el.getAttribute('data-jf'); if (!id) { id = 'f' + (n++); el.setAttribute('data-jf', id); }
    const label = labelOf(el);
    const required = el.required || el.getAttribute('aria-required') === 'true' || /\*\s*$/.test(label);
    if (type === 'radio' || type === 'checkbox') {
      const box = el.closest('fieldset, [role="radiogroup"], [role="group"]');
      const q = box ? txt(box.querySelector('legend, [class*="label"], [class*="question"]')) : '';
      if (type === 'radio') {
        const key = 'r:' + (el.name || id);
        if (!groups[key]) { groups[key] = {id: key, kind: 'radio', label: q || label, required: false, options: [], value: ''}; out.push(groups[key]); }
        groups[key].options.push({id, label}); if (el.checked) groups[key].value = label; if (required) groups[key].required = true;
        continue;
      }
      out.push({id, kind: 'checkbox', label: label || q, question: q, required, options: [], value: el.checked ? 'checked' : ''});
      continue;
    }
    const sel = type === 'select' ? el.options[el.selectedIndex] : null;
    const placeholder = o => !o || !o.value || /^(select|choose|--|please select|pick)/i.test(o.text.trim());
    const options = type === 'select' ? [...el.options].filter(o => !placeholder(o)).map(o => o.text.trim()) : [];
    const value = type === 'select' ? (placeholder(sel) ? '' : sel.text.trim())
                : type === 'file' ? (el.files && el.files.length ? el.files[0].name : '') : el.value;
    out.push({id, kind: type, label, name: el.name || '', required, options, value: value || '', accept: el.accept || ''});
  }
  return out;
}
"""

_BUTTONS_JS = r"""
() => {
  const vis = el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const out = []; let n = document.querySelectorAll('[data-jfb]').length;
  for (const el of document.querySelectorAll('button, input[type="submit"], input[type="button"], a, [role="button"]')) {
    if (!vis(el) || el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
    const text = ((el.innerText || el.value || el.getAttribute('aria-label') || '') + '').replace(/\s+/g, ' ').trim();
    if (!text || text.length > 60) continue;
    let id = el.getAttribute('data-jfb'); if (!id) { id = 'b' + (n++); el.setAttribute('data-jfb', id); }
    out.push({id, text, tag: el.tagName.toLowerCase(), href: el.getAttribute('href') || ''});
  }
  return out;
}
"""

_ERRORS_JS = r"""
() => [...document.querySelectorAll('[role="alert"], .error, .errors, [class*="error-message"], [class*="field-error"], [aria-invalid="true"]')]
  .map(e => (e.innerText || e.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim()).filter(t => t && t.length < 200).slice(0, 6)
"""


# ---- answers from your profile ----------------------------------------------------------------------------------
_WORDS = re.compile(r"[a-z0-9+#]+")
_STOP = {"the", "a", "an", "you", "your", "do", "are", "is", "of", "to", "in", "for", "and", "or", "please", "what",
         "this", "with", "have", "will", "be", "if", "on", "at", "as", "we", "our", "us", "any", "how", "which", "can"}


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[*:?()]+", " ", (text or "").lower())).strip()


def _tokens(text: str) -> set[str]:
    return {w for w in _WORDS.findall((text or "").lower()) if w not in _STOP}


def _similar(a: str, b: str) -> float:
    ta, tb = _tokens(a), _tokens(b)
    return len(ta & tb) / len(ta | tb) if ta and tb else 0.0


def _years_since(year) -> str:
    try:
        return str(max(0, dt.date.today().year - int(year)))
    except (TypeError, ValueError):
        return ""


def known_answers(job_id: str | None = None) -> dict:
    """Everything Auto apply can answer from, gathered once per page."""
    p = documents.get_profile()
    a = p.get("answers") or {}
    name = (p.get("name") or "").strip()
    first, _, last = name.partition(" ")
    loc = p.get("location") or ""
    city = a.get("city") or (loc.split(",")[0].strip() if loc else "")
    state = a.get("state") or (loc.split(",")[1].strip() if "," in loc else "")
    exp = (p.get("experience") or [{}])[0] or {}
    pay = (p.get("pay") or {}).get("base")
    salary = a.get("desiredSalary") or (f"{int(pay):,}" if pay else "")
    saved = [(x.get("q", ""), x.get("a", "")) for x in a.get("custom") or [] if x.get("q") and x.get("a")]
    if job_id:
        kit = documents.get_kit(job_id) or {}
        saved = [(x.get("q", ""), x.get("a", "")) for x in kit.get("qa") or [] if x.get("q") and x.get("a")] + saved
    res = documents.get_resume(job_id) if job_id else None
    return {
        "first": first, "last": last.split()[-1] if last else "", "full": name, "email": p.get("email") or "",
        "phone": p.get("phone") or "", "address": a.get("address") or "", "city": city, "state": state,
        "zip": a.get("zip") or "", "location": loc, "country": "United States",
        "linkedin": a.get("linkedinUrl") or "", "github": a.get("githubUrl") or "", "website": a.get("website") or "",
        "authorized": a.get("workAuthorized") or "", "sponsorship": a.get("sponsorship") or "",
        "relocate": a.get("relocate") or "", "clearance": a.get("clearance") or "", "start": a.get("startDate") or "",
        "salary": salary, "heard": a.get("heardFrom") or "", "gender": a.get("gender") or "",
        "ethnicity": a.get("ethnicity") or "", "veteran": a.get("veteran") or "", "disability": a.get("disability") or "",
        "years_devops": _years_since(p.get("devopsSince")), "years_it": _years_since(p.get("itSince")),
        "company": exp.get("company") or "", "title": exp.get("title") or p.get("headline") or "",
        "cover_text": (res or {}).get("cover_letter") or "", "saved": saved,
        "learned": {r["key"]: r["answer"] for r in learned_rows() if r["answer"]},
        "learned_rows": [r for r in learned_rows() if r["answer"]],
    }


# ---- learned answers: every question it couldn't answer, and what you said ------------------------------------
def learned_rows() -> list[dict]:
    return db.query("SELECT * FROM learned_answers ORDER BY (answer IS NULL) DESC, last_seen DESC")


def record_question(label: str, kind: str, options: list[str], job_id: str | None) -> None:
    key = _norm(label)
    if not key:
        return
    db.execute("INSERT INTO learned_answers (key, label, kind, options, last_job) VALUES (%s,%s,%s,%s,%s) "
               "ON CONFLICT (key) DO UPDATE SET seen=learned_answers.seen+1, last_seen=now(), last_job=EXCLUDED.last_job, "
               "options=CASE WHEN cardinality(EXCLUDED.options) > 0 THEN EXCLUDED.options ELSE learned_answers.options END",
               (key, label[:300], kind, [str(o)[:200] for o in options or []][:60], job_id))


def learn(label: str, kind: str, options: list[str], answer: str, job_id: str | None = None) -> None:
    record_question(label, kind, options, job_id)
    db.execute("UPDATE learned_answers SET answer=%s, answered_at=now() WHERE key=%s", (answer, _norm(label)))


def _hispanic_question(key: str, options: list[str]) -> bool:
    opts = " | ".join(options or []).lower()
    if "not hispanic" in opts and not re.search(r"\bwhite\b|\basian\b|\bblack\b", opts):
        return True                     # "Ethnicity: Hispanic or Latino / Not Hispanic or Latino"
    return bool(re.search(r"hispanic|latin[oa]", key)) and not re.search(r"\brace\b", key)


def _ethnicity_answer(key: str, options: list[str], eth: str) -> str | None:
    """Race and Hispanic questions come as one question or two; your one Profile answer covers both."""
    if not eth:
        return None
    declined = bool(re.search(r"decline|don'?t wish|prefer not", eth, re.I))
    if _hispanic_question(key, options):
        if declined:
            return eth
        hisp = bool(re.search(r"hispanic|latin", eth, re.I)) and not re.search(r"not hispanic", eth, re.I)
        if any("not hispanic" in o.lower() for o in options or []):
            return "Hispanic or Latino" if hisp else "Not Hispanic or Latino"
        return "Yes" if hisp else "No"
    if re.search(r"\brace\b|ethnic", key):
        if declined or any(o.strip().lower() == eth.strip().lower() for o in options or []):
            return eth
        return re.sub(r"\s*\(not hispanic or latino\)", "", eth, flags=re.I).strip()
    return None


# label pattern -> key in known_answers(); first match wins
RULES = [
    (r"\bfirst name|given name|^first$", "first"), (r"\blast name|family name|surname|^last$", "last"),
    (r"preferred (first )?name", "first"), (r"full name|^name$|your name|legal name", "full"),
    (r"e-?mail", "email"), (r"phone|mobile|cell", "phone"),
    (r"address line ?2|apt|suite", None), (r"street|address line|^address", "address"),
    (r"\bcity\b|town", "city"), (r"\bstate\b|province|region", "state"), (r"zip|postal", "zip"),
    (r"\bcountry\b", "country"), (r"current location|where are you located|^location", "location"),
    (r"linkedin", "linkedin"), (r"github", "github"), (r"website|portfolio|personal (site|url)|blog", "website"),
    (r"sponsor", "sponsorship"),
    (r"authori[sz]ed to work|legally (authori[sz]ed|eligible|able)|eligible to work|right to work|work authori[sz]ation", "authorized"),
    (r"relocat", "relocate"), (r"clearance", "clearance"),
    (r"start date|notice period|when can you start|available to start|earliest (start|available)", "start"),
    (r"salary|compensation|pay expectation|desired pay|expected pay|rate expectation", "salary"),
    (r"how did you (hear|find|learn)|where did you (hear|find)|referral source|^source$", "heard"),
    (r"gender|sex\b", "gender"), (r"race|ethnic|hispanic|latino", "ethnicity"), (r"veteran", "veteran"),
    (r"disabilit", "disability"),
    (r"years.*(devops|sre|site reliability|platform|cloud|kubernetes|aws)", "years_devops"),
    (r"^(how many )?(total )?years (of )?(professional |relevant |total |it |work )?experience( do you have)?$", "years_it"),
    (r"current (company|employer)|most recent (company|employer)", "company"),
    (r"current (job )?title|current (role|position)|most recent (title|role)", "title"),
    (r"cover letter", "cover_text"),
]


def answer_for(label: str, kind: str, known: dict, provided: dict, options: list[str] | None = None) -> str | None:
    """The answer for one field, or None when it has to ask you."""
    key = _norm(label)
    if key in provided:
        return provided[key]
    if not key or SKIP_LABEL.search(key):
        return None
    if re.search(r"hispanic|latin[oa]|\brace\b|ethnic", key) or any("hispanic" in str(o).lower() for o in options or []):
        got = _ethnicity_answer(key, options or [], known.get("ethnicity") or "")
        if got:
            return got
    learned = known.get("learned") or {}
    if learned.get(key):
        return learned[key]
    for pat, k in RULES:
        if re.search(pat, key):
            if k is None:
                return None
            if k == "cover_text" and kind not in ("textarea", "text"):
                break
            v = known.get(k) or ""
            if v:
                return v
            break                       # nothing on your Profile for it: try your learned answers
    best, score = None, 0.0
    for q, a in [(v["label"], v["answer"]) for v in (known.get("learned_rows") or [])] + known["saved"]:
        s = _similar(label, q)
        if s > score:
            best, score = a, s
    return best if score >= 0.6 else None


def pick_option(answer: str, options: list[str]) -> str | None:
    """The option that means the same as an answer ('Yes' -> 'Yes, I am authorized...')."""
    if not answer or not options:
        return None
    a = answer.strip().lower()
    for o in options:
        if o.strip().lower() == a:
            return o
    if a in ("yes", "no"):
        for o in options:
            if re.match(rf"^\s*{a}\b", o, re.I):
                return o
    if re.search(r"decline|don'?t wish|prefer not|not to (say|answer|disclose)", a):
        for o in options:
            if re.search(r"decline|don'?t wish|prefer not|not to (say|answer|disclose)|choose not", o, re.I):
                return o
    for o in options:
        ol = o.lower()
        if ol.startswith(a) or a.startswith(ol):
            return o
    scored = sorted(((_similar(answer, o), o) for o in options), reverse=True)
    return scored[0][1] if scored and scored[0][0] >= 0.5 else None


# ---- the browser thread ---------------------------------------------------------------------------------------
def _host(url: str) -> str:
    import urllib.parse

    return (urllib.parse.urlsplit(url or "").hostname or "").removeprefix("www.")


def _site_of(url: str) -> str | None:
    """The job site whose saved sign-in Auto apply uses for this link (Settings -> Site sign-ins)."""
    for site, host in (("linkedin", "linkedin.com"), ("indeed", "indeed.com"), ("dice", "dice.com"),
                       ("himalayas", "himalayas.app")):
        if host in (url or ""):
            return site
    return None


CAPTCHA_FRAME = re.compile(r"challenges\.cloudflare\.com|turnstile|recaptcha|hcaptcha|arkoselabs|funcaptcha", re.I)


def human_check(page) -> str | None:
    """A human check on the page, including the checkbox kinds that live in their own frame."""
    found = challenge_on(page)
    if found:
        return found
    for fr in page.frames:
        if CAPTCHA_FRAME.search(fr.url or "") and "size=invisible" not in (fr.url or ""):
            try:                                   # only a widget you can see counts (sites load hidden ones too)
                box = fr.frame_element().bounding_box()
            except Exception:
                box = None
            if box is None or (box["width"] >= 40 and box["height"] >= 40):
                return "a human-verification checkbox"
    return None


class ApplyManager:
    def __init__(self):
        self._q: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._pw = None
        self._sessions: dict[str, dict] = {}          # account schema -> the run in progress
        self._start_lock = threading.Lock()

    # threading
    def _ensure(self):
        with self._start_lock:
            if not self._thread or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name="apply-browser", daemon=True)
                self._thread.start()

    def call(self, fn, *args, timeout: int = 60):
        self._ensure()
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self._q.put((contextvars.copy_context(), fn, args, fut))
        return fut.result(timeout=timeout)

    def submit(self, fn, *args) -> None:
        """Queues work and returns at once; the page polls status()."""
        self._ensure()
        self._q.put((contextvars.copy_context(), fn, args, concurrent.futures.Future()))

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
            except Exception as e:
                log.warning("auto apply step failed: %s", e)
                fut.set_exception(e)

    @property
    def session(self) -> dict | None:
        return self._sessions.get(users.schema())

    def _expire(self):
        for schema, s in list(self._sessions.items()):
            if time.time() - s["touched"] > IDLE_SECONDS:
                with users.use({"schema_name": schema, "username": schema}):
                    self._close()

    # sessions (browser thread)
    def _set(self, state: str, message: str = "", **extra):
        s = self.session
        if s:
            s.update(state=state, message=message, **extra)
            s["log"].append(f"{time.strftime('%H:%M:%S')} {state}: {message}"[:300])
            s["log"] = s["log"][-40:]

    def _open(self, job: dict, files: dict) -> dict:
        self._close()
        site = _site_of(job["url"])
        lock, ctx, browser, signed_in = None, None, None, False
        if site and db.query_one("SELECT enabled FROM site_logins WHERE site=%s AND enabled", (site,)):
            lock = profile_lock(site)
            try:
                lock.__enter__()
                ctx = self._pw.chromium.launch_persistent_context(
                    str(profiles() / site), headless=True, user_agent=UA, locale="en-US", viewport=VIEWPORT,
                    accept_downloads=False)
                signed_in = True
            except LoginInProgress:
                lock = None
            except Exception:
                lock.__exit__(None, None, None)
                lock = None
        if ctx is None:
            browser = self._pw.chromium.launch(headless=True)
            ctx = browser.new_context(user_agent=UA, locale="en-US", viewport=VIEWPORT, accept_downloads=False)
        s = {"job_id": job["id"], "job": {k: job[k] for k in ("id", "title", "company", "url")}, "ctx": ctx,
             "browser": browser, "lock": lock, "page": ctx.pages[0] if ctx.pages else ctx.new_page(), "files": files,
             "state": "starting", "message": "", "fields": [], "unknown": [], "filled": [], "provided": {},
             "phase": "entry", "touched": time.time(), "log": [], "signed_in": signed_in, "shot": b""}
        ctx.on("page", lambda p: s.update(page=p))      # applications that open in a new tab
        self._sessions[users.schema()] = s
        return s

    def _close(self):
        s = self._sessions.pop(users.schema(), None)
        if not s:
            return
        if s.get("lock") and s.get("ctx"):
            from .browser import keep_session_cookies

            keep_session_cookies(s["ctx"])
        for obj in (s.get("ctx"), s.get("browser")):
            try:
                obj and obj.close()
            except Exception:
                pass
        if s.get("lock"):
            s["lock"].__exit__(None, None, None)

    # the run (browser thread)
    def _go(self, job: dict, files: dict):
        """Browser thread: open the posting and work through the form."""
        s = self._open(job, files)
        url = job["url"]
        if "himalayas.app/" in url:
            # An older Himalayas job still on its Himalayas link: read the employer's link with your Himalayas sign-in.
            from .sources import himalayas

            self._set("running", "Finding the employer's application link on Himalayas…")
            try:
                link, why = himalayas.employer_link_http(url, s["ctx"].cookies() if s["signed_in"] else [])
            except Exception:
                link, why = None, "none"
            if link:
                db.execute("UPDATE jobs SET board_url=url, url=%s, link_checked_at=now() WHERE id=%s", (link, job["id"]))
                url = link
            else:
                # Never open himalayas.app here: its human check turns this browser away. Ask for the link instead.
                why_text = {"signed_out": "Job Finder's Himalayas sign-in has ended",
                            "blocked": "Himalayas answered with its human check"}.get(why, "Himalayas didn't show it")
                return self._set("needs_link", f"This job doesn't have the employer's application link yet ({why_text}). "
                                 "Open the posting on Himalayas in your own browser, copy the Apply link (it goes to the "
                                 "employer's site), and paste it below.")
        self._set("running", f"Opening the posting{' (signed in)' if s['signed_in'] and url == job['url'] else ''}…")
        try:
            s["page"].goto(url, wait_until="domcontentloaded", timeout=45000)
            s["page"].wait_for_timeout(2500)
        except Exception as e:
            self._set("needs_you", f"The posting didn't load ({e.__class__.__name__}). Open it in the view or try again.")
            return
        self._advance()

    def _frames(self, page):
        return [f for f in page.frames if not f.is_detached()]

    def _scan(self, page) -> list[dict]:
        out = []
        for i, fr in enumerate(self._frames(page)):
            try:
                for f in fr.evaluate(_FIELDS_JS):
                    f["frame"] = i
                    out.append(f)
            except Exception:
                continue
        return out

    def _buttons(self, page) -> list[dict]:
        out = []
        for i, fr in enumerate(self._frames(page)):
            try:
                for b in fr.evaluate(_BUTTONS_JS):
                    b["frame"] = i
                    out.append(b)
            except Exception:
                continue
        return out

    def _loc(self, page, f: dict, attr: str = "data-jf", fid: str | None = None):
        fr = self._frames(page)[f["frame"]]
        return fr.locator(f'[{attr}="{fid or f["id"]}"]').first

    def _fill(self, page, f: dict, value: str) -> bool:
        kind = f["kind"]
        try:
            if kind == "file":
                path = value
                self._loc(page, f).set_input_files(path, timeout=8000)
            elif kind == "select":
                choice = pick_option(value, f["options"])
                if not choice:
                    return False
                self._loc(page, f).select_option(label=choice, timeout=8000)
            elif kind == "radio":
                choice = pick_option(value, [o["label"] for o in f["options"]])
                if not choice:
                    return False
                opt = next(o for o in f["options"] if o["label"] == choice)
                self._loc(page, f, fid=opt["id"]).check(timeout=8000, force=True)
            elif kind == "checkbox":
                want = value.strip().lower() in ("checked", "yes", "true", "1", "on")
                self._loc(page, f).set_checked(want, timeout=8000, force=True)
            else:
                self._loc(page, f).fill(str(value), timeout=8000)
            return True
        except Exception as e:
            log.info("auto apply couldn't fill %r: %s", f.get("label"), e)
            return False

    def _advance(self):
        s = self.session
        if not s or "ctx" not in s:
            return
        s["touched"] = time.time()
        last_sig = None
        for _ in range(MAX_PAGES_PER_RUN):
            page = s["page"]
            try:
                page.wait_for_load_state("domcontentloaded", timeout=15000)
            except Exception:
                pass
            page.wait_for_timeout(800)
            body = ""
            try:
                body = page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 6000)")
            except Exception:
                pass
            if s["phase"] == "form" and DONE.search(body):
                return self._submitted()
            check = human_check(page)
            if check:
                return self._set("needs_you", f"The site is showing {check}. These checks are built to turn away automated "
                                 "browsers like this one, so clicking it here usually does nothing, and Job Finder doesn't try "
                                 "to get around them. Finish this application in your own browser (open the posting with the "
                                 "link at the top; your résumé is on the job's page), or press Continue if the check clears.")
            if "himalayas.app/signup" in page.url or "himalayas.app/login" in page.url:
                return self._set("needs_you", "Himalayas wants you signed in before it shows where to apply. Sign in under "
                                 "Settings → Site sign-ins → Himalayas (importing your browser's cookies works), then start again.")
            fields = [f for f in self._scan(page) if not SKIP_LABEL.search(f["label"] or "")]
            buttons = self._buttons(page)

            # The Apply button: on the posting, and again on an employer's own page until the form shows up.
            # Job boards like Himalayas link out to the employer's application, so links are followed in place.
            # Once any form field has been seen, Apply-like buttons are never clicked again (they may be the submit).
            entry = next((b for b in buttons if ENTRY.search(b["text"])), None)
            if entry and not s.get("seen_fields") and s.get("entries", 0) < 3 and (s["phase"] == "entry" or not fields):
                s["entries"] = s.get("entries", 0) + 1
                href = entry.get("href") or ""
                if entry["tag"] == "a" and href.startswith("http") and _host(href) != _host(page.url):
                    self._set("running", f"Following “{entry['text']}” to {_host(href)}…")
                    try:
                        page.goto(href, wait_until="domcontentloaded", timeout=45000)
                    except Exception:
                        self._click(page, entry, "data-jfb")
                else:
                    self._set("running", f"Clicking “{entry['text']}”…")
                    self._click(page, entry, "data-jfb")
                s["phase"] = "form"
                page.wait_for_timeout(2500)
                continue
            s["phase"] = "form"
            if fields:
                s["seen_fields"] = True

            if any(f["kind"] == "password" for f in fields):
                return self._set("needs_you", "The site wants you to sign in or create an account. Do that in the browser "
                                              "view below (Job Finder never types passwords), then press Continue.")

            known = known_answers(s["job_id"])
            unknown, filled = [], []
            used_resume = False
            for f in fields:
                if f["kind"] == "file":
                    if f["value"]:
                        continue
                    text = f"{f['label']} {f.get('name', '')}".lower()
                    path = s["files"].get("cover") if "cover" in text else (
                        s["files"].get("resume") if (re.search(r"resume|résumé|\bcv\b|curriculum|upload|attach", text)
                                                      and not used_resume) else None)
                    if path and self._fill(page, f, path):
                        used_resume = used_resume or "cover" not in text
                        filled.append(f"{f['label'] or 'file'}: {pathlib.Path(path).name}")
                    elif f["required"]:
                        unknown.append(f)
                    continue
                if f["value"]:
                    continue
                if f["kind"] == "checkbox":
                    ans = s["provided"].get(_norm(f["label"]))
                    if ans is None and f["required"]:
                        unknown.append(f)     # consent boxes and the like are always yours to tick
                    elif ans is not None:
                        self._fill(page, f, ans)
                    continue
                ans = answer_for(f["label"], f["kind"], known, s["provided"],
                                 [o["label"] if isinstance(o, dict) else o for o in f.get("options") or []])
                if ans is not None and self._fill(page, f, ans):
                    filled.append(f"{f['label'][:60]}: {ans[:60]}")
                elif f["required"]:
                    unknown.append(f)
            s["filled"] = (s["filled"] + filled)[-60:]
            s["fields"] = fields
            if unknown:
                for f in unknown:
                    if f["kind"] != "file":
                        record_question(f["label"] or f.get("name") or "", f["kind"],
                                        [o["label"] if isinstance(o, dict) else o for o in f.get("options") or []], s["job_id"])
                s["unknown"] = [{"id": f["id"], "frame": f["frame"], "kind": f["kind"], "label": f["label"] or f.get("name") or "(no label)",
                                 "options": [o["label"] if isinstance(o, dict) else o for o in f.get("options") or []]}
                                for f in unknown]
                return self._set("needs_you", f"{len(unknown)} question{'s' if len(unknown) != 1 else ''} on this page "
                                              "need{} your answer.".format("" if len(unknown) != 1 else "s"))
            s["unknown"] = []
            nxt = next((b for b in buttons if NEXT.search(b["text"])), None)
            sub = next((b for b in buttons if SUBMIT.search(b["text"])), None)
            if nxt:
                sig = (page.url, tuple(f["id"] for f in fields))
                if sig == last_sig:
                    errors = []
                    for fr in self._frames(page):
                        try:
                            errors += fr.evaluate(_ERRORS_JS)
                        except Exception:
                            pass
                    return self._set("needs_you", "The form didn't move on"
                                     + (f": {'; '.join(errors[:3])}" if errors else ". Check the page in the view below")
                                     + ". Fix it there or answer below, then press Continue.")
                last_sig = sig
                self._set("running", f"Filled {len(filled)} field{'s' if len(filled) != 1 else ''}; clicking “{nxt['text']}”…")
                self._click(page, nxt, "data-jfb")
                page.wait_for_timeout(1800)
                continue
            if sub:
                s["submit_button"] = sub
                return self._set("ready", f"Everything is filled in. Look it over in the view below, then press "
                                          f"“Submit application” (it clicks “{sub['text']}”).")
            return self._set("needs_you", "Couldn't find a Next or Submit button on this page. Click the right one in the "
                                          "view below, then press Continue.")
        self._set("needs_you", "That took more pages than expected. Check the view below, then press Continue.")

    def _click(self, page, b: dict, attr: str):
        try:
            self._loc(page, b, attr=attr).click(timeout=10000)
        except Exception as e:
            log.info("auto apply click failed: %s", e)

    def _answer(self, answers: dict, remember: set):
        """Answers you typed on the page: fill them, remember the ones you ticked, and carry on."""
        s = self.session
        if not s or "ctx" not in s:
            return
        s["touched"] = time.time()
        page = s["page"]
        by_id = {u["id"]: u for u in s.get("unknown") or []}
        for fid, value in answers.items():
            u = by_id.get(fid)
            if not u or value in (None, ""):
                continue
            s["provided"][_norm(u["label"])] = value
            f = {"id": fid, "frame": u["frame"], "kind": u["kind"], "label": u["label"],
                 "options": [{"label": o, "id": o} for o in u["options"]] if u["kind"] == "radio" else u["options"]}
            if u["kind"] == "radio":     # radio options are found again by label
                for g in self._scan(page):
                    if g["id"] == fid:
                        f["options"] = g["options"]
            self._fill(page, f, value)
            if fid in remember and u["kind"] not in ("file", "checkbox"):
                learn(u["label"], u["kind"], u["options"], value, s["job_id"])
        self._advance()

    def _submit(self):
        s = self.session
        if not s or "ctx" not in s or s.get("state") != "ready":
            return
        page = s["page"]
        b = next((x for x in self._buttons(page) if SUBMIT.search(x["text"])), None)
        if not b:
            return self._set("needs_you", "The Submit button isn't there any more. Check the view below.")
        self._set("running", f"Clicking “{b['text']}”…")
        self._click(page, b, "data-jfb")
        page.wait_for_timeout(4000)
        try:
            body = s["page"].evaluate("() => (document.body && document.body.innerText || '').slice(0, 6000)")
        except Exception:
            body = ""
        if DONE.search(body):
            return self._submitted()
        self._advance()        # more questions, or an error on the page

    def _submitted(self):
        s = self.session
        job = db.query_one("SELECT * FROM jobs WHERE id=%s", (s["job_id"],))
        if job:
            db.execute("UPDATE jobs SET prev_status=status, status='applied', status_at=now() WHERE id=%s AND status <> 'applied'",
                       (job["id"],))
            db.execute("INSERT INTO apps (id, job_id, company, title, notes) VALUES (%s,%s,%s,%s,'Sent with Auto apply') "
                       "ON CONFLICT DO NOTHING", (job["id"], job["id"], job["company"], job["title"]))
        self._set("submitted", "The site confirmed your application. It's marked Applied and is on the Applications page.")

    def _continue(self):
        s = self.session
        if s and "ctx" in s:
            self._advance()

    def _mouse(self, action: str, x: float = 0, y: float = 0, text: str = "", key: str = ""):
        s = self.session
        if not s or "ctx" not in s:
            return
        s["touched"] = time.time()
        page = s["page"]
        try:
            if action == "click":
                page.mouse.click(x, y)
            elif action == "type" and text:
                page.keyboard.type(text, delay=20)
            elif action == "key" and key in ("Enter", "Tab", "Escape", "Backspace", "ArrowDown", "ArrowUp", "Space"):
                page.keyboard.press(key)
            elif action == "scroll":
                page.mouse.wheel(0, y)
            page.wait_for_timeout(600)
        except Exception as e:
            log.info("auto apply view action failed: %s", e)

    def _shot(self) -> bytes:
        s = self.session
        if not s or "ctx" not in s:
            return (s or {}).get("shot", b"")
        try:
            s["shot"] = s["page"].screenshot(type="jpeg", quality=70)
        except Exception:
            pass
        return s["shot"]

    def _status(self) -> dict:
        s = self.session
        if not s:
            return {"state": "none"}
        return {k: s.get(k) for k in ("job_id", "job", "state", "message", "unknown", "filled", "log", "signed_in")} | {
            "url": s["page"].url if s.get("page") else ""}

    # public (any thread)
    def start(self, job_id: str) -> None:
        """Documents are made on their own thread (a local model can take minutes), then the browser takes over."""
        job = db.query_one("SELECT id, title, company, url, source FROM jobs WHERE id=%s", (job_id,))
        if not job:
            return
        self.call(self._close)
        placeholder = {"job_id": job_id, "job": {k: job[k] for k in ("id", "title", "company", "url")},
                       "state": "preparing", "message": "Getting your résumé and cover letter ready…", "log": [],
                       "touched": time.time(), "unknown": [], "filled": [], "fields": [], "shot": b""}
        self._sessions[users.schema()] = placeholder
        ctx = contextvars.copy_context()

        def prep():
            documents._reporter.set(lambda step: placeholder.update(message=f"Getting your documents ready: {step}…"))
            try:
                files = prepare_files(job_id)
            except Exception as e:
                placeholder.update(state="error", message=f"Couldn't make your résumé: {e}")
                return
            if self._sessions.get(users.schema()) is placeholder:      # not stopped meanwhile
                self.submit(self._go, job, files)

        threading.Thread(target=lambda: ctx.run(prep), name="apply-prepare", daemon=True).start()

    def answer(self, answers: dict, remember: set) -> None:
        self.submit(self._answer, answers, remember)

    def resume(self) -> None:
        self.submit(self._continue)

    def send(self) -> None:
        self.submit(self._submit)

    def view(self, action: str, **kw) -> None:
        self.call(self._mouse, action, **kw)

    def stop(self) -> None:
        self.call(self._close)

    def status(self) -> dict:
        try:
            return self.call(self._status, timeout=20)
        except concurrent.futures.TimeoutError:
            s = self.session or {}
            return {"state": s.get("state", "busy"), "message": s.get("message") or "Working…", "job_id": s.get("job_id"), "job": s.get("job"),
                    "unknown": [], "filled": s.get("filled", []), "log": s.get("log", [])}

    def screenshot(self) -> bytes:
        try:
            return self.call(self._shot, timeout=20)
        except concurrent.futures.TimeoutError:
            return (self.session or {}).get("shot", b"")


def prepare_files(job_id: str) -> dict:
    """Makes sure the job has a résumé (and a cover letter if your defaults ask for one) and writes them as Word
    files to upload. Returns {'resume': path, 'cover': path or None}."""
    if not documents.get_resume(job_id):
        documents.package(job_id)
    r = documents.get_resume(job_id)
    if not r:
        raise ValueError("No résumé for this job.")
    job = db.query_one("SELECT title, company FROM jobs WHERE id=%s", (job_id,))
    folder = users.data_dir() / "apply" / re.sub(r"[^A-Za-z0-9_.-]+", "_", job_id)[:80]
    folder.mkdir(parents=True, exist_ok=True)
    resume = folder / documents.filename("resume", job)
    resume.write_bytes(documents.resume_docx(r["resume"]))
    cover = None
    if r.get("cover_letter"):
        cover = folder / documents.filename("cover", job)
        cover.write_bytes(documents.text_docx("Cover letter", r["cover_letter"]))
    return {"resume": str(resume), "cover": str(cover) if cover else None}


manager = ApplyManager()
