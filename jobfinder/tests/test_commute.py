from fastapi.testclient import TestClient

from conftest import login


def test_parse_and_lookup():
    from jobfinder import geo

    charlotte = geo.lookup(*geo.parse("Charlotte, NC"))
    assert charlotte == geo.lookup(*geo.parse("Charlotte, NC (Hybrid)"))
    assert round(geo.miles(charlotte, geo.lookup(*geo.parse("Fort Mill, SC 29715")))) == 16
    assert geo.lookup(*geo.parse("Greater Boston Area"))
    assert geo.lookup(*geo.parse("New York City Metropolitan Area")) == geo.lookup(*geo.parse("New York, NY"))
    assert geo.lookup(*geo.parse("Raleigh-Durham-Chapel Hill Area"))
    assert geo.lookup(*geo.parse("St. Louis, MO")) and geo.lookup(*geo.parse("Austin, Texas, United States"))
    assert geo.parse("United States") == (None, None) and geo.parse("North Carolina") == (None, "NC")
    # an alias never overrides a different state
    assert geo.lookup("new york", "MN") is None


def _add(db, jid, title, loc, remote=False):
    db.execute("INSERT INTO jobs (id, title, company, company_slug, url, source, dedupe_key, remote, location, partial) "
               "VALUES (%s,%s,'Co','co','https://x','LinkedIn',%s,%s,%s,false)", (jid, title, jid, remote, loc))


def test_radius_hides_far_onsite_jobs(fresh_db, monkeypatch):
    monkeypatch.setenv("GEOCODER", "off")
    from jobfinder import geo
    from jobfinder.web.main import app

    db = fresh_db
    _add(db, "near", "Near Job", ["Rock Hill, SC"])                    # ~23 mi from Charlotte
    _add(db, "far", "Far Job", ["Austin, TX"])
    _add(db, "remote", "Remote Job", ["Austin, TX"], remote=True)       # remote: never hidden
    _add(db, "multi", "Multi Job", ["Seattle, WA", "Concord, NC"])     # closest location counts
    _add(db, "vague", "Vague Job", ["United States"])
    c = login(TestClient(app))
    page = c.get("/").text
    assert all(t in page for t in ("Near Job", "Far Job", "Remote Job", "Vague Job"))   # no radius yet

    r = c.post("/profile", data={"name": "Me", "location": "Charlotte, NC", "commute_radius": "40",
                                 "commute_unknown": "show"}, follow_redirects=False)
    assert r.status_code == 303
    assert "40 miles</b> from Charlotte, NC" in c.get("/profile").text
    page = c.get("/").text
    assert "Near Job" in page and "Remote Job" in page and "Multi Job" in page and "Vague Job" in page
    assert "Far Job" not in page and "1 farther away hidden" in page
    assert "mi" in page and "Show outside my radius" in page
    assert "Far Job" in c.get("/?show_far=1").text and "too far" in c.get("/?show_far=1").text
    assert {j["id"] for j in c.get("/api/jobs").json()} == {"near", "remote", "multi", "vague"}
    assert len(c.get("/api/jobs?include_far=true").json()) == 5

    c.post("/profile", data={"name": "Me", "location": "Charlotte, NC", "commute_radius": "40", "commute_unknown": "hide"})
    assert "Vague Job" not in c.get("/").text
    # a separate Home moves the circle
    c.post("/profile", data={"name": "Me", "location": "Charlotte, NC", "commute_home": "Austin, TX",
                             "commute_radius": "40", "commute_unknown": "show"})
    page = c.get("/").text
    assert "Far Job" in page and "Near Job" not in page
    # a place that can't be found says so
    c.post("/profile", data={"name": "Me", "commute_home": "Nowhereville, ZZ", "commute_radius": "40"})
    assert "Couldn" in c.get("/profile").text


def test_notifications_follow_radius(fresh_db, monkeypatch):
    monkeypatch.setenv("GEOCODER", "off")
    from jobfinder import documents, geo
    from jobfinder.sources.base import Job

    p = documents.get_profile(); p.update({"location": "Charlotte, NC", "commute": {"radius": 40}})
    documents.save_profile(p)
    s = geo.settings()
    home = geo.home_point(s, online=False)
    assert geo.passes(Job(id="1", title="t", company="c", url="u", source="x", location=["Fort Mill, SC"]), s, home)
    assert not geo.passes(Job(id="2", title="t", company="c", url="u", source="x", location=["Austin, TX"]), s, home)
    assert geo.passes(Job(id="3", title="t", company="c", url="u", source="x", location=["Austin, TX"], remote=True), s, home)


def test_online_lookup_is_cached(fresh_db, monkeypatch):
    from jobfinder import geo

    calls = []

    class R:
        status_code = 200
        def json(self): return [{"lat": "35.1", "lon": "-80.9"}]

    import httpx
    monkeypatch.setattr(httpx, "get", lambda *a, **k: calls.append(k["params"]["q"]) or R())
    monkeypatch.setattr(geo.time, "sleep", lambda s: None)
    monkeypatch.setenv("GEOCODER", "nominatim")
    assert geo.locate("Ballantyne, NC", online=True) == (35.1, -80.9)
    assert geo.locate("Ballantyne, NC", online=True) == (35.1, -80.9)   # second time from the cache
    assert geo.locate("Ballantyne, NC", online=False) == (35.1, -80.9)
    assert calls == ["Ballantyne, NC"]
