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
