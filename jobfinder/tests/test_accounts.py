"""Login page, sessions, API keys, admin pages and per-account data separation."""
import os

from fastapi.testclient import TestClient

from conftest import login


def _client():
    from jobfinder.web.main import app

    return TestClient(app)


def _add_job(db, job_id, title):
    db.execute("INSERT INTO jobs (id, title, company, company_slug, url, source, dedupe_key) "
               "VALUES (%s, %s, 'Acme', 'acme', 'https://x', 'LinkedIn', %s)", (job_id, title, f"acme|{title.lower()}"))


def test_pages_need_login(fresh_db):
    c = _client()
    r = c.get("/settings?x=1", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/settings%3Fx%3D1"
    assert c.get("/api/jobs").status_code == 401
    assert c.get("/healthz").status_code == 200
    page = c.get("/login").text
    assert 'name="password"' in page and "No accounts exist yet" not in page


def test_login_logout_and_bad_password(fresh_db):
    c = _client()
    r = c.post("/login", data={"username": "admin", "password": "wrong-password"}, follow_redirects=False)
    assert r.status_code == 401 and "Wrong username or password" in r.text
    r = c.post("/login", data={"username": "ADMIN", "password": os.environ["ADMIN_PASSWORD"], "next": "/followups"},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/followups"
    cookie = r.cookies.get("jf_session") or c.cookies.get("jf_session")
    assert cookie and "httponly" in r.headers["set-cookie"].lower() and "samesite=lax" in r.headers["set-cookie"].lower()
    assert c.get("/").status_code == 200
    assert "admin" in c.get("/account").text
    c.post("/logout")
    assert c.get("/", follow_redirects=False).status_code == 303
    # an old cookie stops working after logout
    c.cookies.set("jf_session", cookie)
    assert c.get("/", follow_redirects=False).status_code == 303


def test_open_redirect_blocked(fresh_db):
    r = _client().post("/login", data={"username": "admin", "password": os.environ["ADMIN_PASSWORD"],
                                       "next": "//evil.example/"}, follow_redirects=False)
    assert r.headers["location"] == "/"


def test_rate_limit(fresh_db):
    c = _client()
    for _ in range(5):
        c.post("/login", data={"username": "admin", "password": "nope-nope-nope"})
    r = c.post("/login", data={"username": "admin", "password": os.environ["ADMIN_PASSWORD"]})
    assert r.status_code == 429


def test_accounts_are_separate(fresh_db):
    from jobfinder import users

    db = fresh_db
    _add_job(db, "linkedin--1", "Admin Job")
    db.set_setting("criteria", {**db.get_setting("criteria"), "queries": ["admin phrase"]})
    bob = users.create_user("bob", "bob-password-1")
    assert bob["schema_name"] == f"u_{bob['id']}"
    with users.use(bob):
        _add_job(db, "linkedin--1", "Bob Job")          # same id, different account: no clash
        assert db.get_setting("criteria")["queries"] != ["admin phrase"]

    a, b = login(_client()), login(_client(), "bob", "bob-password-1")
    assert "Admin Job" in a.get("/").text and "Bob Job" not in a.get("/").text
    assert "Bob Job" in b.get("/").text and "Admin Job" not in b.get("/").text
    b.post("/jobs/linkedin--1/status", data={"status": "applied"})
    assert db.query_one("SELECT status FROM jobs WHERE id='linkedin--1'")["status"] == "new"   # admin's copy untouched
    with users.use(bob):
        assert db.query_one("SELECT stage FROM apps WHERE id='linkedin--1'")["stage"] == "applied"
    b.post("/settings/criteria", data={"queries": "bob phrase", "types": ["Full Time"]})
    assert db.get_setting("criteria")["queries"] == ["admin phrase"]
    with users.use(bob):
        assert db.get_setting("criteria")["queries"] == ["bob phrase"]
    # non-admins can't manage accounts; env-only credentials aren't visible to them
    assert b.get("/admin/users").status_code == 403
    os.environ["LINKEDIN_EMAIL"], os.environ["LINKEDIN_PASSWORD"] = "admin@x.com", "pw"
    try:
        from jobfinder.logins import credentials

        assert credentials("linkedin") == ("admin@x.com", "pw")
        with users.use(bob):
            assert credentials("linkedin") == (None, None)
            assert users.data_dir() != users.DATA
    finally:
        del os.environ["LINKEDIN_EMAIL"], os.environ["LINKEDIN_PASSWORD"]


def test_api_keys(fresh_db):
    from jobfinder import users

    db = fresh_db
    bob = users.create_user("bob", "bob-password-1")
    with users.use(bob):
        _add_job(db, "linkedin--9", "Bob Only")
    b = login(_client(), "bob", "bob-password-1")
    page = b.post("/account/keys", data={"name": "script"}).text
    key = page.split('user-select:all">')[1].split("<")[0]
    assert key.startswith("jf_")
    anon = _client()
    jobs = anon.get("/api/jobs", headers={"X-Api-Key": key}).json()
    assert [j["title"] for j in jobs] == ["Bob Only"]
    assert anon.get("/api/jobs", headers={"Authorization": f"Bearer {key}"}).status_code == 200
    assert db.global_one("SELECT count(*) n FROM auth.api_keys WHERE key_hash=%s", (users.token_hash(key),))["n"] == 1
    assert key not in str(db.global_query("SELECT * FROM auth.api_keys"))   # only the hash is stored
    kid = users.list_api_keys(bob["id"])[0]["id"]
    b.post(f"/account/keys/{kid}/revoke")
    assert anon.get("/api/jobs", headers={"X-Api-Key": key}).status_code == 401
    # someone else's key id can't be revoked from another account
    k2 = users.create_api_key(bob["id"], "second")
    admin = login(_client())
    k2_id = [k for k in users.list_api_keys(bob["id"]) if k["name"] == "second"][0]["id"]
    admin.post(f"/account/keys/{k2_id}/revoke")
    assert anon.get("/api/jobs", headers={"X-Api-Key": k2}).status_code == 200
    # the env key acts as ADMIN_USER
    os.environ["JOBFINDER_API_KEY"] = "env-key"
    try:
        assert anon.get("/api/jobs", headers={"X-Api-Key": "env-key"}).json() == []
    finally:
        del os.environ["JOBFINDER_API_KEY"]


def test_admin_pages(fresh_db):
    from jobfinder import users

    db = fresh_db
    a = login(_client())
    assert a.get("/admin/users").status_code == 200
    a.post("/admin/users", data={"username": "carol", "password": "short"})
    assert users.get_user("carol") is None
    a.post("/admin/users", data={"username": "carol", "password": "carol-password-1"})
    carol = users.get_user("carol")
    assert carol and not carol["is_admin"]
    cc = login(_client(), "carol", "carol-password-1")
    a.post(f"/admin/users/{carol['id']}/disable")
    assert cc.get("/", follow_redirects=False).status_code == 303          # signed out
    assert _client().post("/login", data={"username": "carol", "password": "carol-password-1"}).status_code == 401
    a.post(f"/admin/users/{carol['id']}/enable")
    a.post(f"/admin/users/{carol['id']}/password", data={"password": "carol-password-2"})
    login(_client(), "carol", "carol-password-2")
    me = users.get_user("admin")
    assert "to your own account" in a.post(f"/admin/users/{me['id']}/disable").text
    a.post(f"/admin/users/{carol['id']}/delete", data={"confirm": "wrong"})
    assert users.get_user("carol")
    a.post(f"/admin/users/{carol['id']}/delete", data={"confirm": "carol"})
    assert users.get_user("carol") is None
    assert not db.global_one("SELECT 1 x FROM pg_namespace WHERE nspname=%s", (carol["schema_name"],))


def test_env_admin_adopts_old_data_and_resets_password(fresh_db, monkeypatch):
    from jobfinder import users

    db = fresh_db
    _add_job(db, "linkedin--old", "From before accounts")
    admin = users.get_user("admin")
    assert admin["schema_name"] == "public" and admin["is_admin"]
    monkeypatch.setenv("ADMIN_PASSWORD", "a-new-env-password")
    users.current.set(None)
    db.init_all()
    assert users.authenticate("admin", "a-new-env-password")
    assert not users.authenticate("admin", "admin-password-1")
    c = login(_client(), "admin", "a-new-env-password")
    assert "From before accounts" in c.get("/").text


def test_worker_scans_each_account(fresh_db, monkeypatch):
    from jobfinder import users, worker

    db = fresh_db
    bob = users.create_user("bob", "bob-password-1")
    seen = []
    monkeypatch.setattr(worker, "run_scan", lambda trigger, kind="all": seen.append((users.current.get()["username"], trigger))
                        or {"new": 0, "problems": []})
    monkeypatch.setattr(worker.notify, "poll_commands", lambda _r: None)
    monkeypatch.setattr(worker.notify, "flush_pending", lambda: None)
    with users.use(bob):
        worker.request_scan("web")
    for u in users.active_users():
        with users.use(u):
            worker._tick(worker._UserSchedule())
    assert seen == [("bob", "web")]
