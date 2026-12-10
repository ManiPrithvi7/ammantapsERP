#!/usr/bin/env bash
# Bootstrap the Phase 0 feasibility harness: site, app, scheduler config, probe user,
# masters and pool balances.
#
#   scripts/bootstrap.sh
#
# Idempotent: re-running it against an existing site re-applies the configuration
# and leaves the fixture alone (use scripts/reset-fixture.sh for that).
set -euo pipefail
cd "$(dirname "$0")/.."

SITE="${RGP_SITE:-probe.localhost}"
DB_HOST="${RGP_DB_HOST:-pg}"
DB_ROOT_USER="${RGP_DB_ROOT_USER:-frappe}"
DB_ROOT_PASSWORD="${RGP_DB_ROOT_PASSWORD:-probe-only-local}"
ADMIN_PASSWORD="${RGP_ADMIN_PASSWORD:-admin}"

echo "==> Waiting for PostgreSQL and Redis..."
until docker compose exec -T pg pg_isready -U "$DB_ROOT_USER" -q >/dev/null 2>&1; do sleep 2; done
until docker compose exec -T redis redis-cli ping >/dev/null 2>&1; do sleep 1; done

echo "==> Creating site ${SITE} on PostgreSQL (installs ERPNext; runs the full patch list)..."
if docker compose exec -T bench test -d "/home/frappe/frappe-bench/sites/${SITE}"; then
  echo "    site already exists - skipping new-site"
else
  docker compose exec -T bench bash -c "
    cd /home/frappe/frappe-bench && \
    bench new-site ${SITE} \
      --db-host ${DB_HOST} \
      --db-type postgres \
      --db-root-username ${DB_ROOT_USER} \
      --db-root-password ${DB_ROOT_PASSWORD} \
      --db-password ${DB_ROOT_PASSWORD} \
      --admin-password ${ADMIN_PASSWORD} \
      --install-app erpnext"
fi

echo "==> Registering the probe app (apps.txt is written with a trailing newline)..."
docker compose exec -T bench bash -c "
  cd /home/frappe/frappe-bench && \
  python3 - <<'PY'
p = 'sites/apps.txt'
apps = open(p).read().split()
if 'reserve_probe' not in apps:
    apps.append('reserve_probe')
open(p, 'w').write('\n'.join(apps) + '\n')
print('apps.txt:', apps)
PY
"
docker compose exec -T bench bash -c "
  cd /home/frappe/frappe-bench && \
  grep -qx reserve_probe sites/apps.txt || exit 0; \
  bench --site ${SITE} list-apps | grep -qx reserve_probe || bench --site ${SITE} install-app reserve_probe"

echo "==> Installing india_compliance (the client-owned GST app, as on the production site)..."
# The production site has india_compliance 16.12.0 installed, and the
# portability patch patches it (blockers E and F7/F8). The harness must carry
# the same app source, otherwise it is not measuring the same thing. Installing
# it here also exercises india_compliance's own migration patches on
# PostgreSQL, which is part of what a new client site will do.
docker compose exec -T bench bash -c "
  cd /home/frappe/frappe-bench && \
  grep -qx india_compliance sites/apps.txt || exit 0; \
  bench --site ${SITE} list-apps | grep -qx india_compliance || bench --site ${SITE} install-app india_compliance"

echo "==> Verifying that no migration patch was skipped..."
# `bench migrate` SKIPS a failing patch instead of aborting, so a skipped patch
# is invisible unless you look for it. On the unpatched image the v12 stock
# repost patch is skipped exactly this way (blocker F9).
docker compose exec -T bench bash -c "
  cd /home/frappe/frappe-bench/sites && \
  /home/frappe/frappe-bench/env/bin/python - <<'PY'
import frappe
frappe.init(site='${SITE}')
frappe.connect()
skipped = frappe.db.sql('select patch from \`tabPatch Log\` where skipped = 1')
print('patch log rows:', frappe.db.count('Patch Log'))
print('SKIPPED patches:', skipped)
if skipped:
    raise SystemExit('FAILED: a migration patch was skipped: %s' % skipped)
print('no migration patch was skipped')
PY
"

echo "==> Configuring the scheduler tick and the Redis endpoints..."
# Frappe's default Redis URL points at 127.0.0.1:11311, which is not where the
# compose service runs. Without this the scheduler and the workers cannot enqueue
# or dequeue anything.
#
# `-p` (parse) matters: `bench set-config -g` writes the value as a JSON string.
# `scheduler_interval` is then used as `scheduler_interval // 60` in
# frappe/core/doctype/scheduled_job_type/scheduled_job_type.py, and `"60" // 60`
# raises TypeError inside the scheduler tick. The scheduler swallows that
# exception into its own debug log, so the symptom is "the cron never fires and
# nothing is logged" - not an obvious failure. `scheduler_tick_interval` is read
# through cint() and would tolerate a string, but both are written as integers
# here so the config has one shape.
docker compose exec -T bench bash -c "
  cd /home/frappe/frappe-bench && \
  bench set-config -g redis_cache redis://redis:6379 && \
  bench set-config -g redis_queue redis://redis:6379 && \
  bench set-config -g redis_socketio redis://redis:6379 && \
  bench set-config -gp scheduler_tick_interval 60 && \
  bench set-config -gp scheduler_interval 60"

echo "==> Enabling the site scheduler..."
docker compose exec -T bench bash -c "
  cd /home/frappe/frappe-bench && \
  bench --site ${SITE} execute frappe.db.set_single_value \
    --args '[\"System Settings\", \"enable_scheduler\", 1]'"

echo "==> Restarting the app tier so it picks up the Redis and scheduler config..."
docker compose restart backend scheduler worker_default worker_short worker_long >/dev/null
sleep 8

echo "==> Issuing an API token for the probe System Manager user..."
docker compose exec -T bench bash -c "
  cd /home/frappe/frappe-bench/sites && \
  /home/frappe/frappe-bench/env/bin/python - <<'PY'
import frappe
frappe.init(site='${SITE}')
frappe.connect()
frappe.set_user('Administrator')
email = 'probe-system@example.test'
if not frappe.db.exists('User', email):
    u = frappe.new_doc('User')
    u.email = email
    u.first_name = 'Probe'
    u.last_name = 'System'
    u.user_type = 'System User'
    u.send_welcome_email = 0
    u.flags.ignore_permissions = True
    u.insert(ignore_permissions=True)
    u.add_roles('System Manager')
    frappe.db.commit()
from frappe.core.doctype.user.user import generate_keys
keys = generate_keys(email)
# generate_keys() saves the User but does NOT commit. Without the commit the
# api_key/api_secret columns are rolled back when this process exits and every
# subsequent HTTP call answers 401.
frappe.db.commit()
open('/tmp/probe_api_token', 'w').write(keys['api_key'])
open('/tmp/probe_api_secret', 'w').write(keys['api_secret'])
print('probe user roles:', frappe.get_all('Has Role', filters={'parent': email}, pluck='role'))
print('token written to /tmp/probe_api_token')
PY
"

echo "==> Installing masters and creating the three pools..."
./scripts/px.sh <<'PY'
from reserve_probe.fixtures import provision
print(provision.run())
print(provision.make_pools([
    {"code": "A", "supplier": "Probe Supplier A", "baseline_kg": 10},
    {"code": "B", "supplier": "Probe Supplier B", "baseline_kg": 10},
    {"code": "C", "supplier": "Probe Supplier C", "baseline_kg": 10},
]))
PY

echo
echo "Bootstrap complete. Site: ${SITE}"
