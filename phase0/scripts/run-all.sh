#!/usr/bin/env bash
# Run the whole Phase 0 reserve-governance probe suite and capture every
# transcript verbatim under results/raw/.
#
#   scripts/run-all.sh
#
# The probes run inside rgp-bench-1 and talk to the gunicorn tier over HTTP,
# so the transaction boundaries are the real multiprocess ones. Probe 4's
# outage phase needs the host to stop and start containers between runs, so
# this script drives it as a sequence rather than a single call.
#
# Every command and its stdout are captured, so an evidence file can quote the
# transcript instead of paraphrasing it.
set -euo pipefail
cd "$(dirname "$0")/.."

SITE="${RGP_SITE:-probe.localhost}"
RAW="results/raw"
PY='cd /home/frappe/frappe-bench/sites && /home/frappe/frappe-bench/env/bin/python'
mkdir -p "$RAW"

# The probes are noisy on stderr with deprecation warnings from ERPNext v16.
# They are kept verbatim in the .err files; the transcript files hold stdout.
run() {
	local name="$1"; shift
	local src="$1"; shift
	echo "==> ${name}"
	docker cp "$src" "rgp-bench-1:/tmp/${name}.py" >/dev/null
	docker exec rgp-bench-1 bash -c "$PY /tmp/${name}.py $*" \
		> "$RAW/${name}.txt" 2> "$RAW/${name}.err" || echo "  (exit $?)"
}

echo "==> 00-versions"
{
	echo "captured_utc: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
	echo "--- host ---"
	uname -a
	docker --version
	echo "--- upstream base image digest ---"
	docker image inspect frappe/erpnext:v16.63.0@sha256:95a1e2d942905bfa87929cbec7559e50e76a99a8ad5b771e92f1dbd4c499c481 --format '{{.Id}}'
	echo "--- derived harness image ---"
	docker image inspect rgp-bench:local --format '{{.Id}}'
	echo "--- db/cache images ---"
	docker image inspect postgres:16-alpine --format 'postgres:16-alpine {{.Id}}'
	docker image inspect redis:7-alpine --format 'redis:7-alpine {{.Id}}'
	echo "--- running site ---"
	docker exec rgp-bench-1 bash -c "$PY - <<'PYEOF'
import frappe
frappe.init(site='${SITE}')
frappe.connect()
print('site:', frappe.local.site)
print('frappe:', frappe.__version__)
print('apps:', frappe.get_installed_apps())
print('db_type:', frappe.conf.db_type)
print('db_version:', frappe.db.sql('show server_version')[0][0])
print('patch_log_rows:', frappe.db.count('Patch Log'))
print('skipped_patches:', frappe.db.sql('select patch from \`tabPatch Log\` where skipped = 1'))
PYEOF"
} > "$RAW/00-versions.txt" 2>&1

./scripts/reset-fixture.sh > "$RAW/00-reset-fixture.txt" 2>&1

run probe1 scripts/probe1.py
run probe2 scripts/probe2.py
run probe3 scripts/probe3.py "${SITE}"
run probe4-prep scripts/probe4.py prep
run probe4-idle scripts/probe4.py idle
run probe4-load scripts/probe4.py load

# --- phase C: outage recovery -------------------------------------------------
echo "==> probe4-backlog-arm"
docker cp scripts/probe4.py rgp-bench-1:/tmp/probe4.py >/dev/null
docker exec rgp-bench-1 bash -c "$PY /tmp/probe4.py backlog E3" \
	> "$RAW/probe4-backlog-arm.txt" 2> "$RAW/probe4-backlog-arm.err" || echo "  (exit $?)"

echo "==> stopping scheduler + worker_default (outage window opens)"
docker compose stop scheduler worker_default >/dev/null 2>&1
echo "outage_opened_utc: $(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$RAW/probe4-outage.txt"
sleep "${RGP_OUTAGE_SECONDS:-200}"

echo "==> probe4-backlog-readback (during the outage)"
docker exec rgp-bench-1 bash -c "$PY /tmp/probe4.py backlog E3" \
	> "$RAW/probe4-backlog-readback.txt" 2> "$RAW/probe4-backlog-readback.err" || echo "  (exit $?)"

echo "==> restarting scheduler + worker_default"
docker compose start scheduler worker_default >/dev/null 2>&1
echo "outage_closed_utc: $(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "$RAW/probe4-outage.txt"
sleep "${RGP_RECOVERY_WAIT_SECONDS:-120}"

echo "==> probe4-verify (after recovery)"
docker exec rgp-bench-1 bash -c "$PY /tmp/probe4.py verify" \
	> "$RAW/probe4-verify.txt" 2> "$RAW/probe4-verify.err" || echo "  (exit $?)"

# --- phase D: approval vs expiry race ----------------------------------------
run probe4-race-past scripts/probe4.py race E4 past
run probe4-race-cross scripts/probe4.py race E5 cross

# --- phase E: late approval --------------------------------------------------
echo "==> probe4-late"
sleep 90
docker exec rgp-bench-1 bash -c "$PY /tmp/probe4.py late E4" \
	> "$RAW/probe4-late.txt" 2> "$RAW/probe4-late.err" || echo "  (exit $?)"

echo
echo "Transcripts written to ${RAW}/"
