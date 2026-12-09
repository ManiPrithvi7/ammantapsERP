# Probe 1 — two-leg transfer atomicity under an injected post-submit failure

Site `probe.localhost`, `frappe/erpnext:v16.9.1` (Frappe 16.11.0) on PostgreSQL 16,
`enable_perpetual_inventory = 0` on `Probe Co` (see E-03 for why it had to be turned off).
Release `R1` = 7 kg, pool A seeded to 10 kg Available, pool B to 7 kg.

## What was done

1. Fixture stock committed by submitted Stock Entries, verified from a **second connection**.
2. Original hold committed by a real `POST /api/method/reserve_probe.probe.api.hold` to the
   2-worker gunicorn tier → HTTP 200.
3. `POST ... .execute` with `action=reassign_and_approve`, `target_pool=B`,
   `inject_failure=true` → the controller throws *after* `Stock Entry.submit()` succeeded.
4. Independent `psql` readback.
5. Identical request with `inject_failure=false`.

## State immediately after the hold

```
state=PENDING APPROVAL pool=A revision=1 deadline=2026-12-09 18:18:41.683297
A Available 3 | A Held 7 | B Available 7 | C Available 10        stock entries=4  ops: OP-P1-1 Committed
```

`deadline` is exactly `allocation_time + 4h` (14:18:41 → 18:18:41), i.e. the §2 SLA.
Note both timestamps are **naive site-local** (IST, UTC+05:30) strings with no offset —
§6 requires "timezone-qualified deadlines", and the platform default does not supply one.

## Readback after the injected failure

| Check | Expected | Measured |
|---|---|---|
| two-leg Stock Entry present | no | `count(tabStock Entry) = 4` (unchanged) |
| `tabStock Ledger Entry` rows | no new | 5 rows, unchanged |
| warehouse kg vector | unchanged | `A Avail 3 / A Held 7 / B Avail 7 / C Avail 10` |
| operation marker written after submit | rolled back | `tabProbe Op` = `OP-P1-1` only, no `MARKER-R1-2` |
| release | unchanged | `Pending Approval / A / revision 1 / same deadline` |
| **original hold intact** | yes | 7 kg still sitting in `Probe Supplier A Held - PRB` |
| GL rows | — | **0 rows in the whole site** (see caveat) |

The exception surfaced as:

```
HTTP 500  {"exception": "RuntimeError: injected post-submit failure",
           "exc_type": "RuntimeError", "_exc_source": "reserve_probe (app)", "exc": "<full traceback>"}
```

## Repeat success

Same endpoint, `inject_failure=false` → HTTP 200, and readback shows the §4 requirement
literally satisfied — **one** Stock Entry carrying **both** legs:

```
MAT-STE-2026-00005 row 1: Probe Supplier A Held      -> Probe Supplier A Available   7 kg
MAT-STE-2026-00005 row 2: Probe Supplier B Available -> Probe Supplier B Committed   7 kg
release: state=Committed pool=B revision=2
```

## GL half: BLOCKED, not passed

With `enable_perpetual_inventory = 1` the submission cannot be made at all (E-03), so on this
target there is no configuration in which a GL row exists to be rolled back. §7.1 states that
a transfer which generates no GL must not be presented as proof of GL rollback, therefore
**probe 1 passes for documents, both stock legs, SLE, marker and original-hold integrity, and
is BLOCKED for "both legs, SLE, applicable GL"**. That is a stop condition, not a result.

## Idempotency receipt (§5)

Measured on a fresh cohort `P2` after fixing the probe's own ordering bug:

| Request | Result |
|---|---|
| first `hold` with `OP-R2-1` | 200, `MAT-STE-2026-00006`, revision 1 |
| byte-identical replay of the same key | **200, same receipt** (`MAT-STE-2026-00006`, revision 1), **no second movement** |
| same key, `qty_kg` changed 4 → 9 | 500 `ProbeError: operation_key reused with a different body` |

Postgres confirmed 6 stock entries total after the replay, i.e. the replay created nothing.

### Ordering bug found while measuring this

The first implementation validated `expected_revision` **before** looking up the operation
receipt, so a legitimate replay returned `STALE_REVISION` instead of the committed result —
the exact §5 requirement inverted. In this ERP the receipt lookup has to run first, and the
request hash must be computed **once at the API boundary** and threaded down: when the engine
hashed its own view of the body and the API hashed the envelope, a replay of an unchanged
request still reported `IDEMPOTENCY_CONFLICT`. Both are cheap mistakes that a real
implementation would ship silently.
