#!/usr/bin/env bash
# End-to-end test of docker-compose.yml (OPS-08). Starts the whole stack the
# way docs/deploy.md does, but under a throwaway project name with generated
# secrets, its own ports, and its own volumes; checks it through the proxy
# the way a browser and an agent would; takes it down and up again to check
# that data, sign-ins, and the certificate survive; then removes everything
# it created (containers, network, volumes), pass or fail. Images are built
# as pulse-ingest:latest and pulse-dashboard:latest, the names the Compose
# file uses.
#
# Usage: scripts/compose-test.sh [--no-build]
#   --no-build   use the pulse-ingest:latest and pulse-dashboard:latest
#                images as they are
# Needs: Docker, curl, openssl. Uses the Docker Compose plugin if it is
# installed, and otherwise runs Compose from the official docker:cli image.
set -euo pipefail

# Compose lets the shell's variables override the env file, and setup.md has
# you export PULSE_API_KEYS and the password hash; test only the file's.
for name in $(compgen -e | grep '^PULSE_' || true); do
  unset "$name"
done

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROJECT="pulse-compose-test-$$"
WORK="$(mktemp -d)"
ENV_FILE="$WORK/test.env"
JAR="$WORK/cookies"
PASSWORD="compose-test-pw-$RANDOM$RANDOM"
API_KEY="compose-test-key-$RANDOM$RANDOM"
CHECKS=0
STARTED=$SECONDS
CREATED=""   # set once Compose may have created something to remove

if docker compose version > /dev/null 2>&1; then
  COMPOSE=(docker compose)
else
  # The same Compose, from a container that talks to this machine's Docker.
  # Paths are mounted at the same place, so the file and its build contexts
  # resolve exactly as they would on the host.
  COMPOSE=(docker run --rm -v /var/run/docker.sock:/var/run/docker.sock
    -v "$ROOT:$ROOT" -v "$WORK:$WORK" -w "$ROOT" docker:cli compose)
fi

compose() {
  "${COMPOSE[@]}" --project-directory "$ROOT" -f "$ROOT/docker-compose.yml" \
    -p "$PROJECT" --env-file "$ENV_FILE" "$@"
}

cleanup() {
  local status=$?
  trap - EXIT INT TERM
  if [ "$status" != 0 ] && [ "$status" != 130 ] && [ -n "$CREATED" ]; then
    echo
    echo "--- docker compose ps -a ---"
    compose ps -a 2>&1 || true
    echo "--- docker compose logs (last 20 lines each) ---"
    compose logs --no-color --tail 20 2>&1 || true
  fi
  if [ -n "$CREATED" ]; then
    compose down --volumes --remove-orphans --timeout 5 > /dev/null 2>&1 || true
  fi
  rm -rf "$WORK"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

ok() {
  CHECKS=$((CHECKS + 1))
  echo "  ok    $*"
}

fail() {
  echo "  FAIL  $*" >&2
  exit 1
}

# wait_for DESCRIPTION COMMAND...: retry COMMAND for up to 60s.
wait_for() {
  local what="$1"
  shift
  for _ in $(seq 120); do
    if "$@" > /dev/null 2>&1; then return 0; fi
    sleep 0.5
  done
  fail "timed out waiting for $what"
}

free_port() {
  local port
  for port in $(seq "$1" "$(($1 + 100))"); do
    if ! (exec 3<> "/dev/tcp/127.0.0.1/$port") 2> /dev/null; then
      echo "$port"
      return
    fi
  done
  fail "no free port in $1-$(($1 + 100))"
}

# container SERVICE: the ID of SERVICE's container in this project.
container() {
  docker ps -aq --filter "label=com.docker.compose.project=$PROJECT" \
    --filter "label=com.docker.compose.service=$1"
}

# states: "service state health exit-code" for every container, sorted.
states() {
  local id
  for id in $(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT"); do
    docker inspect -f '{{index .Config.Labels "com.docker.compose.service"}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}-{{end}} {{.State.ExitCode}}' "$id"
  done | sort
}

up() {
  if ! out="$(compose up --detach --wait --wait-timeout 120 2>&1)"; then
    echo "$out" >&2
    fail "docker compose up --wait failed"
  fi
}

echo "Pulse Compose test: docker-compose.yml, project $PROJECT"

HTTP_PORT="$(free_port 18280)"
HTTPS_PORT="$(free_port $((HTTP_PORT + 1)))"
SITE="https://localhost:$HTTPS_PORT"

# 1. The file, and what happens when a required setting is missing.
cat > "$ENV_FILE" << EOF
PULSE_DB_PASSWORD=db$RANDOM$RANDOM$RANDOM
PULSE_API_KEYS=$API_KEY
PULSE_SESSION_SECRET=secret-$RANDOM$RANDOM$RANDOM
PULSE_ADMIN_PASSWORD_HASH=''
EOF
if out="$(compose config --quiet 2>&1)"; then
  fail "docker compose config accepted an empty PULSE_ADMIN_PASSWORD_HASH"
fi
[[ "$out" == *"set PULSE_ADMIN_PASSWORD_HASH in .env"* ]] || fail "unhelpful error for a missing setting: $out"
ok "an empty required setting stops docker compose with: ${out##*: }"

# 2. Hash the password the way .env.example says to, with the API image.
if [ "${1:-}" != "--no-build" ]; then
  if ! image="$(docker build -q "$ROOT/ingest" 2> "$WORK/build.log")"; then
    cat "$WORK/build.log" >&2
    fail "docker build of ingest/ failed"
  fi
else
  image=pulse-ingest:latest
fi
hash="$(printf '%s\n' "$PASSWORD" | docker run --rm -i "$image" python -m pulse_ingest.auth hash-password)"
[[ "$hash" == scrypt\$* ]] || fail "hash-password printed: $hash"

# Optional settings: a session length, a prune time, and a time zone, to
# check they reach the API; SMTP and the rest are left out, to check they
# stay unset rather than empty.
cat > "$ENV_FILE" << EOF
PULSE_DB_PASSWORD=db$RANDOM$RANDOM$RANDOM
PULSE_API_KEYS=$API_KEY
PULSE_ADMIN_PASSWORD_HASH='$hash'
PULSE_SESSION_SECRET=secret-$RANDOM$RANDOM$RANDOM
PULSE_SITE_ADDRESS=localhost
PULSE_HTTP_PORT=$HTTP_PORT
PULSE_HTTPS_PORT=$HTTPS_PORT
PULSE_SESSION_TTL_HOURS=2
PULSE_PRUNE_TIME=04:30
TZ=America/Los_Angeles
EOF
compose config --quiet || fail "docker compose config rejected the filled-in settings"
ok "docker-compose.yml valid with a filled-in .env ($("${COMPOSE[@]}" version --short 2>/dev/null || echo compose))"

CREATED=1
if [ "${1:-}" != "--no-build" ]; then
  if ! out="$(compose build --quiet 2>&1)"; then
    echo "$out" >&2
    fail "docker compose build failed"
  fi
  ok "docker compose build: pulse-ingest:latest and pulse-dashboard:latest"
fi

# 3. Start it, and wait for every healthcheck.
up
expected="api running healthy 0
db running healthy 0
migrate exited - 0
web running healthy 0"
[ "$(states)" = "$expected" ] || fail "unexpected container states:"$'\n'"$(states)"
compose logs --no-color migrate | grep -q 'Applied: 001_initial_schema' || fail "migrate didn't apply the schema"
ok "docker compose up --wait: migrate applied the schema and exited 0; db, api, and web healthy"

for service in db api web; do
  ports="$(docker port "$(container "$service")" 2>/dev/null || true)"
  case "$service" in
    web) [[ "$ports" == *"80/tcp -> "*":$HTTP_PORT"* && "$ports" == *"443/tcp -> "*":$HTTPS_PORT"* ]] \
           || fail "web should publish $HTTP_PORT and $HTTPS_PORT, has: $ports" ;;
    *) [ -z "$ports" ] || fail "$service publishes ports: $ports" ;;
  esac
done
ok "only web publishes ports ($HTTP_PORT -> 80, $HTTPS_PORT -> 443); Postgres and the API are on the stack's network only"

api="$(container api)"
logs="$(docker inspect -f '{{.HostConfig.LogConfig.Type}} {{index .HostConfig.LogConfig.Config "max-size"}} {{index .HostConfig.LogConfig.Config "max-file"}}' "$api")"
[ "$logs" = "json-file 10m 3" ] || fail "API container log settings: $logs"
env_out="$(docker exec "$api" env)"
for name in PULSE_SMTP_HOST PULSE_ADMIN_USERNAME PULSE_SLACK_WEBHOOK_URL PULSE_COOKIE_SECURE; do
  ! grep -q "^$name=" <<< "$env_out" || fail "$name is set in the API container though .env leaves it out"
done
ok "container logs capped (10m x 3); optional settings left out of .env stay unset in the API"

pruning="$(compose logs --no-color api | grep -o 'Sample pruning on: .*' | head -1)"
[[ "$pruning" == "Sample pruning on: keeping 7 days of samples, pruned nightly at 04:30 (next "*" 04:30 P"[SD]"T)" ]] \
  || fail "the API's pruning line doesn't show PULSE_PRUNE_TIME and TZ from .env: ${pruning:-none}"
ok "the API prunes nightly with PULSE_PRUNE_TIME and TZ from .env: ${pruning#Sample pruning on: }"

# 4. Through the proxy, over HTTPS (Caddy's local CA, since the site is
#    "localhost"; a real domain gets a Let's Encrypt certificate instead).
wait_for "HTTPS on port $HTTPS_PORT" curl -fsk "$SITE/api/health"
body="$(curl -fsk "$SITE/api/health")"
[[ "$body" == *'"status":"ok"'* ]] || fail "GET /api/health: $body"
curl -fsk "$SITE/hosts/web-1" | grep -q '<div id="root">' || fail "the dashboard isn't served at $SITE"
location="$(curl -s -o /dev/null -w '%{http_code} %{redirect_url}' "http://localhost:$HTTP_PORT/alerts")"
[[ "$location" == "308 https://localhost"*"/alerts" ]] || fail "HTTP should redirect to HTTPS, got: $location"
ok "dashboard and /api/health over HTTPS on $HTTPS_PORT; HTTP on $HTTP_PORT redirects there (308)"

# 5. Sign-in, with the hash that went through .env and Compose.
code="$(curl -sk -o /dev/null -w '%{http_code}' "$SITE/api/hosts")"
[ "$code" = 401 ] || fail "GET /api/hosts without a session answered $code"
response="$(curl -sk -c "$JAR" -D - -o /dev/null -X POST "$SITE/api/auth/login" \
  -H 'Content-Type: application/json' -d "{\"username\":\"admin\",\"password\":\"$PASSWORD\"}")"
grep -q '^HTTP/[12].* 200' <<< "$response" || fail "sign-in failed: $(head -1 <<< "$response")"
grep -i '^set-cookie: pulse_session=' <<< "$response" | grep -qi '; secure' || fail "no Secure flag on the session cookie"
session="$(curl -fsk -b "$JAR" "$SITE/api/auth/session")"
expires="$(grep -o '"expires_at":[0-9.]*' <<< "$session" | cut -d: -f2)"
ttl=$(( ${expires%.*} - $(date +%s) ))
[ "$ttl" -gt 7000 ] && [ "$ttl" -le 7200 ] || fail "session lasts ${ttl}s, expected 2h from PULSE_SESSION_TTL_HOURS=2"
ok "401 before sign-in; signed in with the hash from .env (its \$ signs intact), Secure cookie, 2h session from PULSE_SESSION_TTL_HOURS"

now="$(date +%s)"
batch="{\"host\":\"compose-test-host\",\"metrics\":[{\"name\":\"cpu.usage\",\"value\":12.5,\"unit\":\"percent\",\"timestamp\":$now}]}"
code="$(curl -sk -o /dev/null -w '%{http_code}' -X POST "$SITE/api/metrics" \
  -H "Authorization: Bearer $API_KEY" -H 'Content-Type: application/json' -d "$batch")"
[ "$code" = 202 ] || fail "POST /api/metrics with the API key answered $code"
curl -fsk -b "$JAR" "$SITE/api/hosts" | grep -q '"hostname":"compose-test-host"' || fail "the agent's host isn't listed"
ok "agent batch accepted at $SITE/api/metrics (202); its host is listed"

# 6. Down and up again: the volumes keep the data, the certificate, and
#    (with the same secret) everyone's sign-in.
fingerprint() {
  openssl s_client -connect "localhost:$HTTPS_PORT" -servername localhost < /dev/null 2> /dev/null \
    | openssl x509 -noout -fingerprint -sha256
}
cert_before="$(fingerprint)"
compose down --timeout 10 > /dev/null 2>&1
[ -z "$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT")" ] || fail "docker compose down left containers"
up
compose logs --no-color migrate | grep -q 'Database is up to date.' || fail "migrate should have had nothing to do the second time"
wait_for "HTTPS after the restart" curl -fsk "$SITE/api/health"
curl -fsk -b "$JAR" "$SITE/api/hosts" | grep -q '"hostname":"compose-test-host"' \
  || fail "after down and up, the old session or the stored host is gone"
[ -n "$cert_before" ] && [ "$(fingerprint)" = "$cert_before" ] || fail "Caddy issued a new certificate after down and up"
ok "after down and up: migrate had nothing to do, the host and the sign-in survived, same certificate"

# 7. A crashed API comes back by itself.
api="$(container api)"
docker exec "$api" sh -c 'kill 1'   # uvicorn exits cleanly on SIGTERM
restarted() {
  [ "$(docker inspect -f '{{.RestartCount}} {{.State.Health.Status}}' "$api")" = "1 healthy" ]
}
wait_for "the API to restart and report healthy" restarted
curl -fsk -b "$JAR" "$SITE/api/hosts" > /dev/null || fail "GET /api/hosts after the API restarted"
ok "the API restarts by itself when its process exits (restart: unless-stopped) and is healthy again"

echo "PASS: $CHECKS checks in $((SECONDS - STARTED))s"
