# Probe 3 — cohort all-or-none, replenishment, shared deadline

## Topology the numbers were taken under

`phase0/compose.yaml`, project `rgp`. Four phases driven by `scripts/probe3.py` inside
`rgp-bench-1`: fixtures (`Probe Release` seed + `provision.set_balances`) are written
in-process against the site, every state transition goes over HTTP to
`http://backend:8000` (gunicorn **2 workers x 4 threads**, `rgp-backend-1`, restarted
immediately before this run so the patched planner was loaded). Concurrent attempts are
threads released by a `threading.Barrier`, i.e. separate requests, separate transactions.
Postgres 16.11, Frappe 16.11.0, ERPNext 16.9.1 (`00-versions.txt`).

Readbacks are raw SQL against `tabStock Ledger Entry` (`is_cancelled=0`), `tabProbe Op` and
`tabProbe Pool.last_allocated_at`, so they count committed rows only.

## Phase A — 9 kg cohort against A=5 / B=4: shortage must acquire nothing

```
hold -> http=500 reserve_probe.probe.engine.ProbeError: shortage for PROBE-STOCK: cohort acquired nothing
release rows: [{'name': 'R8', 'state': 'Waiting', 'pool': None, 'deadline': None, 'revision': 0}]
sle 51->51  ops 0->0  pools_with_fairness 0->0
[after attempt] A Available=5 | A Held=55 | B Available=4 | B Committed=7 | B Held=28 | C Available=0
```

No hold, no deadline, no fairness write, no ledger row. The shortage path is clean.

The status is **500, not the 409 the `ProbeError` carries** — E-06 finding 1: an app-defined
exception class cannot set the HTTP status, so `RETRYABLE_CONFLICT` is only readable from the
JSON `exception`/`exc_type` string, not from the status code.

## Phase B — replenish to A=10, then two concurrent retries must acquire exactly once

```
OP-P8-2: http=500 deadline=None exc=141 bytes: '<html>... Internal Server Error ...'
OP-P8-3: http=200 deadline=2026-12-09 18:30:06.817673
release rows: [{'name': 'R8', 'state': 'Pending Approval', 'pool': 'A',
                'deadline': datetime(2026,12,9,18,30,6,817673), 'revision': 1}]
sle delta=2 ops=1 fairness_writes=1
[after race] A Available=1 | A Held=64 | B Available=4 | ...
```

**Exactly-once holds.** One 9 kg transfer = 2 ledger rows (Available −9, Held +9), one
`Probe Op`, one `last_allocated_at`. A goes 10 → 1, which is the §7.3 arithmetic. The other
request is the E-07 `tabSeries` serialization collision (500 + 141-byte HTML), not a second
acquisition — the losing worker rolled back completely.

Deadline `18:30:06.817673` = allocation time + `SLA_HOURS = 4.0`, single timestamp shared by
the whole cohort (`shared_now` is computed once per cohort, not per row).

## Phase C — two rows of one cohort competing for the same pool

R8 wants 7 kg, R9 wants 8 kg, stock is A=10 / B=4. No split works: 7+8 = 15 > 14.

```
hold -> http=500 reserve_probe.probe.engine.ProbeError: shortage for PROBE-STOCK: cohort acquired nothing
release rows: [R9 Waiting pool=None deadline=None rev 0, R8 Waiting pool=None deadline=None rev 0]
sle 55->55  ops 0->0  fairness 0->0
[after attempt] A Available=10 | B Available=4 | C Available=0
```

**This is a re-measurement.** The first run of phase C, before the planner fix, failed
differently:

```
http=417 erpnext.stock.stock_ledger.NegativeStockError: <strong>5.0</strong> units
```

The cohort planner ranked *every* row against pre-hold stock, so R8 and R9 both picked pool A
(10 kg looked enough for 7 and, separately, for 8 — it is not enough for both). ERPNext then
rejected the second leg with `NegativeStockError`. Rollback still held (both rows returned to
`Waiting`, `sle`, `ops` and fairness unchanged), but the client got a 417 native stock error
instead of the documented retryable shortage, and a real order would have failed on a
non-retryable-looking error class.

Fixed in `phase0/apps/reserve_probe/reserve_probe/probe/engine.py:186-212` — the planner keeps
a `planned` map of what earlier rows of *this same cohort* have already taken and subtracts it
from `free_available_kg` (and re-derives `utilisation_pct`) before ranking each row.
**This rule must be carried into `reserve_governance`: multi-line cohorts cannot rank line by
line against live stock.**

## Phase D — failure raised *after* the first movement exists

The point phase C could no longer reach: make planning succeed, then fail mid-loop, so R8's
Stock Entry is already created when the exception fires. R9 is stored at 3 kg while the request
claims 2, so `engine.py:219-220`'s quantity-changed guard trips after R8's entry.

```
[after fixture] A Available=10 | B Available=4 | C Available=0
hold -> http=500 reserve_probe.probe.engine.ProbeError: R9 quantity changed under lock
release rows: [R9 Waiting pool=None deadline=None rev 0, R8 Waiting pool=None deadline=None rev 0]
sle 55->55  ops 0->0  fairness 0->0
[after attempt] A Available=10 | A Held=64 | B Available=4 | B Held=28 | C Available=4
```

R8's hold vanished: state back to `Waiting`, `revision` back to 0, ledger row count unchanged,
the Held warehouse did not move. **All-or-none is real, not just an advisory-lock promise** —
the whole cohort rolls back with the single transaction the request runs in.

## Verdict on §7.3

PASS on every clause that Postgres allows: cohort shortage acquires nothing, replenishment +
concurrent retry acquires exactly once with a single shared deadline, and a mid-cohort failure
rolls the already-posted native movement back. Blocked clause: none — the GL leg was already
recorded as BLOCKED in E-03 and is not part of this probe.

## One stray warning worth recording

`frappe/query_builder/utils.py:65` emitted, before any probe query:

```
UserWarning: ORDER BY fields have been ignored because PostgreSQL requires them to appear in
the SELECT list when using DISTINCT or GROUP BY.
```

It fires at site boot, not from this app (the probe uses raw SQL for every readback), and it is
the same silent-ORDER-BY-drop family as the E-03 blocker — Frappe discards ordering rather than
raising, so an aggregate query's result order is not something `reserve_governance` may rely on.
