"""Sign-in API against a fake site served locally: email + password, then an emailed code."""
import http.server
import re
import threading

import pytest
from fastapi.testclient import TestClient

PAGES = {
    "/login": """<html><body><form action="/after-password" method="get">
        <input id="username" name="u"><input type="password" name="p"><button type="submit">Sign in</button></form></body></html>""",
    "/after-password": """<html><body><form action="/after-code" method="get">
        <p>We sent a code to your email</p><input name="pin" autocomplete="one-time-code"><button type="submit">Verify</button>
        </form></body></html>""",
    "/captcha": "<html><title>Security Check</title><body>Please verify you are human</body></html>",
}


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/after-code":
            ok = "pin=424242" in self.path
            self.send_response(302)
            if ok:
                self.send_header("Set-Cookie", "li_at=session123; Path=/; Max-Age=86400")
            self.send_header("Location", "/feed/" if ok else "/after-password")
            self.end_headers()
            return
        if path == "/feed/":
            if "li_at=" not in (self.headers.get("Cookie") or ""):
                self.send_response(302); self.send_header("Location", "/login"); self.end_headers(); return
            body = "<html><body>Your feed</body></html>"
        else:
            body = PAGES.get(path, "<html><body>home</body></html>")
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body.encode())


@pytest.fixture()
def fake_site(fresh_db, monkeypatch, tmp_path):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    from jobfinder import browser, logins

    monkeypatch.setitem(browser.SITES, "linkedin", {
        "home": base, "login": base + "/login", "check": base + "/feed/",
        "login_url": re.compile(r"/(login|after-password)"), "cookie": "li_at"})
    monkeypatch.setattr(browser, "profiles", lambda: tmp_path)
    monkeypatch.setattr(logins, "profiles", lambda: tmp_path)
    yield base
    srv.shutdown()


def test_password_then_code_via_api(fake_site, monkeypatch):
    monkeypatch.setenv("JOBFINDER_API_KEY", "k")
    from jobfinder.web import main

    c = TestClient(main.app)
    assert c.post("/api/logins/linkedin/start", json={"email": "a@b.c", "password": "pw"}).status_code == 401
    h = {"X-Api-Key": "k"}
    r = c.post("/api/logins/linkedin/start", json={"email": "a@b.c", "password": "pw"}, headers=h).json()
    assert r["state"] == "code_required", r
    assert c.get("/api/logins/linkedin/screenshot", headers=h).headers["content-type"] == "image/png"
    assert c.post("/api/logins/linkedin/code", json={"code": "111"}, headers=h).json()["state"] == "code_required"
    r = c.post("/api/logins/linkedin/code", json={"code": "424 242"}, headers=h).json()
    assert r["state"] == "signed_in", r
    from jobfinder import db
    row = db.query_one("SELECT enabled, status FROM site_logins WHERE site='linkedin'")
    assert row["enabled"] and row["status"] == "signed in"
    assert c.post("/api/logins/linkedin/check", headers=h).json()["state"] == "signed_in"   # saved in the profile
    assert c.get("/healthz").status_code == 200


def test_captcha_is_reported_not_solved(fake_site, monkeypatch):
    from jobfinder import browser
    from jobfinder.logins import manager

    browser.SITES["linkedin"]["login"] = fake_site + "/captcha"
    r = manager.start("linkedin", "a@b.c", "pw")
    assert r["state"] == "check_required"
    manager.cancel("linkedin")


def test_cookie_import(fake_site):
    from jobfinder.logins import manager, parse_cookies

    host = fake_site.split("//")[1].split(":")[0]
    r = manager.import_cookies("linkedin", f'[{{"name": "li_at", "value": "abc", "domain": "{host}", "path": "/"}}]')
    assert r["state"] == "signed_in", r
    assert parse_cookies("li_at=abc; JSESSIONID=x", "linkedin")[0]["name"] == "li_at"
    txt = f"#HttpOnly_{host}\tFALSE\t/\tTRUE\t0\tli_at\tzzz\n"
    c = parse_cookies(txt, "linkedin")[0]
    assert c["httpOnly"] and c["value"] == "zzz" and c["expires"] > 0      # kept when the browser closes


def test_parse_real_domains():
    from jobfinder.logins import parse_cookies

    cs = parse_cookies('[{"name":"li_at","value":"v","domain":".www.linkedin.com","expirationDate":1999999999.5,"sameSite":"no_restriction"},'
                       '{"name":"x","value":"y","domain":".google.com"}]', "linkedin")
    assert [c["name"] for c in cs] == ["li_at"] and cs[0]["sameSite"] == "None" and cs[0]["expires"] == 1999999999
