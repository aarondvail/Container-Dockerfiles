import datetime as dt

import pytest
from fastapi.testclient import TestClient


# ---- open sign-ups -------------------------------------------------------------------------------------------
def _client():
    from jobfinder.web.main import app

    return TestClient(app)


def test_signup_closed_by_default(fresh_db, monkeypatch):
    monkeypatch.delenv("ALLOW_SIGNUP", raising=False)
    c = _client()
    assert "Create an account" not in c.get("/login").text
    assert c.get("/signup").status_code == 404
    r = c.post("/signup", data={"username": "mallory", "password": "x" * 12, "confirm": "x" * 12})
    assert r.status_code == 404
    from jobfinder import users
    assert users.get_user("mallory") is None


def test_signup_open(fresh_db, monkeypatch):
    monkeypatch.setenv("ALLOW_SIGNUP", "true")
    from jobfinder import users

    c = _client()
    assert "Create an account" in c.get("/login").text
    assert c.get("/signup").status_code == 200
    r = c.post("/signup", data={"username": "dana", "password": "pw-1234567", "confirm": "different-1"})
    assert r.status_code == 400 and "match" in r.text
    r = c.post("/signup", data={"username": "dana", "password": "short", "confirm": "short"})
    assert r.status_code == 400 and "at least" in r.text
    r = c.post("/signup", data={"username": "admin", "password": "pw-1234567", "confirm": "pw-1234567"})
    assert r.status_code == 400 and "already" in r.text
    r = c.post("/signup", data={"username": "dana", "password": "pw-1234567", "confirm": "pw-1234567"},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/profile"
    u = users.get_user("dana")
    assert u and not u["is_admin"] and u["schema_name"].startswith("u_")
    # signed in straight away, as an ordinary user
    assert c.get("/profile").status_code == 200
    assert c.get("/admin/users").status_code == 403
    # a fresh client can log in with the new password
    from conftest import login
    login(_client(), "dana", "pw-1234567")


def test_signup_rate_limit(fresh_db, monkeypatch):
    monkeypatch.setenv("ALLOW_SIGNUP", "1")
    from jobfinder import users

    monkeypatch.setattr(users, "SIGNUPS_PER_HOUR", 2)
    for name in ("one-user", "two-user"):
        r = _client().post("/signup", data={"username": name, "password": "pw-1234567", "confirm": "pw-1234567"},
                           follow_redirects=False)
        assert r.status_code == 303
    r = _client().post("/signup", data={"username": "three-user", "password": "pw-1234567", "confirm": "pw-1234567"})
    assert r.status_code == 429
    assert users.get_user("three-user") is None


# ---- time zone -------------------------------------------------------------------------------------------------
@pytest.fixture()
def tz(monkeypatch):
    from jobfinder import clock

    def set_tz(value):
        if value is None:
            monkeypatch.delenv("TIMEZONE", raising=False)
        else:
            monkeypatch.setenv("TIMEZONE", value)
        clock.zone.cache_clear()
        return clock

    yield set_tz
    clock.zone.cache_clear()


WINTER = dt.datetime(2026, 1, 15, 17, 0, tzinfo=dt.timezone.utc)
SUMMER = dt.datetime(2026, 7, 15, 17, 0, tzinfo=dt.timezone.utc)


def test_default_switches_est_edt(tz):
    clock = tz(None)
    assert clock.fmt(WINTER) == "Jan 15 12:00 EST"
    assert clock.fmt(SUMMER) == "Jul 15 13:00 EDT"
    assert "automatically" in clock.describe()
    for alias in ("ET", "auto", "eastern"):
        assert tz(alias).fmt(WINTER).endswith("EST")


def test_force_edt_and_est(tz):
    clock = tz("EDT")
    assert clock.fmt(WINTER) == "Jan 15 13:00 EDT"   # no switch to EST in winter
    assert clock.fmt(SUMMER) == "Jul 15 13:00 EDT"
    assert "all year" in clock.describe()
    clock = tz("est")
    assert clock.fmt(SUMMER) == "Jul 15 12:00 EST"


def test_other_zones_and_bad_value(tz):
    assert tz("America/Chicago").fmt(WINTER) == "Jan 15 11:00 CST"
    assert tz("UTC").fmt(WINTER) == "Jan 15 17:00 UTC"
    clock = tz("Mars/Olympus")                       # bad value: falls back to Eastern
    assert clock.fmt(WINTER).endswith("EST")
    with pytest.raises(ValueError):
        clock.parse("Mars/Olympus")


def test_fmt_edge_cases(tz):
    clock = tz(None)
    assert clock.fmt(None) == ""
    assert clock.fmt(dt.datetime(2026, 1, 15, 17, 0)) == "Jan 15 12:00 EST"      # naive = UTC
    assert clock.fmt("2026-07-15T17:00:00+00:00", "%H:%M") == "13:00 EDT"       # ISO strings (Telegram mute)
    assert clock.fmt(dt.date(2026, 1, 15), "%b %d", False) == "Jan 15"
    # just after midnight UTC is still the previous day in Eastern time
    assert clock.fmt(dt.datetime(2026, 1, 16, 2, 0, tzinfo=dt.timezone.utc), "%b %d", False) == "Jan 15"


def test_schedule_follows_server_zone(tz):
    from jobfinder.worker import _next_run

    tz("EDT")
    after = dt.datetime(2026, 1, 15, 12, 0, tzinfo=dt.timezone.utc)                 # 08:00 EDT
    for zone in ("", "America/New_York", None):                                     # blank and the old default
        nxt = _next_run({"cron": "0 9 * * *", "timezone": zone}, after)
        assert nxt.astimezone(dt.timezone.utc).hour == 13                           # 09:00 EDT = 13:00 UTC
    tz(None)
    nxt = _next_run({"cron": "0 9 * * *", "timezone": ""}, after)
    assert nxt.astimezone(dt.timezone.utc).hour == 14                               # 09:00 EST = 14:00 UTC
    nxt = _next_run({"cron": "0 9 * * *", "timezone": "UTC"}, after)
    assert nxt.astimezone(dt.timezone.utc).hour == 9


def test_follow_up_due_uses_zone(tz):
    from jobfinder.rules import business_days_due

    tz(None)
    due = business_days_due(dt.datetime(2026, 1, 15, 15, 0, tzinfo=dt.timezone.utc))   # Thursday
    assert (due.weekday(), due.hour, due.strftime("%Z")) == (0, 17, "EST")              # Monday 5pm EST
    tz("EDT")
    due = business_days_due(dt.datetime(2026, 1, 15, 15, 0, tzinfo=dt.timezone.utc))
    assert due.strftime("%Z") == "EDT"


def test_pages_show_local_time(admin_client, tz):
    tz(None)
    page = admin_client.get("/settings").text
    assert "Server time: Eastern" in page
    r = admin_client.post("/settings/schedule", data={"cron": "0 9 * * *", "timezone": "Nowhere/Land"})
    assert r.status_code == 400
    r = admin_client.post("/settings/schedule", data={"cron": "0 9 * * *", "timezone": "EDT"}, follow_redirects=False)
    assert r.status_code == 303
    assert "UTC" not in admin_client.get("/runs").text


# ---- Gmail errors ------------------------------------------------------------------------------------------------
def _http_error(status, reason, message):
    import json

    from googleapiclient.errors import HttpError

    class Resp(dict):
        pass

    resp = Resp(status=str(status)); resp.status = status; resp.reason = reason
    body = json.dumps({"error": {"code": status, "message": message, "errors": [{"reason": reason}]}}).encode()
    return HttpError(resp, body, uri="https://gmail.googleapis.com/gmail/v1/users/me/threads/abc?format=full&alt=json")


def test_gmail_errors_are_readable():
    from jobfinder import gmail

    m = gmail.explain(_http_error(401, "required", "Login Required."))
    assert "Reconnect" in m and "googleapis" not in m
    m = gmail.explain(_http_error(403, "accessNotConfigured", "Gmail API has not been used in project 123"))
    assert "Gmail API is turned off" in m
    assert "slow down" in gmail.explain(_http_error(429, "rateLimitExceeded", "Too many"))
    assert "on its side" in gmail.explain(_http_error(503, "backendError", "Backend Error"))

    from google.auth.exceptions import RefreshError
    assert "7 days" in gmail.explain(RefreshError("invalid_grant: Token has been expired or revoked."))


def test_get_thread_skips_deleted_and_explains_others():
    from jobfinder import gmail

    class Req:
        def __init__(self, err): self.err = err
        def execute(self, num_retries=0): raise self.err

    class Svc:
        def __init__(self, err): self.err = err
        def users(self): return self
        def threads(self): return self
        def get(self, **kw): return Req(self.err)

    assert gmail.get_thread(Svc(_http_error(404, "notFound", "Not Found")), "abc")["messages"] == []
    with pytest.raises(gmail.GmailError) as e:
        gmail.get_thread(Svc(_http_error(401, "required", "Login Required.")), "abc")
    assert "googleapis" not in str(e.value)


def test_problem_text_drops_google_api_links():
    from jobfinder.scanner import Scan

    s = Scan.__new__(Scan); s.problems = []
    s.problem("Checking replies failed: <HttpError 500 when requesting https://gmail.googleapis.com/gmail/v1/x?alt=json>")
    assert "googleapis" not in s.problems[0] and "(Google API)" in s.problems[0]


def test_gmail_calls_are_paced(monkeypatch):
    from jobfinder import gmail

    slept = []
    clock = [1000.0]
    monkeypatch.setattr(gmail, "UNITS_PER_MINUTE", 50)
    monkeypatch.setattr(gmail.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(gmail.time, "sleep", lambda s: (slept.append(s), clock.__setitem__(0, clock[0] + s)))
    gmail._spent.clear()
    for _ in range(5):
        gmail._pace(10)                 # 50 units: fits in the minute
    assert not slept
    gmail._pace(10)                     # the 6th waits until the first falls out of the window
    assert sum(slept) >= 60
    gmail._spent.clear()


def test_log_hides_telegram_token():
    import logging

    from jobfinder.cli import _HideSecrets

    rec = logging.LogRecord("httpx", logging.INFO, "", 0, 'HTTP Request: POST %s "200"',
                            ("https://api.telegram.org/bot9086786869:AAEY1_abc-DEF/sendMessage",), None)
    _HideSecrets().filter(rec)
    assert "AAEY1" not in rec.getMessage() and "bot<token>/sendMessage" in rec.getMessage()
