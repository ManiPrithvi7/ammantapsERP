# Phase 0 — reserve governance feasibility probes

Isolated, disposable harness for §7 of
`saas/docs/FRAPPE-RESERVE-GOVERNANCE-HANDOFF.md`. Nothing here is a deliverable: the app is
`reserve_probe`, not `reserve_governance`, and every module carries a throwaway notice.

Built against the handoff's own requirement that versions and digests be recorded rather than
assumed (`results/00-versions.txt`):

| component | measured |
| --- | --- |
| base image | `frappe/erpnext@sha256:c4c18c8126da…317eefed` |
| harness image | `rgp-bench:local` `sha256:65dfa51f316d…400dc614` |
| Frappe | 16.11.0 |
| ERPNext | 16.9.1 |
| database | `postgres:16-alpine` `sha256:a5074487380d…3a5f344b4`, **PostgreSQL 16.11** |
| queue/cache | `redis:7-alpine` `sha256:8b81dd37ff02…d59df065` |
| site | `probe.localhost`, `db_type=postgres`, one company `Probe Co`, one SKU `PROBE-STOCK` (FIFO, Kg) |

## Verdict

**§7's stop rule fires. Do not open Phase 1 as specified.**

| Probe | Result | Evidence |
| --- | --- | --- |
| 1 — two-leg commit + injected failure, independent readback | **PASS for documents, both Stock Ledger legs, the operation marker and the original hold. BLOCKED for "applicable GL"** | `e-05`, `e-03` |
| 2 — 7 kg + 7 kg through the multiprocess tier | **Invariant holds, availability does not** — the loser aborts with SQLSTATE 40001 and returns a 141-byte HTML 500; the §7.2 shape appears only after a retry with the same key | `e-07` |
| 3 — A5/B4 shortage, replenishment, concurrent retry, all-or-none | **PASS** (after a real design flaw in the cohort planner was found and fixed) | `e-08` |
| 4 — real scheduler/worker expiry, lag, restart, approval race | **PASS** — due→released 27-57 s idle, 64 s with a 10-job backlog (30.7 s of it queue wait); recovery exact-once; one outcome in both race directions | `e-09` |
| environment prerequisites | `Vendor` DocType absent from this image; a bare `bench new-site --install-app erpnext` ships zero Item Group / UOM / Warehouse Type / Stock Entry Type / Fiscal Year rows | `e-02`, `e-04` |
| error contract (§6 machine codes) | An app-defined exception **cannot** set an HTTP status; every `ProbeError` is a 500 | `e-06` |

### The blocker

**No General Ledger row can ever be written on Frappe 16.11.0 + PostgreSQL 16** —
`e-03-postgres-gl-blocker.md`. `frappe/database/postgres/database.py` forces
`ORDER BY "tabX"."creation"` onto any aggregate field list, and `erpnext/accounts/general_ledger.py`
builds the period-closing check as `SELECT MAX(…)` with that order by, which Postgres rejects with
`GroupingError`; the query layer's own guard only fires for `distinct or group_by`. Proven with zero
`Period Closing Voucher` rows present and by calling `validate_against_pcv()` directly. Fixing it
needs a core change or a monkeypatch, both of which §1 and §7 forbid — and the parent repo's
`Dockerfile` runs the same image against Neon Postgres, so the live ERP shares the exposure. Every
accounting-side requirement downstream (the expense-vs-capitalization evidence, receipt/valuation
reconciliation, `UAT` cases that assert GL) is therefore untestable on this platform until that is
resolved. The harness only kept probes 2-4 running by setting `enable_perpetual_inventory = 0` on
the probe company, which is exactly the "no GL rows" case the handoff warns must not be reported
as a GL rollback pass.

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
apps/reserve_probe/     3 DocTypes (Probe Release, Probe Pool, Probe Op), api.py, engine.py, fixtures/
scripts/px.sh           in-process bootstrap runner (site bound, no HTTP)
scripts/race.py         barrier-released concurrent holds over HTTP
scripts/probe3.py       cohort phases A-D
scripts/probe4.py       expiry phases prep/idle/load/backlog/verify/race/late
results/                00-versions.txt + e-01…e-09, each stating the config its numbers need
```

## Reproducing

```bash
cd phase0
docker compose up -d                      # pg, redis, bench, backend, scheduler, worker_*

# masters, company, warehouses, item - a bare install ships none of them (e-04), run() is idempotent
./scripts/px.sh <<'PROV'
from reserve_probe.fixtures import provision
print(provision.run())
PROV

# three pools, one per supplier; each probe phase re-balances stock itself
./scripts/px.sh <<'PROV'
from reserve_probe.fixtures import provision
print(provision.make_pools([
    {"code": "A", "supplier": "Probe Supplier A", "baseline_kg": 10},
    {"code": "B", "supplier": "Probe Supplier B", "baseline_kg": 10},
    {"code": "C", "supplier": "Probe Supplier C", "baseline_kg": 10},
]))
print(provision.set_balances({"A": 10, "B": 7, "C": 0}))
PROV
```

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

- `common_site_config.json`: `scheduler_tick_interval: 60` **and** `scheduler_interval: 60`
  (E-01: one key alone leaves an `All` job on a 4-minute cron).
- `Scheduled Job Type.create_log = 1` on the reserve cron row, which Frappe leaves at 0 for Cron
  frequency (E-09).
- `Company.enable_perpetual_inventory = 0` on `Probe Co` only, to work around the E-03 blocker.
- `reserve_probe.probe.engine.SLA_HOURS = 4.0` is the configured production SLA; probes 3 and 4
  verify the 4-hour deadline arithmetic, and expiry is triggered by a pre-dated `deadline` value —
  never by calling `expire_due()` directly.

Tear down (destroys the probe volumes, nothing else):

```bash
docker compose down -v
```

## Still open, outside this harness

- Which repository hosts the real `reserve_governance` app.
- The accountant's expense-vs-capitalization choice, which §7 makes a precondition of Phase 1 — and
  which cannot be evidenced at all until the E-03 GL blocker is resolved.
- Re-running probes 1-4 against the production controllers/hooks once a target exists.
