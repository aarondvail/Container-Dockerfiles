import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@/jobfinder?host=/tmp&port=5544")
os.environ.setdefault("DATA_DIR", "/tmp/jobfinder-data")

import pytest  # noqa: E402


os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "admin-password-1")


@pytest.fixture()
def fresh_db():
    """Empty database with the env admin account (schema public); requests and CLI calls act as that admin."""
    from jobfinder import db, users

    with db.connect("public") as c:
        for r in c.execute("SELECT nspname FROM pg_namespace WHERE nspname = 'auth' OR nspname LIKE 'u\\_%'").fetchall():
            c.execute(f'DROP SCHEMA "{r["nspname"]}" CASCADE')
        c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    users.current.set(None)
    db.init_all()
    users.current.set(users.get_user(os.environ["ADMIN_USER"]))
    yield db
    users.current.set(None)


def login(client, username=None, password=None):
    r = client.post("/login", data={"username": username or os.environ["ADMIN_USER"],
                                    "password": password or os.environ["ADMIN_PASSWORD"]}, follow_redirects=False)
    assert r.status_code == 303, r.text[:300]
    return client


@pytest.fixture()
def admin_client(fresh_db):
    from fastapi.testclient import TestClient

    from jobfinder.web.main import app

    return login(TestClient(app))


@pytest.fixture(autouse=True)
def _stream_uses_post_fakes(monkeypatch):
    """Tests fake Ollama with httpx.post; writing now streams, so route httpx.stream through the same fake."""
    import json

    import httpx

    class _Stream:
        def __init__(self, url, kw):
            body = {**(kw.get("json") or {}), "stream": False}
            self.r = httpx.post(url, headers=kw.get("headers"), timeout=kw.get("timeout"), json=body)
            self.status_code = self.r.status_code
            self.text = self.r.text

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self.r.content

        def raise_for_status(self):
            self.r.raise_for_status()

        def iter_lines(self):
            yield json.dumps({"message": self.r.json().get("message") or {}, "done": True})

    monkeypatch.setattr(httpx, "stream", lambda method, url, **kw: _Stream(url, kw))
