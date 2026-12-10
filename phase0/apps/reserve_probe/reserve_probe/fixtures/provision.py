# Copyright (c) Phase 0 feasibility probe. Throwaway - not the reserve_governance deliverable.
"""Idempotent masters + custody topology for the Phase 0 probes.

Each pool gets three warehouses with *distinct* Stock In Hand accounts. That is not
cosmetic: a transfer between two warehouses sharing one stock account posts no GL rows
at all, and the handoff (s7.1) forbids presenting absent rows as proof of a rollback.
"""
import frappe
from frappe.utils import flt, now_datetime

COMPANY = "Probe Co"
ABBR = "PRB"
ITEM = "PROBE-STOCK"
# `india_compliance` validates the HSN/SAC code on every Item whose
# `is_sales_item` is set - and in ERPNext v16 BOTH `is_sales_item` and
# `is_purchase_item` default to 1. The probe item is a plain stock item, so it
# still needs a structurally valid HSN code and a matching GST HSN Code
# record once the GST app is installed. 210690 is a real 6-digit HSN ("other
# food preparations"); only the digit count is validated.
HSN_CODE = "210690"
# ERPNext 16.9.1 has no "Vendor" DocType at all - the procurement party is "Supplier".
SUPPLIERS = ("Probe Supplier A", "Probe Supplier B", "Probe Supplier C")
LAYERS = ("Available", "Held", "Committed")


def _exists(doctype, filters):
	return frappe.db.exists(doctype, filters)


def run():
	created = []
	# A bare `bench new-site --install-app erpnext` runs no setup wizard, and v16.9.1 creates
	# these masters only in erpnext.setup.setup_wizard.operations.install_fixtures: the site
	# ships with zero Item Group, UOM and Warehouse Type rows.
	if not _exists("Item Group", "All Item Groups"):
		group = frappe.new_doc("Item Group")
		group.item_group_name = "All Item Groups"
		group.is_group = 1
		group.insert(ignore_permissions=True)
		created.append("Item Group All Item Groups")

	if not _exists("UOM", "Kg"):
		uom = frappe.new_doc("UOM")
		uom.uom_name = "Kg"
		uom.insert(ignore_permissions=True)
		created.append("UOM Kg")

	# Stock Entry.stock_entry_type is a required Link to Stock Entry Type, which is
	# Prompt-named and seeded only by the setup wizard: with zero rows no Stock Entry at
	# all can be submitted, so every native movement in the design is unbuildable.
	for stock_entry_type in ("Material Transfer", "Material Receipt", "Material Issue"):
		if not _exists("Stock Entry Type", stock_entry_type):
			doc = frappe.new_doc("Stock Entry Type")
			doc.name = stock_entry_type
			doc.purpose = stock_entry_type
			doc.is_standard = 1
			doc.insert(ignore_permissions=True)
			created.append(f"Stock Entry Type {stock_entry_type}")

	# Every stock movement resolves a fiscal year (stock_controller.py:1031), and a bare
	# install has none. A Fiscal Year with no Fiscal Year Company children matches every
	# company (accounts/utils.py:154-164), so one global row is enough.
	fy_name = "2026-2027"
	if not _exists("Fiscal Year", fy_name):
		fy = frappe.new_doc("Fiscal Year")
		fy.year = fy_name
		fy.year_start_date = "2026-04-01"
		fy.year_end_date = "2027-03-31"
		fy.insert(ignore_permissions=True)
		created.append(f"Fiscal Year {fy_name}")

	# Company.create_default_warehouses links each warehouse to a Warehouse Type, and
	# a freshly installed site has none of them, so the insert dies on "Transit".
	for warehouse_type in ("Transit", "Reserved", "Rejected", "Service"):
		if not _exists("Warehouse Type", warehouse_type):
			doc = frappe.new_doc("Warehouse Type")
			# Warehouse Type is "Prompt" named, so warehouse_name alone never sets a name.
			doc.name = warehouse_type
			doc.warehouse_name = warehouse_type
			doc.insert(ignore_permissions=True)
			created.append(f"Warehouse Type {warehouse_type}")

	if not _exists("Company", COMPANY):
		company = frappe.new_doc("Company")
		company.company_name = COMPANY
		company.abbr = ABBR
		company.default_currency = "INR"
		company.country = "India"
		company.timezone = "Asia/Kolkata"
		company.insert(ignore_permissions=True)
		created.append(f"Company {COMPANY}")

	# "Stock In Hand" is a *root_type* only from v16 on; the Account.account_type Select
	# no longer contains it (verified against account.json on v16.9.1), and the India
	# template names the leaf account "Stock In Hand" with account_type "Stock". So the
	# parent is resolved by account_name, and the probe accounts copy account_type "Stock".
	sih = frappe.db.get_value(
		"Account", {"company": COMPANY, "account_name": "Stock In Hand"}, ["name", "is_group"], as_dict=True
	)
	parent_account = (
		sih.name if sih and sih.is_group else frappe.db.get_value("Account", sih and sih.name, "parent_account")
	)

	for supplier in SUPPLIERS:
		if not _exists("Supplier", supplier):
			doc = frappe.new_doc("Supplier")
			doc.supplier_name = supplier
			doc.insert(ignore_permissions=True)
			created.append(f"Supplier {supplier}")

		for layer in LAYERS:
			account_name = f"{supplier} {layer}"
			if not _exists("Account", {"account_name": account_name, "company": COMPANY}):
				account = frappe.new_doc("Account")
				account.account_name = account_name
				account.parent_account = parent_account
				account.company = COMPANY
				account.account_type = "Stock"
				account.insert(ignore_permissions=True)
				created.append(f"Account {account_name}")

			warehouse_name = f"{supplier} {layer}"
			if not _exists("Warehouse", {"warehouse_name": warehouse_name, "company": COMPANY}):
				warehouse = frappe.new_doc("Warehouse")
				warehouse.warehouse_name = warehouse_name
				warehouse.company = COMPANY
				warehouse.account = f"{account_name} - {ABBR}"
				warehouse.insert(ignore_permissions=True)
				created.append(f"Warehouse {warehouse_name}")

	if not _exists("Item", ITEM):
		item = frappe.new_doc("Item")
		item.item_code = ITEM
		item.item_name = "Probe Stock Item"
		item.stock_uom = "Kg"
		item.is_stock_item = 1
		item.is_purchase_item = 1
		item.item_group = frappe.db.get_value("Item Group", {"is_group": 1}, "name") or "All Item Groups"
		item.valuation_method = "FIFO"
		item.gst_hsn_code = HSN_CODE
		item.insert(ignore_permissions=True)
		created.append(f"Item {ITEM}")

	# The GST HSN Code master the Item points at. `set_taxes_from_hsn_code()`
	# in india_compliance resolves it, so the Item cannot be saved without it.
	if frappe.db.exists("DocType", "GST HSN Code") and not _exists("GST HSN Code", HSN_CODE):
		hsn = frappe.new_doc("GST HSN Code")
		hsn.hsn_code = HSN_CODE
		hsn.description = "Probe fixture HSN code"
		hsn.insert(ignore_permissions=True)
		created.append(f"GST HSN Code {HSN_CODE}")

	frappe.db.commit()
	return {"created": created, "company": COMPANY, "item": ITEM, "suppliers": list(SUPPLIERS)}


def _warehouse(supplier, layer):
	# Warehouse is a NestedSet whose name is "<warehouse_name> - <abbr>", so the Link
	# field has to carry the full name, not the label typed at creation.
	return frappe.db.get_value("Warehouse", {"warehouse_name": f"{supplier} {layer}", "company": COMPANY}, "name")


def make_pools(specs):
	"""specs: [{"code": "A", "supplier": "...", "baseline_kg": 10}] - one SKU in Phase 0."""
	out = []
	for spec in specs:
		name = spec["code"]
		doc = frappe.get_doc("Probe Pool", name) if _exists("Probe Pool", name) else frappe.new_doc("Probe Pool")
		doc.code = name
		doc.company = COMPANY
		doc.supplier = spec["supplier"]
		doc.item_code = spec.get("item_code", ITEM)
		doc.baseline_kg = flt(spec["baseline_kg"], 6)
		doc.available_warehouse = _warehouse(spec["supplier"], "Available")
		doc.held_warehouse = _warehouse(spec["supplier"], "Held")
		doc.committed_warehouse = _warehouse(spec["supplier"], "Committed")
		doc.save(ignore_permissions=True)
		out.append(doc.name)
	frappe.db.commit()
	return out


def _movement(pool_name, target_kg):
	"""Bring a pool's Available warehouse to exactly target_kg using native submitted entries."""
	pool = frappe.get_doc("Probe Pool", pool_name)
	current = flt(
		frappe.db.sql(
			"""
			select coalesce(sum(actual_qty), 0) from `tabStock Ledger Entry`
			where warehouse = %s and item_code = %s and is_cancelled = 0
			""",
			(pool.available_warehouse, pool.item_code),
		)[0][0],
		6,
	)
	delta = flt(target_kg - current, 6)
	if abs(delta) < 1e-6:
		return {"pool": pool_name, "moved": 0.0, "available": current}

	entry = frappe.new_doc("Stock Entry")
	entry.company = COMPANY
	entry.stock_entry_type = "Material Receipt" if delta > 0 else "Material Issue"
	entry.income_account = frappe.db.get_value("Company", COMPANY, "default_expense_account")
	entry.remark = f"probe fixture {pool_name} -> {target_kg} at {now_datetime()}"
	entry.append(
		"items",
		{
			"item_code": pool.item_code,
			"qty": abs(delta),
			"uom": frappe.db.get_value("Item", pool.item_code, "stock_uom"),
			"stock_uom": frappe.db.get_value("Item", pool.item_code, "stock_uom"),
			"conversion_factor": 1,
			"s_warehouse": pool.available_warehouse if delta < 0 else None,
			"t_warehouse": pool.available_warehouse if delta > 0 else None,
			"basic_rate": 100 if delta > 0 else None,
		},
	)
	entry.set_missing_values()
	entry.insert(ignore_permissions=True)
	entry.submit()
	after = flt(
		frappe.db.sql(
			"""
			select coalesce(sum(actual_qty), 0) from `tabStock Ledger Entry`
			where warehouse = %s and item_code = %s and is_cancelled = 0
			""",
			(pool.available_warehouse, pool.item_code),
		)[0][0],
		6,
	)
	return {"pool": pool_name, "moved": delta, "before": current, "after": after, "entry": entry.name}


def set_balances(targets):
	"""targets: {"A": 10, "B": 7}"""
	out = [_movement(code, flt(kg, 6)) for code, kg in targets.items()]
	# Without this the whole fixture rolls back when the process exits, while the
	# in-transaction readback in _movement() still reports the target balance.
	frappe.db.commit()
	return out


def load_job(seconds=4):
	"""Queue-backlog generator for probe 4 only - not part of the reserve model."""
	frappe.db.sql("select pg_sleep(%s)", (seconds,))


def reset():
	"""Clear probe state and every probe stock movement, leaving masters in place."""
	for doctype in ("Probe Op", "Probe Release", "Probe Pool"):
		for name in frappe.get_all(doctype, pluck="name"):
			frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
	names = frappe.get_all(
		"Stock Entry", filters={"company": COMPANY, "docstatus": ["!=", 2]}, pluck="name"
	)
	for name in names:
		entry = frappe.get_doc("Stock Entry", name)
		if entry.docstatus == 1:
			entry.cancel()
		frappe.delete_doc("Stock Entry", name, force=True, ignore_permissions=True)
	frappe.db.commit()
	return {"cleared_stock_entries": len(names)}
