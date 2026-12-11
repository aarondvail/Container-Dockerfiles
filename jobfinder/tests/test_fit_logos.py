from fastapi.testclient import TestClient

from conftest import login


def _add(db, jid, title, desc="", remote=True, hi=None, logo=None, company="Acme Corp"):
    db.execute("INSERT INTO jobs (id, title, company, company_slug, url, source, dedupe_key, remote, min_salary, "
               "max_salary, description, partial, logo_url) VALUES (%s,%s,%s,'acme','https://x','LinkedIn',%s,%s,%s,%s,%s,false,%s)",
               (jid, title, company, jid, remote, hi, hi, desc, logo))


def _profile(db):
    from jobfinder import documents

    p = documents.get_profile()
    p.update({"name": "Me", "targetTitles": ["DevSecOps Engineer"],
              "skillGroups": [{"group": "Cloud", "items": ["AWS", "Terraform", "Kubernetes", "Jenkins", "Python",
                                                          "Docker", "Ansible", "Linux"]}],
              "pay": {"base": 150000, "maxBelowPct": 10, "noPay": "show"}})
    documents.save_profile(p)


def test_fit_scores(fresh_db):
    from jobfinder import fit

    _profile(fresh_db)
    ctx = fit.context()
    great, why = fit.score({"title": "Senior DevSecOps Engineer", "remote": True, "max_salary": 170000,
                            "description": "AWS Terraform Kubernetes Jenkins Python Docker Ansible Linux"}, ctx)
    assert great == 100 and any("Title matches" in w for w in why) and "Remote" in why
    weak, why = fit.score({"title": "Java Developer", "remote": False, "max_salary": 90000,
                           "description": "Spring Boot"}, ctx)
    assert weak < 20 and "Pay is below your floor" in why and "Not marked remote" in why
    mid, _ = fit.score({"title": "Site Reliability Engineer", "remote": True, "description": "AWS and Python"}, ctx)
    assert 40 <= mid < great                                   # 'site reliability engineer' is a default search phrase
    # SRE is a synonym
    assert fit.score({"title": "SRE", "remote": True}, ctx)[0] == fit.score({"title": "Site Reliability Engineer", "remote": True}, ctx)[0]
    # skills are whole words: "Go" mustn't match "Google"
    assert not fit._skill_re("Go").search("Google Cloud")


def test_best_fit_sort_filter_and_rescore(fresh_db):
    from jobfinder import documents, fit
    from jobfinder.web.main import app

    db = fresh_db
    _profile(db)
    _add(db, "great", "DevSecOps Engineer", "AWS Terraform Kubernetes Jenkins Python Docker Ansible Linux", hi=170000)
    _add(db, "weak", "Java Developer", "Spring", remote=False)
    _add(db, "mid", "Cloud Engineer", "AWS", hi=None)
    c = login(TestClient(app))
    page = c.get("/?sort=fit").text                             # the page scores unscored jobs first
    assert page.index("DevSecOps Engineer") < page.index("Cloud Engineer") < page.index("Java Developer")
    assert "Best fit" in page
    page = c.get("/?min_fit=60").text
    assert "DevSecOps Engineer" in page and "Java Developer" not in page
    # partial=1 is just the results, for live filtering
    part = c.get("/?min_fit=60&partial=1").text
    assert "<form" not in part.split("<table")[0] and "DevSecOps Engineer" in part and "<html" not in part
    # a profile change rescores everything
    before = db.query_one("SELECT fit FROM jobs WHERE id='weak'")["fit"]
    p = documents.get_profile(); p["targetTitles"] = ["Java Developer"]; documents.save_profile(p)
    c.get("/")
    assert db.query_one("SELECT fit FROM jobs WHERE id='weak'")["fit"] > before
    # job page explains the score
    assert "Fit " in c.get("/jobs/great").text and "of your skills" in c.get("/jobs/great").text


def test_logos_link_not_download(fresh_db):
    from jobfinder.sources.base import clean_logo
    from jobfinder.web.main import app

    assert clean_logo("https://media.licdn.com/dms/image/abc/company-logo_100_100/0?e=1&t=x") is not None
    assert clean_logo("data:image/gif;base64,R0lG") is None and clean_logo("http://x/logo.png") is None
    assert clean_logo("https://static.licdn.com/aero-v1/sc/h/ghost-company.svg") is None
    db = fresh_db
    _add(db, "withlogo", "DevOps Engineer", logo="https://cdn.example.com/acme.png")
    _add(db, "nologo", "Platform Engineer", company="Blue Lake Systems")
    page = login(TestClient(app)).get("/").text
    assert 'src="https://cdn.example.com/acme.png"' in page and 'referrerpolicy="no-referrer"' in page
    assert ">BL<" in page.replace("\n", "").replace(" ", "")       # initials when there's no logo


def test_himalayas_and_linkedin_logos():
    from jobfinder.sources import himalayas, linkedin

    j = himalayas._to_job({"applicationLink": "https://himalayas.app/companies/acme/jobs/devops", "title": "DevOps",
                           "companyName": "Acme", "companyLogo": "https://cdn-images.himalayas.app/acme.png"}, 1000)
    assert j.logo_url == "https://cdn-images.himalayas.app/acme.png"
    html = ('<ul><li><a href="https://www.linkedin.com/jobs/view/devops-at-acme-4012345678"></a>'
            '<img class="artdeco-entity-image" data-delayed-url="https://media.licdn.com/dms/image/acme-logo" src="data:,">'
            '<h3 class="base-search-card__title">DevOps</h3><h4 class="base-search-card__subtitle">Acme</h4></li></ul>')
    card = linkedin._cards_from_html(html)[0]
    assert linkedin._job_from_card(card, True).logo_url == "https://media.licdn.com/dms/image/acme-logo"


def test_gmail_paces_per_second(monkeypatch):
    from jobfinder import gmail

    slept, clock = [], [500.0]
    monkeypatch.setattr(gmail, "UNITS_PER_MINUTE", 10000)
    monkeypatch.setattr(gmail, "UNITS_PER_SECOND", 30)
    monkeypatch.setattr(gmail.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(gmail.time, "sleep", lambda s: (slept.append(s), clock.__setitem__(0, clock[0] + s)))
    gmail._spent.clear()
    for _ in range(3):
        gmail._pace(10)
    assert not slept
    gmail._pace(10)                         # 4th call in the same second waits about a second
    assert 0.9 <= sum(slept) <= 1.2
    gmail._spent.clear()


def test_gmail_waits_out_rate_limit(monkeypatch):
    import json

    from googleapiclient.errors import HttpError

    from jobfinder import gmail

    class Resp(dict):
        status = 403
        reason = "Forbidden"

    body = json.dumps({"error": {"code": 403, "message": "Quota exceeded", "errors": [{"reason": "rateLimitExceeded"}]}}).encode()
    calls = []

    class Req:
        def execute(self, num_retries=0):
            calls.append(1)
            if len(calls) < 3:
                raise HttpError(Resp(status="403"), body, uri="https://gmail.googleapis.com/x")
            return {"threads": []}

    slept = []
    monkeypatch.setattr(gmail.time, "sleep", lambda s: slept.append(s))
    gmail._spent.clear()
    assert gmail._run(Req()) == {"threads": []}
    assert len(calls) == 3 and slept.count(65) == 2


def test_list_defaults_and_compact_table(fresh_db):
    from jobfinder.web.main import app

    db = fresh_db
    _profile(db)
    _add(db, "great", "DevSecOps Engineer", "AWS Terraform Kubernetes Jenkins Python Docker Ansible Linux", hi=170000)
    _add(db, "weak", "Java Developer", "Spring", remote=False)
    db.execute("UPDATE jobs SET location='{\"Raleigh-Durham-Chapel Hill Metropolitan Area\",\"Austin, TX\"}' WHERE id='weak'")
    c = login(TestClient(app))
    page = c.get("/").text
    assert 'value="found" selected' in page                    # no default yet: newest found
    c.post("/profile", data={"name": "Me", "def_sort": "fit", "def_min_fit": "60", "def_remote": "1"})
    prof = c.get("/profile").text
    assert 'value="fit" selected' in prof and 'value="60" selected' in prof
    page = c.get("/").text                                     # a fresh visit starts from the defaults
    assert 'value="fit" selected' in page and 'name="remote" value="1" checked' in page
    assert "DevSecOps Engineer" in page and "Java Developer" not in page
    page = c.get("/?status=new&sort=found").text               # filters in the address win
    assert 'value="found" selected' in page and "Java Developer" in page
    assert c.get("/?min_fit=&min_pay=").status_code == 200     # empty boxes from the plain form
    # compact cells: first location + count, short pay
    assert "+1</span>" in page and "$170k" in c.get("/?sort=found").text
