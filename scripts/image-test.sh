#!/usr/bin/env bash
# End-to-end test of the container images (OPS-07): builds pulse-ingest and
# pulse-dashboard, runs them with a throwaway Postgres on their own Docker
# network, and checks the whole stack through the proxy only, the way a
# browser and an agent would reach it. Removes everything it started, pass
# or fail.
#
# Usage: scripts/image-test.sh [--no-build]
#   --no-build   use the pulse-ingest:dev and pulse-dashboard:dev images as
#                they are
# Needs: Docker, curl.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN="pulse-image-test-$$"
NET="$RUN"
API_IMAGE=pulse-ingest:dev
WEB_IMAGE=pulse-dashboard:dev
API_KEY="image-test-key-$RANDOM$RANDOM"
PASSWORD="image-test-pw-$RANDOM$RANDOM"
DB_URL="postgresql://pulse:pulse@$RUN-db:5432/pulse"
WORK="$(mktemp -d)"
JAR="$WORK/cookies"
CHECKS=0
STARTED=$SECONDS

cleanup() {
  local status=$?
  trap - EXIT INT TERM
  if [ "$status" != 0 ]; then
    echo
    for name in api web tls; do
      echo "--- $name log (last 20 lines) ---"
      docker logs --tail 20 "$RUN-$name" 2>&1 || true
    done
  fi
  docker rm -f "$RUN-tls" "$RUN-web" "$RUN-api" "$RUN-db" > /dev/null 2>&1 || true
  docker network rm "$NET" > /dev/null 2>&1 || true
  rm -rf "$WORK"
  exit "$status"
}
trap cleanup EXIT INT TERM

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
  for port in $(seq 18080 18180); do
    if ! (exec 3<> "/dev/tcp/127.0.0.1/$port") 2> /dev/null; then
      echo "$port"
      return
    fi
  done
  fail "no free port in 18080-18180"
}

echo "Pulse image test: proxy -> dashboard + API -> Postgres"

if [ "${1:-}" != "--no-build" ]; then
  # Quiet unless it fails: credential helpers for unrelated registries can
  # print warnings on every build.
  for spec in "$API_IMAGE ingest" "$WEB_IMAGE dashboard"; do
    set -- $spec
    if ! out="$(docker build -q -t "$1" "$ROOT/$2" 2>&1)"; then
      echo "$out" >&2
      fail "docker build of $2/ failed"
    fi
  done
  ok "built $API_IMAGE and $WEB_IMAGE"
fi

PORT="$(free_port)"
BASE="http://127.0.0.1:$PORT"

docker network create "$NET" > /dev/null
docker run -d --name "$RUN-db" --network "$NET" \
  -e POSTGRES_USER=pulse -e POSTGRES_PASSWORD=pulse -e POSTGRES_DB=pulse postgres:16 > /dev/null
wait_for "Postgres" docker exec "$RUN-db" pg_isready -U pulse -d pulse -h 127.0.0.1
ok "Postgres up on network $NET"

out="$(docker run --rm --network "$NET" -e PULSE_DATABASE_URL="$DB_URL" "$API_IMAGE" python -m pulse_ingest.migrate)"
[[ "$out" == Applied:* ]] || fail "migrations: $out"
ok "migrations applied by the API image: ${out#Applied: }"

docker run -d --name "$RUN-api" --network "$NET" \
  -e PULSE_DATABASE_URL="$DB_URL" -e PULSE_API_KEYS="$API_KEY" \
  -e PULSE_ADMIN_PASSWORD="$PASSWORD" -e PULSE_SESSION_SECRET="secret-$RANDOM$RANDOM$RANDOM" \
  "$API_IMAGE" > /dev/null
docker run -d --name "$RUN-web" --network "$NET" -p "127.0.0.1:$PORT:80" \
  -e PULSE_API_UPSTREAM="$RUN-api:8000" "$WEB_IMAGE" > /dev/null

health() { [ "$(docker inspect -f '{{.State.Health.Status}}' "$RUN-api")" = healthy ]; }
wait_for "the API container to report healthy" health
uid="$(docker exec "$RUN-api" id -u)"
[ "$uid" != 0 ] || fail "the API runs as root"
ok "API container healthy (Docker HEALTHCHECK), running as uid $uid, port 8000 not published"

wait_for "the proxy" curl -fs "$BASE/api/health"
body="$(curl -fs "$BASE/api/health")"
[[ "$body" == *'"status":"ok"'* ]] || fail "GET /api/health: $body"
ok "GET /api/health through the proxy: $body"

web_health() { [ "$(docker inspect -f '{{.State.Health.Status}}' "$RUN-web")" = healthy ]; }
wait_for "the dashboard container to report healthy" web_health
if docker exec "$RUN-api" python -c \
  "import urllib.request; urllib.request.urlopen('http://$RUN-web:8081/healthz', timeout=2)" > /dev/null 2>&1; then
  fail "the health port 8081 answers other containers; it should be loopback-only"
fi
ok "dashboard container healthy (Docker HEALTHCHECK), its health port not reachable from other containers"

page="$(curl -fs "$BASE/")"
[[ "$page" == *'<div id="root">'* ]] || fail "GET / isn't the dashboard"
asset="$(grep -o '/assets/index-[^"]*\.js' <<< "$page" | head -1)"
[ -n "$asset" ] || fail "no script in the dashboard's index.html"
deep="$(curl -fs "$BASE/hosts/web-1")"
[ "$deep" = "$page" ] || fail "GET /hosts/web-1 should serve index.html for the client-side route"
ok "dashboard at /, and client-side routes like /hosts/web-1 get its index.html"

headers="$(curl -fsI "$BASE$asset")"
grep -qi '^cache-control: public, max-age=31536000, immutable' <<< "$headers" || fail "$asset isn't cached as immutable"
headers="$(curl -fsI "$BASE/")"
grep -qi '^cache-control: no-cache' <<< "$headers" || fail "index.html should be no-cache"
for h in 'x-content-type-options: nosniff' 'x-frame-options: DENY' 'content-security-policy: default-src' ; do
  grep -qi "^$h" <<< "$headers" || fail "missing header: $h"
done
! grep -qi '^server:' <<< "$headers" || fail "the Server header should be removed"
ok "fingerprinted assets cached immutable, index.html no-cache, security headers set"

code="$(curl -s -o /dev/null -w '%{http_code}' "$BASE/api/hosts")"
[ "$code" = 401 ] || fail "GET /api/hosts without a session answered $code"
ok "GET /api/hosts without a session: 401"

now="$(date +%s)"
batch="{\"host\":\"image-test-host\",\"metrics\":[{\"name\":\"cpu.usage\",\"value\":12.5,\"unit\":\"percent\",\"timestamp\":$now}]}"
code="$(curl -s -o /dev/null -w '%{http_code}' -X POST "$BASE/api/metrics" \
  -H "Authorization: Bearer $API_KEY" -H 'Content-Type: application/json' -d "$batch")"
[ "$code" = 202 ] || fail "POST /api/metrics with the API key answered $code"
code="$(curl -s -o /dev/null -w '%{http_code}' -X POST "$BASE/api/metrics" \
  -H 'Authorization: Bearer wrong' -H 'Content-Type: application/json' -d "$batch")"
[ "$code" = 401 ] || fail "POST /api/metrics with a wrong key answered $code"
ok "agent batch accepted at /api/metrics with the API key (202), refused with a wrong one (401)"

code="$(curl -s -o /dev/null -w '%{http_code}' -X POST "$BASE/api/auth/login" \
  -H 'Content-Type: application/json' -d '{"username":"admin","password":"wrong"}')"
[ "$code" = 401 ] || fail "a wrong password answered $code"
web_ip="$(docker inspect -f "{{(index .NetworkSettings.Networks \"$NET\").IPAddress}}" "$RUN-web")"
logged="$(docker logs "$RUN-api" 2>&1 | grep -o "Failed dashboard sign-in for user 'admin' from [^ ]*" | tail -1)"
[ -n "$logged" ] || fail "the failed sign-in wasn't logged"
client="${logged##* from }"
[ "$client" != "$web_ip" ] || fail "the API sees the proxy ($web_ip) as the client; X-Forwarded-For is ignored"
ok "failed sign-in logged from the client's address ($client), not the proxy's ($web_ip)"

response="$(curl -s -c "$JAR" -D - -o "$WORK/login.json" -X POST "$BASE/api/auth/login" \
  -H 'Content-Type: application/json' -d "{\"username\":\"admin\",\"password\":\"$PASSWORD\"}")"
grep -q '^HTTP/1.1 200' <<< "$response" || fail "sign-in failed: $(head -1 <<< "$response")"
cookie="$(grep -i '^set-cookie: pulse_session=' <<< "$response")" || fail "no session cookie"
for flag in HttpOnly 'Path=/' 'SameSite=lax'; do
  grep -qi "$flag" <<< "$cookie" || fail "session cookie lacks $flag"
done
! grep -qi 'secure' <<< "$cookie" || fail "a plain-HTTP sign-in shouldn't get a Secure cookie"
hosts="$(curl -fs -b "$JAR" "$BASE/api/hosts")"
[[ "$hosts" == *'"hostname":"image-test-host"'* ]] || fail "GET /api/hosts after sign-in: $hosts"
ok "signed in through /api/auth/login (HttpOnly cookie, not Secure over HTTP); GET /api/hosts lists the agent's host"

response="$(curl -s -D - -o /dev/null -X POST "$BASE/api/auth/login" -H 'X-Forwarded-Proto: https' \
  -H 'Content-Type: application/json' -d "{\"username\":\"admin\",\"password\":\"$PASSWORD\"}")"
! grep -i '^set-cookie:' <<< "$response" | grep -qi secure || fail "a client's own X-Forwarded-Proto header was trusted"
ok "a client can't fake HTTPS: the proxy replaces X-Forwarded-Proto"

# HTTPS: with a site name, Caddy serves TLS itself (for "localhost", from its
# own local CA; for a real domain, from Let's Encrypt). The API then sees
# https and marks the session cookie Secure.
TLS_PORT="$(free_port)"
docker run -d --name "$RUN-tls" --network "$NET" -p "127.0.0.1:$TLS_PORT:443" \
  -e PULSE_SITE_ADDRESS=localhost -e PULSE_API_UPSTREAM="$RUN-api:8000" "$WEB_IMAGE" > /dev/null
wait_for "the HTTPS proxy" curl -fsk "https://localhost:$TLS_PORT/api/health"
response="$(curl -sk -D - -o /dev/null -X POST "https://localhost:$TLS_PORT/api/auth/login" \
  -H 'Content-Type: application/json' -d "{\"username\":\"admin\",\"password\":\"$PASSWORD\"}")"
grep -q '^HTTP/[12].* 200' <<< "$response" || fail "sign-in over HTTPS failed: $(head -1 <<< "$response")"
grep -i '^set-cookie: pulse_session=' <<< "$response" | grep -qi '; secure' || fail "no Secure flag on the cookie over HTTPS"
tls_health() { [ "$(docker inspect -f '{{.State.Health.Status}}' "$RUN-tls")" = healthy ]; }
wait_for "the HTTPS proxy container to report healthy" tls_health
ok "with PULSE_SITE_ADDRESS=localhost the proxy serves HTTPS (and reports healthy), and sign-in there gets a Secure cookie"

echo "PASS: $CHECKS checks in $((SECONDS - STARTED))s"
