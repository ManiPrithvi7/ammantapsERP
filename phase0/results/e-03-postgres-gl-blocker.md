# E-03 — BLOCKER: no GL entry can be written on Frappe 16.11.0 + PostgreSQL

**Measured**, not inferred, on the harness exactly as pinned in `00-versions.txt`:

| Component | Value |
|---|---|
| image | `frappe/erpnext:v16.9.1` (digest in `00-versions.txt`) |
| Frappe | 16.11.0 (`apps/frappe`, `frappe.__version__`) |
| ERPNext | 16.9.1 |
| database | PostgreSQL 16 (`postgres:16-alpine`) |
| company | `enable_perpetual_inventory = 1` (ERPNext default, read from `tabCompany`) |
| Period Closing Voucher rows | **0** |

## Symptom

Submitting *any* document that writes a GL row dies before the insert:

```
psycopg2.errors.GroupingError: column "tabPeriod Closing Voucher.creation"
must appear in the GROUP BY clause or be used in an aggregate function
LINE 1: ...docstatus"= '1' AND "company"='Probe Co' ORDER BY "creation"...
```

## Minimal reproduction

Not a fixture artefact and not stock-specific — the validator itself, with an empty
`tabPeriod Closing Voucher`, inside the site's own python:

```python
from erpnext.accounts.general_ledger import validate_against_pcv
validate_against_pcv(False, today(), "Probe Co")
# -> GroupingError ... ORDER BY "creation"
```

Run through `scripts/px.sh` (site `probe.localhost`).

## Mechanism

1. `erpnext/accounts/general_ledger.py:823-825` — `validate_against_pcv()` asks for an
   aggregate:
   ```python
   last_pcv_date = frappe.db.get_value(
       "Period Closing Voucher", {"docstatus": 1, "company": company}, [{"MAX": "period_end_date"}]
   )
   ```
2. `apps/frappe/frappe/database/database.py:660-662` — `get_values()` forces an ordering
   whenever the caller left the sentinel in place, without looking at the field list:
   ```python
   if order_by:
       order_by = "creation" if order_by == DefaultOrderBy else order_by
   ```
   so the emitted SQL is `SELECT Max(period_end_date) ... ORDER BY "creation"`.
3. `save_entries()` (`general_ledger.py:414-417`) calls the validator for every GL map
   whose `voucher_type` is not `Period Closing Voucher` — i.e. unconditionally for stock,
   invoice, payment and journal postings.

MySQL/MariaDB tolerates ordering by a column that is neither grouped nor aggregated;
PostgreSQL does not. Nothing in this path is reserve_governance code, and no DocType
setting removes it (`Period Closing Voucher.sort_field` is `creation`, but the string comes
from the hard-coded default in step 2, so clearing it would not help).

Frappe already knows about the class of problem and guards it *partially*:
`apps/frappe/frappe/database/query.py:314-320` drops the ordering with a `UserWarning`
("ORDER BY fields have been ignored because PostgreSQL requires them to appear in the
SELECT list...") but **only when `distinct` or `group_by` is set**. A bare aggregate in the
select list with no GROUP BY — exactly what `[{"MAX": field}]` produces — falls through the
guard and reaches the server. The same warning is visible on unrelated queries during this
harness run, which is how the gap was located.

## Proven workarounds at the call site, and why they are all disqualifying

| Variant on `probe.localhost` | Result |
|---|---|
| `[{"MAX": "period_end_date"}]` (what ERPNext does) | GroupingError |
| same, `order_by=None` | returns `None` — works |
| same, `distinct=True` (sets `order_by=None`, `database.py:643`) | works |
| plain `"period_end_date"` (no aggregate dict) | works |

Every fix is either a **core change** to `general_ledger.py`/`database.py` or a monkeypatch.
The handoff forbids both: §1 requires "unchanged ERPNext/Frappe core", and §7 says to
stop for an "unsafe target" or "required core changes".

## Consequences for Phase 0

- **Probe 1 cannot be run as specified.** §7.1 demands that a failed two-leg transfer be
  read back as *rolled-back Stock Ledger Entry and GL rows* on an independent connection.
  On this target no GL row can ever be created, so there is no positive case to roll back.
  Running the probe with `enable_perpetual_inventory = 0` would produce SLE rows only, and
  §7.1 explicitly forbids presenting absent GL rows as proof of a rollback. That variant is
  therefore **not** an acceptable substitute, only a way to unblock probes 2-4.
- Probes 2, 3 and 4 (concurrency, cohort atomicity, scheduler expiry) exercise locks,
  `tabStock Ledger Entry` and the queue path; they stay meaningful with perpetual inventory
  off, and their results would carry that caveat.
- Refill/GL accounting evidence for the accountant decision (§7 "written accountant
  selection") is unreachable on PostgreSQL + this image.

## Upstream status

The same class is already reported: [frappe/erpnext#55640](https://github.com/frappe/erpnext/issues/55640)
names the `validate_against_pcv` ordering failure in `general_ledger.py` (there on Frappe
16.19.0 / ERPNext 16.20.1, i.e. newer than this target) and [frappe/frappe#39787](https://github.com/frappe/frappe/issues/39787)
documents the identical implicit `ORDER BY creation` in aggregate Number Card queries.
The ERPNext issue's close was a CI workflow change rather than a code fix, so no confirmed
upstream repair exists for the accounting path.

## Same exposure outside this harness

`../Dockerfile` runs the identical `frappe/erpnext:v16.9.1` image against Neon PostgreSQL
(`entrypoint.sh` defaults `DB_TYPE=postgres`). Any accounting or stock submission on that
deployment hits this same query. This is a live-project finding independent of
reserve_governance and should be verified against the deployed site before any of that
stack is trusted for transactions.
