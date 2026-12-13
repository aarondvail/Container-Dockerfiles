"""One full scan: search every source, read alert emails, check stored postings, read replies, record, notify."""
from __future__ import annotations

import contextlib
import re
import datetime as dt
import traceback

import httpx

from . import db, fit, followups, geo, gmail, logins, notify
from .alerts import alert_name, parse_dice, parse_indeed, parse_linkedin
from .browser import Browsers, LoginInProgress
from .notify import esc
from .rules import keep, now
from . import pay
from .sources import dice, himalayas, indeed, linkedin
from .sources.base import Job, SiteBlocked, Throttle, http_client, log

INSERT = """
INSERT INTO jobs (id, title, company, company_slug, location, remote, min_salary, max_salary, currency, salary_period,
  seniority, employment_type, posted_at, found_at, url, categories, description, partial, source, status,
  paused, paused_at, alert_name, search_name, watched_company, dedupe_key, pay_source, logo_url, fit, fit_why)
VALUES (%(id)s, %(title)s, %(company)s, %(company_slug)s, %(location)s, %(remote)s, %(min_salary)s, %(max_salary)s,
  %(currency)s, %(salary_period)s, %(seniority)s, %(employment_type)s, %(posted_at)s, now(), %(url)s, %(categories)s,
  %(description)s, %(partial)s, %(source)s, 'new', %(paused)s, %(paused_at)s, %(alert_name)s, %(search_name)s,
  %(watched_company)s, %(dedupe)s, %(pay_source)s, %(logo_url)s, %(fit)s, %(fit_why)s)
ON CONFLICT (id) DO NOTHING
"""


class Scan:
    def __init__(self, trigger: str = "schedule", kind: str = "all"):
        """kind: 'jobs' = job sites only, 'email' = Gmail only (job-alert emails and replies), 'all' = both."""
        self.trigger = trigger
        self.kind = kind if kind in ("jobs", "email") else "all"
        self.crit = db.get_setting("criteria")
        self.limits = db.get_setting("limits")
        self.problems: list[str] = []
        self.stats = {"found": 0, "new": 0, "from_alerts": 0, "removed": 0, "paused": 0, "reopened": 0,
                      "by_source": {"Himalayas": 0, "LinkedIn": 0, "Indeed": 0, "Dice": 0},
                      "email_new": 0, "email_overdue": 0, "new_followups": [], "watched": [], "new_jobs": []}
        self.ids = {r["id"] for r in db.query("SELECT id FROM jobs")}
        self.keys = {r["dedupe_key"] for r in db.query("SELECT dedupe_key FROM jobs")}
        self.watch = db.query("SELECT * FROM watch ORDER BY name")
        self.candidates: list[Job] = []
        self.li_fetches = 0
        self.li_throttle = Throttle(float(self.limits.get("linkedinSpacingSeconds", 1.5)))
        self.signed_in: dict[str, bool] = {}

    # ---- helpers ---------------------------------------------------------------------------------
    def problem(self, text: str):
        text = text.splitlines()[0][:420] if text else text
        # Google API addresses only show "Login Required" when tapped in Telegram, so leave them out.
        text = re.sub(r"https?://\S*googleapis\.com\S*", "(Google API)", text or "")
        log.warning(text)
        if text not in self.problems:
            self.problems.append(text)

    def add(self, jobs: list[Job], origin: str, name: str | None = None, watched: str | None = None):
        self.stats["found"] += len(jobs)
        for j in jobs:
            j.origin = origin if j.origin == "phrase" else j.origin
            if name and not j.search_name and origin == "saved":
                j.search_name = name
            if watched:
                if watched.lower().split()[0] not in j.company.lower():
                    continue
                j.watched_company = watched
            self.candidates.append(j)

    def site_session(self, b: Browsers, site: str) -> bool:
        if site not in self.signed_in:
            try:
                ok, why = logins.ensure_session(b, site)
            except LoginInProgress:
                ok, why = False, "the login browser is open"
            except Exception as e:
                ok, why = False, f"session check failed ({e.__class__.__name__})"
            self.signed_in[site] = ok
            row = logins.login_rows().get(site, {})
            if not ok and row.get("enabled"):
                self.problem(f"{site.title()} sign-in isn't working ({why}), so its saved searches ran signed out or were skipped.")
                notify.notify("loginNeeded",
                              f"<b>{site.title()} needs you to sign in again</b>\n{esc(why)}\n"
                              f"Reply <code>/signin {site}</code> here (then <code>/code {site} 123456</code> if it asks), "
                              f"or open /logins/{site} in Job Finder.")
            # A bot check on the account page doesn't mean the sign-in is gone: search with it anyway
            # (signed-out searches only get blocked harder). The alert above still goes out.
            if not ok and "human check" in why:
                self.signed_in[site] = True
        return self.signed_in[site]

    # ---- sources -----------------------------------------------------------------------------------
    def run_himalayas(self):
        phrases = list(self.crit["queries"])
        watch_names = [w["name"] for w in self.watch]
        try:
            jobs, _ = himalayas.search(phrases, self.crit.get("country", "US"), self.limits["descriptionChars"])
            self.add(jobs, "phrase")
            for name in watch_names:
                wj, _ = himalayas.search([name], self.crit.get("country", "US"), self.limits["descriptionChars"])
                self.add(wj, "watch", watched=name)
        except SiteBlocked as e:
            self.problem(f"Himalayas was skipped: {e}.")

    def run_linkedin(self, b: Browsers, saved: list[dict]):
        with http_client() as client:
            try:
                if self.crit["sources"].get("linkedin"):
                    for phrase in self.crit["queries"]:
                        self.add(linkedin.guest_search(client, linkedin.phrase_params(phrase, self.crit), self.li_throttle), "phrase")
                    for w in self.watch:
                        params = linkedin.phrase_params(w["name"], self.crit)
                        params.pop("f_WT", None)
                        self.add(linkedin.guest_search(client, params, self.li_throttle), "watch", watched=w["name"])
            except (SiteBlocked, httpx.HTTPError) as e:
                self.problem(f"LinkedIn phrase searches stopped early: {e}.")
            for s in saved:
                try:
                    if s["use_login"] and self.site_session(b, "linkedin"):
                        page = b.page("linkedin", True)
                        try:
                            jobs = linkedin.signed_in_search(page, s["url"], s["max_pages"])
                        finally:
                            page.close()
                    else:
                        jobs = linkedin.guest_search(client, linkedin.params_from_url(s["url"]), self.li_throttle, s["max_pages"])
                    self.add(jobs, "saved", s["name"])
                    db.execute("UPDATE saved_searches SET last_run_at=now(), last_count=%s WHERE id=%s", (len(jobs), s["id"]))
                except Exception as e:
                    self.problem(f"LinkedIn saved search '{s['name']}' was skipped: {e.__class__.__name__}: {e}.")

    def run_browser_site(self, b: Browsers, site: str, saved: list[dict]):
        mod = indeed if site == "indeed" else dice
        urls = []
        # Phrase searches run signed in too when you've signed in to the site (Settings -> Site sign-ins):
        # signed-out browsing is what triggers most of Indeed's "human check" pages.
        use_site_login = bool(logins.login_rows().get(site, {}).get("enabled"))
        if self.crit["sources"].get(site):
            urls += [(mod.phrase_url(p, self.crit), "phrase", None, use_site_login, 2) for p in self.crit["queries"]]
        urls += [(indeed.with_sort_date(s["url"]) if site == "indeed" else s["url"], "saved", s, s["use_login"], s["max_pages"]) for s in saved]
        try:
            self._browser_site_urls(b, site, mod, urls)
        finally:
            b.release(site)            # free the saved sign-in for the sign-in page as soon as this site is done

    def _browser_site_urls(self, b: Browsers, site: str, mod, urls: list):
        anon_page = None
        blocked = {"anon": False, "login": False}
        for url, origin, s, use_login, pages in urls:
            login = bool(use_login and self.site_session(b, site))
            mode = "login" if login else "anon"
            if blocked[mode]:
                continue
            label = f"saved search '{s['name']}'" if s else "search"
            try:
                page = b.page(site, True) if login else (anon_page or b.page(None, False))
                if not login:
                    anon_page = page
                try:
                    jobs = mod.search_page(page, url, pages)
                    self.add(jobs, origin, s["name"] if s else None)
                    if s:
                        db.execute("UPDATE saved_searches SET last_run_at=now(), last_count=%s WHERE id=%s", (len(jobs), s["id"]))
                finally:
                    if login:
                        page.close()
            except SiteBlocked as e:
                blocked[mode] = True
                hint = ("" if login else f" Signed-out searches get these checks often; sign in to {site.title()} under "
                        f"Settings → Site sign-ins (importing your browser's cookies works) so searches run as you.")
                self.problem(f"{site.title()} ({'signed in' if login else 'signed out'}) was skipped for the rest of this run: "
                             f"{re.sub(r'https?://', '', str(e))}.{hint}")
            except LoginInProgress:
                self.problem(f"{site.title()} signed-in searches were skipped because the login browser is open.")
            except Exception as e:
                self.problem(f"{site.title()} {label} failed: {e.__class__.__name__}: {str(e).splitlines()[0][:140]}")

    def run_alerts(self):
        cfg = db.get_setting("gmail")
        if not cfg.get("enabled") or not gmail.available():
            return
        svc = gmail.service()
        since = cfg.get("lastAlertScanAt")
        since_dt = dt.datetime.fromisoformat(since) - dt.timedelta(days=1) if since else now() - dt.timedelta(days=2)
        senders = cfg["alertSenders"]
        frm = " OR ".join(f"from:{a}" for v in senders.values() for a in v)
        for tid in gmail.search_ids(svc, f"after:{gmail.gmail_date(since_dt)} ({frm})", 100):
            for m in gmail.get_thread(svc, tid)["messages"]:
                addr = m["from_addr"]
                name = alert_name(m["subject"], m["body"])
                if addr in senders.get("linkedin", []):
                    jobs = parse_linkedin(m["body"], name)
                elif addr in senders.get("indeed", []):
                    jobs = parse_indeed(m["body"], name, m["date"])
                elif addr in senders.get("dice", []):
                    jobs = parse_dice(m["body"], name, m["date"])
                else:
                    continue
                for j in jobs:
                    j.posted_at = j.posted_at or m["date"]
                self.add(jobs, "alert")
        db.update_setting("gmail", lastAlertScanAt=now().isoformat())

    # ---- filter, enrich, store ---------------------------------------------------------------------
    def select(self) -> list[Job]:
        out, seen_ids, seen_keys = [], set(self.ids), set(self.keys)
        for j in self.candidates:
            if j.id in seen_ids and j.logo_url:        # a known job: fill in its logo if it had none
                db.execute("UPDATE jobs SET logo_url=%s WHERE id=%s AND logo_url IS NULL", (j.logo_url, j.id))
            if j.id in seen_ids or j.dedupe in seen_keys:
                if j.source == "Indeed" and j.site_ref:  # upgrade old search-link urls to viewjob links
                    db.execute("UPDATE jobs SET url=%s WHERE id=%s AND url LIKE 'https://www.indeed.com/jobs?q=%%'",
                               (j.url, j.id))
                continue
            require_family = j.origin in ("phrase", "watch")
            ok, _ = keep(j, self.crit, require_family)
            if not ok:
                continue
            seen_ids.add(j.id)
            seen_keys.add(j.dedupe)
            out.append(j)
        return out

    def enrich(self, jobs: list[Job], b: Browsers):
        limit = int(self.limits.get("linkedinDetailFetches", 40))
        with http_client() as client:
            for j in [j for j in jobs if j.source == "LinkedIn" and j.site_ref]:
                if self.li_fetches >= limit:
                    break
                try:
                    info = linkedin.fetch_posting(client, j.site_ref, self.li_throttle, self.limits["descriptionChars"])
                    self.li_fetches += 1
                    linkedin.apply_posting(j, info)
                except SiteBlocked as e:
                    self.problem(f"LinkedIn stopped answering job-page requests ({e}); some roles were saved without descriptions.")
                    break
        per_site = int(self.limits.get("detailFetchesPerSite", 15))
        for site, mod in (("Dice", dice),):          # Indeed's pages aren't opened (see run)
            todo = [j for j in jobs if j.source == site and j.partial][:per_site]
            if not todo:
                continue
            page = b.page(None, False)
            try:
                for j in todo:
                    mod.fetch_details(page, j, self.limits["descriptionChars"])
            except SiteBlocked as e:
                self.problem(f"{site} job pages showed a check ({e}); remaining {site} roles keep their short snippets.")
            except Exception as e:
                log.info("%s details failed: %s", site, e)
            finally:
                page.close()

    def store(self, jobs: list[Job]):
        ctx = fit.context()
        for j in jobs:
            if j.closed:
                continue
            pay_source = pay.fill(j)
            fit.fill(j, ctx)
            row = {**j.__dict__, "company_slug": j.company_slug, "dedupe": j.dedupe,
                   "paused_at": now() if j.paused else None, "pay_source": pay_source}
            if db.execute(INSERT, row):
                self.stats["new"] += 1
                self.stats["by_source"][j.source] = self.stats["by_source"].get(j.source, 0) + 1
                if j.origin == "alert":
                    self.stats["from_alerts"] += 1
                if j.watched_company or any(w["name"].lower().split()[0] in j.company.lower() for w in self.watch):
                    self.stats["watched"].append(j)
                self.stats["new_jobs"].append(j)

    def himalayas_links(self, b: Browsers, limit: int = 25):
        """Swaps Himalayas links for the employer's own application link (needs your Himalayas sign-in)."""
        if not logins.login_rows().get("himalayas", {}).get("enabled"):
            return
        rows = db.query("""SELECT id, url FROM jobs WHERE source='Himalayas' AND board_url IS NULL
                             AND url LIKE 'https://himalayas.app/%%' AND status IN ('new','saved')
                             AND (link_checked_at IS NULL OR link_checked_at < now() - interval '3 days')
                           ORDER BY fit DESC NULLS LAST, found_at DESC LIMIT %s""", (limit,))
        if not rows:
            return
        try:
            ctx = b.signed_in("himalayas")
            page = ctx.new_page()
            cookies = ctx.cookies()
        except LoginInProgress:
            return
        found = 0
        use_browser = True
        try:
            for r in rows:
                try:
                    link, why = himalayas.employer_link_http(r["url"], cookies)      # a plain request first
                    if not link and why in ("none", "blocked") and use_browser:
                        link, why = himalayas.employer_link(page, r["url"])
                except Exception as e:
                    log.info("Himalayas apply link for %s: %s", r["id"], e)
                    continue
                if why == "blocked":
                    self.problem("Himalayas showed its human check, so some Himalayas jobs still have Himalayas links. "
                                 "Job Finder doesn't try to get past it: open such a job and paste the employer's "
                                 "Apply link (the box on the job's page).")
                    break
                if why == "signed_out":
                    self.problem("Himalayas jobs keep their Himalayas link: your Himalayas sign-in has ended. Sign in again "
                                 "under Settings → Site sign-ins (importing your browser's cookies works).")
                    break
                if link:
                    db.execute("UPDATE jobs SET board_url=url, url=%s, link_checked_at=now() WHERE id=%s", (link, r["id"]))
                    found += 1
                else:
                    db.execute("UPDATE jobs SET link_checked_at=now() WHERE id=%s", (r["id"],))
        finally:
            with contextlib.suppress(Exception):
                page.close()
            b.release("himalayas")
        log.info("Himalayas: employer links for %d of %d jobs", found, len(rows))

    # ---- stored postings ------------------------------------------------------------------------
    def check_postings(self, b: Browsers):
        limit = int(self.limits.get("postingChecks", 40))
        rows = db.query(
            """SELECT id, COALESCE(board_url, url) AS url, source, status, paused, paused_at FROM jobs
               WHERE status IN ('new','saved','applied') AND source IN ('LinkedIn','Himalayas','Dice')
                 AND (paused OR last_checked_at IS NULL OR last_checked_at < now() - interval '20 hours')
               ORDER BY paused DESC, last_checked_at NULLS FIRST LIMIT %s""", (limit,))
        him_blocked = False
        dice_page = None
        with http_client() as client:
            him_throttle = Throttle(1.0)
            for r in rows:
                try:
                    if r["source"] == "LinkedIn":
                        jid = r["id"].split("--")[1]
                        state = linkedin.fetch_posting(client, jid, self.li_throttle).get("state", "unknown")
                    elif r["source"] == "Himalayas":
                        if him_blocked:
                            continue
                        state = himalayas.check_posting(client, r["url"], him_throttle)
                    else:
                        dice_page = dice_page or b.page(None, False)
                        state = dice.check_posting(dice_page, r["url"])
                except SiteBlocked as e:
                    if r["source"] == "Himalayas":
                        him_blocked = True
                        self.problem("Himalayas job pages showed a human check, so Himalayas postings weren't checked.")
                        continue
                    self.problem(f"Posting checks stopped early: {e}.")
                    break
                if state == "paused":
                    db.execute("UPDATE jobs SET paused=TRUE, paused_at=COALESCE(paused_at, now()), last_checked_at=now() WHERE id=%s", (r["id"],))
                    if not r["paused"]:
                        self.stats["paused"] += 1
                elif state == "gone":
                    db.execute("UPDATE jobs SET prev_status=status, status='removed', removed_at=now(), last_checked_at=now(), paused=FALSE WHERE id=%s", (r["id"],))
                    self.stats["removed"] += 1
                elif state == "open":
                    if r["paused"]:
                        db.execute("UPDATE jobs SET paused=FALSE, paused_at=NULL, last_checked_at=now() WHERE id=%s", (r["id"],))
                        self.stats["reopened"] += 1
                    else:
                        db.execute("UPDATE jobs SET last_checked_at=now() WHERE id=%s", (r["id"],))
        if dice_page:
            dice_page.close()

    # ---- run ---------------------------------------------------------------------------------------
    def run(self) -> dict:
        label = self.trigger if self.kind == "all" else f"{self.trigger} ({'job sites' if self.kind == 'jobs' else 'Gmail'})"
        run_id = db.query_one("INSERT INTO runs (trigger) VALUES (%s) RETURNING id", (label,))["id"]
        do_jobs, do_email = self.kind in ("all", "jobs"), self.kind in ("all", "email")
        last = db.query_one("SELECT started_at FROM runs WHERE id < %s AND finished_at IS NOT NULL ORDER BY id DESC LIMIT 1", (run_id,))
        saved = db.query("SELECT * FROM saved_searches WHERE enabled ORDER BY id")
        by_site = {s: [x for x in saved if x["site"] == s] for s in ("linkedin", "indeed", "dice")}
        steps = []
        with Browsers() as b:
            if do_jobs and self.crit["sources"].get("himalayas"):
                steps.append(("Himalayas", self.run_himalayas))
            if do_jobs:
                steps.append(("LinkedIn", lambda: self.run_linkedin(b, by_site["linkedin"])))
            # Indeed isn't scanned: its Cloudflare check turns automated browsers away, so Indeed jobs come from its
            # job-alert emails instead (read with Gmail below). See "Indeed job alerts" at the bottom of Settings.
            if do_jobs and (self.crit["sources"].get("dice") or by_site["dice"]):
                steps.append(("Dice", lambda: self.run_browser_site(b, "dice", by_site["dice"])))
            if do_email:
                steps.append(("Job-alert emails", self.run_alerts))
            for name, fn in steps:
                try:
                    fn()
                except Exception as e:
                    log.debug("%s failed: %s", name, traceback.format_exc())
                    self.problem(f"{name} failed: {e}" if isinstance(e, gmail.GmailError)
                                 else f"{name} failed: {e.__class__.__name__}: {str(e)[:160]}")
            try:
                pay.backfill()     # stored jobs from before pay was read from descriptions (once each)
            except Exception as e:
                log.warning("pay backfill failed: %s", e)
            with contextlib.suppress(Exception):
                fit.refresh()      # scores for stored jobs (all of them again if your profile or criteria changed)
            try:
                chosen = self.select()
                self.enrich(chosen, b)
                self.store(chosen)
                with contextlib.suppress(Exception):
                    geo.refresh(online=True)   # miles from home for onsite/hybrid jobs (Profile -> Commute)
                if do_jobs:
                    self.himalayas_links(b)
            except Exception as e:
                log.error(traceback.format_exc())
                self.problem(f"Saving new roles failed: {e}")
            if do_jobs:
                with contextlib.suppress(Exception):
                    self.check_postings(b)
        if do_email:
            try:
                followups.scan(self.stats, self.problems)
            except Exception as e:
                log.error(traceback.format_exc())
                self.problem(f"Checking replies in Gmail failed: {e}" if isinstance(e, gmail.GmailError)
                             else f"Checking replies in Gmail failed: {e.__class__.__name__}: {str(e)[:160]}")
        since = last["started_at"] if last else now() - dt.timedelta(days=1)
        overdue_now = db.query(
            "SELECT company, action, summary, due_at FROM followups WHERE status='open' AND kind <> 'rejection' "
            "AND due_at < now() AND due_at >= %s", (since,))
        self.stats["email_overdue"] = db.query_one(
            "SELECT count(*) n FROM followups WHERE status='open' AND kind <> 'rejection' AND due_at < now()")["n"]
        s = self.stats
        db.execute(
            """UPDATE runs SET finished_at=now(), found=%s, new_jobs=%s, from_alerts=%s, removed=%s, paused=%s,
               reopened=%s, by_source=%s, email_new=%s, email_overdue=%s, problems=%s WHERE id=%s""",
            (s["found"], s["new"], s["from_alerts"], s["removed"], s["paused"], s["reopened"], db.Json(s["by_source"]),
             s["email_new"], s["email_overdue"], db.Json(self.problems), run_id))
        self.send_notifications(overdue_now)
        return {**s, "problems": self.problems}

    def send_notifications(self, overdue_now):
        s = self.stats
        if s["new_followups"]:
            lines = []
            for f in s["new_followups"]:
                due = f" – reply by {f['due']:%a %b %d}" if f.get("due") else ""
                lines.append(f"<b>{esc(f['company'])}</b> ({f['kind']}): {esc(f['summary'])}{due}")
            notify.notify("followupNew", "📬 <b>New follow-ups</b>\n" + "\n".join(lines))
        if s.get("rejections"):
            notify.notify("rejections", "Not moving forward: " + ", ".join(esc(c) for c in s["rejections"]))
        if overdue_now:
            notify.notify("followupOverdue", "⏰ <b>Now overdue</b>\n" + "\n".join(
                f"<b>{esc(r['company'])}</b>: {esc(r['action'] or r['summary'])}" for r in overdue_now))
        floor = pay.settings()
        near = geo.settings()
        home = geo.home_point(near, online=False) if geo.active(near) else None

        def wanted(j):                     # the same pay floor and commute radius as the Jobs list
            return pay.passes(j, floor) and geo.passes(j, near, home)

        watched = [j for j in s["watched"] if wanted(j)]
        if watched:
            notify.notify("watchedCompany", "⭐ <b>New roles at watched companies</b>\n" + "\n".join(
                f"• <a href=\"{esc(j.url)}\">{esc(j.title)}</a> – {esc(j.company)}" for j in watched))
        cfg = notify.config()
        dg = cfg.get("digest", {})
        picks = [j for j in s["new_jobs"]
                 if wanted(j) and (not dg.get("remoteOnly") or j.remote)
                 and (not dg.get("minPay") or (j.max_salary or 0) >= dg["minPay"] or j.salary_period == "hourly")]
        if picks:
            shown = picks[: int(dg.get("maxListed", 15))]
            more = len(picks) - len(shown)
            notify.notify("newJobsDigest", f"🆕 <b>{len(picks)} new roles</b>\n" + "\n".join(
                f"• <a href=\"{esc(j.url)}\">{esc(j.title)}</a> – {esc(j.company)}"
                + (f" (${j.max_salary:,.0f}{'/hr' if j.salary_period == 'hourly' else ''})" if j.max_salary else "")
                for j in shown) + (f"\n…and {more} more" if more > 0 else ""))
        if self.problems:
            notify.notify("runProblems", "⚠️ <b>Scan problems</b>\n" + "\n".join(f"• {esc(p)}" for p in self.problems))


def run_scan(trigger: str = "schedule", kind: str = "all") -> dict:
    return Scan(trigger, kind).run()
