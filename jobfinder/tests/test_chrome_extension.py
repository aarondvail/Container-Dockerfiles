"""The Chrome extension, end to end in real Chromium: Job Finder -> Himalayas (served locally) -> employer form."""
import io
import socket
import tempfile
import threading
import time
import zipfile

import pytest

from test_auto_apply import Handler  # the fake employer site


def _free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close(); return port


@pytest.fixture()
def servers(fresh_db):
    import http.server

    import uvicorn

    from jobfinder.web.main import app

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
    threading.Thread(target=server.run, daemon=True).start()
    emp = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=emp.serve_forever, daemon=True).start()
    for _ in range(50):
        if server.started:
            break
        time.sleep(0.1)
    yield f"http://127.0.0.1:{port}", f"http://localhost:{emp.server_address[1]}"
    server.should_exit = True
    emp.shutdown()


def test_extension_applies_for_a_himalayas_job(fresh_db, servers, monkeypatch):
    monkeypatch.setenv("GEOCODER", "off")
    from playwright.sync_api import sync_playwright

    from jobfinder import apply, documents

    base, emp = servers
    db = fresh_db
    p = documents.get_profile()
    p.update({"name": "Aaron Vail", "email": "aaron@example.com", "phone": "555-0100",
              "experience": [{"title": "DevOps Engineer", "company": "Acme", "dates": "2019 - Present", "bullets": ["Ran CI"]}],
              "answers": {"workAuthorized": "Yes", "custom": []}, "docDefaults": {"resume": "base", "cover": "none"}})
    documents.save_profile(p)
    db.execute("INSERT INTO jobs (id, title, company, company_slug, url, source, dedupe_key) VALUES ('hx--1', 'DevOps Engineer', "
               "'Avaya', 'avaya', 'https://himalayas.app/companies/avaya/jobs/devops?utm_source=api', 'Himalayas', 'hx')")
    himalayas = f"""<html><body><h1>DevOps Engineer</h1><button>Apply now</button>
        <div role="dialog"><a href="https://checkout.stripe.com/x">Try Himalayas AI</a>
        <a href="{emp}/apply1">Apply on company website</a></div></body></html>"""
    with sync_playwright() as pw:
        b = pw.chromium.launch(); pg = b.new_page()
        pg.goto(base + "/login"); pg.fill("#username", "admin"); pg.fill("#password", "admin-password-1"); pg.click("button")
        data = pg.request.get(base + "/extension/jobfinder-chrome.zip").body()
        cookies = pg.context.cookies(); b.close()
        folder = tempfile.mkdtemp(); zipfile.ZipFile(io.BytesIO(data)).extractall(folder)
        ext = folder + "/jobfinder-chrome"
        assert '"http://127.0.0.1/*"' in open(ext + "/manifest.json").read()          # no port in the pattern
        ctx = pw.chromium.launch_persistent_context(tempfile.mkdtemp(), headless=False,
            args=["--headless=new", f"--disable-extensions-except={ext}", f"--load-extension={ext}"])
        ctx.add_cookies(cookies)
        ctx.route("https://himalayas.app/**", lambda r: r.fulfill(status=200, content_type="text/html", body=himalayas))
        page = ctx.new_page()
        page.goto(base + "/go/hx--1", wait_until="commit")
        page.wait_for_url(emp + "/apply1", timeout=30000)
        assert db.query_one("SELECT url FROM jobs WHERE id='hx--1'")["url"] == emp + "/apply1"   # link saved
        page.wait_for_function("document.getElementById('cv').files.length > 0 && document.getElementById('fn').value", timeout=20000)
        assert page.input_value("#fn") == "Aaron" and page.input_value("#em") == "aaron@example.com"
        assert page.eval_on_selector("#auth", "e => e.options[e.selectedIndex].text") == "Yes"
        page.click("text=Next")                                                    # you press the site's buttons
        page.wait_for_url(emp + "/apply2")
        page.wait_for_selector("text=need you", timeout=20000)                     # the panel asks
        page.fill("[data-i='0']", "Jenkins")
        page.click("text=Fill in and remember")
        page.wait_for_function("document.getElementById('tool').value === 'Jenkins'")
        page.check("#ok")                                                         # consent: yours to tick
        page.click("text=Continue")
        page.wait_for_url(emp + "/review")
        assert db.query_one("SELECT status FROM jobs WHERE id='hx--1'")["status"] == "new"   # nothing sent by itself
        page.click("text=Submit application")
        page.wait_for_url(emp + "/thanks")
        page.wait_for_selector("text=Application sent", timeout=20000)
        ctx.close()
    assert db.query_one("SELECT status FROM jobs WHERE id='hx--1'")["status"] == "applied"
    assert db.query_one("SELECT notes FROM apps WHERE id='hx--1'")["notes"] == "Sent with the Chrome extension"
    assert {r["label"]: r["answer"] for r in apply.learned_rows()}.get("What is your favorite CI tool? *") == "Jenkins"


def test_zip_address_behind_proxy_and_go_page_without_extension(admin_client, fresh_db):
    import zipfile as zf

    fresh_db.execute("INSERT INTO jobs (id, title, company, company_slug, url, source, dedupe_key) VALUES "
                     "('hx--2', 'SRE', 'Co', 'co', 'https://himalayas.app/companies/co/jobs/sre', 'Himalayas', 'hx2')")
    r = admin_client.get("/extension/jobfinder-chrome.zip",
                         headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "jobs.vail-industries.com"})
    z = zf.ZipFile(io.BytesIO(r.content))
    assert "https://jobs.vail-industries.com/*" in z.read("jobfinder-chrome/manifest.json").decode()
    assert '"server": "https://jobs.vail-industries.com"' in z.read("jobfinder-chrome/config.js").decode()
    assert "Chrome extension (" in admin_client.get("/account").text                # its own, revocable key
    page = admin_client.get("/go/hx--2").text
    assert 'data-jf-go="hx--2"' in page and "isn't installed" in page and "/apply/hx--2" in page
    assert "Download for Chrome" in admin_client.get("/profile").text
