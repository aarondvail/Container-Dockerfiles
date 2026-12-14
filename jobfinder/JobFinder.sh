#!/bin/bash
# Redeploys Job Finder: one container (web UI + API on $PORT, scan scheduler, Telegram bot) that uses
# your existing PostgreSQL container.
#
#   ./JobFinder.sh                 full redeploy (pull image, recreate container)
#   PORT=9090 HOST_PORT=9090 ./JobFinder.sh   redeploy on other ports (see "Ports" below)
#   ./JobFinder.sh createdb        one time: create the jobfinder user + database in your Postgres container
#   ./JobFinder.sh signin <site> [user]  sign in to linkedin | indeed | dice in this terminal (email, password, code)
#   ./JobFinder.sh gmail [user]    connect Gmail read-only in this terminal (or use the web page /gmail)
#   ./JobFinder.sh scan [user]     run a scan now and print the summary
#   ./JobFinder.sh users           list accounts
#   ./JobFinder.sh adduser <name> [--admin]   create an account (asks for its password)
#   ./JobFinder.sh passwd <name>   set an account's password
#   ./JobFinder.sh unlock [name]   clear the 15-minute lockout after too many failed logins
#   ./JobFinder.sh import <file> [user]   import the export from the Claude-hosted Job Finder page
#   ./JobFinder.sh migrate [--dry-run]    move every account's files into data/accounts/<username>
#                                  (stops Job Finder while it moves them; a full redeploy also does this on its own)
#   [user] defaults to ADMIN_USER; every account has its own jobs, sign-ins, Gmail, Telegram and API keys.
#   ./JobFinder.sh logs            follow the logs
#   ./JobFinder.sh dbcheck         test the Postgres connection step by step (DNS, TCP, login, schema)
#
# Secrets for this script live outside it (chmod 600): /root/.secrets/JobFinder.env
#   JOBFINDER_DB_PASSWORD=...      (openssl rand -hex 24) password for the jobfinder Postgres user
#   ALLOW_SIGNUP=true              anyone who can reach the login page can make an ordinary account
#   TIMEZONE=                      empty: Eastern, EST/EDT automatically; EDT or EST forces one all year
#   ADMIN_USER / ADMIN_PASSWORD    the admin account, created on start (the password here always wins,
#                                  so changing it and redeploying also resets a forgotten one)
#   JOBFINDER_API_KEY=...          optional extra API key for ADMIN_USER (users make their own keys under Account)
#   TELEGRAM_BOT_TOKEN=...         optional; can also be set in the web UI
#   LINKEDIN_EMAIL / LINKEDIN_PASSWORD, INDEED_..., DICE_...   optional, for /signin and automatic re-sign-in
#   OLLAMA_URL / OLLAMA_MODEL      the AI that sorts recruiter replies (e.g. http://127.0.0.1:11434, llama3.1:8b)
#   JOBFINDER_SECRET_KEY=...       encrypts passwords users save for job sites (created on first run if missing)
#   ANTHROPIC_API_KEY=...          optional instead of Ollama (AI_PROVIDER=anthropic)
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
if [ -z "$JOBFINDER_SECRET_KEY" ] && [ -z "${1:-}" ]; then
    # Encrypts saved job-site passwords. Keep it: if it changes, users have to save their passwords again.
    JOBFINDER_SECRET_KEY=$(openssl rand -hex 32)
    printf '\n# Encrypts job-site passwords users save (added by JobFinder.sh). Keep it; changing it loses saved passwords.\nJOBFINDER_SECRET_KEY=%s\n' \
        "$JOBFINDER_SECRET_KEY" >> "$SECRETS_FILE"
    export JOBFINDER_SECRET_KEY
    echo "Added JOBFINDER_SECRET_KEY to $SECRETS_FILE."
fi
if [ -z "${ADMIN_PASSWORD:-$WEB_PASSWORD}" ] && [ -z "${1:-}" ]; then
    echo "Note: ADMIN_USER / ADMIN_PASSWORD aren't set in $SECRETS_FILE, so no admin account will be created." >&2
fi

DockerDataHome=/opt/port
ContainerName=JobFinder
ImageName=containerrepo.vail-industries.com/jobfinder:latest
export PORT="${PORT:-9090}"                    # app's listen port inside the container
HOST_PORT="${HOST_PORT:-9090}"                 # published port on the docker host
HOST_IP="${HOST_IP:-172.16.248.11}"                # localhost only by default
for p in "$PORT" "$HOST_PORT"; do
    case "$p" in ''|*[!0-9]*) echo "PORT and HOST_PORT must be numbers (got '$p')" >&2; exit 1 ;; esac
    if [ "$p" -lt 1 ] || [ "$p" -gt 65535 ]; then echo "Port $p is out of range (1-65535)" >&2; exit 1; fi
done
WebBind="$HOST_IP:$HOST_PORT"                  # web UI + API on the docker host
if [ "$HOST_IP" = "0.0.0.0" ]; then CheckUrl="http://127.0.0.1:$HOST_PORT"; else CheckUrl="http://$WebBind"; fi
PUID=1000
PGID=1000
# --- your PostgreSQL container ---
PgContainer=Postgres                           # container name (also its host name on PgNetwork)
PgNetwork=host                             # docker network your Postgres container is on
PgPort=5432
PgDb=jobfinder
PgUser=jobfinder
ContDataHome=$DockerDataHome/$ContainerName
DefaultMounts="-v /etc/localtime:/etc/localtime:ro -e TZ=America/New_York"
# The password travels separately as PGPASSWORD, so characters like @ : / # in it can't break the URL.
# PgNetwork=host: Postgres uses the host's network, so Job Finder joins it too and connects to 127.0.0.1.
# In that mode the web UI listens straight on HOST_IP:HOST_PORT (there's no -p port mapping).
if [ "$PgNetwork" = host ]; then
    PgHost="${PgHost:-127.0.0.1}"
    export PORT="$HOST_PORT"
    NetArgs="--network host -e BIND_HOST=$HOST_IP"
else
    PgHost="${PgHost:-$PgContainer}"
    NetArgs="--network $PgNetwork -p $WebBind:$PORT"
fi
DbNet="--network $PgNetwork"                   # one-off commands only need the database, never the web port
export DATABASE_URL="postgresql://$PgUser@$PgHost:$PgPort/${PgDb:-jobfinder}"
export PGPASSWORD="$JOBFINDER_DB_PASSWORD"

# Checks that the Postgres container exists, runs, and is attached to PgNetwork.
check_pg() {
    if [ "$PgNetwork" != host ] && ! docker network inspect $PgNetwork >/dev/null 2>&1; then
        echo "Docker network $PgNetwork not found - set PgNetwork to the network $PgContainer is on:" >&2
        echo "  docker inspect $PgContainer --format '{{range \$k,\$v := .NetworkSettings.Networks}}{{\$k}} {{end}}'" >&2
        return 1
    fi
    local nets
    if ! nets=$(docker inspect "$PgContainer" --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' 2>/dev/null); then
        echo "No container named $PgContainer - set PgContainer to your Postgres container's name (docker ps)." >&2
        return 1
    fi
    if [ "$(docker inspect "$PgContainer" --format '{{.State.Running}}')" != "true" ]; then
        echo "$PgContainer isn't running - start it first." >&2
        return 1
    fi
    local mode
    mode=$(docker inspect "$PgContainer" --format '{{.HostConfig.NetworkMode}}' 2>/dev/null)
    if [ "$PgNetwork" = host ]; then
        if [ "$mode" != host ]; then
            echo "PgNetwork=host, but $PgContainer isn't using host networking (it's on: $nets). Set PgNetwork to one of those." >&2
            return 1
        fi
        return 0
    fi
    if [ "$mode" = host ]; then
        echo "$PgContainer uses host networking: set PgNetwork=host in $0 (Job Finder then reaches it on 127.0.0.1:$PgPort)." >&2
        return 1
    fi
    case "$PgNetwork" in
        bridge|none)
            echo "PgNetwork=$PgNetwork won't work: Docker only resolves container names (like $PgContainer) on networks you create." >&2
            echo "  Fix (Postgres keeps running; it just joins one more network):" >&2
            echo "    docker network create jobfinder-db" >&2
            echo "    docker network connect jobfinder-db $PgContainer" >&2
            echo "  then set PgNetwork=jobfinder-db in $0." >&2
            return 1 ;;
    esac
    case " $nets " in
        *" $PgNetwork "*) ;;
        *)  echo "$PgContainer is on: $nets- but not on $PgNetwork, so Job Finder can't reach it by name." >&2
            echo "  Either set PgNetwork to one of those (not 'bridge'), or run: docker network connect $PgNetwork $PgContainer" >&2
            return 1 ;;
    esac
}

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
        exec docker exec -it $ContainerName jobfinder signin "${2:?usage: $0 signin linkedin|indeed|dice [user]}" ${3:+--user "$3"} ;;
    gmail)
        exec docker exec -it $ContainerName jobfinder gmail-auth ${2:+--user "$2"} ;;
    scan)
        exec docker exec $ContainerName jobfinder scan ${2:+--user "$2"} ;;
    users)
        exec docker exec $ContainerName jobfinder users ;;
    adduser)
        exec docker exec -it $ContainerName jobfinder adduser "${2:?usage: $0 adduser <name> [--admin]}" ${3:+"$3"} ;;
    passwd)
        exec docker exec -it $ContainerName jobfinder passwd "${2:?usage: $0 passwd <name>}" ;;
    unlock)
        exec docker exec $ContainerName jobfinder unlock ${2:+"$2"} ;;
    import)
        # ./JobFinder.sh import job-finder-export.json [user]   (default user: ADMIN_USER)
        [ -f "${2:-}" ] || { echo "usage: $0 import <export.json> [user]" >&2; exit 2; }
        exec docker exec -i $ContainerName jobfinder import - ${3:+--user "$3"} < "$2" ;;
    logs)
        exec docker logs -f $ContainerName ;;
    migrate)
        # Moves each account's files (browser sign-ins, Gmail, documents) into data/accounts/<username>.
        # Job Finder is stopped while files move, so no open browser profile is in the way; run ./JobFinder.sh after.
        check_pg || exit 1
        if [ "${2:-}" != "--dry-run" ] && docker ps -q -f name="^${ContainerName}$" | grep -q .; then
            echo "Stopping $ContainerName while files move..."
            docker container stop $ContainerName >/dev/null
        fi
        docker run --rm --user $PUID:$PGID $DbNet -v $ContDataHome/data:/data -e DATABASE_URL -e PGPASSWORD \
            $ImageName migrate-data ${2:+"$2"} || exit 1
        [ "${2:-}" = "--dry-run" ] || echo "Done. Start Job Finder again with: $0"
        exit 0 ;;
    dbcheck)
        # Tests the connection from a throwaway container on PgNetwork, so it works even when JobFinder won't start.
        check_pg || exit 1
        exec docker run --rm --network $PgNetwork -e DATABASE_URL -e PGPASSWORD $ImageName dbcheck ;;   # host mode: --network host
    "") ;;
    *)
        echo "Unknown option $1 (createdb | dbcheck | signin <site> [user] | gmail [user] | scan [user] | users | adduser <name> | passwd <name> | unlock [name] | import <file> [user] | migrate [--dry-run] | logs)" >&2; exit 2 ;;
esac

mkdir -p $ContDataHome/data
chown $PUID:$PGID $ContDataHome/data

check_pg || exit 1

docker container stop $ContainerName
docker container rm $ContainerName
docker image pull $ImageName

# Move any account files still in the old layout into data/accounts/<username> (nothing to do after the first time)
docker run --rm --user $PUID:$PGID $DbNet -v $ContDataHome/data:/data -e DATABASE_URL -e PGPASSWORD $ImageName migrate-data \
    || echo "Note: moving account files into data/accounts didn't finish; run $0 migrate --dry-run to see why." >&2

# --- jobfinder: web UI + API ($PORT), scheduler, Telegram bot; Chromium needs --shm-size ---
ContainerMounts="--user $PUID:$PGID $NetArgs --shm-size=1g -e PORT -v $ContDataHome/data:/data -e DATABASE_URL -e PGPASSWORD -e JOBFINDER_API_KEY -e ADMIN_USER -e ADMIN_PASSWORD -e WEB_USER -e WEB_PASSWORD -e COOKIE_SECURE -e SESSION_DAYS -e ALLOW_SIGNUP -e SIGNUPS_PER_HOUR -e TIMEZONE -e GMAIL_UNITS_PER_MINUTE -e GMAIL_UNITS_PER_SECOND -e GEOCODER -e TELEGRAM_BOT_TOKEN -e LINKEDIN_EMAIL -e LINKEDIN_PASSWORD -e INDEED_EMAIL -e INDEED_PASSWORD -e DICE_EMAIL -e DICE_PASSWORD -e HIMALAYAS_EMAIL -e HIMALAYAS_PASSWORD -e JOBFINDER_SECRET_KEY -e AI_PROVIDER -e OLLAMA_URL -e OLLAMA_MODEL -e OLLAMA_MODEL_WRITING -e OLLAMA_MODEL_SORTING -e OLLAMA_API_KEY -e OLLAMA_TIMEOUT -e OLLAMA_GEN_TIMEOUT -e OLLAMA_NUM_CTX -e OLLAMA_NODES -e PUBLIC_URL -e ANTHROPIC_API_KEY -e ANTHROPIC_MODEL"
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
echo "Job Finder didn't answer on $CheckUrl/healthz. Last log lines:" >&2
docker logs --tail 15 $ContainerName >&2
echo "For a database problem, run: $0 dbcheck" >&2
notify "${ContainerName} restart FAILED (no answer on /healthz)"
exit 1
