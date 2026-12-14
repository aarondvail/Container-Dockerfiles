"""Web UI: jobs, follow-ups, applications, run history and every setting (searches, sign-ins, Telegram)."""
from __future__ import annotations

import contextlib
import json
import re
import os
import urllib.parse
import pathlib
import secrets
import time

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import ai, apply, clock, db, documents, fit, geo, gmail, notify, pay, prep, users, vault
from ..browser import SITES
from ..logins import credentials, forget_credentials, manager, save_credentials, saved_credentials
from ..rules import slug
from ..worker import request_scan

HERE = pathlib.Path(__file__).parent
templates = Jinja2Templates(directory=str(HERE / "templates"))
templates.env.filters["when"] = clock.fmt          # {{ t|when('%b %d %H:%M') }} -> "Dec 11 06:31 EST"
templates.env.globals["clock"] = clock


def _money(v) -> str:
    """$160k, $162.5k, $75 (hourly rates stay as dollars)."""
    if v is None:
        return ""
    v = float(v)
    if v < 1000:
        return f"${v:,.0f}" if v == int(v) else f"${v:,.2f}"
    k = v / 1000
    return f"${k:,.0f}k" if abs(k - round(k)) < 0.05 else f"${k:,.1f}k"


templates.env.filters["money"] = _money


def _place(loc: str) -> str:
    """'Tampa-St. Petersburg-Clearwater Metropolitan Area' -> 'Tampa-St. Petersburg-Clearwater'; drops '(Hybrid)'."""
    import re

    t = re.sub(r"\((hybrid|on-?site|remote|in office)\)", "", loc or "", flags=re.I)
    t = re.sub(r"^greater\s+|\s+(metropolitan|metro)?\s*area$|,\s*united states$", "", t.strip(), flags=re.I)
    return t.strip(" ,") or (loc or "")


templates.env.filters["place"] = _place
COOKIE = "jf_session"
OPEN_PATHS = {"/healthz", "/login", "/signup"}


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
# Logo and icons. Mounted apps skip the auth dependency, so the login page can show them.
app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")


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
         min_pay: str = "", sort: str = "found", show_paused: str = "", show_below: str = "", min_fit: str = "",
         show_far: str = "", partial: str = ""):
    min_pay = int(min_pay) if min_pay.strip().isdigit() else 0     # empty boxes arrive as "" from the plain form
    min_fit = int(min_fit) if min_fit.strip().isdigit() else 0
    fit.refresh()                      # only does work when there are unscored jobs or your profile changed
    geo.refresh()                      # distances from the bundled town list (online lookups happen during scans)
    if not request.query_params:       # a fresh visit: start from your defaults (Profile -> Jobs list defaults)
        d = list_defaults()
        sort, min_fit, remote, source = d["sort"], d["minFit"], "1" if d["remote"] else "", d["source"]
    where, params = ["status = %s"], [status]
    if min_fit:
        where.append("fit >= %s"); params.append(min_fit)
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
    ps = pay.settings()
    pay_sql, pay_params = pay.sql_filter(ps)
    below = 0
    if pay.floor(ps) is not None:
        below = db.query_one(f"SELECT count(*) n FROM jobs WHERE {' AND '.join(where)} AND NOT {pay_sql}",
                             params + pay_params)["n"]
        if not show_below:
            where.append(pay_sql); params += pay_params
    gs = geo.settings()
    far = 0
    if geo.active(gs):
        geo_sql, geo_params = geo.sql_filter(gs)
        far = db.query_one(f"SELECT count(*) n FROM jobs WHERE {' AND '.join(where)} AND NOT {geo_sql}",
                           params + geo_params)["n"]
        if not show_far:
            where.append(geo_sql); params += geo_params
    order = {"found": "found_at DESC", "posted": "posted_at DESC NULLS LAST", "fit": "fit DESC NULLS LAST, found_at DESC",
             "pay": "(CASE WHEN salary_period='hourly' THEN max_salary*2080 ELSE max_salary END) DESC NULLS LAST"}.get(sort, "found_at DESC")
    rows = db.query(f"SELECT * FROM jobs WHERE {' AND '.join(where)} ORDER BY {order} LIMIT 300", params)
    docs = _docs_state([r["id"] for r in rows])
    counts = {r["status"]: r["n"] for r in db.query("SELECT status, count(*) n FROM jobs GROUP BY status")}
    ctx = dict(jobs=rows, counts=counts, below=below, pay_floor=pay.floor(ps), pay_cfg=ps, fit_label=fit.label,
               far=far, geo_cfg=gs, geo_on=geo.active(gs), sorts=SORTS, docs=docs,
               f={"status": status, "source": source, "q": q, "remote": remote, "min_pay": min_pay, "sort": sort,
                  "show_paused": show_paused, "show_below": show_below, "min_fit": min_fit, "show_far": show_far})
    ctx["prep"] = prep.status()
    if partial:                        # live filtering: just the results, swapped in by the page's script
        return templates.TemplateResponse(request, "_job_rows.html", ctx)
    return render(request, "jobs.html", **ctx)


def _docs_state(ids: list[str]) -> dict:
    """job id -> {state: running | done | error | none, error, resume, cover} for the Jobs list."""
    if not ids:
        return {}
    have = {r["job_id"]: r for r in db.query("SELECT job_id, (cover_letter <> '') AS cover FROM resumes "
                                             "WHERE job_id = ANY(%s)", (ids,))}
    out = {}
    for i in ids:
        t = documents.task(i, "package") or {}
        out[i] = {"state": t.get("state") or ("done" if i in have else "none"), "error": t.get("error", ""),
                  "step": t.get("step", "") if t.get("state") == "running" else "",
                  "resume": i in have, "cover": bool(have.get(i, {}).get("cover"))}
    return out


@app.post("/jobs/{job_id}/package")
def job_package(request: Request, job_id: str):
    """Résumé (and cover letter) for this job the way Profile -> Résumé and cover letter defaults say."""
    if not db.query_one("SELECT 1 AS x FROM jobs WHERE id=%s", (job_id,)):
        raise HTTPException(404)
    if not documents.has_profile():
        msg = "Fill in your Profile first: résumés start from it."
        if "json" in request.headers.get("accept", ""):
            return JSONResponse({"state": "error", "error": msg}, status_code=400)
        return _job_done(job_id, msg)
    documents.start(job_id, "package")
    if "json" in request.headers.get("accept", ""):
        return _docs_state([job_id])[job_id]
    return _job_done(job_id, "Writing your résumé and cover letter. This page updates when they're ready.")


@app.post("/prep/start")
def prep_start(request: Request):
    """Runs the Overnight preparation queue now (one job at a time, best fit first)."""
    prep.start_now()
    prep.tick()                        # the first job starts straight away; the scheduler starts the rest
    return back(request)


@app.post("/prep/stop")
def prep_stop(request: Request):
    prep.stop_now()                    # the job being written finishes; no new one starts
    return back(request)


@app.get("/prep-panel", response_class=HTMLResponse)
def prep_panel(request: Request):
    return templates.TemplateResponse(request, "_prep_panel.html", {"prep": prep.status()})


@app.get("/docs-status")
def docs_status(ids: str = ""):
    return _docs_state([i for i in ids.split(",") if i][:300])


# ---- Auto apply ---------------------------------------------------------------------------------------------
@app.post("/jobs/{job_id}/apply-link")
def job_apply_link(job_id: str, link: str = Form(""), then: str = Form("")):
    """The employer's own application link for a job board posting (Himalayas): pasted from your own browser."""
    job = db.query_one("SELECT id, url, board_url FROM jobs WHERE id=%s", (job_id,))
    if not job:
        raise HTTPException(404)
    link = link.strip()
    if not re.match(r"^https?://", link) or "himalayas.app/" in link:
        msg = "That isn't the employer's link: paste the address the Apply button on Himalayas takes you to."
        target = f"/apply/{urllib.parse.quote(job_id)}" if then == "apply" else f"/jobs/{urllib.parse.quote(job_id)}"
        return RedirectResponse(f"{target}?msg={urllib.parse.quote(msg)}", status_code=303)
    db.execute("UPDATE jobs SET board_url=COALESCE(board_url, url), url=%s, link_checked_at=now() WHERE id=%s",
               (link, job_id))
    if then == "apply":
        apply.manager.start(job_id)                     # straight on with Auto apply, now at the employer's site
        return RedirectResponse(f"/apply/{urllib.parse.quote(job_id)}", status_code=303)
    return _job_done(job_id, "Saved the employer's application link.", "top")


@app.get("/profile/answers", response_class=HTMLResponse)
def learned_page(request: Request, msg: str = ""):
    return render(request, "learned.html", rows=apply.learned_rows(), msg=msg)


@app.post("/profile/answers")
async def learned_save(request: Request):
    form = await request.form()
    changed = 0
    for k, key in form.items():
        if not k.startswith("key-"):
            continue
        i = k[4:]
        if form.get(f"del-{i}"):
            db.execute("DELETE FROM learned_answers WHERE key=%s", (key,))
            changed += 1
            continue
        ans = str(form.get(f"ans-{i}") or "").strip()
        row = db.query_one("SELECT answer FROM learned_answers WHERE key=%s", (key,))
        if row is not None and (row["answer"] or "") != ans:
            db.execute("UPDATE learned_answers SET answer=%s, answered_at=CASE WHEN %s IS NULL THEN NULL ELSE now() END "
                       "WHERE key=%s", (ans or None, ans or None, key))
            changed += 1
    return RedirectResponse(f"/profile/answers?msg=Saved ({changed} changed).", status_code=303)



@app.get("/apply/{job_id}", response_class=HTMLResponse)
def apply_page(request: Request, job_id: str):
    job = db.query_one("SELECT * FROM jobs WHERE id=%s", (job_id,))
    if not job:
        raise HTTPException(404)
    st = apply.manager.status()
    return render(request, "apply.html", job=job, st=st, mine=st.get("job_id") == job_id,
                  has_profile=documents.has_profile(), doc_defaults=documents.doc_defaults())


@app.post("/apply/{job_id}/start")
def apply_start(job_id: str):
    if not db.query_one("SELECT 1 AS x FROM jobs WHERE id=%s", (job_id,)):
        raise HTTPException(404)
    if not documents.has_profile():
        return RedirectResponse(f"/apply/{urllib.parse.quote(job_id)}?msg=profile", status_code=303)
    apply.manager.start(job_id)
    return RedirectResponse(f"/apply/{urllib.parse.quote(job_id)}", status_code=303)


@app.get("/apply-status")
def apply_status():
    return apply.manager.status()


@app.get("/apply-view.jpg")
def apply_view():
    data = apply.manager.screenshot()
    if not data:
        raise HTTPException(404)
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/apply-control/{action}")
async def apply_control(request: Request, action: str):
    """The page's buttons and the browser view: answer, continue, submit, stop, click, type, key, scroll."""
    form = await request.form()
    m = apply.manager
    if action == "answer":
        answers = {k[4:]: str(v).strip() for k, v in form.items() if k.startswith("ans-")}
        remember = {k[4:] for k, v in form.items() if k.startswith("rem-") and v}
        m.answer(answers, remember)
    elif action == "continue":
        m.resume()
    elif action == "submit":
        m.send()
    elif action == "stop":
        await run_in_threadpool(m.stop)
    elif action in ("click", "type", "key", "scroll"):
        def num(k):
            try:
                return float(form.get(k) or 0)
            except ValueError:
                return 0.0
        await run_in_threadpool(m.view, action, x=num("x"), y=num("y"), text=str(form.get("text") or "")[:2000],
                                key=str(form.get("key") or ""))
    else:
        raise HTTPException(404)
    if "json" in request.headers.get("accept", ""):
        return {"ok": True}
    return back(request)


@app.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_detail(request: Request, job_id: str):
    job = db.query_one("SELECT * FROM jobs WHERE id=%s", (job_id,))
    if not job:
        raise HTTPException(404)
    tasks = {k: documents.task(job_id, k) for k in ("resume", "cover", "kit", "package")}
    running = any(t and t["state"] == "running" for t in tasks.values())
    return render(request, "job.html", job=job, fit_label=fit.label, app_row=db.query_one("SELECT * FROM apps WHERE id=%s", (job_id,)),
                  res=documents.get_resume(job_id), kit=documents.get_kit(job_id), tasks=tasks, running=running,
                  has_profile=documents.has_profile(), ai=ai.describe(), msg=request.query_params.get("msg", ""))


# ---- profile, tailored résumés, cover letters, application kits ----------------------------------------------
def _lines(text: str) -> list[str]:
    return [l.strip() for l in (text or "").splitlines() if l.strip()]


def _csv(text: str) -> list[str]:
    return [x.strip() for x in (text or "").split(",") if x.strip()]


def _groups(text: str) -> list[dict]:
    out = []
    for line in _lines(text):
        group, _, items = line.partition(":")
        out.append({"group": group.strip(), "items": _csv(items)} if items else {"group": "Skills", "items": _csv(group)})
    return out


def _indexed(form, prefix: str, fields: tuple[str, ...]) -> list[dict]:
    """Rows posted as <prefix>-<n>-<field>; rows ticked <prefix>-<n>-remove are dropped."""
    idx = sorted({int(k.split("-")[1]) for k in form.keys() if k.startswith(prefix + "-") and k.split("-")[1].isdigit()})
    rows = []
    for i in idx:
        if form.get(f"{prefix}-{i}-remove"):
            continue
        rows.append({f: (form.get(f"{prefix}-{i}-{f}") or "").strip() for f in fields})
    return rows


def _year(v):
    try:
        return int(str(v).strip()) if str(v).strip() else None
    except ValueError:
        return None


SORTS = {"found": "Newest found", "posted": "Newest posted", "fit": "Best fit", "pay": "Highest pay"}
SOURCES = ["LinkedIn", "Indeed", "Dice", "Himalayas"]


def list_defaults(p: dict | None = None) -> dict:
    """How the Jobs list starts out (Profile -> Jobs list defaults)."""
    d = ((p if p is not None else documents.get_profile()).get("listDefaults")) or {}
    try:
        min_fit = int(d.get("minFit") or 0)
    except (TypeError, ValueError):
        min_fit = 0
    return {"sort": d.get("sort") if d.get("sort") in SORTS else "found",
            "minFit": min_fit if min_fit in (0, 40, 60, 80) else 0,
            "remote": bool(d.get("remote")), "source": d.get("source") if d.get("source") in SOURCES else ""}


def _logins() -> list[dict]:
    """This account's job-site sign-ins (Profile -> Site sign-ins)."""
    rows = db.query("SELECT * FROM site_logins ORDER BY site")
    creds = saved_credentials()
    for r in rows:
        r["has_password"] = all(credentials(r["site"]))
        r["saved"] = creds.get(r["site"])
    return rows


def _logins_done(msg: str = "") -> RedirectResponse:
    return RedirectResponse("/profile" + (f"?msg={urllib.parse.quote(msg)}" if msg else "") + "#logins", status_code=303)


def _commute_ctx(p: dict) -> dict:
    gs = geo.settings(p)
    point = geo.locate(gs["home"], online=True) if gs["home"] else None
    return {"commute": gs, "home_found": point is not None, "defaults": list_defaults(p), "sorts": SORTS,
            "sources": SOURCES, "doc_defaults": documents.doc_defaults(p), "ai_ready": ai.describe()["ready"],
            "overnight": prep.settings(p), "prep_status": prep.status(), "logins": _logins(), "vault_ok": vault.available()}


@app.get("/profile", response_class=HTMLResponse)
def profile_page(request: Request, msg: str = ""):
    p = documents.get_profile()
    return render(request, "profile.html", p=p, fields=documents.ANSWER_FIELDS, msg=msg, pay=pay.settings(p),
                  floor=pay.floor(pay.settings(p)), as_json=json.dumps(p, indent=2), **_commute_ctx(p))


@app.post("/profile")
async def profile_save(request: Request):
    form = await request.form()
    p = documents.get_profile()
    if form.get("raw_json") is not None and form.get("save") == "json":
        try:
            data = json.loads(form["raw_json"])
            if not isinstance(data, dict):
                raise ValueError("The profile must be a JSON object.")
        except ValueError as e:
            return RedirectResponse("/profile?msg=" + urllib.parse.quote(f"Not saved: {e}"), status_code=303)
        await run_in_threadpool(documents.save_profile, {**documents.empty_profile(), **data})
        return RedirectResponse("/profile?msg=Saved.", status_code=303)
    for k in ("name", "headline", "location", "phone", "email", "summary", "education"):
        p[k] = (form.get(k) or "").strip()
    p["targetTitles"], p["skills"] = _csv(form.get("targetTitles")), _csv(form.get("skills"))
    p["devopsSince"], p["itSince"] = _year(form.get("devopsSince")), _year(form.get("itSince"))
    p["skillGroups"], p["certifications"] = _groups(form.get("skillGroups")), _lines(form.get("certifications"))
    p["experience"] = [{**e, "bullets": _lines(e["bullets"])}
                       for e in _indexed(form, "exp", ("title", "company", "location", "dates", "bullets"))
                       if e["title"] or e["company"]]
    p["projects"] = [{**x, "skills": _csv(x["skills"])}
                     for x in _indexed(form, "proj", ("name", "context", "dates", "link", "description", "skills")) if x["name"]]
    p["accomplishments"] = [{**a, "skills": _csv(a["skills"])} for a in _indexed(form, "acc", ("text", "role", "skills")) if a["text"]]
    def money(v):
        v = (v or "").replace(",", "").replace("$", "").strip().lower()
        try:
            return float(v.rstrip("k")) * (1000 if v.endswith("k") else 1) if v else None
        except ValueError:
            return None
    try:
        pct = float(form.get("pay_pct") or 10)
    except ValueError:
        pct = 10.0
    p["pay"] = {"base": money(form.get("pay_base")), "maxBelowPct": max(0.0, min(100.0, pct)),
                "noPay": "hide" if form.get("pay_nopay") == "hide" else "show"}
    try:
        radius = float((form.get("commute_radius") or "").replace(",", "").strip() or 0) or None
    except ValueError:
        radius = None
    p["overnight"] = {"enabled": form.get("ov_enabled") == "1", "minFit": form.get("ov_min_fit") or 80,
                      "start": form.get("ov_start") or "18:00", "end": form.get("ov_end") or "06:00"}
    p["docDefaults"] = {"resume": "base" if form.get("doc_resume") == "base" else "ai",
                        "cover": "none" if form.get("doc_cover") == "none" else "ai",
                        "redo": form.get("doc_redo") == "1"}
    p["listDefaults"] = {"sort": form.get("def_sort") or "found", "minFit": form.get("def_min_fit") or 0,
                         "remote": form.get("def_remote") == "1", "source": form.get("def_source") or ""}
    p["commute"] = {"home": (form.get("commute_home") or "").strip(), "radius": radius,
                    "unknown": "hide" if form.get("commute_unknown") == "hide" else "show"}
    answers = {k: (form.get(f"ans-{k}") or "").strip() for k, _, _ in documents.ANSWER_FIELDS}
    answers["custom"] = [x for x in _indexed(form, "qa", ("q", "a")) if x["q"]]
    p["answers"] = answers
    add = form.get("add")
    if add == "exp":
        p["experience"].insert(0, {"title": "", "company": "", "location": "", "dates": "", "bullets": []})
    elif add == "proj":
        p["projects"].append({"name": "", "context": "", "dates": "", "link": "", "description": "", "skills": []})
    elif add == "acc":
        p["accomplishments"].insert(0, {"text": "", "role": "", "skills": []})
    elif add == "qa":
        p["answers"]["custom"].append({"q": "", "a": ""})
    if add:
        # Show the empty row without saving it yet (empty rows are dropped on save).
        return render(request, "profile.html", p=p, fields=documents.ANSWER_FIELDS, msg="Fill in the new row, then Save profile.",
                      pay=pay.settings(p), floor=pay.floor(pay.settings(p)), as_json=json.dumps(p, indent=2), anchor=add,
                      **_commute_ctx(p))
    await run_in_threadpool(documents.save_profile, p)
    return RedirectResponse("/profile?msg=Saved.", status_code=303)


def _docx(data: bytes, name: str) -> Response:
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/profile/resume.docx")
def profile_docx():
    return _docx(documents.resume_docx(documents.base_resume(documents.get_profile())), documents.filename("base", None))


def _job_done(job_id: str, msg: str = "", anchor: str = "docs") -> RedirectResponse:
    return RedirectResponse(f"/jobs/{urllib.parse.quote(job_id)}" + (f"?msg={urllib.parse.quote(msg)}" if msg else "")
                            + f"#{anchor}", status_code=303)


@app.post("/jobs/{job_id}/resume/{action}")
async def resume_action(request: Request, job_id: str, action: str):
    form = await request.form()
    if action == "tailor":
        if not ai.describe()["ready"]:
            return _job_done(job_id, "No AI is set up: add OLLAMA_URL and OLLAMA_MODEL to JobFinder.env.")
        if not documents.has_profile():
            return _job_done(job_id, "Fill in your profile first: tailoring starts from it.")
        documents.start(job_id, "resume")
        return _job_done(job_id)
    if action == "base":
        await run_in_threadpool(documents.save_resume, job_id, documents.base_resume(documents.get_profile()), None, "base")
        return _job_done(job_id, "Started from your base résumé. Edit it below.")
    if action == "delete":
        db.execute("DELETE FROM resumes WHERE job_id=%s", (job_id,))
        return _job_done(job_id, "Tailored résumé and cover letter deleted.")
    if action == "save":
        cur = documents.get_resume(job_id)
        if not cur:
            raise HTTPException(404)
        r = dict(cur["resume"])
        r["contact"] = _lines(form.get("contact"))
        for k in ("name", "headline", "summary", "earlier", "education"):
            r[k] = (form.get(k) or "").strip()
        r["skills"], r["certifications"] = _groups(form.get("skills")), _lines(form.get("certifications"))
        r["experience"] = [{**e, "bullets": _lines(e["bullets"])}
                           for e in _indexed(form, "exp", ("title", "company", "location", "dates", "bullets"))
                           if e["title"] or e["company"]]
        r["projects"] = [{"name": n.strip(), "description": d.strip()}
                         for n, _, d in (l.partition(":") for l in _lines(form.get("projects")))]
        await run_in_threadpool(documents.save_resume, job_id, r, None, "edited")
        return _job_done(job_id, "Résumé saved.")
    raise HTTPException(404)


@app.post("/jobs/{job_id}/cover/{action}")
def cover_action(job_id: str, action: str, letter: str = Form("")):
    if action == "draft":
        if not ai.describe()["ready"]:
            return _job_done(job_id, "No AI is set up: add OLLAMA_URL and OLLAMA_MODEL to JobFinder.env.")
        documents.start(job_id, "cover")
        return _job_done(job_id)
    if action == "save":
        if not documents.get_resume(job_id):
            documents.save_resume(job_id, documents.base_resume(documents.get_profile()), letter, "base")
        else:
            documents.save_resume(job_id, cover=letter)
        return _job_done(job_id, "Cover letter saved.", "cover")
    raise HTTPException(404)


@app.post("/jobs/{job_id}/kit/{action}")
async def kit_action(request: Request, job_id: str, action: str):
    form = await request.form()
    if action == "draft":
        if not ai.describe()["ready"]:
            return _job_done(job_id, "No AI is set up: add OLLAMA_URL and OLLAMA_MODEL to JobFinder.env.", "kit")
        questions = (form.get("questions") or "").strip()
        if not questions:
            return _job_done(job_id, "Paste at least one question.", "kit")
        documents.save_kit(job_id, questions, (documents.get_kit(job_id) or {}).get("qa") or [])
        documents.start(job_id, "kit", questions)
        return _job_done(job_id, "", "kit")
    kit = documents.get_kit(job_id) or {"questions": "", "qa": []}
    qa = [x for x in _indexed(form, "qa", ("q", "a")) if x["q"]]
    if action == "save":
        documents.save_kit(job_id, (form.get("questions") or kit["questions"]).strip(), qa)
        return _job_done(job_id, "Answers saved.", "kit")
    if action.startswith("keep-") and action[5:].isdigit():
        i = int(action[5:])
        if i < len(qa):
            documents.save_kit(job_id, kit["questions"], qa)
            p = documents.get_profile()
            custom = p["answers"].setdefault("custom", [])
            custom[:] = [c for c in custom if c.get("q") != qa[i]["q"]] + [qa[i]]
            documents.save_profile(p)
            return _job_done(job_id, "Saved to your standard answers in Profile.", "kit")
    raise HTTPException(404)


@app.get("/jobs/{job_id}/{kind}.{ext}")
def job_document(job_id: str, kind: str, ext: str):
    r = documents.get_resume(job_id)
    job = db.query_one("SELECT title, company FROM jobs WHERE id=%s", (job_id,))
    if not r or kind not in ("resume", "cover") or ext not in ("docx", "txt"):
        raise HTTPException(404)
    if kind == "cover" and not r["cover_letter"]:
        raise HTTPException(404, "No cover letter yet.")
    text = documents.resume_text(r["resume"]) if kind == "resume" else r["cover_letter"]
    if ext == "txt":
        return Response(text, media_type="text/plain; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{documents.filename(kind, job, "txt")}"'})
    data = documents.resume_docx(r["resume"]) if kind == "resume" else documents.text_docx("Cover letter", text)
    return _docx(data, documents.filename(kind, job))


@app.post("/jobs/{job_id}/pay")
def job_pay(job_id: str, min_pay: str = Form(""), max_pay: str = Form(""), period: str = Form("annual")):
    """Set or clear a job's pay by hand (when the posting shows it but the scan missed it)."""
    def num(v):
        v = (v or "").replace(",", "").replace("$", "").strip().lower()
        if not v:
            return None
        mult = 1000 if v.endswith("k") else 1
        try:
            return float(v.rstrip("k")) * mult
        except ValueError:
            return None
    lo, hi = num(min_pay), num(max_pay)
    if lo is None and hi is None:
        db.execute("UPDATE jobs SET min_salary=NULL, max_salary=NULL, pay_source='none' WHERE id=%s", (job_id,))
    else:
        lo, hi = lo if lo is not None else hi, hi if hi is not None else lo
        db.execute("UPDATE jobs SET min_salary=%s, max_salary=%s, salary_period=%s, currency='USD', pay_source='manual' "
                   "WHERE id=%s", (min(lo, hi), max(lo, hi), "hourly" if period == "hourly" else "annual", job_id))
    fit.rescore(job_id)
    return _job_done(job_id, "Pay saved.", "top")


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
def run_now(request: Request, kind: str = Form("all")):
    request_scan("web", kind if kind in ("jobs", "email") else "all")
    return back(request)


# ---- settings ------------------------------------------------------------------------------------------
@app.get("/settings", response_class=HTMLResponse)
def settings(request: Request, saved: str = ""):
    tg = db.get_setting("telegram")
    env_token = bool(users.is_env_owner() and os.environ.get("TELEGRAM_BOT_TOKEN"))
    token = tg.get("botToken") or ""
    tg["tokenHint"] = "set in .env" if env_token else (f"…{token[-6:]}" if token else "")
    return render(request, "settings.html", saved=saved, crit=db.get_setting("criteria"),
                  sched=db.get_setting("schedule"), limits=db.get_setting("limits"), gm=db.get_setting("gmail"),
                  gmail_ok=gmail.available(), tg=tg,
                  searches=db.query("SELECT * FROM saved_searches ORDER BY site, name"),
                  watch=db.query("SELECT * FROM watch ORDER BY name"),
                  claude_key=bool(os.environ.get("ANTHROPIC_API_KEY")), vault_ok=vault.available(),
                  ai=ai.describe(), ai_tasks=ai.TASKS, ai_pulled=ai.pulled_models(), ai_mine=ai.account_models(),
                  ai_server={t: ai.server_model(t) for t in ai.TASKS},
                  k8s=ai.cluster(), k8s_nodes=ai.node_status() if ai.cluster()["nodes"] else [], k8s_capacity=ai.capacity(),
                  indeed={"week": db.query_one("SELECT count(*) n FROM jobs WHERE source='Indeed' AND alert_name IS NOT NULL "
                                               "AND found_at > now() - interval '7 days'")["n"]})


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
def save_schedule(request: Request, cron: str = Form(...), timezone: str = Form(""), email_cron: str = Form(""),
                  linkedin_detail: int = Form(40), posting_checks: int = Form(40), detail_per_site: int = Form(15),
                  spacing: float = Form(1.5)):
    from croniter import croniter

    if not croniter.is_valid(cron.strip()):
        raise HTTPException(400, "That schedule isn't a valid cron expression (minute hour day month weekday).")
    email_cron = email_cron.strip() or "47 7,12,18 * * *"
    if not croniter.is_valid(email_cron):
        raise HTTPException(400, "The Gmail schedule isn't a valid cron expression (minute hour day month weekday).")
    if timezone.strip():
        try:
            clock.parse(timezone)
        except ValueError as e:
            raise HTTPException(400, str(e))
    db.set_setting("schedule", {"cron": cron.strip(), "emailCron": email_cron, "timezone": timezone.strip()})
    if (request.state.user or {}).get("is_admin"):          # scan limits are for admins
        db.update_setting("limits", linkedinDetailFetches=linkedin_detail, postingChecks=posting_checks,
                          detailFetchesPerSite=detail_per_site, linkedinSpacingSeconds=spacing)
    return done("schedule")


@app.post("/settings/gmail")
def save_gmail(enabled: str = Form(""), use_ai: str = Form(""), linkedin_senders: str = Form(""),
               indeed_senders: str = Form(""), dice_senders: str = Form(""), ats_domains: str = Form("")):
    db.update_setting("gmail", enabled=bool(enabled), useAI=bool(use_ai), useClaude=False, atsDomains=lines(ats_domains),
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
    return _logins_done(f"{site.title()} sign-in saved.")


@app.post("/settings/ai")
def save_ai(request: Request, writing: str = Form(""), sorting: str = Form("")):
    _admin_only(request)
    db.update_server_setting("ai", writing=writing.strip(), sorting=sorting.strip())
    return done("ai")


def _admin_only(request: Request) -> None:
    """Server settings (the AI models and the Ollama servers) are for admins."""
    if not (request.state.user or {}).get("is_admin"):
        raise HTTPException(403, "Only admins can change the server's AI settings.")


@app.post("/settings/ai/cluster")
def save_ai_cluster(request: Request, k8s: str = Form(""), nodes: str = Form(""), fallback: str = Form("")):
    """Run on Kubernetes: the switch, the node list and the fallback to OLLAMA_URL (for the whole server)."""
    _admin_only(request)
    clean = [ai._clean(n) for n in re.split(r"[\s,]+", nodes) if ai._clean(n)]
    db.update_server_setting("ai", k8s=k8s == "1", nodes=list(dict.fromkeys(clean)), fallback=fallback == "1")
    return done("k8s")


@app.post("/settings/ai/test")
def ai_test(request: Request, task: str = Form("sorting")):
    _admin_only(request)
    ok, msg = ai.test(task if task in ai.TASKS else "sorting")
    return RedirectResponse(f"/settings?saved=ai-test:{'ok' if ok else 'fail'}:{urllib.parse.quote(msg)}#ai",
                            status_code=303)


@app.post("/settings/credentials/{site}")
def save_site_credentials(site: str, action: str = Form("save"), email: str = Form(""), password: str = Form("")):
    _site(site)
    if action == "forget":
        forget_credentials(site)
        return _logins_done(f"Forgot the saved {site.title()} login.")
    try:
        save_credentials(site, email, password or None)
    except (ValueError, vault.VaultError) as e:
        return _logins_done(f"Login not saved: {str(e)[:150]}")
    return _logins_done(f"Saved your {site.title()} login.")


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
    return templates.TemplateResponse(request, "signin.html", {"msg": msg, "next": next_url, "has_accounts": has_accounts,
                                                               "signup": users.signups_open()}, status_code=status)


def _secure(request: Request) -> bool:
    return os.environ.get("COOKIE_SECURE", "").lower() in ("1", "true", "yes") or request.url.scheme == "https"


def _signed_in(user: dict, request: Request, target: str) -> RedirectResponse:
    secure = _secure(request)
    resp = RedirectResponse(target, status_code=303)
    resp.set_cookie(COOKIE, users.new_session(user["id"]), max_age=users.SESSION_DAYS * 86400,
                    httponly=True, samesite="lax", secure=secure, path="/")
    return resp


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
    if _secure(request) and request.url.scheme != "https":
        # A Secure cookie sent over plain http is dropped by the browser, which looks like a login that silently fails.
        return _login_page(request, "Your password is right, but COOKIE_SECURE is on and this page is plain http, so your "
                           "browser would drop the login cookie. Open Job Finder over https, or remove COOKIE_SECURE "
                           "from JobFinder.env and redeploy.", _safe_next(next), 400)
    return _signed_in(user, request, _safe_next(next))


def _signup_page(request: Request, msg: str = "", username: str = "", status: int = 200):
    return templates.TemplateResponse(request, "signup.html", {"msg": msg, "username": username,
                                                               "min_password": users.MIN_PASSWORD}, status_code=status)


@app.get("/signup", response_class=HTMLResponse)
def signup_form(request: Request):
    """Only when ALLOW_SIGNUP is on in JobFinder.env. New accounts are ordinary (non-admin) accounts."""
    if not users.signups_open():
        raise HTTPException(404, "Sign-ups are closed. Ask the admin for an account.")
    if users.session_user(request.cookies.get(COOKIE)):
        return RedirectResponse("/", status_code=303)
    return _signup_page(request)


@app.post("/signup")
def signup_submit(request: Request, username: str = Form(""), password: str = Form(""), confirm: str = Form("")):
    if not users.signups_open():
        raise HTTPException(404, "Sign-ups are closed. Ask the admin for an account.")
    ip = _client_ip(request)
    if users.too_many_signups(ip):
        return _signup_page(request, "Too many new accounts from this address. Try again in an hour.", username, 429)
    if password != confirm:
        return _signup_page(request, "The two passwords don't match.", username, 400)
    if _secure(request) and request.url.scheme != "https":
        return _signup_page(request, "COOKIE_SECURE is on and this page is plain http, so your browser would drop the "
                            "login cookie. Open Job Finder over https.", username, 400)
    try:
        user = users.create_user(username, password)
    except ValueError as e:
        return _signup_page(request, str(e), username, 400)
    users.record_signup(ip, user["username"])
    return _signed_in(user, request, "/profile")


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


@app.post("/account/import")
async def account_import(request: Request, export: UploadFile = File(...)):
    """Imports the JSON from the Claude-hosted Job Finder page into the signed-in account."""
    from .. import importer

    raw = await export.read(100 * 1024 * 1024 + 1)
    if len(raw) > 100 * 1024 * 1024:
        msg = "That file is over 100 MB."
    else:
        try:
            data = importer.load(raw.decode("utf-8-sig"))
            msg = "Import done: " + importer.summary(await run_in_threadpool(importer.run, data))
        except (ValueError, UnicodeDecodeError) as e:
            msg = f"Import failed: {e}"
    return RedirectResponse("/account?msg=" + urllib.parse.quote(msg[:900]) + "#import", status_code=303)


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
    return render(request, "admin_users.html", rows=rows, msg=msg, signup_open=users.signups_open())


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
        raise HTTPException(404, f"Unknown site {site}. Use linkedin, indeed, dice or himalayas.")
    return site


@app.get("/logins/{site}", response_class=HTMLResponse)
def login_page(request: Request, site: str, msg: str = ""):
    st = manager.status(_site(site))
    email, password = credentials(site)
    row = db.query_one("SELECT diag FROM site_logins WHERE site=%s", (site,)) or {}
    diag = row.get("diag") or {}
    order = [k for k in ("after sign-in", "manual check", "scan check") if k in diag]
    names = sorted({c["name"] for k in order for c in diag[k].get("cookies", [])})
    return render(request, "login.html", site=site, st=st, msg=msg, env_email=email or "", has_saved_pw=bool(password),
                  vault_ok=vault.available(), ts=int(time.time()), diag=diag, diag_order=order, diag_names=names)


@app.post("/logins/{site}/{step}")
def login_step(site: str, step: str, email: str = Form(""), password: str = Form(""), code: str = Form(""),
               cookies: str = Form(""), remember: str = Form("")):
    _site(site)
    try:
        if step == "start":
            if remember and email:
                save_credentials(site, email, password or None)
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
    except (ValueError, RuntimeError, vault.VaultError) as e:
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
def api_jobs(status: str = "new", limit: int = 50, source: str = "", include_below: bool = False,
             include_far: bool = False):
    """include_below=true also returns jobs under the pay floor set in Profile; include_far=true also returns
    onsite/hybrid jobs outside your commute radius."""
    where, params = ["status=%s"], [status]
    if source:
        where.append("source=%s"); params.append(source)
    if not include_below:
        clause, extra = pay.sql_filter()
        where.append(clause); params += extra
    if not include_far:
        clause, extra = geo.sql_filter()
        where.append(clause); params += extra
    return db.query(f"SELECT * FROM jobs WHERE {' AND '.join(where)} ORDER BY found_at DESC LIMIT %s",
                    params + [min(limit, 500)])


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


# ---- the Chrome extension (Auto apply in your own browser; Himalayas for now) --------------------------------
def _ext_job(job_id: str) -> dict:
    job = db.query_one("SELECT id, title, company, url, board_url, source, status FROM jobs WHERE id=%s", (job_id,))
    if not job:
        raise HTTPException(404, "That job isn't in Job Finder.")
    job["has_employer_link"] = "himalayas.app/" not in (job["url"] or "")
    return job


@app.get("/go/{job_id}", response_class=HTMLResponse)
def go(request: Request, job_id: str):
    """Opens a job in your own browser for the extension: it notes the tab, then the page moves on to the job."""
    job = _ext_job(job_id)
    return templates.TemplateResponse(request, "go.html", {"job": job})


@app.get("/api/ext/ping")
def ext_ping(request: Request):
    return {"ok": True, "user": request.state.user["username"]}


@app.get("/api/ext/job/{job_id}")
def ext_job(job_id: str):
    return _ext_job(job_id)


@app.post("/api/ext/job/{job_id}/link")
async def ext_link(job_id: str, request: Request):
    """The employer's application link the extension read off the Himalayas page in your browser."""
    _ext_job(job_id)
    link = str((await request.json()).get("link") or "").strip()
    if not re.match(r"^https?://", link) or "himalayas.app/" in link:
        raise HTTPException(400, "That isn't an employer link.")
    db.execute("UPDATE jobs SET board_url=COALESCE(board_url, url), url=%s, link_checked_at=now() WHERE id=%s",
               (link, job_id))
    return _ext_job(job_id)


@app.post("/api/ext/job/{job_id}/prepare")
def ext_prepare(job_id: str):
    """Makes sure the résumé (and cover letter) exist, the way your Profile defaults say; poll until ready."""
    _ext_job(job_id)
    have = documents.get_resume(job_id)
    t = documents.task(job_id, "package") or {}
    if have and t.get("state") != "running":
        return {"state": "ready", "cover": bool(have.get("cover_letter"))}
    if t.get("state") == "error":
        return {"state": "error", "error": t.get("error", "")}
    if t.get("state") != "running":
        if not documents.has_profile():
            return {"state": "error", "error": "Fill in your Profile first: résumés start from it."}
        documents.start(job_id, "package")
        t = documents.task(job_id, "package") or {}
    return {"state": "running", "step": t.get("step", "")}


@app.get("/api/ext/job/{job_id}/files")
def ext_files(job_id: str):
    """The résumé and cover letter as Word files, for the extension to attach to the form."""
    import base64

    job = _ext_job(job_id)
    r = documents.get_resume(job_id)
    if not r:
        raise HTTPException(409, "No résumé for this job yet.")
    out = {"resume": {"name": documents.filename("resume", job),
                      "b64": base64.b64encode(documents.resume_docx(r["resume"])).decode()}, "cover": None}
    if r.get("cover_letter"):
        out["cover"] = {"name": documents.filename("cover", job),
                        "b64": base64.b64encode(documents.text_docx("Cover letter", r["cover_letter"])).decode(),
                        "text": r["cover_letter"]}
    return out


@app.post("/api/ext/job/{job_id}/match")
async def ext_match(job_id: str, request: Request):
    """Answers for the form fields on the page, from your Profile, learned answers and this job's questions.
    Required ones it can't answer are recorded in Learned answers, waiting for you."""
    _ext_job(job_id)
    body = await request.json()
    known = apply.known_answers(job_id)
    answers, unknown = {}, []
    for f in body.get("fields") or []:
        kind, label = str(f.get("kind") or "text"), str(f.get("label") or "")[:300]
        options = [str(o)[:200] for o in f.get("options") or []][:80]
        fid = str(f.get("id"))
        if kind == "file":
            continue
        ans = None if kind == "checkbox" else apply.answer_for(label, kind, known, {}, options)
        if ans is not None and options:
            ans = apply.pick_option(ans, options)
        if ans:
            answers[fid] = ans
        elif f.get("required"):
            unknown.append(fid)
            if label:
                apply.record_question(label, kind, options, job_id)
    return {"answers": answers, "unknown": unknown}


@app.post("/api/ext/job/{job_id}/learn")
async def ext_learn(job_id: str, request: Request):
    b = await request.json()
    if b.get("label") and b.get("answer") not in (None, ""):
        apply.learn(str(b["label"])[:300], str(b.get("kind") or "text"), [str(o) for o in b.get("options") or []][:80],
                    str(b["answer"])[:4000], job_id)
    return {"ok": True}


@app.post("/api/ext/job/{job_id}/applied")
def ext_applied(job_id: str):
    job = _ext_job(job_id)
    db.execute("UPDATE jobs SET prev_status=status, status='applied', status_at=now() WHERE id=%s AND status <> 'applied'",
               (job_id,))
    db.execute("INSERT INTO apps (id, job_id, company, title, notes) VALUES (%s,%s,%s,%s,'Sent with the Chrome extension') "
               "ON CONFLICT DO NOTHING", (job_id, job_id, job["company"], job["title"]))
    return {"ok": True}


@app.get("/extension/jobfinder-chrome.zip")
def extension_zip(request: Request):
    """The Chrome extension, set up for this server with a new API key of its own (see Account to revoke it)."""
    from .. import extension

    base = extension.public_base(request)
    key = users.create_api_key(request.state.user["id"], f"Chrome extension ({clock.fmt(clock.now(), '%b %d %H:%M', False)})")
    data = extension.build_zip(base, key)
    return Response(data, media_type="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="jobfinder-chrome.zip"'})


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
