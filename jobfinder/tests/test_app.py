import datetime as dt

from fastapi.testclient import TestClient

from jobfinder.sources.base import Job


def test_web_pages_and_settings(fresh_db):
    from jobfinder.web.main import app

    db = fresh_db
    db.execute("INSERT INTO jobs (id, title, company, company_slug, url, source, dedupe_key, posted_at) "
               "VALUES ('linkedin--1', 'DevOps Engineer', 'Acme', 'acme', 'https://x', 'LinkedIn', 'acme|devops engineer', now())")
    db.execute("INSERT INTO followups (id, thread_id, company, kind, summary, action, received_at, due_at) "
               "VALUES ('gm-1','1','Acme','interview','Wants a call','Reply with times', now(), now() - interval '1 day')")
    c = TestClient(app)
    for path in ["/", "/jobs/linkedin--1", "/followups", "/apps", "/runs", "/settings", "/?status=new&source=LinkedIn&q=dev&remote=1&min_pay=100000&sort=pay"]:
        r = c.get(path)
        assert r.status_code == 200, (path, r.text[:500])
    assert "DevOps Engineer" in c.get("/").text

    r = c.post("/jobs/linkedin--1/status", data={"status": "applied"}, follow_redirects=False)
    assert r.status_code == 303
    assert db.query_one("SELECT stage FROM apps WHERE id='linkedin--1'")["stage"] == "applied"

    c.post("/settings/telegram", data={"enabled": "1", "bot_token": "123:abc", "chat_ids": "111\n@mychannel",
                                       "events": ["followupNew", "newJobsDigest"], "quiet_enabled": "1",
                                       "quiet_start": "22:00", "quiet_end": "07:00", "quiet_mode": "silent",
                                       "parse_mode": "HTML", "digest_max": "5", "commands": "1"})
    tg = db.get_setting("telegram")
    assert tg["botToken"] == "123:abc" and tg["chatIds"] == ["111", "@mychannel"]
    assert tg["events"]["newJobsDigest"] and not tg["events"]["followupOverdue"]
    assert tg["quietHours"]["mode"] == "silent" and tg["digest"]["maxListed"] == 5
    c.post("/settings/telegram", data={"enabled": "1", "chat_ids": "111"})   # empty token keeps the saved one
    assert db.get_setting("telegram")["botToken"] == "123:abc"
    page = c.get("/settings").text
    assert "…23:abc" in page and "123:abc" not in page   # only a hint of the token is shown

    c.post("/settings/searches", data={"site": "indeed", "name": "Tampa devops",
                                       "url": "https://www.indeed.com/jobs?q=devops&l=Tampa", "use_login": "1"})
    assert db.query_one("SELECT site, use_login FROM saved_searches")["use_login"] is True
    c.post("/settings/logins/linkedin", data={"enabled": "1", "mode": "session"})
    assert db.query_one("SELECT enabled FROM site_logins WHERE site='linkedin'")["enabled"]
    c.post("/settings/criteria", data={"queries": "devops engineer\nsre", "sources": ["dice", "linkedin"],
                                       "types": ["Full Time"], "max_age_days": "3"})
    crit = db.get_setting("criteria")
    assert crit["queries"] == ["devops engineer", "sre"] and crit["sources"]["dice"] and not crit["sources"]["indeed"]
    assert c.post("/settings/schedule", data={"cron": "not a cron"}).status_code == 400
    c.post("/settings/schedule", data={"cron": "0 */4 * * 1-5", "timezone": "America/New_York"})
    assert db.get_setting("schedule")["cron"] == "0 */4 * * 1-5"
    c.post("/settings/watch", data={"name": "General Dynamics"})
    assert db.query_one("SELECT id FROM watch")["id"] == "general-dynamics"
    c.post("/run")
    assert db.get_setting("run_request")["by"] == "web"


def test_scan_select_store_and_notify(fresh_db, monkeypatch):
    from jobfinder import notify, scanner

    db = fresh_db
    db.execute("INSERT INTO jobs (id, title, company, company_slug, url, source, dedupe_key) "
               "VALUES ('agero--principal-devops-engineer', 'Principal DevOps Engineer', 'Agero', 'agero', 'u', 'Himalayas', 'agero|principal devops engineer')")
    db.execute("INSERT INTO watch (id, name) VALUES ('general-dynamics', 'General Dynamics')")
    db.update_setting("telegram", enabled=True, botToken="t", chatIds=["1"],
                      events={**db.get_setting("telegram")["events"], "newJobsDigest": True})
    sent = []
    monkeypatch.setattr(notify, "_call", lambda token, method, **p: sent.append(p) or {})

    s = scanner.Scan("test")
    s.add([
        Job(id="indeed--agero--principal-devops-engineer", title="Principal DevOps Engineer", company="Agero", url="u", source="Indeed"),  # duplicate by key
        Job(id="linkedin--9", title="Senior DevOps CI/CD Engineer", company="General Dynamics Information Technology", url="u", source="LinkedIn"),
        Job(id="linkedin--10", title="Java Developer", company="X", url="u", source="LinkedIn"),             # not DevOps family
        Job(id="dice--1", title="Java Developer", company="Y", url="u", source="Dice", origin="alert"),         # alerts keep any title
        Job(id="linkedin--11", title="Cloud Engineer", company="Z", url="u", source="LinkedIn", closed=True),   # closed posting
    ], "phrase")
    chosen = s.select()
    assert [j.id for j in chosen] == ["linkedin--9", "dice--1", "linkedin--11"]
    s.store(chosen)
    assert s.stats["new"] == 2 and s.stats["from_alerts"] == 1 and s.stats["by_source"]["Dice"] == 1
    assert [j.id for j in s.stats["watched"]] == ["linkedin--9"]
    s.send_notifications([])
    texts = [p["text"] for p in sent]
    assert any("watched companies" in t for t in texts) and any("2 new roles" in t for t in texts)
    assert all(p["parse_mode"] == "HTML" for p in sent)


def test_quiet_hours_defer_then_flush(fresh_db, monkeypatch):
    from jobfinder import notify

    db = fresh_db
    db.update_setting("telegram", enabled=True, botToken="t", chatIds=["1"],
                      quietHours={"enabled": True, "start": "00:00", "end": "23:59", "mode": "defer"})
    sent = []
    monkeypatch.setattr(notify, "_call", lambda token, method, **p: sent.append(p) or {})
    notify.notify("followupNew", "<b>Stifel</b> wants a call")
    notify.notify("followupNew", "second")
    assert sent == [] and db.query_one("SELECT count(*) n FROM notifications WHERE status='pending'")["n"] == 2
    db.update_setting("telegram", quietHours={"enabled": False, "start": "00:00", "end": "23:59", "mode": "defer"})
    notify.flush_pending()
    assert len(sent) == 1 and "While you were away" in sent[0]["text"] and "second" in sent[0]["text"]
    db.update_setting("telegram", parseMode="plain")
    notify.send_now('<b>X</b> <a href="https://a">role</a>', notify.config())
    assert sent[-1]["text"].strip() == "X role (https://a)" and "parse_mode" not in sent[-1]


def test_bot_commands(fresh_db, monkeypatch):
    from jobfinder import notify

    db = fresh_db
    db.update_setting("telegram", enabled=True, botToken="t", chatIds=["42"], commandsEnabled=True)
    replies, requested = [], []

    def fake(token, method, **p):
        if method == "getUpdates":
            return [{"update_id": 7, "message": {"chat": {"id": 42}, "text": "/scan"}},
                    {"update_id": 8, "message": {"chat": {"id": 99}, "text": "/scan"}},   # not an allowed chat
                    {"update_id": 9, "message": {"chat": {"id": 42}, "text": "/mute 2"}}]
        replies.append(p)
        return {}

    monkeypatch.setattr(notify, "_call", fake)
    notify.poll_commands(lambda by: requested.append(by))
    assert requested == ["telegram"] and len(replies) == 2
    tg = db.get_setting("telegram")
    assert tg["updateOffset"] == 10 and notify.muted(tg)


def test_followup_rules():
    from jobfinder.followups import classify_rules

    assert classify_rules("Your application", "Unfortunately, we have decided to move forward with other candidates.") == "rejection"
    assert classify_rules("Next steps", "We'd like to schedule a phone screen. Please share your availability.") == "interview"
    assert classify_rules("Follow up", "Please send your references and complete the ID.me verification") == "info"
    assert classify_rules("Thanks", "Thank you for applying to Acme!") == "ack"
    assert classify_rules("Quick question", "I came across your profile. Are you open to a contract role?") == "recruiter"
    assert dt  # keep import used
