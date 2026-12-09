# e-02: The handoff's "Vendor" link does not exist on ERPNext 16.9.1

Measured on the harness site `probe.localhost` (ERPNext 16.9.1, Frappe 16.11.0),
2026-12-09, via read-only queries against `tabDocType` / `information_schema.tables`.

```sql
select name from "tabDocType"
where name in ('Vendor','Supplier','Item','Company','Warehouse','Warehouse Type',
               'Stock Reservation Entry','Material Request','Purchase Order',
               'Stock Entry','Purchase Invoice','Delivery Note','Sales Order');
```

Returned: `Company, Delivery Note, Item, Material Request, Purchase Invoice,
Purchase Order, Sales Order, Stock Entry, Stock Reservation Entry, Supplier,
Supplier Group, UOM, Warehouse, Warehouse Type`.

`Vendor` is **absent**, and `to_regclass`-style lookup confirms `tabVendor` does not
exist either (`ERROR: relation "tabVendor" does not exist`). The procurement party in
this release is `Supplier`, named via `supplier_name`.

## Why this blocks packaging as written

Handoff s3 defines `Reserve Pool` with "Unique company/**vendor**/SKU", and s2 ranks
"eligible, sufficient-stock **vendors**". A DocType Link field with `options: "Vendor"`
fails validation on this release - `frappe.new_doc("Vendor")` raises
`DoesNotExistError` - so every one of the five parent DocTypes that references the
procurement party would fail `bench migrate` on the installed version.

This is the class of defect Phase 0 exists to catch: the handoff says "a local v15 image
tag is not runtime-version evidence" and requires recording exact versions before
packaging. Vocabulary written against a different ERPNext major does not survive contact
with the pinned release.

## Resolution taken in the probe

`Probe Pool.vendor` became `Probe Pool.supplier` with `options: "Supplier"`, and fixture
creation uses `frappe.new_doc("Supplier")`. The domain word "vendor" is kept in prose and
in `Reserve Pool` semantics; only the link target changed.

## Open question for the real app

Before `reserve_governance` is packaged, the deployment owner must confirm the target
ERPNext major. If the production target really does expose `Vendor`, the harness is
testing the wrong release; if it exposes `Supplier`, the spec's field names need a
correction pass. Either way this is a documentation defect, not an implementation choice
to make silently.

## Second finding from the same query

`Stock Reservation Entry` **does** exist in this release. Handoff s4 requires holds to use
submitted native Material Transfers and explicitly forbids SREs, and s5 requires existing
competing SREs to block activation. So the guard against SRE-driven reservations is
implementable - the doctype it must defend against is present - which is worth stating
because a release without SREs would have made that clause untestable.
