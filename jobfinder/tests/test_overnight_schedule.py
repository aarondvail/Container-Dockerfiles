import datetime as dt
import time

from fastapi.testclient import TestClient

from conftest import login


def _profile():
    from jobfinder import documents

    p = documents.get_profile()
    p.update({"name": "Aaron Vail", "experience": [{"title": "DevOps", "company": "Acme", "dates": "2019 - Present", "bullets": ["x"]}],
              "docDefaults": {"resume": "base", "cover": "none"}})
    documents.save_profile(p)


def _job(db, jid, fit, status="new"):
    db.execute("INSERT INTO jobs (id, title, company, company_slug, url, source, dedupe_key, fit, status, remote) "
               "VALUES (%s,%s,'Co','co','https://x','LinkedIn',%s,%s,%s,true)", (jid, f"Job {jid}", jid, fit, status))


def _at(hour):
    from jobfinder import clock

    local = dt.datetime(2026, 12, 10, hour, 0, tzinfo=clock.zone())
    return local.astimezone(dt.timezone.utc)


def test_overnight_preparation(fresh_db, monkeypatch):
    monkeypatch.setenv("GEOCODER", "off")
    from jobfinder import documents, prep

    db = fresh_db
    _profile()
    _job(db, "great", 95); _job(db, "good", 85); _job(db, "low", 60); _job(db, "done", 99, status="applied")
    s = prep.settings()
    assert s == {"enabled": True, "minFit": 80, "start": "18:00", "end": "06:00"}
    assert prep.in_window(s, _at(23)) and prep.in_window(s, _at(3)) and not prep.in_window(s, _at(12))
    assert [j["id"] for j in prep.candidates(s)] == ["great", "good"]
    assert prep.tick(_at(12)) == []                                      # daytime: nothing
    assert prep.tick(_at(22)) == ["great"]
    for _ in range(40):
        if not prep.busy():
            break
        time.sleep(0.25)
    assert documents.get_resume("great")["source"] == "base"
    assert prep.tick(_at(22)) == ["good"]
    for _ in range(40):
        if not prep.busy():
            break
        time.sleep(0.25)
    assert prep.tick(_at(23)) == []                                      # nothing left over 80
    assert prep.status()["ready"] == 2


def test_progress_from_streaming(monkeypatch):
    import json

    import httpx

    from jobfinder import ai, documents

    chunks = ['{"headline":"DevOps",', '"summary":"Builds things",', '"skills":[{"group":"Cloud","items":["AWS"]}],',
              '"experience":[{"company":"Acme","title":"DevOps"},{"company":"Beta"}]}']

    class FakeStream:
        status_code = 200
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def raise_for_status(self): pass
        def iter_lines(self):
            for c in chunks:
                yield json.dumps({"message": {"content": c}, "done": False})
            yield json.dumps({"message": {"content": ""}, "done": True})

    seen = []
    t = [0.0]
    monkeypatch.setattr(httpx, "stream", lambda *a, **k: FakeStream())
    import time as _time
    monkeypatch.setattr(_time, "monotonic", lambda: t.__setitem__(0, t[0] + 2) or t[0])
    out = ai._stream_ollama("http://x", {}, 10, {"model": "m"}, lambda text: seen.append(documents.resume_step(text)))
    assert json.loads(out)["experience"][1]["company"] == "Beta"
    assert list(dict.fromkeys(seen)) == ["Résumé – Headline", "Résumé – Summary", "Résumé – Skills", "Résumé – Experience (role 2)"]


def test_separate_job_and_gmail_scans(fresh_db, monkeypatch):
    from jobfinder import followups, scanner, worker

    calls = []
    for name in ("run_himalayas", "run_linkedin", "run_browser_site", "run_alerts", "check_postings"):
        monkeypatch.setattr(scanner.Scan, name, (lambda n: lambda self, *a, **k: calls.append(n))(name))
    monkeypatch.setattr(followups, "scan", lambda *a, **k: calls.append("replies"))
    fresh_db.update_setting("criteria", sources={"himalayas": True, "linkedin": True, "indeed": False, "dice": False})
    scanner.run_scan("test", "jobs")
    assert "run_alerts" not in calls and "replies" not in calls and "run_linkedin" in calls
    calls.clear()
    scanner.run_scan("test", "email")
    assert set(calls) == {"run_alerts", "replies"}
    assert fresh_db.query_one("SELECT trigger FROM runs ORDER BY id DESC LIMIT 1")["trigger"] == "test (Gmail)"
    sched = {"cron": "0 */2 * * *", "emailCron": "47 7,12,18 * * *", "timezone": ""}
    after = dt.datetime(2026, 12, 10, 15, 5, tzinfo=dt.timezone.utc)             # 10:05 EST
    assert worker._next_run(sched, after).astimezone(dt.timezone.utc).hour == 17  # 12:00 EST
    assert worker._next_run(sched, after, "emailCron").astimezone(dt.timezone.utc).hour == 17   # 12:47 EST


def test_schedule_and_overnight_forms(admin_client):
    c = admin_client
    r = c.post("/settings/schedule", data={"cron": "0 */2 * * *", "email_cron": "15 8,17 * * *"}, follow_redirects=False)
    assert r.status_code == 303
    page = c.get("/settings").text
    assert 'value="15 8,17 * * *"' in page and "Check Gmail now" in page
    c.post("/profile", data={"name": "Me", "ov_enabled": "1", "ov_min_fit": "75", "ov_start": "20:00", "ov_end": "05:30"})
    page = c.get("/profile").text
    assert 'value="75"' in page and 'value="20:00"' in page and "Overnight preparation" in page
    assert "Learned answers" in page
    assert c.get("/profile/answers").status_code == 200


def test_indeed_by_email_only(fresh_db, admin_client, monkeypatch):
    from jobfinder import scanner

    calls = []
    for name in ("run_himalayas", "run_linkedin", "run_browser_site", "run_alerts", "check_postings"):
        monkeypatch.setattr(scanner.Scan, name, (lambda n: lambda self, *a, **k: calls.append((n, a[1:2])))(name))
    fresh_db.update_setting("criteria", sources={"himalayas": False, "linkedin": True, "indeed": True, "dice": False})
    fresh_db.execute("INSERT INTO saved_searches (site, name, url) VALUES ('indeed', 'Old one', 'https://www.indeed.com/jobs?q=devops')")
    scanner.run_scan("test", "jobs")
    assert not any(n == "run_browser_site" and a == ("indeed",) for n, a in calls)   # never opens Indeed
    page = admin_client.get("/settings").text
    assert "Indeed job alerts (by email)" in page and "Communications settings" in page and "Activate" in page
    assert 'name="sources" value="indeed"' not in page                            # no Indeed scan checkbox
    assert "not run" in page                                                       # the old Indeed saved search
    assert "/logins/indeed" not in page                                            # no Indeed sign-in row


def test_prepare_now_from_jobs_list(fresh_db, admin_client, monkeypatch):
    monkeypatch.setenv("GEOCODER", "off")
    from jobfinder import prep

    db = fresh_db
    _profile()
    _job(db, "a", 92); _job(db, "b", 88); _job(db, "c", 50)
    admin_client.get("/")                                             # scores everything from the profile once...
    for jid, f in (("a", 92), ("b", 88), ("c", 50)):                  # ...then fix the fits this test needs
        db.execute("UPDATE jobs SET fit=%s WHERE id=%s", (f, jid))
    page = admin_client.get("/").text
    assert "Prepare now" in page and "fit 80+" in page
    s = prep.status()
    assert (s["total"], s["ready"], s["waiting"], s["avg"]) == (2, 0, 2, None)
    admin_client.post("/prep/start")                                  # daytime is fine: it doesn't wait for the night
    for _ in range(80):                                               # the scheduler's ticks, sped up
        if not prep.busy():
            prep.tick()
        if not prep.running_now() and not prep.busy():
            break
        time.sleep(0.25)
    s = prep.status()
    assert (s["ready"], s["waiting"], s["running"]) == (2, 0, False), s
    assert s["avg"] is not None and s["avg"] >= 0
    page = admin_client.get("/").text
    assert "average per job" in page and "Prepare now" in page
    assert "fit 80+" in admin_client.get("/prep-panel").text
