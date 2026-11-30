# sample-erp

ERPNext running entirely on managed data services — **Neon Postgres** and **Upstash
Redis** over TLS TCP — with **no MariaDB and no local Redis container**, reachable
through its REST API.

This is a standalone, self-contained deployment. It does not read from, mount, or
share volumes with the `erp` repo's stack.

## What is actually proven, and what is not

| Claim | Evidence | Status |
|---|---|---|
| Stable `frappe/erpnext:v16.9.1` supports Postgres | image carries Frappe 16.11.0 with `frappe/database/postgres/{database,schema,setup_db}.py`, `framework_postgres.sql`, psycopg2 2.9.11; `setup_database()` routes `postgres` | **proven** |
| A full ERPNext install completes on Postgres | `bench new-site --db-type postgres --install-app erpnext` → 100% of DocTypes for `frappe` and `erpnext`. **Against a local Postgres**, not across a WAN | **proven (local)** |
| That install matches the MariaDB one | 794 DocTypes, 727 patches — identical to the MariaDB site built by the same image | **proven** |
| Redis works on Upstash | Frappe `RedisWrapper` → `SSLConnection` → Upstash, reads and writes | **proven** |
| ERPNext serves the REST API from a Neon-hosted schema | `scripts/test-api.sh`: 9/9 — login, `COUNT` over `tabDocType` = 794, insert, read back, filtered list, delete, 404 after delete | **proven — see [PROOF.md](file:///home/maniprithvi/Desktop/sample-erp/PROOF.md)** |
| One delete finishes from a distant client | it does, in ~9.5 min, only once the gunicorn timeout is raised past the default | **slow, not broken** |
| `bench new-site` finishes against Neon from a distant client | ~22 tables/hour across a 163 ms WAN leg | **not viable remotely — co-locate** |

The one hard limitation is **latency, not capability**. Do not run provisioning across
a WAN link to the database. Compute cannot sit in Neon's region (London — neither
Render nor Upstash has one); Frankfurt is the closest point where all three fit.

## Why this is provisioning, not migration

There was no legacy data to convert. The predecessor MariaDB site held 727 tables and
zero business rows — `tabCustomer`, `tabItem`, `tabCompany`, `tabSales Order`,
`tabWarehouse` all empty, `tabUser` holding only the 4 install defaults. That is the
fingerprint of a fresh install. So the Postgres schema is created by
`bench new-site --db-type postgres` directly; no dump conversion, no pgloader, no
MariaDB→Postgres transform anywhere in this project.

## Architecture

```
browser / saas  --HTTP (Host: <site>)-->  gunicorn (this container, stateless)
                                              |
                          Postgres (Neon, direct endpoint, TLS)
                          Redis    (Upstash, rediss://)
                          files    (optional S3-compatible bucket)
```

The container holds no state. `entrypoint.sh` writes `sites/apps.txt`,
`sites/common_site_config.json` and `sites/<site>/site_config.json` from environment
variables on every boot. That is what makes this deployable on a PaaS with no
persistent disk, and it means a redeploy needs no recovery procedure.

## Run it locally

```bash
cp .env.example .env      # fill in Neon + Upstash + ERPNEXT_ENCRYPTION_KEY
docker compose up -d      # boots against the managed services
./scripts/test-api.sh
```

Provision an empty database once, from a machine near Neon:

```bash
docker compose run --rm create-site     # bench new-site into DB_NAME
docker compose run --rm migrate         # later, after an image bump
```

`ERPNEXT_ENCRYPTION_KEY` must be generated once and kept. Rotating it makes stored
API keys and password hashes undecryptable.

## Four constraints that will bite you

**1. Use the direct Neon endpoint, never the pooled one.** The `-pooler` host
(port 6432) is PgBouncer in transaction mode. Frappe issues `SET` statements after
connecting, holds session-scoped `pg_advisory_lock`, and uses prepared statements —
transaction pooling supports none of them. Port 5432, no `-pooler` in the hostname.

**2. Postgres TLS travels only through libpq environment variables.** Frappe passes
no TLS kwargs for a Postgres backend, and `db_ssl_*` site config is read by the
MariaDB backend only. Hence `PGSSLMODE`, `PGKEEPALIVE*`, `PGTCP_USER_TIMEOUT` in the
compose file. Leave those commented out rather than setting them to empty values —
libpq rejects an empty `PGSSLMODE` and tries to open a file named `""` for
`PGSSLROOTCERT`.

**3. The site name is the Host header.** Frappe resolves sites by `Host`, so with
`ERPNEXT_SITE_NAME=frontend` a request carrying `Host: localhost:8080` returns 404
"localhost does not exist" — which looks like a routing bug and is not. Clients must
send `Host: frontend`, and `test-api.sh` does. On Render this is handled for you:
`entrypoint.sh` names the site after `RENDER_EXTERNAL_HOSTNAME` when
`ERPNEXT_SITE_NAME` is unset, so the deployed site answers on its real domain with no
`Host` override needed.

**4. A distant database makes DELETE hit the gunicorn timeout.** `frappe.delete_doc`
calls `get_dynamic_link_map()`, which is rebuilt per request from `tabDocField` and
then runs a `select distinct <field> from <tab...>` for every Dynamic Link field —
**109 of them across 89 DocTypes** in a full ERPNext schema — plus a meta load for
each. Each hop is a Postgres round trip plus a Redis one. At 163 ms + 49 ms that one
request measured ~9.5 minutes, and gunicorn's default 30 s kills the worker instead,
which the client sees as `curl: (52) Empty reply from server` rather than a slow API.
`GUNICORN_TIMEOUT` is therefore raised in the compose file and the entrypoint; the
real cure is co-location (below), not a bigger number.

## Deploy on Render

`render.yaml` is a Blueprint for it: `runtime: docker`, `region: frankfurt`.

- **Why frankfurt.** Neon's endpoint for this project is AWS `eu-west-2` (London).
  Render has no London region (its set is `oregon, frankfurt, singapore, ohio,
  virginia`) and neither does Upstash (its European options are `eu-west-1` Ireland
  and `eu-central-1` Frankfurt). Frankfurt is therefore the only AWS region where
  compute, Redis and Postgres can all be close to each other. London↔Frankfurt is
  roughly 10–15 ms; Oregon would put ~150 ms on every single query.
- **Why no disk.** The container is stateless, so the free plan is workable. Uploaded
  files are not — set the `OBJECT_STORAGE_*` variables, or accept that `/files`
  contents die on the next deploy.
- **Why no `healthCheckPath`.** Render would probe without a `Host` header, Frappe
  would answer 404, and a healthy instance would be cycled.
- **Why no site name or `host_name` in the Blueprint.** Both depend on the public
  hostname, which does not exist until the service is created — and it moves again if
  the name is taken or you attach a custom domain. Render injects
  `RENDER_EXTERNAL_HOSTNAME` and `RENDER_EXTERNAL_URL`, so `entrypoint.sh` derives the
  site directory and Frappe's `host_name` from them. Checked against the real image:
  with those two set it generates `sites/sample-erp.onrender.com/site_config.json`
  with `"host_name":"https://sample-erp.onrender.com"`; with `ERPNEXT_SITE_NAME=frontend`
  it still generates `sites/frontend`. Consequence: a deployed site answers on its own
  domain, so `curl https://<service>.onrender.com/api/method/ping` needs no `Host`
  override, unlike the local stack.
- **What you still have to edit.** `repo:` and `branch:` are placeholders — push this
  directory to a GitHub repo Render can clone (a private repo needs the GitHub app
  installed, not a personal token). Then fill the `sync: false` secrets in the
  dashboard: `DB_HOST` (Neon **direct** endpoint), `DB_NAME`, `DB_USER`,
  `DB_PASSWORD`, `REDIS_CACHE_URL`, `ERPNEXT_ADMIN_PASSWORD`,
  `ERPNEXT_ENCRYPTION_KEY`.
- **Free-plan caveat.** Render free services sleep after ~15 minutes idle, and Neon
  scales compute to zero. The first request after a wake pays both cold starts;
  `wsgi.py` retries the connection so that request succeeds instead of returning 500.
  Note also that this Blueprint has not been deployed — the REST proof in
  [PROOF.md](file:///home/maniprithvi/Desktop/sample-erp/PROOF.md) ran from a local
  container against the same Neon and Upstash endpoints. Render's own edge allows
  responses up to ~100 minutes, so a slow delete is bounded by gunicorn, not by
  Render.

For a client-facing deployment, co-locate all three in one region and keep Redis
there too: an ERPNext desk page issues dozens of serially-dependent queries, so
page latency is roughly `(queries per page) x RTT`, for both Postgres and Redis.

## Files

| Path | Role |
|---|---|
| `Dockerfile` | `frappe/erpnext:v16.9.1` + entrypoint + wsgi module |
| `entrypoint.sh` | generates `sites/` from env; `serve` / `create-site` / `migrate` |
| `wsgi.py` | `/assets` + `/files` serving, Redis socket timeouts, Neon wake retry |
| `docker-compose.yml` | local run; one backend, two opt-in one-shots |
| `render.yaml` | Render Blueprint, frankfurt, no datastore resources |
| `.env.example` | every variable, with the reason for each |
| `scripts/test-api.sh` | login, read, insert, read back, filter, delete |
| `PROOF.md` | the 9/9 run, its timings, and the delete fan-out explained |
