#!/usr/bin/env bash
# Prove ERPNext answers over REST on the managed stack: authenticate, read, write,
# read back, delete. The write is what separates a server that boots from a server
# whose schema and Redis actually work.
#
# Usage: ./scripts/test-api.sh [BASE_URL] [USER] [PASSWORD] [SITE]
# Defaults: http://localhost:8080 Administrator admin frontend
#
# Read ERPNEXT_* from .env when present so the site name always matches the one the
# container was configured with - Frappe resolves sites by the Host header, and a
# mismatch answers 404, not an auth error.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASE_URL="${1:-http://localhost:${ERPNEXT_PORT:-8080}}"
USER="${2:-Administrator}"
PASS="${3:-admin}"
SITE="${4:-frontend}"

if [ -f "$HERE/../.env" ]; then
  SITE="$(sed -n 's/^ERPNEXT_SITE_NAME=//p' "$HERE/../.env" | head -1)"
  SITE="${SITE:-frontend}"
fi
BASE_URL="${BASE_URL%/}"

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
