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
