"""Web UI: jobs, follow-ups, applications, run history and every setting (searches, sign-ins, Telegram)."""
from __future__ import annotations

import contextlib
import json
import os
import urllib.parse
import pathlib
import secrets
import time

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.templating import Jinja2Templates

from .. import db, gmail, notify, users
from ..browser import SITES
from ..logins import credentials, manager
from ..rules import slug
from ..worker import request_scan

HERE = pathlib.Path(__file__).parent
templates = Jinja2Templates(directory=str(HERE / "templates"))
COOKIE = "jf_session"
OPEN_PATHS = {"/healthz", "/login"}


async def auth(request: Request):
    """Every page needs a signed-in account (session cookie from /login). /api/* also takes an API key
    (X-Api-Key or Authorization: Bearer). The account found here scopes every query in the request."""
    users.current.set(None)
    request.state.user = None
    path = request.url.path
    if path in OPEN_PATHS:
        return
    key = request.headers.get("x-api-key") or request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if key:
        user = await run_in_threadpool(users.api_key_user, key)
        if not user:
            raise HTTPException(401, "That API key isn't valid (revoked, or the account is disabled).")
    else:
        user = await run_in_threadpool(users.session_user, request.cookies.get(COOKIE))
    if not user:
        if path.startswith("/api/"):
            raise HTTPException(401, "Log in, or send an API key in an X-Api-Key header.")
        target = path + (f"?{request.url.query}" if request.url.query else "")
        raise HTTPException(303, headers={"Location": "/login?next=" + urllib.parse.quote(target)})
    if path.startswith("/admin") and not user["is_admin"]:
        raise HTTPException(403, "Only admins can manage accounts.")
    users.current.set(user)
    request.state.user = user


@contextlib.asynccontextmanager
async def lifespan(_app):
    db.init_all()
    yield


app = FastAPI(title="Job Finder", dependencies=[Depends(auth)], lifespan=lifespan)


def back(request: Request, default: str = "/") -> RedirectResponse:
    return RedirectResponse(request.headers.get("referer") or default, status_code=303)


def render(request: Request, name: str, **ctx):
    last = db.query_one("SELECT * FROM runs ORDER BY id DESC LIMIT 1")
    open_f = db.query_one("SELECT count(*) n FROM followups WHERE status='open' AND kind <> 'rejection'")["n"]
    return templates.TemplateResponse(request, name, {"last_run": last, "open_followups": open_f,
                                                      "user": request.state.user, **ctx})


def lines(text: str) -> list[str]:
    return [l.strip() for l in (text or "").replace(",", "\n").split("\n") if l.strip()]


# ---- jobs --------------------------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def jobs(request: Request, status: str = "new", source: str = "", q: str = "", remote: str = "",
         min_pay: int = 0, sort: str = "found", show_paused: str = ""):
    where, params = ["status = %s"], [status]
    if source:
        where.append("source = %s"); params.append(source)
    if q:
        where.append("(title ILIKE %s OR company ILIKE %s OR description ILIKE %s)"); params += [f"%{q}%"] * 3
    if remote:
        where.append("remote")
    if min_pay:
        where.append("(salary_period = 'hourly' OR max_salary IS NULL OR max_salary >= %s)"); params.append(min_pay)
    if not show_paused:
        where.append("NOT paused")
    order = {"found": "found_at DESC", "posted": "posted_at DESC NULLS LAST", "pay": "max_salary DESC NULLS LAST"}.get(sort, "found_at DESC")
    rows = db.query(f"SELECT * FROM jobs WHERE {' AND '.join(where)} ORDER BY {order} LIMIT 300", params)
    counts = {r["status"]: r["n"] for r in db.query("SELECT status, count(*) n FROM jobs GROUP BY status")}
    return render(request, "jobs.html", jobs=rows, counts=counts,
                  f={"status": status, "source": source, "q": q, "remote": remote, "min_pay": min_pay, "sort": sort,
                     "show_paused": show_paused})


@app.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_detail(request: Request, job_id: str):
    job = db.query_one("SELECT * FROM jobs WHERE id=%s", (job_id,))
    if not job:
        raise HTTPException(404)
    return render(request, "job.html", job=job,
                  app_row=db.query_one("SELECT * FROM apps WHERE id=%s", (job_id,)))


@app.post("/jobs/{job_id}/status")
def set_job_status(request: Request, job_id: str, status: str = Form(...), notes: str = Form(None)):
    job = db.query_one("SELECT * FROM jobs WHERE id=%s", (job_id,))
    if not job:
        raise HTTPException(404)
    db.execute("UPDATE jobs SET prev_status=status, status=%s, status_at=now(), notes=COALESCE(%s, notes) WHERE id=%s",
               (status, notes, job_id))
    if status == "applied":
        db.execute("INSERT INTO apps (id, job_id, company, title) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                   (job_id, job_id, job["company"], job["title"]))
    return back(request)


# ---- follow-ups and applications ---------------------------------------------------------------------------
@app.get("/followups", response_class=HTMLResponse)
def followups(request: Request):
    open_rows = db.query("SELECT * FROM followups WHERE status='open' ORDER BY due_at NULLS LAST, received_at DESC")
    done_rows = db.query("SELECT * FROM followups WHERE status='done' ORDER BY received_at DESC LIMIT 60")
    return render(request, "followups.html", open_rows=open_rows, done_rows=done_rows, now_ts=time.time())


@app.post("/followups/{fid}/{action}")
def followup_action(request: Request, fid: str, action: str):
    if action == "done":
        db.execute("UPDATE followups SET status='done', done_at=now(), done_by='you' WHERE id=%s", (fid,))
    elif action == "reopen":
        db.execute("UPDATE followups SET status='open', done_at=NULL, done_by=NULL WHERE id=%s", (fid,))
    return back(request, "/followups")


@app.get("/apps", response_class=HTMLResponse)
def apps(request: Request):
    rows = db.query("SELECT a.*, j.url FROM apps a LEFT JOIN jobs j ON j.id = a.job_id ORDER BY a.applied_at DESC")
    return render(request, "apps.html", rows=rows)


@app.post("/apps/{app_id}")
def app_update(request: Request, app_id: str, stage: str = Form(...), notes: str = Form("")):
    db.execute("UPDATE apps SET stage=%s, stage_at=now(), notes=%s WHERE id=%s", (stage, notes, app_id))
    return back(request, "/apps")


@app.post("/apps")
def app_add(request: Request, company: str = Form(...), title: str = Form(...)):
    aid = f"manual--{slug(company)}--{slug(title)}"
    db.execute("INSERT INTO apps (id, company, title) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING", (aid, company, title))
    return back(request, "/apps")


# ---- runs ------------------------------------------------------------------------------------------------
@app.get("/runs", response_class=HTMLResponse)
def runs(request: Request):
    return render(request, "runs.html", runs=db.query("SELECT * FROM runs ORDER BY id DESC LIMIT 50"),
                  notes=db.query("SELECT * FROM notifications ORDER BY id DESC LIMIT 30"))


@app.post("/run")
def run_now(request: Request):
    request_scan("web")
    return back(request)


# ---- settings ------------------------------------------------------------------------------------------
@app.get("/settings", response_class=HTMLResponse)
def settings(request: Request, saved: str = ""):
    tg = db.get_setting("telegram")
    env_token = bool(users.is_env_owner() and os.environ.get("TELEGRAM_BOT_TOKEN"))
    token = tg.get("botToken") or ""
    tg["tokenHint"] = "set in .env" if env_token else (f"…{token[-6:]}" if token else "")
    logins = db.query("SELECT * FROM site_logins ORDER BY site")
    for r in logins:
        r["has_password"] = all(credentials(r["site"]))
    return render(request, "settings.html", saved=saved, crit=db.get_setting("criteria"),
                  sched=db.get_setting("schedule"), limits=db.get_setting("limits"), gm=db.get_setting("gmail"),
                  gmail_ok=gmail.available(), tg=tg, logins=logins,
                  searches=db.query("SELECT * FROM saved_searches ORDER BY site, name"),
                  watch=db.query("SELECT * FROM watch ORDER BY name"),
                  claude_key=bool(os.environ.get("ANTHROPIC_API_KEY")))


def done(section: str) -> RedirectResponse:
    return RedirectResponse(f"/settings?saved={section}#{section}", status_code=303)


@app.post("/settings/criteria")
def save_criteria(queries: str = Form(""), exclude_words: str = Form(""), exclude_companies: str = Form(""),
                  types: list[str] = Form([]), sources: list[str] = Form([]), country: str = Form("US"),
                  max_age_days: int = Form(7), remote_only: str = Form("")):
    crit = db.get_setting("criteria")
    crit.update({
        "queries": [l.strip() for l in (queries or "").split("\n") if l.strip()][:20],
        "excludeWords": lines(exclude_words), "excludeCompanies": lines(exclude_companies),
        "types": types or ["Full Time"], "country": country.strip() or "US", "maxAgeDays": max(1, max_age_days),
        "remoteOnly": bool(remote_only),
        "sources": {s: s in sources for s in ("himalayas", "linkedin", "indeed", "dice")},
    })
    db.set_setting("criteria", crit)
    return done("criteria")


@app.post("/settings/schedule")
def save_schedule(cron: str = Form(...), timezone: str = Form("America/New_York"),
                  linkedin_detail: int = Form(40), posting_checks: int = Form(40), detail_per_site: int = Form(15),
                  spacing: float = Form(1.5)):
    from croniter import croniter

    if not croniter.is_valid(cron.strip()):
        raise HTTPException(400, "That schedule isn't a valid cron expression (minute hour day month weekday).")
    db.set_setting("schedule", {"cron": cron.strip(), "timezone": timezone.strip()})
    db.update_setting("limits", linkedinDetailFetches=linkedin_detail, postingChecks=posting_checks,
                      detailFetchesPerSite=detail_per_site, linkedinSpacingSeconds=spacing)
    return done("schedule")


@app.post("/settings/gmail")
def save_gmail(enabled: str = Form(""), use_claude: str = Form(""), linkedin_senders: str = Form(""),
               indeed_senders: str = Form(""), dice_senders: str = Form(""), ats_domains: str = Form("")):
    db.update_setting("gmail", enabled=bool(enabled), useClaude=bool(use_claude), atsDomains=lines(ats_domains),
                      alertSenders={"linkedin": lines(linkedin_senders), "indeed": lines(indeed_senders),
                                    "dice": lines(dice_senders)})
    return done("gmail")


@app.post("/settings/telegram")
def save_telegram(enabled: str = Form(""), bot_token: str = Form(""), clear_token: str = Form(""),
                  chat_ids: str = Form(""), parse_mode: str = Form("HTML"), silent: str = Form(""),
                  disable_preview: str = Form(""), events: list[str] = Form([]), digest_min_pay: int = Form(0),
                  digest_max: int = Form(15), digest_remote: str = Form(""), quiet_enabled: str = Form(""),
                  quiet_start: str = Form("22:00"), quiet_end: str = Form("07:00"), quiet_mode: str = Form("defer"),
                  commands: str = Form("")):
    tg = db.get_setting("telegram")
    if clear_token:
        tg["botToken"] = ""
    elif bot_token.strip():
        tg["botToken"] = bot_token.strip()
    tg.update({
        "enabled": bool(enabled), "chatIds": lines(chat_ids), "parseMode": parse_mode, "silent": bool(silent),
        "disablePreview": bool(disable_preview), "commandsEnabled": bool(commands),
        "events": {k: k in events for k in tg["events"]},
        "digest": {"minPay": digest_min_pay, "maxListed": max(1, digest_max), "remoteOnly": bool(digest_remote)},
        "quietHours": {"enabled": bool(quiet_enabled), "start": quiet_start, "end": quiet_end, "mode": quiet_mode},
    })
    db.set_setting("telegram", tg)
    return done("telegram")


@app.post("/settings/telegram/test")
def telegram_test():
    try:
        notify.send_now("✅ Job Finder test message. Notifications are working.")
        return done("telegram-test-ok")
    except Exception as e:
        return RedirectResponse(f"/settings?saved=telegram-test-failed:{str(e)[:120]}#telegram", status_code=303)


@app.post("/settings/logins/{site}")
def save_login(site: str, enabled: str = Form(""), mode: str = Form("session")):
    db.execute("UPDATE site_logins SET enabled=%s, mode=%s WHERE site=%s", (bool(enabled), mode, site))
    return done("logins")


@app.post("/settings/searches")
def add_search(site: str = Form(...), name: str = Form(...), url: str = Form(...), use_login: str = Form(""),
               max_pages: int = Form(3)):
    db.execute("INSERT INTO saved_searches (site, name, url, use_login, max_pages) VALUES (%s,%s,%s,%s,%s)",
               (site, name.strip(), url.strip(), bool(use_login), max(1, min(max_pages, 10))))
    return done("searches")


@app.post("/settings/searches/{sid}")
def edit_search(sid: int, action: str = Form("save"), enabled: str = Form(""), use_login: str = Form(""),
                max_pages: int = Form(3), name: str = Form(None), url: str = Form(None)):
    if action == "delete":
        db.execute("DELETE FROM saved_searches WHERE id=%s", (sid,))
    else:
        db.execute("UPDATE saved_searches SET enabled=%s, use_login=%s, max_pages=%s, name=COALESCE(%s,name), "
                   "url=COALESCE(%s,url) WHERE id=%s", (bool(enabled), bool(use_login), max(1, min(max_pages, 10)), name, url, sid))
    return done("searches")


@app.post("/settings/watch")
def add_watch(name: str = Form(...), careers_url: str = Form("")):
    db.execute("INSERT INTO watch (id, name, careers_url) VALUES (%s,%s,%s) ON CONFLICT (id) DO UPDATE SET careers_url=EXCLUDED.careers_url",
               (slug(name), name.strip(), careers_url.strip()))
    return done("watch")


@app.post("/settings/watch/{wid}/delete")
def delete_watch(wid: str):
    db.execute("DELETE FROM watch WHERE id=%s", (wid,))
    return done("watch")


@app.get("/healthz")
def healthz():
    db.global_one("SELECT 1 AS ok")
    return {"ok": True}


# ---- logging in and out --------------------------------------------------------------------------------
def _client_ip(request: Request) -> str:
    return request.client.host if request.client else ""


def _safe_next(target: str) -> str:
    return target if target.startswith("/") and not target.startswith("//") and "\\" not in target else "/"


def _login_page(request: Request, msg: str = "", next_url: str = "/", status: int = 200):
    has_accounts = bool(db.global_one("SELECT 1 AS x FROM auth.users LIMIT 1"))
    return templates.TemplateResponse(request, "signin.html", {"msg": msg, "next": next_url, "has_accounts": has_accounts},
                                      status_code=status)


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, next: str = "/"):
    if users.session_user(request.cookies.get(COOKIE)):
        return RedirectResponse(_safe_next(next), status_code=303)
    return _login_page(request, next_url=_safe_next(next))


@app.post("/login")
def login_submit(request: Request, username: str = Form(""), password: str = Form(""), next: str = Form("/")):
    ip = _client_ip(request)
    if users.too_many_failures(username, ip):
        return _login_page(request, "Too many failed attempts. Wait 15 minutes and try again.", _safe_next(next), 429)
    user = users.authenticate(username, password, ip)
    if not user:
        return _login_page(request, "Wrong username or password.", _safe_next(next), 401)
    resp = RedirectResponse(_safe_next(next), status_code=303)
    secure = os.environ.get("COOKIE_SECURE", "").lower() in ("1", "true", "yes") or request.url.scheme == "https"
    resp.set_cookie(COOKIE, users.new_session(user["id"]), max_age=users.SESSION_DAYS * 86400,
                    httponly=True, samesite="lax", secure=secure, path="/")
    return resp


@app.post("/logout")
def logout(request: Request):
    users.end_session(request.cookies.get(COOKIE))
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE, path="/")
    return resp


# ---- your account: password and API keys -----------------------------------------------------------------
@app.get("/account", response_class=HTMLResponse)
def account(request: Request, msg: str = "", new_key: str = ""):
    u = request.state.user
    return render(request, "account.html", msg=msg, new_key=new_key, keys=users.list_api_keys(u["id"]),
                  env_owner=users.is_env_owner(), env_key=bool(os.environ.get("JOBFINDER_API_KEY")))


@app.post("/account/password")
def account_password(request: Request, current: str = Form(""), new: str = Form(""), confirm: str = Form("")):
    u = request.state.user
    if not users.authenticate(u["username"], current, _client_ip(request)):
        return account(request, msg="Your current password wasn't right.")
    if new != confirm:
        return account(request, msg="The new passwords don't match.")
    try:
        users.set_password(u["id"], new)
    except ValueError as e:
        return account(request, msg=str(e))
    resp = RedirectResponse("/login?next=/account", status_code=303)   # every session was signed out
    resp.delete_cookie(COOKIE, path="/")
    return resp


@app.post("/account/keys")
def account_key_create(request: Request, name: str = Form("")):
    key = users.create_api_key(request.state.user["id"], name)
    return account(request, msg="Key created. Copy it now: it won't be shown again.", new_key=key)


@app.post("/account/keys/{key_id}/revoke")
def account_key_revoke(request: Request, key_id: int):
    users.revoke_api_key(request.state.user["id"], key_id)
    return RedirectResponse("/account?msg=" + urllib.parse.quote("Key revoked."), status_code=303)


# ---- admin: accounts -----------------------------------------------------------------------------------------
@app.get("/admin/users", response_class=HTMLResponse)
def admin_users(request: Request, msg: str = ""):
    rows = users.list_users()
    env_name, _ = users.env_admin()
    for r in rows:
        r["env_admin"] = bool(env_name) and r["username"].lower() == env_name.lower()
    return render(request, "admin_users.html", rows=rows, msg=msg)


def _admin_done(msg: str) -> RedirectResponse:
    return RedirectResponse("/admin/users?msg=" + urllib.parse.quote(msg), status_code=303)


@app.post("/admin/users")
def admin_user_create(request: Request, username: str = Form(""), password: str = Form(""), is_admin: str = Form("")):
    try:
        u = users.create_user(username, password, is_admin=bool(is_admin))
    except ValueError as e:
        return _admin_done(str(e))
    return _admin_done(f"Created {u['username']}. They can log in now and set up their own job boards, Gmail and keys.")


@app.post("/admin/users/{uid}/{action}")
def admin_user_action(request: Request, uid: int, action: str, password: str = Form(""), confirm: str = Form("")):
    me = request.state.user
    target = users.get_user_by_id(uid)
    if not target:
        raise HTTPException(404)
    env_name, _ = users.env_admin()
    is_env = bool(env_name) and target["username"].lower() == env_name.lower()
    if uid == me["id"] and action in ("disable", "demote", "delete"):
        return _admin_done("You can't do that to your own account.")
    if is_env and action in ("disable", "demote", "delete"):
        return _admin_done(f"{target['username']} comes from ADMIN_USER in JobFinder.env; change it there instead.")
    try:
        if action == "password":
            users.set_password(uid, password)
            msg = f"Password changed for {target['username']}; their sessions were signed out."
        elif action in ("promote", "demote"):
            users.set_flags(uid, is_admin=action == "promote")
            msg = f"{target['username']} is {'now' if action == 'promote' else 'no longer'} an admin."
        elif action in ("disable", "enable"):
            users.set_flags(uid, disabled=action == "disable")
            msg = f"{target['username']} is {action}d" + (" (signed out, API keys stop working, no scans)." if action == "disable" else ".")
        elif action == "delete":
            if confirm != target["username"]:
                return _admin_done(f"Type {target['username']} in the box to delete that account.")
            users.delete_user(uid)
            msg = f"Deleted {target['username']} and all of its data."
        else:
            raise HTTPException(404)
    except ValueError as e:
        msg = str(e)
    return _admin_done(msg)


# ---- site sign-in pages (same steps as the API) ---------------------------------------------------------
def _site(site: str) -> str:
    if site not in SITES:
        raise HTTPException(404, f"Unknown site {site}. Use linkedin, indeed or dice.")
    return site


@app.get("/logins/{site}", response_class=HTMLResponse)
def login_page(request: Request, site: str, msg: str = ""):
    st = manager.status(_site(site))
    email, _ = credentials(site)
    return render(request, "login.html", site=site, st=st, msg=msg, env_email=email or "", ts=int(time.time()))


@app.post("/logins/{site}/{step}")
def login_step(site: str, step: str, email: str = Form(""), password: str = Form(""), code: str = Form(""),
               cookies: str = Form("")):
    _site(site)
    try:
        if step == "start":
            r = manager.start(site, email or None, password or None)
        elif step == "code":
            r = manager.code(site, code)
        elif step == "password":
            r = manager.password(site, password)
        elif step == "check":
            r = manager.check(site)
        elif step == "cookies":
            r = manager.import_cookies(site, cookies)
        elif step == "cancel":
            r = manager.cancel(site)
        else:
            raise HTTPException(404)
        msg = f"{r['state'].replace('_', ' ')}. {r.get('message', '')}".strip()
    except (ValueError, RuntimeError) as e:
        msg = str(e)
    return RedirectResponse(f"/logins/{site}?msg={urllib.parse.quote(msg[:300])}", status_code=303)


@app.get("/logins/{site}/screenshot")
def login_screenshot(site: str):
    png = manager.screenshot(_site(site))
    return Response(png, media_type="image/png") if png else Response(status_code=204)


# ---- Gmail connection pages ---------------------------------------------------------------------------
@app.get("/gmail", response_class=HTMLResponse)
def gmail_page(request: Request, msg: str = ""):
    url = None
    if gmail.has_client():
        try:
            url, _ = gmail.start_auth()
        except Exception as e:
            msg = msg or str(e)
    return render(request, "gmail.html", has_client=gmail.has_client(), connected=gmail.available(),
                  auth_url=url, msg=msg)


@app.post("/gmail/client")
def gmail_client(client_json: str = Form(...)):
    try:
        gmail.save_client(client_json)
        msg = "Client saved. Now open the Google link."
    except Exception as e:
        msg = f"Couldn't use that: {e}"
    return RedirectResponse(f"/gmail?msg={urllib.parse.quote(msg)}", status_code=303)


@app.post("/gmail/finish")
def gmail_finish(pasted: str = Form(...)):
    try:
        gmail.finish_auth(pasted)
        msg = "Gmail connected."
    except Exception as e:
        msg = f"That didn't work: {e}"
    return RedirectResponse(f"/gmail?msg={urllib.parse.quote(msg)}", status_code=303)


# ---- JSON API ----------------------------------------------------------------------------------------
@app.get("/api/status")
def api_status():
    run = db.query_one("SELECT * FROM runs ORDER BY id DESC LIMIT 1")
    f = db.query_one("SELECT count(*) FILTER (WHERE status='open' AND kind <> 'rejection') open, "
                     "count(*) FILTER (WHERE status='open' AND kind <> 'rejection' AND due_at < now()) overdue FROM followups")
    return {"last_run": run, "followups_open": f["open"], "followups_overdue": f["overdue"],
            "logins": list(db.query("SELECT site, enabled, mode, status, status_detail, last_ok_at FROM site_logins")),
            "gmail_connected": gmail.available()}


@app.post("/api/scan")
def api_scan():
    request_scan("api")
    return {"requested": True}


@app.get("/api/jobs")
def api_jobs(status: str = "new", limit: int = 50, source: str = ""):
    sql = "SELECT * FROM jobs WHERE status=%s" + (" AND source=%s" if source else "") + " ORDER BY found_at DESC LIMIT %s"
    return db.query(sql, (status, source, min(limit, 500)) if source else (status, min(limit, 500)))


@app.post("/api/jobs/{job_id}/status")
async def api_job_status(job_id: str, request: Request):
    body = await request.json()
    status = body.get("status")
    if status not in ("new", "saved", "applied", "hidden", "removed"):
        raise HTTPException(400, "status must be new, saved, applied, hidden or removed")
    job = db.query_one("SELECT * FROM jobs WHERE id=%s", (job_id,))
    if not job:
        raise HTTPException(404)
    db.execute("UPDATE jobs SET prev_status=status, status=%s, status_at=now() WHERE id=%s", (status, job_id))
    if status == "applied":
        db.execute("INSERT INTO apps (id, job_id, company, title) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                   (job_id, job_id, job["company"], job["title"]))
    return {"id": job_id, "status": status}


@app.get("/api/followups")
def api_followups(status: str = "open"):
    return db.query("SELECT * FROM followups WHERE status=%s ORDER BY due_at NULLS LAST, received_at DESC", (status,))


@app.get("/api/logins")
def api_logins():
    return [manager.status(s) for s in SITES]


@app.get("/api/logins/{site}")
def api_login_status(site: str):
    return manager.status(_site(site))


async def _json(request: Request) -> dict:
    try:
        return await request.json()
    except Exception:
        return {}


@app.post("/api/logins/{site}/start")
async def api_login_start(site: str, request: Request):
    body = await _json(request)
    try:
        return await run_in_threadpool(manager.start, _site(site), body.get("email"), body.get("password"))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/logins/{site}/code")
async def api_login_code(site: str, request: Request):
    body = await _json(request)
    if not body.get("code"):
        raise HTTPException(400, 'Send {"code": "123456"}')
    return await run_in_threadpool(manager.code, _site(site), str(body["code"]))


@app.post("/api/logins/{site}/password")
async def api_login_password(site: str, request: Request):
    body = await _json(request)
    if not body.get("password"):
        raise HTTPException(400, 'Send {"password": "..."}')
    return await run_in_threadpool(manager.password, _site(site), body["password"])


@app.post("/api/logins/{site}/check")
def api_login_check(site: str):
    return manager.check(_site(site))


@app.post("/api/logins/{site}/cancel")
def api_login_cancel(site: str):
    return manager.cancel(_site(site))


@app.post("/api/logins/{site}/cookies")
async def api_login_cookies(site: str, request: Request):
    text = (await request.body()).decode("utf-8", "replace")
    try:
        return await run_in_threadpool(manager.import_cookies, _site(site), text)
    except (ValueError, json.JSONDecodeError) as e:
        raise HTTPException(400, str(e))


@app.get("/api/logins/{site}/screenshot")
def api_login_screenshot(site: str):
    return login_screenshot(site)


@app.exception_handler(TimeoutError)
async def timeout_handler(request: Request, exc: TimeoutError):
    return JSONResponse({"state": "timeout", "message": "The site took too long to answer. Check the screenshot."}, 504)
