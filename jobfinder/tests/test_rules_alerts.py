import datetime as dt

from jobfinder.alerts import alert_name, parse_dice, parse_indeed, parse_linkedin
from jobfinder.defaults import DEFAULT_SETTINGS
from jobfinder.rules import business_days_due, dedupe_key, keep, parse_pay, slug
from jobfinder.sources.base import Job

CRIT = DEFAULT_SETTINGS["criteria"]


def job(title, company="Acme", typ="Full Time"):
    return Job(id="x", title=title, company=company, url="u", source="LinkedIn", employment_type=typ)


def test_keep_rules():
    assert keep(job("Senior DevOps Engineer"), CRIT, True)[0]
    assert keep(job("Site Reliability Engineer II"), CRIT, True)[0]
    assert keep(job("DevSecOps Lead"), CRIT, True)[0]
    assert not keep(job("Software Engineer"), CRIT, True)[0]
    assert keep(job("Software Engineer"), CRIT, False)[0]          # alerts and saved searches skip the title check
    assert not keep(job("Cloud Sales Engineer"), CRIT, False)[0]   # exclude words always apply
    assert not keep(job("Cloud QA Automation Engineer"), CRIT, True)[0]
    assert not keep(job("DevOps Engineer", typ="Part Time"), CRIT, True)[0]


def test_ids_and_pay():
    assert slug("Senior Platform Engineer, APIs & Workflow Automation") == "senior-platform-engineer-apis-workflow-automation"
    assert dedupe_key("Agero", "Principal DevOps Engineer (Remote)") == "agero|principal devops engineer"
    assert parse_pay("$120,000 - $150,000 a year") == (120000, 150000, "annual")
    assert parse_pay("$85 an hour") == (85, 85, "hourly")
    assert parse_pay("$140K/yr - $160K/yr") == (140000, 160000, "annual")


def test_due_date_skips_weekend():
    fri = dt.datetime(2026, 12, 11, 15, 0, tzinfo=dt.timezone.utc)
    due = business_days_due(fri)
    assert due.strftime("%a %H:%M") == "Tue 17:00"


LINKEDIN = """Your job alert for devops manager
New jobs match your preferences.

Senior Manager, Site Reliability Engineering
Centene Corporation
Florida, United States
This company is actively hiring
View job: https://www.linkedin.com/comm/jobs/view/4499054775/?trackingId=abc

---------------------------------------------------------

DevSecOps Lead Engineer
CACI International Inc
United States
View job: https://www.linkedin.com/comm/jobs/view/4500049374/?trackingId=def

---------------------------------------------------------

See all jobs: https://www.linkedin.com/comm/jobs/search?keywords=devops
"""

INDEED = """devops engineer $160,000 jobs
14 new jobs

Principal DevOps Engineer
Agero - Medford, MA
$180,000 - $215,000 a year
Easily apply
Build and run the platform behind our dispatch products.
Just posted
https://www.indeed.com/rc/clk/dl?jk=1a2b3c4d5e6f7a8b&from=ja

Sr Engineer, Site Reliability
T-Mobile USA, Inc. - Atlanta, GA
$107,300 - $222,525 a year
All team members receive a competitive base salary.
1 day ago
https://www.indeed.com/rc/clk/dl?jk=5bba1275bb69d637&from=ja
"""

DICE = """New jobs for "devops engineer"

Senior DevOps Engineer
Acme Federal
Remote
https://www.dice.com/job-detail/1b2c3d4e-1111-2222-3333-444455556666?utm=alert

Cloud Platform Engineer
Widget Co
Austin, TX
https://www.dice.com/job-detail/9f8e7d6c-aaaa-bbbb-cccc-ddddeeeeffff
"""


def test_linkedin_alert():
    jobs = parse_linkedin(LINKEDIN, alert_name("Your job alert for devops manager"))
    assert [j.id for j in jobs] == ["linkedin--4499054775", "linkedin--4500049374"]
    assert jobs[0].title == "Senior Manager, Site Reliability Engineering"
    assert jobs[0].company == "Centene Corporation"
    assert jobs[1].remote and jobs[0].alert_name == "devops manager"


def test_indeed_alert():
    sent = dt.datetime(2026, 12, 9, 5, 55, tzinfo=dt.timezone.utc)
    jobs = parse_indeed(INDEED, alert_name("Principal DevOps Engineer at Agero. 13 more devops engineer $160,000 jobs"), sent)
    assert [j.id for j in jobs] == ["indeed--agero--principal-devops-engineer", "indeed--t-mobile-usa-inc--sr-engineer-site-reliability"]
    assert jobs[0].url.endswith("jk=1a2b3c4d5e6f7a8b") and jobs[0].min_salary == 180000
    assert jobs[1].location == ["Atlanta, GA"] and jobs[1].posted_at == sent - dt.timedelta(days=1)
    assert jobs[0].alert_name == "devops engineer $160,000"


def test_dice_alert():
    jobs = parse_dice(DICE, alert_name('New jobs for "devops engineer"'), dt.datetime.now(dt.timezone.utc))
    assert [j.title for j in jobs] == ["Senior DevOps Engineer", "Cloud Platform Engineer"]
    assert jobs[0].company == "Acme Federal" and jobs[0].remote
    assert jobs[1].id == "dice--9f8e7d6c-aaaa-bbbb-cccc-ddddeeeeffff"


def test_extract_pay_from_descriptions():
    from jobfinder.rules import extract_pay, parse_pay

    cases = {
        "The annual base salary for this position ranges from $103,500 - $138,000. Eligible for an annual bonus.": (103500, 138000, "annual"),
        "Salary: 65-75/hr": (65, 75, "hourly"),
        "Benefits ... 175,000-195,000k Salary": (175000, 195000, "annual"),
        "Pay:$140-$180/yr DOE": (140000, 180000, "annual"),
        "$67.00 monthly tech allowance. Base Salary Range $125,200—$187,800 USD": (125200, 187800, "annual"),
        "Base pay range $175,000.00/yr - $205,000.00/yr": (175000, 205000, "annual"),
        "California $132,500 to $302,400 Colorado $132,500 to $261,300 Maine $112,900 to $222,500": (112900, 302400, "annual"),
        "We raised $40 million in Series B funding. Salary $150K - $170K": (150000, 170000, "annual"),
        "Target compensation: $180k–$215k plus equity": (180000, 215000, "annual"),
        "Sign-on bonus of $10,000. Salary range $120,000 – $140,000": (120000, 140000, "annual"),
        "Rate: $70.00 - $75.00 an hour": (70, 75, "hourly"),
        "compensation of USD 140,000 to 160,000 per year": (140000, 160000, "annual"),
        "Minimum starting base of $185,000, with upward flexibility": (185000, 185000, "annual"),
        "401(k) with match up to 50% of your 6% contributions; 3-5 years in AWS": None,
        "$1,500 home office stipend": None,
        "We have over 10,000 customers and 2,000 employees.": None,
    }
    for text, want in cases.items():
        assert extract_pay(text) == want, (text, extract_pay(text))
    assert parse_pay("$120,000 - $150,000 a year") == (120000, 150000, "annual")
    assert parse_pay("$85/hr") == (85, 85, "hourly")
    assert parse_pay("") == (None, None, "annual")


def test_pay_floor(fresh_db):
    from fastapi.testclient import TestClient

    from conftest import login
    from jobfinder import documents, pay
    from jobfinder.web.main import app

    db = fresh_db
    for jid, lo, hi, per, desc in [("a", 160000, 180000, "annual", ""), ("b", 90000, 120000, "annual", ""),
                                   ("c", 70, 75, "hourly", ""), ("d", None, None, "annual", "no pay here"),
                                   ("e", None, None, "annual", "Salary range $150,000 - $165,000 plus bonus")]:
        db.execute("INSERT INTO jobs (id, title, company, company_slug, url, source, dedupe_key, min_salary, max_salary, "
                   "salary_period, description) VALUES (%s, %s, 'Co', 'co', 'https://x', 'LinkedIn', %s, %s, %s, %s, %s)",
                   (jid, f"Job {jid.upper()}", jid, lo, hi, per, desc))
    assert pay.backfill() == 1
    assert db.query_one("SELECT max_salary, pay_source FROM jobs WHERE id='e'") == {"max_salary": 165000, "pay_source": "description"}
    assert db.query_one("SELECT pay_source FROM jobs WHERE id='d'")["pay_source"] == "none"

    c = login(TestClient(app))
    c.post("/profile", data={"name": "Me", "pay_base": "170k", "pay_pct": "10", "pay_nopay": "show"})
    assert pay.settings() == {"base": 170000.0, "maxBelowPct": 10.0, "noPay": "show"}
    page = c.get("/").text                                     # floor 153,000
    assert "Job A" in page and "Job E" in page and "Job C" in page and "Job D" in page and "Job B" not in page
    assert "1 job hidden" in page
    assert "Job B" in c.get("/?show_below=1").text
    c.post("/profile", data={"name": "Me", "pay_base": "170,000", "pay_pct": "10", "pay_nopay": "hide"})
    page = c.get("/").text
    assert "Job D" not in page and "Job C" in page          # 75/hr x 2080 = 156,000
    assert {j["id"] for j in c.get("/api/jobs").json()} == {"a", "c", "e"}
    assert len(c.get("/api/jobs?include_below=true").json()) == 5
    c.post("/jobs/b/pay", data={"min_pay": "160k", "max_pay": "175k", "period": "annual"})
    assert db.query_one("SELECT min_salary, pay_source FROM jobs WHERE id='b'") == {"min_salary": 160000, "pay_source": "manual"}
    assert "Job B" in c.get("/").text
