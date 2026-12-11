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
