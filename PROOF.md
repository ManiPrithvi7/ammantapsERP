# Proof: ERPNext on managed Neon Postgres + managed Upstash Redis

The requirement: ERPNext runs with **no MariaDB and no local Redis container**,
reaches both data services over TLS TCP, and answers through its REST API.

Run date: 2026-11-30. Result: **9 of 9 checks passed**, end to end in 13 m 17 s.

## Stack under test

| Component | What it actually was |
|---|---|
| App image | `frappe/erpnext:v16.9.1`, Frappe framework `16.11.0`, Python 3.14 |
| Web server | gunicorn `gthread`, 2 workers x 4 threads, served by this repo's `wsgi.py` |
| Database | **Neon** `ep-jolly-hall-zaav343y.c-2.eu-west-2.aws.neon.tech:5432`, database `erpnext_api`, `PGSSLMODE=require`, **direct** endpoint (not `-pooler`) |
| Redis | **Upstash** `grand-kitten-116396.upstash.io:6379`, `rediss://` |
| Local containers | none providing data. `docker-compose.yml` defines no database and no Redis and mounts no data volume |
| Compute location | a laptop in India — 163 ms to Neon (London), 49 ms to Upstash (Mumbai) |

## What the Neon schema is, exactly

Honest provenance, because it changes what this proof covers:

`erpnext_api` was created by `bench new-site --db-type postgres` against a **local**
Postgres 15 container and then `pg_dump` → `pg_restore` into Neon. That is a
Postgres-to-Postgres copy of Frappe's own schema — no MariaDB, no pgloader, no
engine conversion involved — but it is *not* the same as Frappe provisioning a
database across the WAN, which is a separate and much slower path (see below).

Verified on Neon after restore: **722 tables in `public`**, **794 DocTypes**,
**727 rows in `tabPatch Log`** — identical counts to the locally installed site.

One gap needed a manual fix: `pg_dump` cannot quote the reserved word `system_user`,
so the `tabAuthorization Rule` table failed to load and every DELETE aborted in
`get_dynamic_link_map` → `fetch_distinct_link_doctypes`. Creating that table by hand
took the restore from 721 tables to 722 and unblocked the delete path. This is a
`pg_dump`/reserved-word artifact, not an ERPNext or Postgres defect.

## The nine checks

`./scripts/test-api.sh http://localhost:8090 Administrator admin frontend`

Every request carries `Host: frontend` and `X-Frappe-Site-Name: frontend` — Frappe
resolves the site from `Host`, so without it every call 404s for a reason that has
nothing to do with the database.

| # | Check | Response |
|---|---|---|
| 1 | `GET /api/method/ping` | `{"message":"pong"}` |
| 2 | `POST /api/method/login` | `{"message":"Logged In","home_page":"desk","full_name":"Administrator"}` |
| 3 | `GET /api/resource/User?limit_page_length=3` | rows returned |
| 4 | `GET /api/method/frappe.client.get_count?doctype=DocType` | `{"message":794}` |
| 5 | `POST /api/resource/ToDo` | created `5aq2atv0cr` |
| 6 | `GET /api/resource/ToDo/5aq2atv0cr` | description read back, marker present |
| 7 | filtered list, `description like %marker%` | `{"data":[{"name":"5aq2atv0cr","description":"sample-erp-..."}]}` |
| 8 | `DELETE /api/resource/ToDo/5aq2atv0cr` | `202 {"data":"ok"}` |
| 9 | `GET` the deleted doc | `404` with `"exc_type":"DoesNotExistError"` |

Checks 4–9 are the ones that matter. 1–3 would pass against an empty cache with a dead
database; a COUNT over `tabDocType`, a real INSERT, a filtered SELECT that returns the
new row, and a DELETE that makes it 404 cannot.

## Timing — the cost of distance, measured

Gaps between gunicorn's completion stamps, so each includes client overhead:

| Request | Approx. duration |
|---|---|
| ping (cold, after boot) | ~1.5 min |
| login (cold) | ~1.5 min |
| list User | ~7 s |
| get_count DocType | ~3 s |
| insert ToDo | ~30 s |
| read back by name | ~2 s |
| filtered list | ~4 s |
| **delete ToDo** | **~9.5 min** |
| read deleted doc | ~67 s |

### Why DELETE is the outlier, in the code

`frappe.model.delete_doc.delete_doc` calls `get_dynamic_link_map()`
(`apps/frappe/frappe/model/dynamic_links.py` in the image), which is rebuilt **per
request** with no cross-request cache:

1. two queries over `tabDocField`/`tabCustom Field` for every `Dynamic Link` field —
   **109 of them across 89 DocTypes** in this schema;
2. for each one, `frappe.get_meta(df.parent)` — a full meta load, several queries per
   DocType, hitting `tabDocType`, `tabDocField`, `tabCustom Field`, `tabProperty
   Setter`, and friends;
3. for each one, `fetch_distinct_link_doctypes` → a `select distinct "<field>" from
   "tab<doctype>"`, plus a `has_table` check against `information_schema.tables` when
   the Redis cache is cold.

Multiply a few hundred of those by 163 ms of Postgres latency plus 49 ms of Redis
latency and one delete costs ten minutes. Nothing is broken; the wire is the bill.
The symptom is misleading, though — gunicorn's default 30 s timeout killed the worker
mid-query and the client saw `curl: (52) Empty reply from server`, which looks like a
crash and is a timeout. `GUNICORN_TIMEOUT` is raised in `docker-compose.yml` and
`entrypoint.sh` so the request is allowed to finish.

## What this proves, and what it does not

Proven, with the exact step named:
- Stable `frappe/erpnext:v16.9.1` serves authenticated REST reads, writes, filtered
  reads and deletes against **Neon Postgres** with **no MariaDB anywhere** in the path.
- Frappe's cache, session and site-config layers work on **Upstash Redis** over
  `rediss://`, including the `dynamic_link_map` cache lookups inside the delete path.
- The container is genuinely stateless: `entrypoint.sh` regenerated `sites/` from
  environment on every boot, including through the rebuild for `GUNICORN_TIMEOUT`.

Not proven, and do not claim it:
- **`bench new-site` / `bench migrate` run *against Neon from this client*.** The first
  attempt from the sibling `erp` repo died at ~11% with `SSL SYSCALL error: EOF
  detected`; provisioning needs compute near the database. The `create-site` and
  `migrate` one-shots here are wired and syntax-clean but unexercised against Neon.
- The desk UI in a browser, and any real concurrency or load.
- Co-location. Render cannot reach Neon's region (London) and Upstash has no London;
  Frankfurt (`eu-central-1`) is the nearest point where all three fit, which is the
  remaining task.

## Reproduce

```bash
cp .env.example .env      # Neon direct endpoint, Upstash rediss://, encryption key
docker compose up -d      # boots stateless against both managed services
./scripts/test-api.sh http://localhost:${ERPNEXT_PORT:-8080} Administrator <pass> frontend
```

Expect roughly 13 minutes from a client 160 ms away, almost all of it in the delete.
