-- Job Finder schema (PostgreSQL 14+). Safe to run repeatedly.

CREATE TABLE IF NOT EXISTS jobs (
    id              TEXT PRIMARY KEY,
    title           TEXT NOT NULL,
    company         TEXT NOT NULL,
    company_slug    TEXT NOT NULL,
    location        TEXT[] NOT NULL DEFAULT '{}',
    remote          BOOLEAN NOT NULL DEFAULT FALSE,
    min_salary      NUMERIC,
    max_salary      NUMERIC,
    currency        TEXT,
    salary_period   TEXT NOT NULL DEFAULT 'annual',
    seniority       TEXT[] NOT NULL DEFAULT '{}',
    employment_type TEXT NOT NULL DEFAULT 'Full Time',
    posted_at       TIMESTAMPTZ,
    found_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    url             TEXT NOT NULL,
    categories      TEXT[] NOT NULL DEFAULT '{}',
    description     TEXT NOT NULL DEFAULT '',
    partial         BOOLEAN NOT NULL DEFAULT TRUE,
    source          TEXT NOT NULL,             -- Himalayas | LinkedIn | Indeed | Dice
    status          TEXT NOT NULL DEFAULT 'new', -- new | saved | applied | hidden | removed
    status_at       TIMESTAMPTZ,
    prev_status     TEXT,
    removed_at      TIMESTAMPTZ,
    paused          BOOLEAN NOT NULL DEFAULT FALSE,
    paused_at       TIMESTAMPTZ,
    last_checked_at TIMESTAMPTZ,
    alert_name      TEXT,
    search_name     TEXT,
    watched_company TEXT,
    dedupe_key      TEXT NOT NULL,
    notes           TEXT NOT NULL DEFAULT ''
);
-- added later: where the pay came from (listed | description | manual | none); NULL = not looked at yet
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS pay_source TEXT;
-- added later: company logo link (shown from the site, never downloaded) and the fit score (0-100) with its reasons
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS logo_url TEXT;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS fit INTEGER;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS fit_why TEXT[] NOT NULL DEFAULT '{}';
-- added later: miles from your home (Profile -> Commute) for onsite/hybrid jobs; geo_done = looked up already
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS distance_mi NUMERIC;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS geo_done BOOLEAN NOT NULL DEFAULT FALSE;
-- added later: for job boards that link out (Himalayas), url becomes the employer's own application link and the
-- board's page is kept here; link_checked_at = when the board page was last read for that link
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS board_url TEXT;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS link_checked_at TIMESTAMPTZ;
-- Questions Auto apply couldn't answer, and the answers you gave (Profile -> Learned answers)
CREATE TABLE IF NOT EXISTS learned_answers (
    key         TEXT PRIMARY KEY,          -- the question, normalized
    label       TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'text',
    options     TEXT[] NOT NULL DEFAULT '{}',
    answer      TEXT,                      -- NULL = still waiting for your answer
    seen        INTEGER NOT NULL DEFAULT 1,
    last_job    TEXT,
    first_seen  TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen   TIMESTAMPTZ NOT NULL DEFAULT now(),
    answered_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS geocache (
    query  TEXT PRIMARY KEY,           -- a job location the bundled town list didn't have, looked up once online
    lat    DOUBLE PRECISION,           -- NULL = not found
    lon    DOUBLE PRECISION,
    at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS jobs_dedupe_idx  ON jobs (dedupe_key);
CREATE INDEX IF NOT EXISTS jobs_status_idx  ON jobs (status);
CREATE INDEX IF NOT EXISTS jobs_found_idx   ON jobs (found_at DESC);
CREATE INDEX IF NOT EXISTS jobs_checked_idx ON jobs (last_checked_at NULLS FIRST);

CREATE TABLE IF NOT EXISTS apps (
    id          TEXT PRIMARY KEY,               -- same as the job id when it came from a job
    job_id      TEXT REFERENCES jobs(id) ON DELETE SET NULL,
    company     TEXT NOT NULL,
    title       TEXT NOT NULL,
    stage       TEXT NOT NULL DEFAULT 'applied', -- applied | screen | interview | offer | rejected | withdrawn
    stage_at    TIMESTAMPTZ,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    notes       TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS followups (
    id          TEXT PRIMARY KEY,               -- gm-<threadId>
    thread_id   TEXT NOT NULL,
    job_id      TEXT NOT NULL DEFAULT '',
    company     TEXT NOT NULL DEFAULT '',
    title       TEXT NOT NULL DEFAULT '',
    kind        TEXT NOT NULL,                  -- interview | recruiter | info | rejection
    sender      TEXT NOT NULL DEFAULT '',       -- name and role, never an address
    summary     TEXT NOT NULL DEFAULT '',
    action      TEXT NOT NULL DEFAULT '',
    received_at TIMESTAMPTZ NOT NULL,
    due_at      TIMESTAMPTZ,
    email_url   TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'open',   -- open | done
    found_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    done_at     TIMESTAMPTZ,
    done_by     TEXT
);
CREATE INDEX IF NOT EXISTS followups_status_idx ON followups (status, due_at);

CREATE TABLE IF NOT EXISTS watch (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    careers_url TEXT NOT NULL DEFAULT '',
    added_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Searches saved on each site (paste the URL of the search results page).
CREATE TABLE IF NOT EXISTS saved_searches (
    id          SERIAL PRIMARY KEY,
    site        TEXT NOT NULL,                  -- linkedin | indeed | dice
    name        TEXT NOT NULL,
    url         TEXT NOT NULL,
    enabled     BOOLEAN NOT NULL DEFAULT TRUE,
    use_login   BOOLEAN NOT NULL DEFAULT TRUE,  -- run it with your signed-in session when one is available
    max_pages   INTEGER NOT NULL DEFAULT 3,
    last_run_at TIMESTAMPTZ,
    last_count  INTEGER
);

-- Sign-in state per site. Passwords are never stored here: they come from the environment.
CREATE TABLE IF NOT EXISTS site_logins (
    site            TEXT PRIMARY KEY,           -- linkedin | indeed | dice
    enabled         BOOLEAN NOT NULL DEFAULT FALSE,
    mode            TEXT NOT NULL DEFAULT 'session', -- session (sign in once in the login browser) | password (also retry from env credentials)
    status          TEXT NOT NULL DEFAULT 'not signed in', -- signed in | not signed in | needs sign-in | blocked
    status_detail   TEXT NOT NULL DEFAULT '',
    last_ok_at      TIMESTAMPTZ,
    last_checked_at TIMESTAMPTZ
);
INSERT INTO site_logins (site) VALUES ('linkedin'), ('indeed'), ('dice'), ('himalayas') ON CONFLICT DO NOTHING;

-- Email and password a user saved for a job site. The password is encrypted with JOBFINDER_SECRET_KEY.
-- added later: what the last sign-in and the last checks saw (cookie names and expiry, storage key names; no values)
ALTER TABLE site_logins ADD COLUMN IF NOT EXISTS diag JSONB NOT NULL DEFAULT '{}';
CREATE TABLE IF NOT EXISTS site_credentials (
    site         TEXT PRIMARY KEY,              -- linkedin | indeed | dice | himalayas
    email        TEXT NOT NULL,
    password_enc TEXT NOT NULL DEFAULT '',
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS runs (
    id            SERIAL PRIMARY KEY,
    started_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at   TIMESTAMPTZ,
    trigger       TEXT NOT NULL DEFAULT 'schedule',
    found         INTEGER NOT NULL DEFAULT 0,
    new_jobs      INTEGER NOT NULL DEFAULT 0,
    from_alerts   INTEGER NOT NULL DEFAULT 0,
    removed       INTEGER NOT NULL DEFAULT 0,
    paused        INTEGER NOT NULL DEFAULT 0,
    reopened      INTEGER NOT NULL DEFAULT 0,
    by_source     JSONB NOT NULL DEFAULT '{}',
    email_new     INTEGER NOT NULL DEFAULT 0,
    email_overdue INTEGER NOT NULL DEFAULT 0,
    problems      JSONB NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS notifications (
    id         SERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    kind       TEXT NOT NULL,
    text       TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending', -- pending | sent | failed | skipped
    sent_at    TIMESTAMPTZ,
    error      TEXT
);
CREATE INDEX IF NOT EXISTS notifications_status_idx ON notifications (status);

-- Your base résumé and standard application answers (one row), the base for tailored résumés.
CREATE TABLE IF NOT EXISTS profile (
    id         INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    data       JSONB NOT NULL DEFAULT '{}',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- A résumé tailored to one job, and its cover letter.
CREATE TABLE IF NOT EXISTS resumes (
    job_id       TEXT PRIMARY KEY,
    resume       JSONB NOT NULL,
    cover_letter TEXT NOT NULL DEFAULT '',
    job_title    TEXT NOT NULL DEFAULT '',
    company      TEXT NOT NULL DEFAULT '',
    source       TEXT NOT NULL DEFAULT 'ai',   -- ai | base | import | edited
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Application questions for one job and the drafted answers.
CREATE TABLE IF NOT EXISTS kits (
    job_id     TEXT PRIMARY KEY,
    questions  TEXT NOT NULL DEFAULT '',
    qa         JSONB NOT NULL DEFAULT '[]',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
