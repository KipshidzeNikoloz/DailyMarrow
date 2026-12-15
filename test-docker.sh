#!/bin/bash
# Smoke-test the DailyMarrow+ Docker image. CI runs this same script.
#
#   ./test-docker.sh              build the image, then test it
#   SKIP_BUILD=1 ./test-docker.sh test an image that is already built
#
# Exits non-zero if any check fails.

set -u

IMAGE="${IMAGE:-daily-marrow-plus:test}"
NAME="${NAME:-daily-marrow-plus-test}"
PORT="${PORT:-18080}"
BASE="http://localhost:$PORT"
ADMIN_USER="smoke-admin"
ADMIN_PASS="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"
SESSION_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
COOKIE_JAR="$(mktemp)"
failures=0

pass() { echo "OK: $1"; }
fail() { echo "FAIL: $1"; failures=$((failures + 1)); }

cleanup() {
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    rm -f "$COOKIE_JAR"
}
trap cleanup EXIT

if [ -z "${SKIP_BUILD:-}" ]; then
    echo "=== Building $IMAGE ==="
    docker build -t "$IMAGE" . || exit 1
fi

echo "=== Starting container ==="
cleanup
docker run -d --name "$NAME" \
    -p "$PORT:8080" \
    -e "MARROW_SECRET_KEY=$SESSION_KEY" \
    -e "BOOTSTRAP_ADMIN_USER=$ADMIN_USER" \
    -e "BOOTSTRAP_ADMIN_PASSWORD=$ADMIN_PASS" \
    -e "REFRESH_INTERVAL_MINUTES=0" \
    "$IMAGE" >/dev/null || exit 1

ready=""
for _ in $(seq 1 30); do
    code=$(curl -s -o /dev/null -w "%{http_code}" "$BASE/login" || true)
    if [ "$code" = "200" ]; then
        ready=1
        break
    fi
    sleep 1
done
[ -n "$ready" ] && pass "Server is answering on /login" || fail "Server did not start"

echo "=== Checking login and auth boundary ==="
curl -fs "$BASE/login" | grep -q "Daily Marrow+" \
    && pass "Login page served" || fail "Login page missing"

redirect=$(curl -s -o /dev/null -w "%{redirect_url}" "$BASE/")
case "$redirect" in
    */login*) pass "Unauthenticated front page redirects to /login" ;;
    *) fail "Unauthenticated front page redirect was '$redirect'" ;;
esac

code=$(curl -s -o /dev/null -w "%{http_code}" "$BASE/api/settings")
[ "$code" = "401" ] && pass "Settings API locked without session" || fail "Settings API returned $code, expected 401"

curl -fs "$BASE/healthz" | python3 -c "import json,sys; assert json.load(sys.stdin).get('ok') is True" \
    && pass "Health endpoint is JSON" || fail "Health endpoint invalid"
code=$(curl -s -o /dev/null -w "%{http_code}" "$BASE/refresh-status")
[ "$code" = "401" ] && pass "Refresh status requires authentication" || fail "Refresh status returned $code, expected 401"

login_body=$(python3 -c 'import json,sys; print(json.dumps({"username": sys.argv[1], "password": sys.argv[2]}))' "$ADMIN_USER" "$ADMIN_PASS")
login_resp=$(curl -fs -c "$COOKIE_JAR" -H "Content-Type: application/json" -d "$login_body" "$BASE/login" || true)
csrf=$(printf '%s' "$login_resp" | python3 -c "import json,sys; d=json.load(sys.stdin); assert d.get('ok') is True and d.get('csrf'); print(d['csrf'])" 2>/dev/null || true)
[ -n "$csrf" ] && pass "Admin login succeeded with CSRF token" || fail "Admin login failed: $login_resp"

curl -fs -b "$COOKIE_JAR" "$BASE/api/me" | python3 -c "import json,sys; d=json.load(sys.stdin); assert d.get('authenticated') is True" \
    && pass "/api/me reports authenticated session" || fail "/api/me check failed"

curl -fs -b "$COOKIE_JAR" "$BASE/api/edition" | python3 -c "import json,sys; d=json.load(sys.stdin); assert d.get('schema_version') == 2" \
    && pass "/api/edition returns schema v2" || fail "/api/edition check failed"

curl -fs -b "$COOKIE_JAR" "$BASE/api/settings" | python3 -c "import json,sys; d=json.load(sys.stdin); assert isinstance(d, dict) and d.get('auth') is True and 'sections' in d" \
    && pass "/api/settings returns authenticated settings JSON" || fail "/api/settings check failed"

curl -fs -b "$COOKIE_JAR" "$BASE/api/diagnostics" | python3 -c "import json,sys; d=json.load(sys.stdin); assert d.get('ok') is True and 'backlog' in d and 'audio_mount' in d" \
    && pass "/api/diagnostics returns diagnostics payload" || fail "/api/diagnostics check failed"

curl -fs -b "$COOKIE_JAR" "$BASE/settings" | grep -q "Audiobookshelf" \
    && pass "Settings page served after login" || fail "Settings page missing ABS panel"

if [ -n "$csrf" ]; then
    save_body=$(python3 -c 'import json,sys; print(json.dumps({"abs_url": "https://abs.example.invalid"}))')
    curl -fs -b "$COOKIE_JAR" -H "Content-Type: application/json" -H "X-CSRF-Token: $csrf" \
        -d "$save_body" "$BASE/api/settings" | python3 -c "import json,sys; assert json.load(sys.stdin).get('ok') is True" \
        && pass "Settings save accepted with CSRF header" || fail "Settings save failed"
fi

echo "=== Checking security headers ==="
headers=$(curl -fs -D - -o /dev/null "$BASE/login" | tr -d '\r')
for h in "Content-Security-Policy: default-src 'self'" "X-Content-Type-Options: nosniff" \
         "Referrer-Policy: no-referrer" "X-Frame-Options: DENY"; do
    echo "$headers" | grep -qi "^$h" && pass "${h%%:*} set" || fail "${h%%:*} missing"
done

echo "=== Checking the container ==="
uid=$(docker exec "$NAME" cat /proc/1/status | awk '/^Uid:/ {print $2}')
[ -n "$uid" ] && [ "$uid" != "0" ] && pass "Server runs as non-root (uid $uid)" || fail "Server runs as root"

# Invoke the same HTTP probe used by HEALTHCHECK and verify the container
# transitions to "healthy" (the image has a 20s start-period).
docker exec "$NAME" python3 -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT', '8080'), timeout=4)" \
    && pass "HEALTHCHECK probe succeeds" || fail "HEALTHCHECK probe failed"
curl -fs "$BASE/healthz" | python3 -c "import json,sys; assert json.load(sys.stdin) == {'ok': True}" \
    && pass "/healthz returns {\"ok\": true}" || fail "/healthz JSON check failed"

health=""
for _ in $(seq 1 45); do
    health=$(docker inspect -f '{{.State.Health.Status}}' "$NAME" 2>/dev/null || echo missing)
    [ "$health" = "healthy" ] && break
    [ "$health" = "unhealthy" ] && break
    sleep 1
done
[ "$health" = "healthy" ] && pass "Container HEALTHCHECK status: healthy" || fail "Container health status: $health"

start=$(date +%s)
docker stop "$NAME" >/dev/null
took=$(( $(date +%s) - start ))
[ "$took" -lt 5 ] && pass "Stops cleanly in ${took}s" || fail "docker stop took ${took}s (SIGTERM ignored?)"

echo
if [ "$failures" -gt 0 ]; then
    echo "=== $failures check(s) failed ==="
    docker logs "$NAME" 2>&1 | tail -60
    exit 1
fi
echo "=== All checks passed ==="
