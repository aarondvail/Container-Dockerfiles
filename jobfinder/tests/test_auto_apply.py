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
}


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = PAGES.get(self.path.split("?")[0])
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
        saved = documents.get_profile()["answers"]["custom"]
        assert {"q": tool["label"], "a": "Jenkins"} in saved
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
