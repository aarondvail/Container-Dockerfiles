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
