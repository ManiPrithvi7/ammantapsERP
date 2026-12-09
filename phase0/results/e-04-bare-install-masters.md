# E-04 — a bare `bench new-site --install-app erpnext` site cannot transact

Measured while provisioning `phase0`'s `probe.localhost` (Frappe 16.11.0 / ERPNext 16.9.1 /
PostgreSQL 16). 794 DocTypes and 722 tables sync, the site answers HTTP, and yet every
transactional doctype is unusable until masters are added by hand.

## Masters that do not exist after install

Created by `reserve_probe/fixtures/provision.py` — each of these was a hard failure first:

| Master | Failure if absent |
|---|---|
| `Item Group` "All Item Groups" | `LinkValidationError: Could not find Item Group: All Item Groups` on Item insert; `tabItem Group` had **0 rows** |
| `UOM` "Kg" | Item insert; `tabUOM` empty |
| `Warehouse Type` Transit/Reserved/Rejected/Service | `LinkValidationError: Could not find Warehouse Type: Transit` inside `Company.create_default_warehouses`, i.e. **the Company itself cannot be created** |
| `Stock Entry Type` Material Transfer/Receipt/Issue | `MandatoryError: [Stock Entry, MAT-STE-...]: stock_entry_type` |
| `Fiscal Year` | `FiscalYearError: Date 2026-12-09 is not in any active Fiscal Year for Probe Co`, raised from `stock_controller.py:1031` while building the SLE |

All five are seeded by `erpnext.setup.setup_wizard.operations.install_fixtures`, which a
headless `bench new-site --install-app erpnext` never runs. Consequence for the handoff:
§8's "migrate normal native fixtures" is not a nicety — without an explicit provisioning
step the target cannot submit a Stock Entry, and the reserve design has no fallback.

## Version drift inside the masters that do exist

1. **`Account.account_type` no longer contains "Stock In Hand".** The Select options in
   `account.json` are `... Stock, Stock Adjustment, Stock Received But Not Billed ...`;
   "Stock In Hand" is gone. The India template's stock leaf is *named* `Stock In Hand` and
   carries `account_type: "Stock"`, under `Stock Assets`. Any code that locates stock
   accounts by `account_type="Stock In Hand"` (the v14/v15 idiom, and what my first fixture
   revision did) silently resolves to `None` and then fails as
   `The root account ... must be a group`.
2. **`Stock Entry.purpose` is derived, not set.** `stock_entry.py:1330` overwrites it with
   `frappe.get_cached_value("Stock Entry Type", self.stock_entry_type, "purpose")`. The
   required field is the Link `stock_entry_type`; `purpose` is optional. v14/v15 code that
   only sets `purpose` produces an un-submittable document.
3. **Warehouse and Account names are `<label> - <abbr>`.** A `Link` to `Warehouse` needs the
   suffixed name; writing the `warehouse_name` typed at creation fails link validation.

## Idempotency note (positive)

`provision.run()` was re-executed three times after failures and reported only the
genuinely new rows on each pass, matching §8's "repeated setup must not duplicate masters".
The 9 custody warehouses (3 suppliers x Available/Held/Committed) carry **distinct** stock
accounts, which is what makes a Held -> Available transfer post a GL pair at all — a
transfer between two warehouses on one account posts nothing, and §7.1 forbids reading that
silence as proof of a rollback.
