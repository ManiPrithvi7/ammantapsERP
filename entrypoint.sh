#!/usr/bin/env bash
# Stateless ERPNext boot for a fully managed stack.
#
# There is no database and no Redis in this project. Postgres is Neon, Redis is
# Upstash, both reached over TLS TCP URLs. That means nothing here needs a
# persistent disk, so the sites directory is *generated from the environment on
# every boot* instead of being mounted. A container can be destroyed and replaced
# with no recovery step, which is what makes it deployable on Render/Railway/Fly.
#
# Modes:
#   serve        (default) generate config, then run gunicorn on $PORT
#   create-site  generate config, then `bench new-site` into the managed database
#   migrate      bench migrate against the existing site
#   bash / <cmd> drop to a shell, or run any command with the config in place
set -euo pipefail

BENCH=/home/frappe/frappe-bench
SITES="$BENCH/sites"

: "${DB_HOST:?DB_HOST is required (Neon DIRECT endpoint - never the -pooler host)}"
: "${DB_NAME:?DB_NAME is required}"
: "${DB_USER:?DB_USER is required}"
: "${DB_PASSWORD:?DB_PASSWORD is required}"
: "${REDIS_CACHE_URL:?REDIS_CACHE_URL is required (rediss:// Upstash endpoint)}"
: "${ERPNEXT_ENCRYPTION_KEY:?ERPNEXT_ENCRYPTION_KEY is required - generate it once and keep it; \
rotating it makes stored API keys and password hashes undecryptable}"

DB_TYPE="${DB_TYPE:-postgres}"
DB_PORT="${DB_PORT:-5432}"
DB_SCHEMA="${DB_SCHEMA:-public}"
# Frappe resolves the site from the Host header, so the site name has to be the
# hostname clients actually send. Render injects RENDER_EXTERNAL_HOSTNAME, which is
# the only place that value is knowable before the service exists.
SITE="${ERPNEXT_SITE_NAME:-${RENDER_EXTERNAL_HOSTNAME:-frontend}}"
REDIS_QUEUE_URL="${REDIS_QUEUE_URL:-$REDIS_CACHE_URL}"
REDIS_SOCKETIO_URL="${REDIS_SOCKETIO_URL:-$REDIS_QUEUE_URL}"

case "$DB_TYPE" in
  postgres|mariadb) ;;
  *) echo "DB_TYPE must be postgres or mariadb (got: $DB_TYPE)" >&2; exit 1 ;;
esac

# Frappe opens a RotatingFileHandler at sites/<site>/logs/frappe.log on the first
# request, and the worker dies mid-request if the directory is missing.
mkdir -p "$SITES/$SITE/logs" "$BENCH/logs"
printf 'frappe\nerpnext\n' > "$SITES/apps.txt"

db_block() {
  jq -n \
    --arg t "$DB_TYPE" --arg h "$DB_HOST" --argjson p "$DB_PORT" \
    --arg n "$DB_NAME" --arg u "$DB_USER" --arg w "$DB_PASSWORD" --arg s "$DB_SCHEMA" \
    '{db_type:$t, db_host:$h, db_port:$p, db_name:$n, db_user:$u, db_password:$w}
     + (if $t == "postgres" then {db_schema:$s} else {} end)'
}

db_block > "$SITES/common_site_config.json"
jq --arg r1 "$REDIS_CACHE_URL" --arg r2 "$REDIS_QUEUE_URL" --arg r3 "$REDIS_SOCKETIO_URL" \
   --arg d "$SITE" \
   '.redis_cache=$r1 | .redis_queue=$r2 | .redis_socketio=$r3 | .default_site=$d
    | .socketio_port = 9000' \
   "$SITES/common_site_config.json" > "$SITES/common_site_config.json.tmp" \
  && mv "$SITES/common_site_config.json.tmp" "$SITES/common_site_config.json"

# Object storage is the only durable home for uploaded files on an ephemeral
# container; without it /files downloads die with the deploy.
object_block='{}'
if [ -n "${OBJECT_STORAGE_BUCKET:-}" ]; then
  object_block=$(jq -n \
    --arg b "$OBJECT_STORAGE_BUCKET" --arg k "${OBJECT_STORAGE_ACCESS_KEY:-}" \
    --arg s "${OBJECT_STORAGE_SECRET_KEY:-}" --arg e "${OBJECT_STORAGE_ENDPOINT:-}" \
    --arg r "${OBJECT_STORAGE_REGION:-}" \
    '{object_storage:"S3", region:$r, bucket_name:$b, access_key:$k, secret_key:$s}
     + (if $e != "" then {endpoint:$e} else {} end)')
fi

jq -n --argjson db "$(db_block)" \
   --arg key "$ERPNEXT_ENCRYPTION_KEY" \
   --arg host "${ERPNEXT_HOST_NAME:-${RENDER_EXTERNAL_URL:-http://127.0.0.1:${PORT:-8000}}}" \
   --argjson obj "$object_block" \
   '$db + {encryption_key:$key, host_name:$host} + $obj' \
   > "$SITES/$SITE/site_config.json"

echo "sites/ generated: site=$SITE db=$DB_TYPE $DB_HOST:$DB_PORT/$DB_NAME redis=$(echo "$REDIS_CACHE_URL" | sed -E 's#(rediss?://)[^@]*@#\1***@#')"

MODE="${1:-serve}"
[ "$#" -gt 0 ] && shift || true

case "$MODE" in
  serve)
    exec "$BENCH/env/bin/gunicorn" \
      --chdir="$SITES" \
      --bind="0.0.0.0:${PORT:-8000}" \
      --threads="${GUNICORN_THREADS:-4}" \
      --workers="${GUNICORN_WORKERS:-2}" \
      --worker-class=gthread \
      --worker-tmp-dir=/dev/shm \
      --timeout="${GUNICORN_TIMEOUT:-300}" \
      --graceful-timeout=30 \
      --keep-alive="${GUNICORN_KEEP_ALIVE:-5}" \
      --preload \
      --access-logfile=- \
      wsgi:application
    ;;

  create-site)
    cd "$BENCH"
    exec bench new-site "$SITE" \
      --no-setup-db \
      --db-type "$DB_TYPE" \
      --db-host "$DB_HOST" \
      --db-port "$DB_PORT" \
      --db-name "$DB_NAME" \
      --db-user "$DB_USER" \
      --db-password "$DB_PASSWORD" \
      --admin-password "${ERPNEXT_ADMIN_PASSWORD:-admin}" \
      --install-app erpnext \
      --set-default
    ;;

  migrate)
    cd "$BENCH"
    exec bench --site "$SITE" migrate
    ;;

  bash|sh)
    exec bash "$@"
    ;;

  *)
    exec "$MODE" "$@"
    ;;
esac
