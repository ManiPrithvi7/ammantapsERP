#!/usr/bin/env bash
# Prove ERPNext answers over REST on the managed stack: authenticate, read, write,
# read back, delete. The write is what separates a server that boots from a server
# whose schema and Redis actually work.
#
# Usage: ./scripts/test-api.sh [BASE_URL] [USER] [PASSWORD] [SITE]
# Defaults: http://localhost:<ERPNEXT_PORT or 8080> Administrator admin <see below>
#
# Frappe resolves sites by the Host header and a mismatch answers 404, not an auth
# error, so the site name has to be right: the fourth argument, else ERPNEXT_SITE_NAME
# from .env when testing localhost, else the host in BASE_URL.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
USER="${2:-Administrator}"
PASS="${3:-admin}"

env_get() { sed -n "s/^$1=//p" "$HERE/../.env" 2>/dev/null | head -1 | tr -d '"'; }
ENV_SITE="$(env_get ERPNEXT_SITE_NAME)"
BASE_URL="${1:-http://localhost:${ERPNEXT_PORT:-$(env_get ERPNEXT_PORT)}}"
BASE_URL="${BASE_URL%/}"
URL_HOST="$(printf '%s' "$BASE_URL" | sed -E 's#^[a-z]+://##; s#[:/].*$##')"
# .env describes the *local* stack, so it only speaks for the site name when the
# target is local. Against any other host, the hostname itself wins - entrypoint.sh
# names a deployed site after RENDER_EXTERNAL_HOSTNAME, so `Host` must match it or
# every request 404s for a reason that has nothing to do with the database.
case "$URL_HOST" in
  localhost|127.0.0.1) SITE="${4:-${ENV_SITE:-frontend}}" ;;
  *)                   SITE="${4:-$URL_HOST}" ;;
esac

COOKIE="$(mktemp)"
trap 'rm -f "$COOKIE"' EXIT

hdr=(-H "Host: $SITE" -H "X-Frappe-Site-Name: $SITE")
pass=0; fail=0
check() { # name  expected-substring  actual
  if printf '%s' "$3" | grep -q "$2"; then echo "  PASS  $1"; pass=$((pass+1));
  else echo "  FAIL  $1"; echo "        got: $(printf '%s' "$3" | head -c 300)"; fail=$((fail+1)); fi
}

echo "=== sample-erp REST API proof ==="
echo "base=$BASE_URL site=$SITE user=$USER"
echo

# 1. Unauthenticated reachability. This only shows gunicorn is up.
raw="$(curl -sS -m "${API_TIMEOUT:-300}" "${hdr[@]}" "$BASE_URL/api/method/ping" 2>&1 || true)"
check "ping responds" '"message":"pong"' "$raw"

# 2. Authenticate -> session cookie.
login="$(curl -sS -m "${API_TIMEOUT:-300}" -c "$COOKIE" -b "$COOKIE" -X POST \
  -H 'Content-Type: application/json' "${hdr[@]}" \
  -d "{\"usr\":\"$USER\",\"pwd\":\"$PASS\"}" "$BASE_URL/api/method/login" || true)"
check "login accepted" 'Logged In' "$login"

api() { curl -sSg -m "${API_TIMEOUT:-300}" -b "$COOKIE" -c "$COOKIE" "${hdr[@]}" "$@"; }

# 3. Read: the install itself must be visible in Postgres.
users="$(api "$BASE_URL/api/resource/User?limit_page_length=3")"
check "list User returns rows" '"name"' "$users"

# An aggregate over the schema. v16 dropped with_count from the list endpoint, so
# get_count is what proves a COUNT reaches Postgres and comes back.
dts="$(api "$BASE_URL/api/method/frappe.client.get_count?doctype=DocType")"
check "DocType table readable" '"message":' "$dts"

# 4. Write. ToDo is the cheapest real DocType and exists in every install.
#    Frappe v16 auto-generates short random names (71abq45jt8), not TODO-xxxx.
marker="sample-erp-$(date +%s)"
created="$(api -X POST -H 'Content-Type: application/json' \
  -d "{\"description\":\"$marker\",\"priority\":\"Medium\",\"date\":\"$(date +%Y-%m-%d)\"}" \
  "$BASE_URL/api/resource/ToDo")"
name="$(printf '%s' "$created" | sed -n 's/.*"name":"\([^"]*\)".*/\1/p' | head -1)"
if [ -n "$name" ]; then echo "  PASS  insert ToDo ($name)"; pass=$((pass+1));
else echo "  FAIL  insert ToDo"; echo "        got: $(printf '%s' "$created" | head -c 400)"; fail=$((fail+1)); fi

if [ -n "$name" ]; then
  # 5. Read it back by name - a different query path than the insert.
  enc="$(printf '%s' "$name" | sed 's/ /%20/g')"
  read_back="$(api "$BASE_URL/api/resource/ToDo/$enc")"
  check "read back by name" "$marker" "$read_back"

  # 6. Find it through a filtered list query. v16 returns only "name" unless asked
  #    for more, so request description or the marker is invisible to the check.
  filt="$(api --get \
    --data-urlencode "filters=[[\"ToDo\",\"description\",\"like\",\"%$marker%\"]]" \
    --data-urlencode 'fields=["name","description"]' \
    "$BASE_URL/api/resource/ToDo")"
  check "filtered list finds it" "$marker" "$filt"

  # 7. Delete, then confirm it is gone. v16 answers DELETE with {"data":"ok"}, and
  #    the read-back is a 404 carrying DoesNotExistError, not a plain message string.
  deleted="$(api -X DELETE "$BASE_URL/api/resource/ToDo/$enc")"
  check "delete accepted" '"data":"ok"' "$deleted"
  gone="$(api "$BASE_URL/api/resource/ToDo/$enc")"
  check "record deleted" 'DoesNotExistError' "$gone"
fi

echo
echo "=== $pass passed, $fail failed ==="
[ "$fail" -eq 0 ] || exit 1
