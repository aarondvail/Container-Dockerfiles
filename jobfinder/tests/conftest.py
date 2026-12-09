import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@/jobfinder?host=/tmp&port=5544")
os.environ.setdefault("DATA_DIR", "/tmp/jobfinder-data")

import pytest  # noqa: E402


@pytest.fixture()
def fresh_db():
    from jobfinder import db

    with db.connect() as c:
        c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    db.init_schema()
    return db
