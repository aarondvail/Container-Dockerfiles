#!/bin/bash
# Redeploys Job Finder: one container (web UI + API on $PORT, scan scheduler, Telegram bot) that uses
# your existing PostgreSQL container.
#
#   ./JobFinder.sh                 full redeploy (pull image, recreate container)
#   PORT=9090 HOST_PORT=9090 ./JobFinder.sh   redeploy on other ports (see "Ports" below)
#   ./JobFinder.sh createdb        one time: create the jobfinder user + database in your Postgres container
#   ./JobFinder.sh signin <site>   sign in to linkedin | indeed | dice in this terminal (email, password, code)
#   ./JobFinder.sh gmail           connect Gmail read-only in this terminal (or use the web page /gmail)
#   ./JobFinder.sh scan            run a scan now and print the summary
#   ./JobFinder.sh logs            follow the logs
#
# Secrets for this script live outside it (chmod 600): /root/.secrets/JobFinder.env
#   JOBFINDER_DB_PASSWORD=...      (openssl rand -hex 24) password for the jobfinder Postgres user
#   JOBFINDER_API_KEY=...          (openssl rand -hex 24) for /api/* (X-Api-Key header)
#   WEB_PASSWORD=...               optional basic-auth password for the web UI (user: WEB_USER, default admin)
#   TELEGRAM_BOT_TOKEN=...         optional; can also be set in the web UI
#   LINKEDIN_EMAIL / LINKEDIN_PASSWORD, INDEED_..., DICE_...   optional, for /signin and automatic re-sign-in
#   ANTHROPIC_API_KEY=...          optional: sort recruiter replies with Claude
#   PG_ADMIN_USER / PG_ADMIN_PASSWORD   only for "createdb" (defaults: postgres / none)
# Ports (set in the environment when you run the script, or in JobFinder.env):
#   PORT=8080          port the app listens on inside the container (passed to it as -e PORT)
#   HOST_PORT=8088     port published on the docker host
#   HOST_IP=127.0.0.1  host address to publish on (0.0.0.0 = all interfaces; set WEB_PASSWORD first)
# They're passed to docker as "-e NAME" (value taken from this script's environment),
# so they never appear in the "docker run" lines echoed below.
TG_LIB="$(dirname "$(readlink -f "$0")")/lib/telegram.sh"
if [ -f "$TG_LIB" ]; then . "$TG_LIB"; else notify() { :; }; fi
SECRETS_FILE="/root/.secrets/JobFinder.env"
if [ -f "$SECRETS_FILE" ]; then set -a; . "$SECRETS_FILE"; set +a; else echo "Missing $SECRETS_FILE" >&2; exit 1; fi
if [ -z "$JOBFINDER_DB_PASSWORD" ]; then echo "Set JOBFINDER_DB_PASSWORD in $SECRETS_FILE" >&2; exit 1; fi

DockerDataHome=/opt/port
ContainerName=JobFinder
ImageName=containerrepo.vail-industries.com/jobfinder:latest
export PORT="${PORT:-8080}"                    # app's listen port inside the container
HOST_PORT="${HOST_PORT:-8088}"                 # published port on the docker host
HOST_IP="${HOST_IP:-127.0.0.1}"                # localhost only by default
for p in "$PORT" "$HOST_PORT"; do
    case "$p" in ''|*[!0-9]*) echo "PORT and HOST_PORT must be numbers (got '$p')" >&2; exit 1 ;; esac
    if [ "$p" -lt 1 ] || [ "$p" -gt 65535 ]; then echo "Port $p is out of range (1-65535)" >&2; exit 1; fi
done
WebBind="$HOST_IP:$HOST_PORT"                  # web UI + API on the docker host
if [ "$HOST_IP" = "0.0.0.0" ]; then CheckUrl="http://127.0.0.1:$HOST_PORT"; else CheckUrl="http://$WebBind"; fi
PUID=1000
PGID=1000
# --- your PostgreSQL container ---
PgContainer=postgres                           # container name (also its host name on PgNetwork)
PgNetwork=postgres                             # docker network your Postgres container is on
PgPort=5432
PgDb=jobfinder
PgUser=jobfinder
ContDataHome=$DockerDataHome/$ContainerName
DefaultMounts="-v /etc/localtime:/etc/localtime:ro -e TZ=America/New_York"
export DATABASE_URL="postgresql://$PgUser:$JOBFINDER_DB_PASSWORD@$PgContainer:$PgPort/$PgDb"

case "${1:-}" in
    createdb)
        # Creates the role and database if missing; safe to run again. Uses psql inside your Postgres container.
        PgAdmin="${PG_ADMIN_USER:-postgres}"
        docker exec -i -e PGPASSWORD="$PG_ADMIN_PASSWORD" "$PgContainer" psql -v ON_ERROR_STOP=1 -U "$PgAdmin" -d postgres \
            -v user="$PgUser" -v pass="$JOBFINDER_DB_PASSWORD" -v db="$PgDb" <<'SQL' || exit 1
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'user', :'pass')
 WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'user') \gexec
SELECT format('ALTER ROLE %I PASSWORD %L', :'user', :'pass') \gexec
SELECT format('CREATE DATABASE %I OWNER %I', :'db', :'user')
 WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = :'db') \gexec
SQL
        echo "Database $PgDb and user $PgUser are ready in $PgContainer."
        exit 0 ;;
    signin)
        exec docker exec -it $ContainerName jobfinder signin "${2:?usage: $0 signin linkedin|indeed|dice}" ;;
    gmail)
        exec docker exec -it $ContainerName jobfinder gmail-auth ;;
    scan)
        exec docker exec $ContainerName jobfinder scan ;;
    logs)
        exec docker logs -f $ContainerName ;;
    "") ;;
    *)
        echo "Unknown option $1 (createdb | signin <site> | gmail | scan | logs)" >&2; exit 2 ;;
esac

mkdir -p $ContDataHome/data
chown $PUID:$PGID $ContDataHome/data

if ! docker network inspect $PgNetwork >/dev/null 2>&1; then
    echo "Docker network $PgNetwork not found - set PgNetwork to the network $PgContainer is on:" >&2
    echo "  docker inspect $PgContainer --format '{{range \$k,\$v := .NetworkSettings.Networks}}{{\$k}} {{end}}'" >&2
    exit 1
fi

docker container stop $ContainerName
docker container rm $ContainerName
docker image pull $ImageName

# --- jobfinder: web UI + API ($PORT), scheduler, Telegram bot; Chromium needs --shm-size ---
ContainerMounts="--user $PUID:$PGID --network $PgNetwork --shm-size=1g -p $WebBind:$PORT -e PORT -v $ContDataHome/data:/data -e DATABASE_URL -e JOBFINDER_API_KEY -e WEB_USER -e WEB_PASSWORD -e TELEGRAM_BOT_TOKEN -e LINKEDIN_EMAIL -e LINKEDIN_PASSWORD -e INDEED_EMAIL -e INDEED_PASSWORD -e DICE_EMAIL -e DICE_PASSWORD -e ANTHROPIC_API_KEY -e ANTHROPIC_MODEL"
echo docker run -d --name=$ContainerName --restart unless-stopped $DefaultMounts $ContainerMounts $ImageName
docker run -d --name=$ContainerName --restart unless-stopped $DefaultMounts $ContainerMounts $ImageName

# Wait for the health check so a bad DATABASE_URL shows up here, not hours later
for i in $(seq 1 30); do
    if curl -fs "$CheckUrl/healthz" >/dev/null 2>&1; then
        echo "Job Finder is up on http://$WebBind (container port $PORT)"
        notify "${ContainerName} Restarted"
        exit 0
    fi
    sleep 3
done
echo "Job Finder didn't answer on $CheckUrl/healthz - check: docker logs $ContainerName" >&2
notify "${ContainerName} restart FAILED (no answer on /healthz)"
exit 1
