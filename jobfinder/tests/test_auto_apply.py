"""Auto apply against a small fake applicant-tracking site served on localhost."""
import http.server
import threading
import time

import pytest

PAGES = {
    "/job": """<html><body><input placeholder="Search jobs"><h1>DevOps Engineer</h1><p>Great job.</p>
        <a href="/apply1">Apply now</a></body></html>""",
    "/apply1": """<html><body><form id="f" onsubmit="return false">
        <label for="fn">First name *</label><input id="fn" required>
        <label for="ln">Last name *</label><input id="ln" required>
        <label for="em">Email *</label><input id="em" type="email" required>
        <label for="ph">Phone</label><input id="ph">
        <label for="cv">Resume/CV *</label><input id="cv" type="file" required>
        <label for="auth">Are you legally authorized to work in the United States? *</label>
        <select id="auth" required><option value="">Select...</option><option value="y">Yes</option><option value="n">No</option></select>
        <div class="error" id="err"></div>
        <button type="button" onclick="if (document.getElementById('f').reportValidity()) location='/apply2';
          else document.getElementById('err').textContent='Please fill in the required fields'">Next</button>
        </form></body></html>""",
    "/apply2": """<html><body><form id="f" onsubmit="return false">
        <label for="tool">What is your favorite CI tool? *</label><input id="tool" required>
        <label for="g">Gender</label><select id="g"><option value="">Select...</option><option>Male</option>
          <option>Female</option><option>Decline to self-identify</option></select>
        <label><input type="checkbox" id="ok" required> I agree to the privacy policy *</label>
        <button type="button" onclick="if (document.getElementById('f').reportValidity()) location='/review'">Continue</button>
        </form></body></html>""",
    "/review": """<html><body><h2>Review your application</h2><button onclick="location='/thanks'">Submit application</button></body></html>""",
    "/thanks": """<html><body><h1>Thank you for applying!</h1></body></html>""",
    "/himalayas-job": """<html><body><h1>DevOps Engineer</h1><a href="EMPLOYER/careers/123" target="_blank">Apply now</a></body></html>""",
    "/careers/123": """<html><body><h1>DevOps Engineer at Fake Co</h1><button onclick="location='/apply1'">Apply for this job</button></body></html>""",
}


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = PAGES.get(self.path.split("?")[0])
        if body and "EMPLOYER" in body:      # the employer's site: same server, other host name
            body = body.replace("EMPLOYER", f"http://localhost:{self.server.server_address[1]}")
        self.send_response(200 if body else 404)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write((body or "not found").encode())

    def log_message(self, *a):
        pass


@pytest.fixture()
def site():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def _wait(m, states, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        st = m.status()
        if st.get("state") in states:
            return st
        time.sleep(0.5)
    raise AssertionError(f"timed out; last status {m.status()}")


def test_answer_matching():
    from jobfinder import apply

    known = {"first": "Aaron", "last": "Vail", "full": "Aaron Vail", "email": "a@x.com", "phone": "555", "authorized": "Yes",
             "sponsorship": "No", "salary": "150,000", "gender": "Decline to self-identify", "linkedin": "https://li/x",
             "saved": [("Do you have experience with Terraform?", "Yes, 6 years")]}
    for k in ("address", "city", "state", "zip", "location", "country", "github", "website", "relocate", "clearance",
              "start", "heard", "ethnicity", "veteran", "disability", "years_devops", "years_it", "company", "title", "cover_text"):
        known.setdefault(k, "")
    assert apply.answer_for("First Name *", "text", known, {}) == "Aaron"
    assert apply.answer_for("Will you now or in the future require sponsorship?", "select", known, {}) == "No"
    assert apply.answer_for("Are you legally authorized to work in the US?", "select", known, {}) == "Yes"
    assert apply.answer_for("Desired salary", "text", known, {}) == "150,000"
    assert apply.answer_for("Do you have any experience with Terraform?", "text", known, {}) == "Yes, 6 years"
    assert apply.answer_for("Favorite color?", "text", known, {}) is None
    assert apply.answer_for("Favorite color?", "text", known, {"favorite color": "Blue"}) == "Blue"
    assert apply.pick_option("Yes", ["Yes, I am authorized", "No"]) == "Yes, I am authorized"
    assert apply.pick_option("Decline to self-identify", ["Male", "Female", "I don't wish to answer"]) == "I don't wish to answer"
    assert apply.pick_option("Purple", ["Male", "Female"]) is None


def test_auto_apply_walkthrough(fresh_db, site, monkeypatch):
    monkeypatch.setenv("GEOCODER", "off")
    from jobfinder import apply, documents

    db = fresh_db
    p = documents.get_profile()
    p.update({"name": "Aaron Vail", "email": "aaron@example.com", "phone": "555-0100", "headline": "DevOps Engineer",
              "experience": [{"title": "DevOps Engineer", "company": "Acme", "dates": "2019 - Present", "bullets": ["Ran CI"]}],
              "answers": {"workAuthorized": "Yes", "gender": "Decline to self-identify", "custom": []},
              "docDefaults": {"resume": "base", "cover": "none"}})
    documents.save_profile(p)
    db.execute("INSERT INTO jobs (id, title, company, company_slug, url, source, dedupe_key) "
               "VALUES ('fake--1', 'DevOps Engineer', 'Fake Co', 'fake', %s, 'Himalayas', 'fake')", (site + "/job",))
    m = apply.ApplyManager()
    try:
        m.start("fake--1")
        st = _wait(m, {"needs_you", "ready", "error"})
        assert st["state"] == "needs_you", st
        labels = {u["label"]: u for u in st["unknown"]}
        assert any("favorite CI tool" in l for l in labels), labels
        assert not any("First name" in l or "Email" in l for l in labels)     # those came from the profile
        assert any("Resume" in f for f in st["filled"]) and any("authorized" in f for f in st["filled"])
        assert any("Gender" in f for f in st["filled"])                        # optional, but known
        consent = next(u for l, u in labels.items() if "agree" in l)           # consent boxes are always yours
        tool = next(u for l, u in labels.items() if "CI tool" in l)
        m.answer({tool["id"]: "Jenkins", consent["id"]: "checked"}, {tool["id"]})
        st = _wait(m, {"ready", "needs_you", "error"})
        assert st["state"] == "ready", st
        assert db.query_one("SELECT status FROM jobs WHERE id='fake--1'")["status"] == "new"   # nothing sent yet
        assert m.screenshot()[:2] == b"\xff\xd8"                                # a JPEG of the page
        m.send()
        st = _wait(m, {"submitted", "needs_you", "error"})
        assert st["state"] == "submitted", st
        assert db.query_one("SELECT status FROM jobs WHERE id='fake--1'")["status"] == "applied"
        assert db.query_one("SELECT notes FROM apps WHERE id='fake--1'")["notes"] == "Sent with Auto apply"
        learned = {r["label"]: r for r in apply.learned_rows()}
        assert learned[tool["label"]]["answer"] == "Jenkins"          # remembered for next time
        assert learned[consent["label"]]["answer"] is None             # consent boxes: recorded, never auto-ticked
    finally:
        m.call(m._close)


def test_apply_pages(fresh_db):
    from fastapi.testclient import TestClient

    from conftest import login
    from jobfinder.web.main import app

    fresh_db.execute("INSERT INTO jobs (id, title, company, company_slug, url, source, dedupe_key) "
                     "VALUES ('j1', 'DevOps Engineer', 'Co', 'co', 'https://x', 'LinkedIn', 'j1')")
    c = login(TestClient(app))
    page = c.get("/apply/j1").text
    assert "Start Auto apply" in page and "never presses the final Submit" in page
    assert "Auto apply" in c.get("/").text and "make-docs" in c.get("/").text
    assert c.get("/apply-status").json()["state"] == "none"


def test_doc_defaults_and_list_button(fresh_db):
    from fastapi.testclient import TestClient

    from conftest import login
    from jobfinder import documents
    from jobfinder.web.main import app

    db = fresh_db
    db.execute("INSERT INTO jobs (id, title, company, company_slug, url, source, dedupe_key) "
               "VALUES ('j2', 'DevOps Engineer', 'Co', 'co', 'https://x', 'LinkedIn', 'j2')")
    c = login(TestClient(app))
    r = c.post("/jobs/j2/package", headers={"Accept": "application/json"})
    assert r.status_code == 400 and "Profile" in r.json()["error"]           # no profile yet
    c.post("/profile", data={"name": "Aaron Vail", "exp-0-title": "DevOps Engineer", "exp-0-company": "Acme",
                             "exp-0-dates": "2019 - Present", "exp-0-bullets": "Ran CI",
                             "doc_resume": "base", "doc_cover": "none"})
    assert documents.doc_defaults() == {"resume": "base", "cover": "none", "redo": False}
    assert 'value="base" selected' in c.get("/profile").text
    c.post("/jobs/j2/package", headers={"Accept": "application/json"})
    for _ in range(40):
        st = c.get("/docs-status?ids=j2").json()["j2"]
        if st["state"] != "running":
            break
        time.sleep(0.25)
    assert st["state"] == "done" and st["resume"] and not st["cover"], st
    assert documents.get_resume("j2")["source"] == "base"
    page = c.get("/").text
    assert 'href="/jobs/j2/resume.docx"' in page                            # download link in the row
    assert c.get("/jobs/j2/resume.docx").status_code == 200


def test_learned_answers_and_employer_link(fresh_db, site, monkeypatch):
    """Second time round it answers from what it learned, and it follows a job board's link to the employer."""
    monkeypatch.setenv("GEOCODER", "off")
    from jobfinder import apply, documents

    db = fresh_db
    p = documents.get_profile()
    p.update({"name": "Aaron Vail", "email": "aaron@example.com", "phone": "555-0100",
              "experience": [{"title": "DevOps Engineer", "company": "Acme", "dates": "2019 - Present", "bullets": ["Ran CI"]}],
              "answers": {"workAuthorized": "Yes", "custom": []}, "docDefaults": {"resume": "base", "cover": "none"}})
    documents.save_profile(p)
    apply.learn("What is your favorite CI tool? *", "text", [], "Jenkins")
    db.execute("INSERT INTO jobs (id, title, company, company_slug, url, source, dedupe_key) "
               "VALUES ('him--1', 'DevOps Engineer', 'Fake Co', 'fake', %s, 'Himalayas', 'him')", (site + "/himalayas-job",))
    m = apply.ApplyManager()
    try:
        m.start("him--1")
        st = _wait(m, {"needs_you", "ready", "error"})
        assert st["state"] == "needs_you", st
        assert st["url"].startswith("http://localhost:")                      # followed the link to the employer
        labels = [u["label"] for u in st["unknown"]]
        assert labels == [l for l in labels if "agree" in l], labels           # only the consent box is left
        assert any("CI tool" in f and "Jenkins" in f for f in st["filled"])
        assert apply.learned_rows()[0]["seen"] >= 1
    finally:
        m.call(m._close)


def test_race_and_hispanic_variants():
    from jobfinder import apply

    base = {k: "" for k in ("first", "last", "full", "email", "phone", "address", "city", "state", "zip", "location",
                            "country", "linkedin", "github", "website", "authorized", "sponsorship", "relocate",
                            "clearance", "start", "salary", "heard", "gender", "veteran", "disability",
                            "years_devops", "years_it", "company", "title", "cover_text")}
    known = {**base, "ethnicity": "White", "saved": [], "learned": {}}
    race_opts = ["American Indian or Alaska Native", "Asian", "White (Not Hispanic or Latino)", "Decline to self identify"]
    ans = apply.answer_for("Race", "select", known, {}, race_opts)
    assert apply.pick_option(ans, race_opts) == "White (Not Hispanic or Latino)"
    assert apply.answer_for("Are you Hispanic or Latino?", "radio", known, {}, ["Yes", "No"]) == "No"
    eth_opts = ["Hispanic or Latino", "Not Hispanic or Latino", "Decline to self-identify"]
    assert apply.pick_option(apply.answer_for("Ethnicity", "select", known, {}, eth_opts), eth_opts) == "Not Hispanic or Latino"
    known["ethnicity"] = "Hispanic or Latino"
    assert apply.answer_for("Are you Hispanic/Latino?", "radio", known, {}, ["Yes", "No"]) == "Yes"
    known["ethnicity"] = "Decline to self-identify"
    assert apply.pick_option(apply.answer_for("Race/Ethnicity", "select", known, {}, race_opts), race_opts) == "Decline to self identify"
    # learned answers match reworded questions
    known.update(ethnicity="White", learned_rows=[{"label": "How many years of Terraform experience do you have?", "answer": "6"}])
    assert apply.answer_for("Years of experience with Terraform?", "text", known, {}) == "6"


def test_himalayas_employer_link(site):
    """With a signed-in page, the employer's link is read from Himalayas' apply pop-up (not social links)."""
    from playwright.sync_api import sync_playwright

    from jobfinder.sources import himalayas

    PAGES["/companies/fake/jobs/devops"] = """<html><body><a href="https://twitter.com/fake">Twitter</a>
        <div role="dialog"><h2>Apply</h2><a href="EMPLOYER/careers/123">Apply on company website</a></div></body></html>"""
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        page = b.new_page()
        link, why = himalayas.employer_link(page, site + "/companies/fake/jobs/devops?utm_source=api")
        b.close()
    assert link.startswith("http://localhost:") and link.endswith("/careers/123") and why == ""
    assert himalayas.SIGNUP.search("https://himalayas.app/signup/talent?redirect=%2Fcompanies")


def test_scan_swaps_himalayas_links(fresh_db, monkeypatch):
    from jobfinder import logins, scanner
    from jobfinder.sources import himalayas

    db = fresh_db
    db.execute("INSERT INTO jobs (id, title, company, company_slug, url, source, dedupe_key, fit) VALUES "
               "('h1','DevOps','Co','co','https://himalayas.app/companies/co/jobs/devops?utm_source=api','Himalayas','h1',90),"
               "('h2','SRE','Co2','co2','https://himalayas.app/companies/co2/jobs/sre?utm_source=api','Himalayas','h2',70)")
    monkeypatch.setattr(logins, "login_rows", lambda: {"himalayas": {"enabled": True}})
    links = {"devops": ("https://boards.greenhouse.io/co/jobs/1", ""), "sre": (None, "none")}
    monkeypatch.setattr(himalayas, "employer_link", lambda page, url: links["devops" if "devops" in url else "sre"])
    monkeypatch.setattr(himalayas, "employer_link_http", lambda url, cookies: (None, "none"))

    class FakeCtx:
        def new_page(self):
            return type("P", (), {"close": lambda self: None})()

        def cookies(self):
            return []

    class FakeBrowsers:
        def signed_in(self, site):
            return FakeCtx()

        def release(self, site):
            pass

    scanner.Scan("test").himalayas_links(FakeBrowsers())
    r1 = db.query_one("SELECT url, board_url FROM jobs WHERE id='h1'")
    assert r1["url"] == "https://boards.greenhouse.io/co/jobs/1" and r1["board_url"].startswith("https://himalayas.app/")
    r2 = db.query_one("SELECT url, board_url, link_checked_at FROM jobs WHERE id='h2'")
    assert r2["board_url"] is None and r2["link_checked_at"] is not None           # not retried for 3 days
    # signed out: one clear problem, links untouched
    db.execute("UPDATE jobs SET link_checked_at=NULL WHERE id='h2'")
    links["sre"] = (None, "signed_out")
    s = scanner.Scan("test")
    s.himalayas_links(FakeBrowsers())
    assert any("Himalayas sign-in has ended" in p for p in s.problems)


def test_checkbox_human_check_is_reported():
    from jobfinder import apply

    class Fr:
        def __init__(self, url): self.url = url

    class Page:
        url = "https://jobs.example.com/apply"
        frames = [Fr("https://jobs.example.com/apply"), Fr("https://challenges.cloudflare.com/cdn-cgi/challenge-platform/turnstile")]
        def title(self): return "Apply"
        def evaluate(self, js): return "Apply for DevOps Engineer"

    assert apply.human_check(Page()) == "a human-verification checkbox"
    assert apply._site_of("https://himalayas.app/companies/x/jobs/y") == "himalayas"



def test_himalayas_lookup_by_plain_request(site):
    from jobfinder.sources import himalayas

    PAGES["/companies/avaya/jobs/devops"] = """<html><body><a href="https://twitter.com/avaya">Twitter</a>
        <div class="Modal_root"><a href="https://careers.avaya.com/job/123">Apply on company website</a></div></body></html>"""
    PAGES["/companies/blocked/jobs/x"] = "<html><head><title>Just a moment...</title></head><body>Checking your browser</body></html>"
    assert himalayas.employer_link_http(site + "/companies/avaya/jobs/devops", []) == ("https://careers.avaya.com/job/123", "")
    assert himalayas.employer_link_http(site + "/companies/blocked/jobs/x", []) == (None, "blocked")


def test_auto_apply_asks_for_link_instead_of_opening_himalayas(fresh_db, site, monkeypatch):
    monkeypatch.setenv("GEOCODER", "off")
    from fastapi.testclient import TestClient

    from conftest import login
    from jobfinder import apply, documents
    from jobfinder.sources import himalayas
    from jobfinder.web import main

    db = fresh_db
    p = documents.get_profile()
    p.update({"name": "Aaron Vail", "email": "a@example.com",
              "experience": [{"title": "DevOps", "company": "Acme", "dates": "2019 - Present", "bullets": ["x"]}],
              "answers": {"workAuthorized": "Yes", "custom": []}, "docDefaults": {"resume": "base", "cover": "none"}})
    documents.save_profile(p)
    db.execute("INSERT INTO jobs (id, title, company, company_slug, url, source, dedupe_key) VALUES "
               "('av--1', 'DevOps Engineer', 'Avaya', 'avaya', 'https://himalayas.app/companies/avaya/jobs/devops?utm_source=api', 'Himalayas', 'av')")
    monkeypatch.setattr(himalayas, "employer_link_http", lambda url, cookies: (None, "blocked"))
    m = apply.ApplyManager()
    monkeypatch.setattr(apply, "manager", m)
    try:
        m.start("av--1")
        st = _wait(m, {"needs_link", "needs_you", "ready", "error"})
        assert st["state"] == "needs_link", st
        assert "himalayas.app" not in (st.get("url") or "")                    # never opened Himalayas
        c = login(TestClient(main.app))
        page = c.get("/apply/av--1").text
        assert "Use this link and continue" in page and "Open on Himalayas" in page
        r = c.post("/jobs/av--1/apply-link", data={"link": "https://himalayas.app/x", "then": "apply"})
        assert "isn" in r.text                                                 # a Himalayas link is refused
        c.post("/jobs/av--1/apply-link", data={"link": site + "/apply1", "then": "apply"})
        row = db.query_one("SELECT url, board_url FROM jobs WHERE id='av--1'")
        assert row["url"] == site + "/apply1" and row["board_url"].startswith("https://himalayas.app/")
        st = _wait(m, {"needs_you", "ready", "error"})
        assert st["url"].startswith(site), st                                   # carried on at the employer's form
    finally:
        m.call(m._close)


def test_himalayas_sales_popup_is_ignored():
    from jobfinder.sources import himalayas

    links = [
        {"href": "https://checkout.stripe.com/pay/abc", "host": "checkout.stripe.com", "text": "Apply with Himalayas AI", "dialog": True},
        {"href": "https://ai-tools.example/upgrade", "host": "ai-tools.example", "text": "Upgrade to Pro and apply faster", "dialog": True},
        {"href": "https://careers.avaya.com/job/123", "host": "careers.avaya.com", "text": "Apply on company website", "dialog": False},
    ]
    assert himalayas._pick(links) == "https://careers.avaya.com/job/123"
