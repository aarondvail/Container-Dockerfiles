"""Importing the Claude-page export, saved site passwords, and the Ollama AI provider."""
import json
import os

import httpx
from fastapi.testclient import TestClient

from conftest import login

EXPORT = {
    "format": "job-finder-export", "version": 2, "exportedAt": "2026-12-10T03:00:00Z",
    "profile": {"name": "Aaron"}, "resumes": {"r1": {}},
    "criteria": {"queries": ["devsecops", "IT manager"], "excludeWords": ["sales"], "types": ["Full Time", "Contractor"],
                 "sources": {"himalayas": True, "linkedin": True, "indeed": False}, "country": "US",
                 "searches": [{"site": "linkedin", "name": "Tampa", "url": "https://www.linkedin.com/jobs/search/?keywords=devops"}],
                 "homeArea": "Tampa", "minPay": 150000},
    "lastRun": {"lastRunAt": 1796871458614, "lastFound": 515, "lastNew": 35, "fromAlerts": 2,
                "bySource": {"Himalayas": 8}, "lastProblems": ["LinkedIn rate-limited"]},
    "watching": {"spacex": {"name": "SpaceX", "careersUrl": "https://www.spacex.com/careers", "addedAt": 1791577898356}},
    "jobs": {
        "agero--principal-devops-engineer": {
            "title": "Principal DevOps Engineer", "company": "Agero", "companySlug": "agero", "location": ["United States"],
            "remote": True, "minSalary": 180000, "maxSalary": 215000, "currency": "USD", "salaryPeriod": "annual",
            "seniority": ["Senior"], "employmentType": "Full Time", "postedAt": 1796821517000, "foundAt": 1796839090065,
            "url": "https://himalayas.app/companies/agero/jobs/principal-devops-engineer", "categories": ["DevOps-Engineer"],
            "description": "Agero...", "partial": False, "source": "Himalayas", "status": "applied", "statusAt": 1796840000000},
        "linkedin--4499612459": {
            "title": "Senior Release Engineer", "company": "KANINI", "location": ["Tampa, FL"], "remote": True,
            "employmentType": "Contractor", "postedAt": 1796817600000, "foundAt": 1796871458614,
            "url": "https://www.linkedin.com/jobs/view/4499612459", "description": "", "partial": True,
            "source": "LinkedIn", "status": "dismissed"},
        "broken": {"title": "", "company": "X"},
    },
    "applications": {"agero--principal-devops-engineer": {"jobId": "agero--principal-devops-engineer", "company": "Agero",
                                                          "title": "Principal DevOps Engineer", "stage": "screen",
                                                          "appliedAt": 1796840000000, "notes": ""},
                     "orphan": {"jobId": "gone", "company": "Old Co", "title": "SRE", "stage": "applied", "appliedAt": 1791000000000}},
    "followups": {"gm-abc": {"threadId": "abc", "jobId": "", "company": "Royal Caribbean", "title": "Sr Cloud Engineer",
                             "kind": "recruiter", "from": "Olivia Flynn, recruiter", "summary": "Wants a call",
                             "action": "Reply on LinkedIn", "receivedAt": 1796847611000, "dueAt": 1796853600000,
                             "emailUrl": "https://mail.google.com/x", "status": "open", "foundAt": 1796871458614},
                  "gm-ack": {"kind": "ack", "receivedAt": 1796847611000}},
}


def test_import_cli_and_web(fresh_db, tmp_path):
    from jobfinder import cli, importer, users

    db = fresh_db
    f = tmp_path / "export.json"
    f.write_text(json.dumps(EXPORT))
    assert cli.main(["import", str(f)]) == 0
    jobs = {r["id"]: r for r in db.query("SELECT id, status, min_salary, dedupe_key FROM jobs")}
    assert jobs["agero--principal-devops-engineer"]["status"] == "applied"
    assert jobs["linkedin--4499612459"]["status"] == "hidden"
    assert "broken" not in jobs
    apps = {r["id"]: r for r in db.query("SELECT * FROM apps")}
    assert apps["agero--principal-devops-engineer"]["stage"] == "screen" and apps["orphan"]["job_id"] is None
    assert db.query_one("SELECT sender, status FROM followups WHERE id='gm-abc'")["sender"] == "Olivia Flynn, recruiter"
    assert db.query_one("SELECT count(*) n FROM followups")["n"] == 1        # the "ack" one isn't a follow-up
    assert db.query_one("SELECT name FROM watch")["name"] == "SpaceX"
    crit = db.get_setting("criteria")
    assert crit["queries"] == ["devsecops", "IT manager"] and crit["sources"]["dice"] and not crit["sources"]["indeed"]
    assert db.query_one("SELECT count(*) n FROM saved_searches")["n"] == 1
    assert db.query_one("SELECT found FROM runs WHERE trigger='import'")["found"] == 515

    # again: nothing duplicated, statuses here are kept
    db.execute("UPDATE jobs SET status='saved' WHERE id='agero--principal-devops-engineer'")
    r = importer.run(importer.load(json.dumps(EXPORT)))
    assert r["jobs_new"] == 0 and r["jobs_updated"] == 2 and r["applications"] == 0
    assert db.query_one("SELECT status FROM jobs WHERE id='agero--principal-devops-engineer'")["status"] == "saved"
    assert db.query_one("SELECT count(*) n FROM saved_searches")["n"] == 1

    # web upload goes into the signed-in account only
    bob = users.create_user("bob", "bob-password-1")
    c = login(TestClient(__import__("jobfinder.web.main", fromlist=["app"]).app), "bob", "bob-password-1")
    r = c.post("/account/import", files={"export": ("export.json", json.dumps(EXPORT), "application/json")})
    assert r.status_code == 200 and "Import done" in r.text and "2 new jobs" in r.text
    with users.use(bob):
        assert db.query_one("SELECT count(*) n FROM jobs")["n"] == 2
    bad = c.post("/account/import", files={"export": ("x.json", "{\"hello\": 1}", "application/json")})
    assert "isn&#39;t a Job Finder export" in bad.text or "isn't a Job Finder export" in bad.text


def test_saved_site_passwords(fresh_db, monkeypatch):
    from jobfinder import logins, users, vault

    db = fresh_db
    monkeypatch.delenv("JOBFINDER_SECRET_KEY", raising=False)
    a = login(TestClient(__import__("jobfinder.web.main", fromlist=["app"]).app))
    r = a.post("/settings/credentials/himalayas", data={"email": "me@x.com", "password": "pw1"}, follow_redirects=False)
    assert "logins-failed" in r.headers["location"]                    # no key, no saved password
    monkeypatch.setenv("JOBFINDER_SECRET_KEY", "k" * 32)
    a.post("/settings/credentials/himalayas", data={"email": "me@x.com", "password": "pw1"})
    row = db.query_one("SELECT * FROM site_credentials WHERE site='himalayas'")
    assert row["email"] == "me@x.com" and "pw1" not in row["password_enc"]
    assert logins.credentials("himalayas") == ("me@x.com", "pw1")
    page = a.get("/settings").text
    assert "me@x.com + password" in page and "pw1" not in page and "Himalayas" in page
    a.post("/settings/credentials/himalayas", data={"email": "new@x.com", "password": ""})   # keeps the password
    assert logins.credentials("himalayas") == ("new@x.com", "pw1")

    bob = users.create_user("bob", "bob-password-1")
    with users.use(bob):
        assert logins.credentials("himalayas") == (None, None)            # not shared between accounts
    monkeypatch.setenv("JOBFINDER_SECRET_KEY", "z" * 32)
    assert logins.credentials("himalayas") == ("new@x.com", None)        # unreadable with another key
    a.post("/settings/credentials/himalayas", data={"action": "forget"})
    assert db.query_one("SELECT count(*) n FROM site_credentials")["n"] == 0
    assert vault.available()


def test_ollama_provider(fresh_db, monkeypatch):
    from jobfinder import ai, followups

    monkeypatch.setenv("OLLAMA_URL", "http://ollama.test:11434")
    monkeypatch.setenv("OLLAMA_MODEL", "qwen2.5:7b")
    calls = []

    def fake_post(url, **kw):
        calls.append((url, kw["json"]))
        body = {"message": {"content": json.dumps({"kind": "interview", "summary": "Wants a call", "action": "Reply",
                                                   "deadline": None, "company": "Acme", "title": "SRE"})}}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    def fake_get(url, **kw):
        return httpx.Response(200, json={"models": [{"name": "qwen2.5:7b"}]}, request=httpx.Request("GET", url))

    monkeypatch.setattr(ai.httpx, "post", fake_post)
    monkeypatch.setattr(ai.httpx, "get", fake_get)
    assert ai.provider() == "ollama" and ai.describe()["label"] == "Ollama · qwen2.5:7b"
    out = followups.classify_ai("Interview", "Jane", "Can we talk Tuesday?")
    assert out["kind"] == "interview"
    url, payload = calls[-1]
    assert url == "http://ollama.test:11434/api/chat" and payload["format"] == "json" and payload["model"] == "qwen2.5:7b"
    ok, msg = ai.test()
    assert ok, msg
    monkeypatch.setenv("OLLAMA_MODEL", "missing:1b")
    ok, msg = ai.test()
    assert not ok and "doesn't have missing:1b" in msg
    a = login(TestClient(__import__("jobfinder.web.main", fromlist=["app"]).app))
    assert "Sort replies with AI (Ollama" in a.get("/settings").text
    a.post("/settings/gmail", data={"enabled": "1", "use_ai": "1"})
    assert fresh_db.get_setting("gmail")["useAI"] is True
