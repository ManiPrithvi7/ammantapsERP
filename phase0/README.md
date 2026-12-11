# Phase 0 — reserve governance feasibility probes

Isolated, disposable harness for §7 of
`saas/docs/FRAPPE-RESERVE-GOVERNANCE-HANDOFF.md`. Nothing here is a deliverable: the app is
`reserve_probe`, not `reserve_governance`, and every module carries a throwaway notice.

> **Re-measured on the patched production image, 2026-12-10.** The harness was
> rebuilt from scratch on `rgp-bench:local`
> `sha256:1b79f7dcfb333670d5927acb2881e5356d81dcfe9d159266f0ad7a125cebc717`,
> which carries the same PostgreSQL portability patch as the production image
> (`flowos/erpnext:16.63.0-ic-pg1`
> `sha256:6fa7c259679398e8672afeda01ce9032d0b4103bc0df76316bc34cf7471e359b`),
> plus `india_compliance` 16.12.0 and a race-safe container entrypoint.
> **The E-03 GL blocker is resolved** — probes 1–4 all PASS on this image, and
> probe 1 now writes and rolls back **real GL rows** with perpetual inventory
> **on**. The harness site also installs with **zero skipped migration
> patches** (blocker F9 would otherwise be skipped silently by `bench migrate`).
>
> Verbatim transcripts of the re-run are in [`results/raw/`](results/raw/).

Built against the handoff's own requirement that versions and digests be recorded rather than
assumed (`results/raw/00-versions.txt`):

| component | measured |
| --- | --- |
| base image | `frappe/erpnext:v16.63.0@sha256:95a1e2d942905bfa87929cbec7559e50e76a99a8ad5b771e92f1dbd4c499c481` |
| harness image | `rgp-bench:local` `sha256:1b79f7dcfb333670d5927acb2881e5356d81dcfe9d159266f0ad7a125cebc717` |
| Frappe | 16.65.0 |
| ERPNext | 16.63.0 |
| india_compliance | 16.12.0 (`version-16`) |
| database | `postgres:16-alpine` `sha256:a5074487380d…3a5f344b4`, **PostgreSQL 16.11** |
| queue/cache | `redis:7-alpine` `sha256:8b81dd37ff02…d59df065` |
| site | `probe.localhost`, `db_type=postgres`, one company `Probe Co`, one SKU `PROBE-STOCK` (FIFO, Kg) |
| installed apps | `frappe`, `erpnext`, `reserve_probe`, `india_compliance` |
| migration patches skipped | **0** (994 `Patch Log` rows) |

## Verdict

**The PostgreSQL GL blocker is resolved. §7's stop rule no longer fires on
technical grounds.** Probes 1–4 all PASS on the patched image. What still
blocks Phase 1 is **§7's accountant-selection rule**, which no probe can
satisfy.

| Probe | Result | Evidence |
| --- | --- | --- |
| 1 — two-leg commit + injected failure, independent readback | **PASS** — GL rows are written and rolled back, both Stock Ledger legs, the operation marker and the original hold all revert | `e-05`, `results/raw/probe1.txt` |
| 2 — 7 kg + 7 kg through the multiprocess tier | **PASS** — exactly one winner per barrier-released pair; the loser gets SQLSTATE 40001 and the **same operation key retried returns HTTP 200** | `e-07`, `results/raw/probe2.txt` |
| 3 — A5/B4 shortage, replenishment, concurrent retry, all-or-none | **PASS** (after a real design flaw in the cohort planner was found and fixed) | `e-08`, `results/raw/probe3.txt` |
| 4 — real scheduler/worker expiry, lag, restart, approval race | **PASS** — due→released 13.01 s idle, 64.03 s with a 10-job backlog (4.23 s of it queue wait); recovery exact-once; one outcome in both race directions | `e-09`, `results/raw/probe4-*.txt` |
| environment prerequisites | `Vendor` DocType absent; a bare `bench new-site --install-app erpnext` ships zero Item Group / UOM / Warehouse Type / Stock Entry Type / Fiscal Year rows; `india_compliance` additionally requires a valid HSN/SAC code on every Item | `e-02`, `e-04` |
| error contract (§6 machine codes) | An app-defined exception **cannot** set an HTTP status; every `ProbeError` is a 500 | `e-06` |

### The blocker that was resolved

**No General Ledger row could be written on Frappe 16.11.0 + PostgreSQL 16** —
`e-03-postgres-gl-blocker.md` (the original 16.9.1 measurement).
`frappe/database/postgres/database.py` forces `ORDER BY "tabX"."creation"` onto
any aggregate field list, and `erpnext/accounts/general_ledger.py` builds the
period-closing check as `SELECT MAX(…)` with that order by, which Postgres
rejects with `GroupingError`; the query layer's own guard only fires for
`distinct or group_by`.

This was **not** fixable inside the harness (it needs a core change, which §1
and §7 forbid). It was resolved upstream in the parent repo instead, by a
SQL-portability-only build-time patch applied to the image — see
[`docs/ADR-0002-postgres-portability-patch.md`](../../saas/docs/ADR-0002-postgres-portability-patch.md)
in the parent repository. The patch layer now covers **six classes** of
PostgreSQL-invalid construct, 23 exact-match replacements across 13 files in
three apps, and this harness runs on the same patched image content as
production.

The consequence for this harness: `enable_perpetual_inventory` is **1** on
`Probe Co`, and probe 1 asserts real `tabGL Entry` rows exist, are balanced,
and are rolled back. The old "no GL rows" workaround is gone.

### Two design rules Phase 1 must inherit

1. **Concurrency:** `postgres/database.py` forces `ISOLATION_LEVEL_REPEATABLE_READ`
   (server default is `read committed`), so *every* §4 transition that submits a native document
   is a 40001 candidate on the shared `tabSeries` counter — five back-to-back barrier pairs produced
   five one-sided failures. Retry-with-same-operation-key is mandatory inside the app, and the
   response must say so, because a 500 + HTML carries no machine code.
2. **Cohort planning:** sibling lines of one cohort must be ranked against stock already committed
   to earlier lines of that same cohort (`e-08` phase C: without it, two lines double-book one pool
   and ERPNext answers `NegativeStockError` instead of a retryable shortage).

## Layout

```
compose.yaml            pg16 + redis7 + bench + backend(gunicorn 2x4) + scheduler + 3 workers
Dockerfile.bench        derives from the pinned frappe/erpnext digest, installs reserve_probe
entrypoint.sh           race-safe replacement for the upstream entrypoint (shared sites volume)
patches/                byte-identical copy of the parent's PostgreSQL portability patch
apps/reserve_probe/     3 DocTypes (Probe Release, Probe Pool, Probe Op), api.py, engine.py, fixtures/
scripts/px.sh           in-process bootstrap runner (site bound, no HTTP)
scripts/bootstrap.sh    site + apps + scheduler + API token bootstrap, asserts zero skipped patches
scripts/reset-fixture.sh  resets the probe fixture to a known state (A=10, B=7, C=0)
scripts/probe1.py       two-leg atomicity + GL rollback, with an independent psql readback
scripts/probe2.py       multiprocess race probe (2 vendors, sole vendor, 5 barrier-released pairs)
scripts/probe3.py       cohort phases A-D
scripts/probe4.py       expiry phases prep/idle/load/backlog/verify/race/late
scripts/race.py         barrier-released concurrent holds over HTTP
scripts/scan_group_by.py  AST scanner that found blocker class F
scripts/run-all.sh      runs the whole suite and captures every transcript under results/raw/
results/                00-versions.txt + e-01…e-09, each stating the config its numbers need
results/raw/            verbatim transcripts of the 2026-12-10 re-run
```

## Reproducing

```bash
cd phase0
docker compose down -v && docker compose up -d      # pg, redis, bench, backend, scheduler, worker_*
./scripts/bootstrap.sh                                # site, apps, scheduler config, API token

# The whole suite, with every transcript captured verbatim:
./scripts/run-all.sh
```

`bootstrap.sh` creates the site, installs `reserve_probe` **and**
`india_compliance` (the client-owned GST app, as on the production site),
writes `scheduler_tick_interval` / `scheduler_interval` as **integers**
(`bench set-config -gp`, not `-g` — Frappe does `scheduler_interval // 60`, so
a JSON string raises `TypeError` inside the scheduler tick, which the
scheduler swallows at debug level: the symptom is "the cron never fires and
nothing is logged"), issues the probe API token, and **asserts that
`tabPatch Log.skipped` is empty**. That assertion matters: `bench migrate`
*skips* a failing patch instead of aborting, so blocker F9 would be silently
skipped rather than failed on.

`scripts/run-all.sh` writes `results/raw/*.txt` and `results/raw/*.err`. The
`.err` files hold ERPNext v16 deprecation warnings; the `.txt` files hold the
probe output.

`px.sh` bootstraps `frappe.init/connect/set_user` inside `rgp-bench-1`; `bench execute` cannot do
that for a freshly added app, because it eval()s the dotted path against already-imported modules.

The HTTP probes read an API token for the probe System Manager user from `/tmp/probe_api_token`
inside `rgp-bench-1` (never committed; `e-06` records that re-saving that User wipes its `__Auth`
row, which is how a working key turns into a 401):

```bash
B='cd /home/frappe/frappe-bench/sites && /home/frappe/frappe-bench/env/bin/python'
docker cp scripts/race.py   rgp-bench-1:/tmp/race.py   && docker exec rgp-bench-1 bash -c "$B /tmp/race.py"
docker cp scripts/probe3.py rgp-bench-1:/tmp/probe3.py && docker exec rgp-bench-1 bash -c "$B /tmp/probe3.py probe.localhost"
docker cp scripts/probe4.py rgp-bench-1:/tmp/probe4.py && for ph in prep idle load verify; do docker exec rgp-bench-1 bash -c "$B /tmp/probe4.py $ph"; done
```

Probe 4's outage phases need the host to stop and start containers between runs, so they are driven
one step at a time, e.g. phase C:

```bash
docker stop rgp-worker_default-1
docker exec rgp-bench-1 bash -c "$B /tmp/probe4.py backlog E3"     # arms E3 and leaves it overdue
docker start rgp-worker_default-1
docker exec rgp-bench-1 bash -c "$B /tmp/probe4.py backlog E3"     # reads back one expiry, one notice
```

Harness deviations that the measurements depend on — all local to `phase0`, none of them derived
from the parent stack:

- `common_site_config.json`: `scheduler_tick_interval: 60` **and** `scheduler_interval: 60`,
  both written as **integers** (E-01: one key alone leaves an `All` job on a 4-minute cron;
  a JSON string breaks the tick outright).
- `Scheduled Job Type.create_log = 1` on the reserve cron row, which Frappe leaves at 0 for Cron
  frequency (E-09).
- `india_compliance` is installed on the harness site, exactly as on the production site. It
  tightens the fixture: every Item needs a valid HSN/SAC code, so the probe item carries
  `gst_hsn_code = "210690"` and a matching `GST HSN Code` master.
- `reserve_probe.probe.engine.SLA_HOURS = 4.0` is the configured production SLA; probes 3 and 4
  verify the 4-hour deadline arithmetic, and expiry is triggered by a pre-dated `deadline` value —
  never by calling `expire_due()` directly.
- `Company.enable_perpetual_inventory = 1` (the ERPNext default) — **no longer worked around.**
  The E-03 GL blocker is fixed in the image, so probe 1 writes and rolls back real GL rows.

Tear down (destroys the probe volumes, nothing else):

```bash
docker compose down -v
```

## Still open, outside this harness

- **The accountant's expense-vs-capitalization selection, and the job-work e-Way Bill / ITC-04
  treatment.** §7 makes this a precondition of Phase 1, and it is now the *only* thing blocking
  Phase 1 — no probe can produce it. It is the same selection that decides whether the GL rows
  probe 1 now writes are expense postings or capitalised asset postings, so it changes what the
  accounting evidence in Phase 1 has to assert.
- **Normalising Postgres `40001` to a clean `RETRYABLE_CONFLICT` (HTTP 409).** Measured
  behaviour is unchanged from `e-06`: the raw `SerializationFailure` still surfaces as HTTP 500
  from the Frappe API layer, and an app-defined exception cannot set the status code. Probe 2
  demonstrates that the retry with the **same `operation_key`** succeeds (HTTP 200), which is the
  behaviour the contract needs — but the mapping itself is Phase 1 work in the BFF, not here.
- Which repository hosts the real `reserve_governance` app.
- Re-running probes 1-4 against the production controllers/hooks once a target exists.
