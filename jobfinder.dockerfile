# syntax=docker/dockerfile:1
# =============================================================================
#  jobfinder — job search across Himalayas, LinkedIn, Indeed and Dice
# =============================================================================
#
#  WHAT IT DOES
#  ------------
#  On a schedule, searches every source with your phrases and saved searches,
#  reads LinkedIn / Indeed / Dice job-alert emails, re-checks stored postings
#  (removed / paused / reopened), and turns recruiter and employer replies in
#  Gmail into follow-ups with due dates. Everything lives in your PostgreSQL;
#  updates go to Telegram. One container: web UI + JSON API + scheduler.
#
#  THE CONTAINER
#  -------------
#    jobfinder            THIS image (ENTRYPOINT jobfinder, CMD serve)
#                           - web UI and JSON API on $PORT (default 8080)
#                           - scheduler: scans on the cron set in Settings
#                           - Telegram bot (notifications + commands)
#                           - headless Chromium (Playwright) for Indeed, Dice and
#                             signed-in searches; profiles kept under /data/browser
#    PostgreSQL (yours)   any 14+; the container joins its network
#
#  BUILD CONTEXT LAYOUT (same convention as sharebox / IncrediblePBX)
#  ------------------------------------------------------------------
#    jobfinder.dockerfile              <- this file; build from this directory
#    jobfinder/
#      JobFinder.sh                    deploy script (copy next to ShareBox.sh)
#      JobFinder.env.example           secrets for the script (/root/.secrets/JobFinder.env)
#      requirements.txt
#      app/jobfinder/                  the Python app
#        cli.py  worker.py  scanner.py  logins.py  notify.py  gmail.py  ...
#        schema.sql                    tables (created on start, safe to re-run)
#        sources/                      himalayas  linkedin  indeed  dice
#        web/                          FastAPI app + templates
#      tests/                          pytest (needs a scratch Postgres)
#
#  BUILD
#  -----
#    docker build -f jobfinder.dockerfile -t containerrepo.vail-industries.com/jobfinder:1.0 .
#    docker push containerrepo.vail-industries.com/jobfinder:1.0
#  (Jenkins: add 'jobfinder' to NEXUS_BRANCHES and DATE_VERSION_BRANCHES.)
#
#  DEPLOY
#  ------
#    cp jobfinder/JobFinder.env.example /root/.secrets/JobFinder.env && chmod 600 $_ && nano $_
#    ./JobFinder.sh createdb      one time: user + database in your Postgres container
#    ./JobFinder.sh               (re)deploy
#  Web UI: http://127.0.0.1:8088 on the docker host. Change ports with
#  PORT (listen port in the container) and HOST_PORT / HOST_IP (published on
#  the host), e.g.  PORT=9090 HOST_PORT=9090 ./JobFinder.sh
#
#  SIGN-INS (LinkedIn / Indeed / Dice) — no remote desktop needed
#  --------------------------------------------------------------
#  Web:      Settings -> Site sign-ins -> "Sign in…": email + password, then the
#            code the site emails/texts you; a screenshot shows each step.
#  API:      POST /api/logins/<site>/start   {"email": "...", "password": "..."}
#              -> {"state": "signed_in" | "code_required" | "password_required" |
#                           "approval_required" | "check_required" | "failed" | "busy"}
#            POST /api/logins/<site>/code    {"code": "123456"}
#            POST /api/logins/<site>/password {"password": "..."}
#            POST /api/logins/<site>/check     GET /api/logins/<site>
#            GET  /api/logins/<site>/screenshot (PNG)   POST /api/logins/<site>/cancel
#            POST /api/logins/<site>/cookies  body = Cookie-Editor JSON, cookies.txt,
#                                             or "name=value; ..." (when a site shows a CAPTCHA)
#  Telegram: /signin linkedin   /code linkedin 123456   /check linkedin
#  CLI:      docker exec -it JobFinder jobfinder signin linkedin
#  Passwords are used for that request only and never stored. CAPTCHAs and
#  human checks are reported ("check_required"), never worked around.
#
#  ACCOUNTS
#  --------
#  Every page needs a login (/login). Each account has its own jobs, follow-ups,
#  applications, searches, job board sign-ins, Gmail, Telegram and API keys
#  (one PostgreSQL schema per account; accounts, sessions and keys in schema auth).
#  ADMIN_USER / ADMIN_PASSWORD create the admin on start; admins add users under
#  Users, or:  docker exec -it JobFinder jobfinder adduser <name> [--admin]
#
#  OTHER API (header X-Api-Key: <key from Account>, or Authorization: Bearer)
#  ---------------------------------------------------------------------------
#    GET  /api/status            last run, open/overdue follow-ups, sign-ins, Gmail
#    POST /api/scan              run a scan now
#    GET  /api/jobs?status=new&limit=50&source=LinkedIn
#    POST /api/jobs/<id>/status  {"status": "saved" | "applied" | "hidden" | "new"}
#    GET  /api/followups?status=open
#    GET  /healthz               no key needed
#
#  COMMANDS
#  --------
#    docker exec JobFinder jobfinder scan [--user bob] scan now, print summary
#    docker run --rm --network <pg-net> -e DATABASE_URL -e PGPASSWORD <image> dbcheck
#                                                      test the database connection step by step
#    docker exec -it JobFinder jobfinder signin dice   sign in from the terminal
#    docker exec -it JobFinder jobfinder gmail-auth    connect Gmail (or use /gmail)
#    docker exec JobFinder jobfinder telegram-test
#    docker exec JobFinder jobfinder telegram-chats    find chat IDs for Settings
#    docker logs -f JobFinder
#
#  ENVIRONMENT
#  -----------
#    DATABASE_URL         postgresql://jobfinder:<pw>@<pg-container>:5432/jobfinder
#    ADMIN_USER/ADMIN_PASSWORD  admin account, created on start (env password wins;
#                         falls back to the older WEB_USER/WEB_PASSWORD)
#    JOBFINDER_API_KEY    optional extra API key acting as ADMIN_USER
#    COOKIE_SECURE=1      https-only login cookie (behind an https proxy)
#    SESSION_DAYS=14      how long an unused login lasts
#    PGPASSWORD           database password (kept out of DATABASE_URL by the script)
#    TELEGRAM_BOT_TOKEN   optional, ADMIN_USER only; also settable in the UI (env wins)
#    <SITE>_EMAIL / <SITE>_PASSWORD   optional, ADMIN_USER only: LINKEDIN_, INDEED_, DICE_ — used by
#                         /signin and by "password mode" re-sign-in during scans
#    ANTHROPIC_API_KEY    optional: sort recruiter replies with Claude
#    ANTHROPIC_MODEL      default claude-haiku-5-5
#    PORT                 port the web UI + API listen on (default 8080)
#    DATA_DIR=/data  TZ
#  Everything else (phrases, sources, saved searches, schedule, limits, Telegram
#  events / quiet hours / digest, Gmail alert senders) is set in the web UI and
#  stored in Postgres.
#
#  CAVEATS
#  -------
#  - Automated searching, especially signed in, can go against LinkedIn's,
#    Indeed's and Dice's terms; a site may limit the account. Keep the schedule
#    modest (defaults space LinkedIn requests and cap job-page fetches).
#  - Dice changes its markup often; if Dice results drop to zero, check the logs.
#  - Chromium needs shared memory: run with --shm-size=1g (the script does).
#
# =============================================================================

ARG PLAYWRIGHT_VERSION=1.49.0
# Playwright's image ships Chromium and its system libraries (Ubuntu 24.04, Python 3.12)
FROM mcr.microsoft.com/playwright/python:v${PLAYWRIGHT_VERSION}-noble

ARG PLAYWRIGHT_VERSION
ARG VERSION_NUMBER=dev
LABEL org.opencontainers.image.title="jobfinder" org.opencontainers.image.version="${VERSION_NUMBER}"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    DATA_DIR=/data \
    HOME=/data \
    PORT=8080 \
    JOBFINDER_VERSION=${VERSION_NUMBER}

COPY jobfinder/requirements.txt /tmp/requirements.txt
RUN python3 -m pip install --no-cache-dir --break-system-packages "playwright==${PLAYWRIGHT_VERSION}" -r /tmp/requirements.txt \
 && rm /tmp/requirements.txt

COPY jobfinder/app /app
RUN printf '#!/bin/sh\nexec python3 -m jobfinder.cli "$@"\n' > /usr/local/bin/jobfinder \
 && chmod 0755 /usr/local/bin/jobfinder \
 && mkdir -p /data && chmod 0777 /data \
 && python3 -c "import jobfinder.cli, jobfinder.web.main, jobfinder.scanner, jobfinder.logins, jobfinder.users"   # import smoke test

# web UI + API; default port, override at run time with -e PORT=<n>
EXPOSE 8080
VOLUME ["/data"]

HEALTHCHECK --interval=60s --timeout=5s --start-period=60s \
  CMD python3 -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT', '8080'), timeout=4)" || exit 1

ENTRYPOINT ["jobfinder"]
CMD ["serve"]
