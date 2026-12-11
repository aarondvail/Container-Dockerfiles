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
