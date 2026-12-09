# Probe 2 — concurrent 7 kg + 7 kg through the multiprocess tier

## Topology the numbers were taken under

`phase0/compose.yaml`, project `rgp`: `backend` = gunicorn **2 workers x 4 threads**
(`--worker-class=gthread`) bound to `127.0.0.1:8091`, one `bench` provisioning container,
`postgres:16-alpine`, `redis:7-alpine`. Both clients run as separate OS-level HTTP requests
from `scripts/race.py` inside `rgp-bench-1`, released by a `threading.Barrier`, so they are
handled by different gunicorn PIDs with independent transactions. Versions as in
`00-versions.txt`; `reserve_probe.probe.api.runtime` reported
`{"frappe_version":"16.11.0","db_type":"postgres","db_version":"16.11"}` over HTTP 200.

## Fixture

One SKU `PROBE-STOCK`. Pool A (baseline 10) Available **10 kg**, pool B (baseline 10)
Available **7 kg**, pool C Available 0. All `last_allocated_at` cleared, so ranking is pure
§2 utilisation: A 0 % first, B 30 % second.

## Result

```
[attempt 1] OP5-1: http=200 cohort=P5 refs=['MAT-STE-2026-00022']
[attempt 1] OP6-1: http=500 RAW[141]='<html>... <title>Internal Server Error</title> ...</html>'
retry OP6-1: http=200 body[:120]={"message":{"status":"ok","cohort_key":"P6", ...
```

Readback after the retry:

```
R5  Pending Approval  pool A  revision 1
R6  Pending Approval  pool B  revision 1
A Available 3 kg | A Held +7 | B Available 0 | B Held +7 | C Available 0
```

So the **safety invariant held**: two distinct vendors, 14 kg held in total, the first pool
retains exactly 3 kg, nothing negative, nothing held twice.

The **availability invariant did not**: the second request did not fall back to pool B on its
own. It aborted, and only a client-side retry with the same operation key succeeded.

## Why: Frappe forces REPEATABLE READ on PostgreSQL

`apps/frappe/frappe/database/postgres/database.py:24,196`

```python
from psycopg2.extensions import ISOLATION_LEVEL_REPEATABLE_READ
...
conn.set_isolation_level(ISOLATION_LEVEL_REPEATABLE_READ)
```

while the server itself defaults to `read committed` (`show default_transaction_isolation`
→ `read committed`). Every Frappe transaction on Postgres therefore runs snapshot-isolated.

The loser's traceback is not in pool stock, and not a deadlock:

```
File "apps/reserve_probe/reserve_probe/probe/engine.py", line 116, in _stock_entry
    entry.insert(ignore_permissions=True)
  ... frappe/model/naming.py:412, in getseries
    current = (frappe.qb.from_(series).where(series.name == key).for_update().select("current")).run()
psycopg2.errors.SerializationFailure: could not serialize access due to concurrent update
```

`frappe.model.naming.getseries()` does `SELECT current FROM "tabSeries" WHERE name=… FOR UPDATE`
to mint `MAT-STE-2026-#####`. Two concurrent Stock Entry inserts contend on that **one shared
counter row**; under REPEATABLE READ a locking read of a row updated after the snapshot raises
SQLSTATE 40001 instead of waiting and re-reading.

Greps of the whole run: `SerializationFailure` present, **no** `DeadlockDetected`, no
`psycopg2.errors.DependsOnInvalidStatement` from the pool locks.

## What this means for §5's lock contract

1. **Advisory pool locks cannot prevent this.** `pg_advisory_xact_lock` is held on
   `Probe Pool` names; the collision is on `tabSeries`, which no part of the reserve design
   owns. Deterministic pool ordering reduces stock deadlocks and remains worth doing, but it
   does not make concurrent submissions safe.
2. **Every §4 transition that submits a native document is a 40001 candidate** — hold, approve,
   reassign, expire, receipt. `Stock Entry`, `Purchase Material Request`, `Purchase Order`,
   `ToDo`, `Notification Log`: all mint names through the same counter. On the MariaDB path
   Frappe does not force this isolation level (the override lives in the Postgres adapter), so
   the identical code has materially different concurrency behaviour per engine. §1's "local
   v15 image tag is not runtime-version evidence" understates it: **the database engine changes
   the correctness argument.**
3. **Retry is mandatory, and currently unattributable.** The client received a 500 with an HTML
   body (E-06 row 8), so a BFF cannot distinguish "rolled-back serialization conflict, safe to
   replay with the same key" from "server broke, do not retry" without inspecting server-side
   logs. §5's "retry confirmed rolled-back deadlocks with the same key" needs an explicit
   retry-on-40001 loop inside the app, plus a response that says so.
4. **The operation receipt did its job.** The retry used the same `operation_key` and produced
   one hold, not two, which is the §5 "resolve uncertain commits by lookup" path working.

## Rate

Five back-to-back barrier-released pairs on this fixture: **every pair produced exactly one
200 and one 500** (winner alternated). With 2 workers and a 4-second window this is not a rare
race; it is the normal outcome of two simultaneous submissions.
