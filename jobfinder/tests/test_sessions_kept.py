def test_session_cookies_survive_closing(tmp_path):
    """Chromium drops cookies without an expiry when it closes; Job Finder keeps them, or every scan is signed out."""
    from playwright.sync_api import sync_playwright

    from jobfinder.browser import keep_session_cookies

    prof = str(tmp_path / "indeed")
    cookie = {"name": "SOCK", "value": "abc", "domain": ".indeed.com", "path": "/", "secure": True, "sameSite": "Lax"}
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(prof, headless=True)
        ctx.add_cookies([{**cookie, "name": "LOST", "value": "x"}])     # a plain session cookie, closed as before
        ctx.close()
        ctx = pw.chromium.launch_persistent_context(prof, headless=True)
        assert not [c for c in ctx.cookies() if c["name"] == "LOST"]     # this was the bug
        ctx.add_cookies([cookie])
        assert keep_session_cookies(ctx) == 1
        ctx.close()
        ctx = pw.chromium.launch_persistent_context(prof, headless=True)
        kept = [c for c in ctx.cookies() if c["name"] == "SOCK"]
        ctx.close()
    assert kept and kept[0]["value"] == "abc" and kept[0]["expires"] > 0


def test_imported_session_cookies_get_an_expiry():
    import json
    import time

    from jobfinder.logins import parse_cookies

    text = json.dumps([{"name": "CTK", "value": "1", "domain": ".indeed.com", "session": True},
                       {"name": "SHOE", "value": "2", "domain": ".indeed.com", "expirationDate": time.time() + 999}])
    got = {c["name"]: c for c in parse_cookies(text, "indeed")}
    assert got["CTK"]["expires"] > time.time() + 20 * 86400
    assert parse_cookies("CTK=1; SHOE=2", "indeed")[0]["expires"] > time.time()


def test_snapshot_lists_names_not_values(tmp_path):
    from playwright.sync_api import sync_playwright

    from jobfinder.browser import snapshot

    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(str(tmp_path / "dice"), headless=True)
        ctx.add_cookies([{"name": "access", "value": "SECRET", "domain": ".dice.com", "path": "/"},
                         {"name": "other", "value": "x", "domain": ".example.com", "path": "/"}])
        snap = snapshot(ctx, "dice")
        ctx.close()
    assert [c["name"] for c in snap["cookies"]] == ["access"] and snap["cookies"][0]["expires"] == "session"
    assert "SECRET" not in str(snap)


def test_scan_releases_profile_and_keeps_sign_in_after_bot_check(fresh_db, monkeypatch):
    from jobfinder import logins, notify, scanner
    from jobfinder.browser import Browsers, profile_lock

    db = fresh_db
    db.execute("UPDATE site_logins SET enabled=TRUE WHERE site='indeed'")
    db.update_setting("telegram", enabled=True, botToken="t", chatIds=["1"])
    sent = []
    monkeypatch.setattr(notify, "_call", lambda token, method, **p: sent.append(p) or {})
    monkeypatch.setattr(logins, "ensure_session", lambda b, site: (False, "the site showed a human check"))
    s = scanner.Scan("test")
    assert s.site_session(None, "indeed") is True                     # still searches with the saved sign-in
    assert any("Indeed needs you to sign in again" in p["text"] for p in sent)   # and the alert still goes out
    with Browsers() as b:
        b.signed_in("indeed")
        b.release("indeed")
        with profile_lock("indeed"):                                   # the sign-in page can have it now
            pass


def test_sign_in_page_shows_comparison(admin_client, fresh_db):
    import json

    diag = {"after sign-in": {"at": "2026-12-11T22:36:40+00:00", "ok": True, "why": "", "url": "https://www.dice.com/dashboard/profiles",
                              "cookies": [{"name": "access", "expires": "session", "domain": ".dice.com"},
                                          {"name": "refresh", "expires": "2027-01-10", "domain": ".dice.com"}],
                              "local": ["auth.user"], "session": ["auth.token"]},
            "scan check": {"at": "2026-12-11T22:42:27+00:00", "ok": False, "why": "the site asked to sign in again",
                           "url": "https://www.dice.com/dashboard/login", "cookies": [{"name": "refresh", "expires": "2027-01-10", "domain": ".dice.com"}],
                           "local": ["auth.user"], "session": []}}
    fresh_db.execute("UPDATE site_logins SET diag=%s WHERE site='dice'", (json.dumps(diag),))
    page = admin_client.get("/logins/dice").text
    assert "What Job Finder saw" in page and "missing" in page and "auth.token" in page


def test_check_waits_for_site_to_restore_sign_in(monkeypatch, tmp_path):
    """Dice starts on its login page and signs you back in from storage a moment later."""
    import http.server
    import re
    import threading

    from playwright.sync_api import sync_playwright

    from jobfinder import browser

    pages = {
        "/dashboard/profiles": "<script>location='/dashboard/login?redirectUrl=%2Fprofile'</script>",
        "/dashboard/login": """<p>Log in</p><script>if (localStorage.getItem('refreshToken'))
                                setTimeout(() => location='/profile', 3000)</script>""",
        "/profile": "<h1>Your profile</h1>",
    }

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers()
            self.wfile.write(pages.get(self.path.split("?")[0], "").encode())

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    monkeypatch.setitem(browser.SITES, "dice", {**browser.SITES["dice"], "home": base, "check": base + "/dashboard/profiles",
                                                "login_url": re.compile(r"/dashboard/login")})
    try:
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(str(tmp_path / "p"), headless=True)
            assert browser._is_signed_in(ctx, "dice") == (False, "the site asked to sign in again")   # no token: out
            page = ctx.new_page(); page.goto(base + "/profile"); page.evaluate("localStorage.setItem('refreshToken', 'x')"); page.close()
            assert browser._is_signed_in(ctx, "dice") == (True, "")                                    # token: back in
            ctx.close()
    finally:
        srv.shutdown()


def test_after_sign_in_is_recorded(fresh_db, monkeypatch):
    from jobfinder import browser, logins

    def fake_check(ctx, site):
        browser.LAST_SEEN[("_pending", site)] = {"at": "2026-12-11T23:00:00+00:00", "url": "https://www.dice.com/profile",
                                                 "cookies": [], "local": ["refreshToken"], "session": ["tok"]}
        return True, ""
    monkeypatch.setattr(browser, "_is_signed_in", fake_check)
    monkeypatch.setattr(logins, "fill_credentials", lambda page, ctx, site, e, p: logins._state(page, ctx, site))
    m = logins.LoginManager()
    r = m.start("dice", "a@b.c", "pw")
    assert r["state"] == "signed_in"
    assert "after sign-in" in fresh_db.query_one("SELECT diag FROM site_logins WHERE site='dice'")["diag"]


def test_indeed_google_account_signs_in_with_a_code(monkeypatch):
    """Indeed's screens for a Google-linked account: never click 'Continue with Google'; take the emailed code."""
    import http.server
    import re
    import threading

    from playwright.sync_api import sync_playwright

    from jobfinder import browser, logins

    footer = "<p>This site is protected by reCAPTCHA and the Google Privacy Policy and Terms of Service apply.</p>"
    pages = {
        "/auth": """<h1>Ready to take the next step?</h1>
            <button onclick="location='/google'">Continue with Google</button><button onclick="location='/apple'">Continue with Apple</button>
            <form onsubmit="location='/welcome'; return false"><label>Email address *<input type="email" name="email"></label>
            <button type="submit">Continue →</button></form>""" + footer,
        "/welcome": """<h1>Welcome back</h1><p>Your email is securely powered by Google.</p>
            <button onclick="location='/google'">Continue with Google</button>
            <a href="/code">Sign in with a code instead</a>""" + footer,
        "/code": """<p>We sent a code to your email.</p><input autocomplete="one-time-code" name="code"><button type="submit">Sign in</button>""",
        "/google": "<h1>Google sign-in</h1>", "/apple": "<h1>Apple</h1>",
    }

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers()
            self.wfile.write(pages.get(self.path.split("?")[0], "").encode())

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    monkeypatch.setitem(browser.SITES, "indeed", {**browser.SITES["indeed"], "home": base, "login": base + "/auth",
                                                  "login_url": re.compile(r"/auth|/welcome|/code")})
    try:
        with sync_playwright() as pw:
            b = pw.chromium.launch()
            ctx = b.new_context()
            page = ctx.new_page()
            page.goto(base + "/welcome")
            assert browser.challenge_on(page) is None            # the reCAPTCHA fine print isn't a check
            state, msg = logins.fill_credentials(page, ctx, "indeed", "aaron@example.com", None)
            assert "/google" not in page.url and "/apple" not in page.url
            assert page.url.endswith("/code") and state == "code_required", (page.url, state, msg)
            b.close()
    finally:
        srv.shutdown()
