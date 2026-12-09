# Copyright (c) Phase 0 feasibility probe. Throwaway - not the reserve_governance deliverable.
#
# Carries only the mechanics the four Phase 0 probes exercise: deterministic pool locking,
# stock-derived availability, cohort all-or-none acquisition, the two-leg reassignment
# transfer, and scheduler-driven expiry. No settings UI, outbox, latch or receipt model.
import hashlib
from datetime import timedelta

import frappe
from frappe.utils import cint, flt, get_datetime, now_datetime

SLA_HOURS = 4.0


class ProbeError(Exception):
	def __init__(self, code, message, http=400):
		super().__init__(message)
		self.code = code
		self.message = message
		self.http = http


def _lock_key(*parts):
	return int(hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:15], 16)


def lock_pool(pool_name):
	"""Advisory transaction-scoped lock taken before any native posting lock."""
	frappe.db.sql("SELECT pg_advisory_xact_lock(%s)", (_lock_key("probe-pool", pool_name),))


def stock_kg(warehouse, item_code):
	"""Availability is derived from submitted native movements, never a balance column."""
	return flt(
		frappe.db.sql(
			"""
			select coalesce(sum(actual_qty), 0)
			from `tabStock Ledger Entry`
			where warehouse = %s and item_code = %s and is_cancelled = 0
			""",
			(warehouse, item_code),
		)[0][0],
		6,
	)


def _pool_view(pool_name):
	pool = frappe.get_doc("Probe Pool", pool_name)
	free = stock_kg(pool.available_warehouse, pool.item_code)
	utilisation = (1 - (free / pool.baseline_kg)) * 100 if pool.baseline_kg else None
	return {
		"name": pool.name,
		"supplier": pool.supplier,
		"item_code": pool.item_code,
		"baseline_kg": flt(pool.baseline_kg, 6),
		"free_available_kg": free,
		"utilisation_pct": flt(utilisation, 6) if utilisation is not None else None,
		"last_allocated_at": pool.last_allocated_at,
		"available_warehouse": pool.available_warehouse,
		"held_warehouse": pool.held_warehouse,
		"committed_warehouse": pool.committed_warehouse,
	}


def candidates(company, item_code):
	"""Pools locked in a deterministic order, then re-read after locking."""
	names = sorted(
		frappe.get_all(
			"Probe Pool",
			filters={"company": company, "item_code": item_code, "disabled": 0},
			pluck="name",
		)
	)
	for name in names:
		lock_pool(name)
	return [_pool_view(name) for name in names]


def rank(pools, needed_kg):
	"""Lowest utilisation first, then oldest successful allocation, then stable pool id.

	Surplus above baseline stays negative rather than clamping to zero, and a pool that
	cannot cover the whole quantity is excluded rather than split across vendors.
	"""
	eligible = [p for p in pools if flt(p["free_available_kg"], 6) >= flt(needed_kg, 6)]
	epoch = get_datetime("1970-01-01")
	eligible.sort(key=lambda p: (flt(p["utilisation_pct"], 6), p["last_allocated_at"] or epoch, p["name"]))
	return eligible


def _stock_entry(company, item_code, rows, remark):
	entry = frappe.new_doc("Stock Entry")
	entry.company = company
	# v16 requires the Link field stock_entry_type and derives `purpose` from it
	# (stock_entry.py:1330); setting purpose alone leaves the doc un-submittable.
	entry.stock_entry_type = "Material Transfer"
	entry.income_account = frappe.db.get_value("Company", company, "default_expense_account")
	entry.remarks = remark
	uom = frappe.db.get_value("Item", item_code, "stock_uom")
	for source, target, qty in rows:
		entry.append(
			"items",
			{
				"item_code": item_code,
				"qty": qty,
				"uom": uom,
				"stock_uom": uom,
				# set_missing_values() does not backfill this when the row already carries a
				# uom, and Stock Entry submit throws "UOM Conversion Factor is mandatory".
				"conversion_factor": 1,
				"s_warehouse": source,
				"t_warehouse": target,
			},
		)
	entry.set_missing_values()
	entry.insert(ignore_permissions=True)
	entry.submit()
	return entry


def request_hash(payload):
	return hashlib.sha256(
		frappe.as_json({k: payload[k] for k in sorted(payload)}).encode()
	).hexdigest()[:64]


def existing_operation(operation_key, digest):
	if not operation_key:
		return None
	row = frappe.db.get_value(
		"Probe Op",
		{"operation_key": operation_key},
		["name", "request_hash", "state", "result", "revision"],
		as_dict=True,
	)
	if not row:
		return None
	if row["request_hash"] != digest:
		raise ProbeError("IDEMPOTENCY_CONFLICT", "operation_key reused with a different body", 409)
	return row


def record_operation(operation_key, digest, company, release_code, revision, result):
	doc = frappe.new_doc("Probe Op")
	doc.operation_key = operation_key
	doc.request_hash = digest
	doc.company = company
	doc.release_code = release_code
	doc.actor = frappe.session.user
	doc.revision = revision
	doc.state = "Committed"
	doc.result = frappe.as_json(result)
	doc.insert(ignore_permissions=True)
	return doc


def cohort_hold(cohort_key, releases, operation_key=None):
	"""Acquire the whole waiting cohort or nothing.

	releases: [{"code": ..., "item_code": ..., "qty_kg": ...}]
	"""
	digest = request_hash({"cohort_key": cohort_key, "releases": releases})
	prior = existing_operation(operation_key, digest)
	if prior:
		return frappe.parse_json(prior["result"])

	locked = set()
	for spec in releases:
		for name in sorted(
			frappe.get_all(
				"Probe Pool",
				filters={"company": spec["company"], "item_code": spec["item_code"], "disabled": 0},
				pluck="name",
			)
		):
			if name not in locked:
				lock_pool(name)
				locked.add(name)

	# Everything is read after the whole cohort is locked, so a sibling cannot be scored
	# against a pool another worker is still moving. Siblings inside *this* cohort have to be
	# subtracted too: ranking every row against pre-hold stock lets two rows of one order
	# double-book the same pool, which ERPNext then rejects as NegativeStockError instead of
	# reporting a clean shortage.
	chosen = []
	planned = {}
	for spec in releases:
		views = candidates(spec["company"], spec["item_code"])
		for view in views:
			taken = planned.get(view["available_warehouse"], 0.0)
			if taken:
				view["free_available_kg"] = flt(view["free_available_kg"] - taken, 6)
				if view["baseline_kg"]:
					view["utilisation_pct"] = (1 - (view["free_available_kg"] / view["baseline_kg"])) * 100
		ordered = rank(views, spec["qty_kg"])
		if not ordered:
			# Shortage: no holds, no deadline, no fairness write anywhere in the cohort.
			for spec_other in releases:
				doc = frappe.get_doc("Probe Release", spec_other["code"])
				doc.state = "Waiting"
				doc.deadline = None
				doc.save(ignore_permissions=True)
			raise ProbeError(
				"RETRYABLE_CONFLICT",
				f"shortage for {spec['item_code']}: cohort acquired nothing",
				409,
			)
		chosen.append((spec, ordered[0]))
		pool = ordered[0]
		planned[pool["available_warehouse"]] = flt(
			planned.get(pool["available_warehouse"], 0.0) + flt(spec["qty_kg"], 6), 6
		)

	shared_now = now_datetime()
	deadline = shared_now + timedelta(hours=SLA_HOURS)
	refs = []
	for spec, pool in chosen:
		release = frappe.get_doc("Probe Release", spec["code"])
		if flt(release.qty_kg, 6) != flt(spec["qty_kg"], 6):
			raise ProbeError("STALE_REVISION", f"{release.name} quantity changed under lock", 409)
		entry = _stock_entry(
			spec["company"],
			spec["item_code"],
			[(pool["available_warehouse"], pool["held_warehouse"], flt(spec["qty_kg"], 6))],
			f"probe hold {cohort_key}/{release.name}",
		)
		release.state = "Pending Approval"
		release.pool = pool["name"]
		release.cohort_key = cohort_key
		release.deadline = deadline
		release.revision = cint(release.revision) + 1
		release.save(ignore_permissions=True)
		target = frappe.get_doc("Probe Pool", pool["name"])
		target.last_allocated_at = shared_now
		target.save(ignore_permissions=True)
		refs.append({"doctype": "Stock Entry", "name": entry.name})

	result = {
		"status": "ok",
		"cohort_key": cohort_key,
		"allocation_time": str(shared_now),
		"deadline": str(deadline),
		"native_refs": refs,
		"revision": 1,
	}
	if operation_key:
		record_operation(operation_key, digest, releases[0]["company"], cohort_key, 1, result)
	return result


def approve(release_code, operation_key=None, digest=None):
	digest = digest or request_hash({"action": "approve", "release_code": release_code})
	prior = existing_operation(operation_key, digest)
	if prior:
		return frappe.parse_json(prior["result"])

	release = frappe.get_doc("Probe Release", release_code)
	lock_pool(release.pool)
	release = frappe.get_doc("Probe Release", release_code)
	_assert_actionable(release)
	pool = frappe.get_doc("Probe Pool", release.pool)
	entry = _stock_entry(
		release.company,
		release.item_code,
		[(pool.held_warehouse, pool.committed_warehouse, flt(release.qty_kg, 6))],
		f"probe approve {release.name}",
	)
	release.state = "Committed"
	release.revision = cint(release.revision) + 1
	release.save(ignore_permissions=True)
	result = {
		"status": "ok",
		"state": release.state,
		"revision": release.revision,
		"native_refs": [{"doctype": "Stock Entry", "name": entry.name}],
	}
	if operation_key:
		record_operation(operation_key, digest, release.company, release.name, release.revision, result)
	return result


def reassign_and_approve(release_code, target_pool, reason, operation_key=None, digest=None, inject_failure=False):
	"""One Stock Entry carrying both legs, so vendor change and state commit together."""
	digest = digest or request_hash(
		{"action": "reassign", "release_code": release_code, "target_pool": target_pool, "reason": reason}
	)
	prior = existing_operation(operation_key, digest)
	if prior:
		return frappe.parse_json(prior["result"])
	if not reason:
		raise ProbeError("INVALID_INPUT", "reason is required", 422)

	release = frappe.get_doc("Probe Release", release_code)
	old_pool = frappe.get_doc("Probe Pool", release.pool)
	for name in sorted({old_pool.name, target_pool}):
		lock_pool(name)
	release = frappe.get_doc("Probe Release", release_code)
	_assert_actionable(release)
	new_pool = frappe.get_doc("Probe Pool", target_pool)
	if new_pool.item_code != release.item_code:
		raise ProbeError("INVALID_INPUT", "target pool is a different SKU", 422)
	if flt(stock_kg(new_pool.available_warehouse, new_pool.item_code), 6) < flt(release.qty_kg, 6):
		raise ProbeError("RETRYABLE_CONFLICT", "target pool lacks stock", 409)

	entry = _stock_entry(
		release.company,
		release.item_code,
		[
			(old_pool.held_warehouse, old_pool.available_warehouse, flt(release.qty_kg, 6)),
			(new_pool.available_warehouse, new_pool.committed_warehouse, flt(release.qty_kg, 6)),
		],
		f"probe reassign {release.name} -> {new_pool.name}",
	)
	marker = frappe.new_doc("Probe Op")
	marker.operation_key = f"MARKER-{release.name}-{release.revision + 1}"
	marker.request_hash = digest
	marker.company = release.company
	marker.release_code = release.name
	marker.actor = frappe.session.user
	marker.revision = cint(release.revision) + 1
	marker.state = "Committed"
	marker.result = frappe.as_json({"two_leg_entry": entry.name})
	marker.insert(ignore_permissions=True)

	release.state = "Committed"
	release.pool = new_pool.name
	release.reason = reason
	release.revision = cint(release.revision) + 1
	release.save(ignore_permissions=True)

	if inject_failure:
		# Uncaught after the native submit: the whole transaction, including the submitted
		# Stock Entry, both SLE legs, GL rows and the marker, must disappear.
		raise RuntimeError("injected post-submit failure")

	result = {
		"status": "ok",
		"state": release.state,
		"revision": release.revision,
		"supplier": new_pool.supplier,
		"native_refs": [{"doctype": "Stock Entry", "name": entry.name}],
	}
	if operation_key:
		record_operation(operation_key, digest, release.company, release.name, release.revision, result)
	return result


def _assert_actionable(release):
	if release.state != "Pending Approval":
		raise ProbeError("RETRYABLE_CONFLICT", f"{release.name} is {release.state}", 409)
	if release.deadline and get_datetime(release.deadline) <= now_datetime():
		raise ProbeError("DEADLINE_PASSED", f"{release.name} is past its deadline", 409)


def expire_one(release_code):
	"""Independent transaction per overdue task: Held -> Available, marked Expired."""
	release = frappe.get_doc("Probe Release", release_code)
	lock_pool(release.pool)
	release = frappe.get_doc("Probe Release", release_code)
	if release.state != "Pending Approval" or not release.deadline:
		return None
	if get_datetime(release.deadline) > now_datetime():
		return None
	pool = frappe.get_doc("Probe Pool", release.pool)
	entry = _stock_entry(
		release.company,
		release.item_code,
		[(pool.held_warehouse, pool.available_warehouse, flt(release.qty_kg, 6))],
		f"probe expire {release.name}",
	)
	release.state = "Expired"
	release.revision = cint(release.revision) + 1
	release.deadline = None
	release.save(ignore_permissions=True)
	# Durable intent written inside the same transaction, so a missed enqueue is
	# recoverable by lookup instead of by repeating the stock movement.
	notice = frappe.new_doc("Notification Log")
	notice.for_user = "Administrator"
	notice.subject = f"Reserve expired: {release.name}"
	notice.document_type = "Probe Release"
	notice.document_name = release.name
	notice.type = "Alert"
	notice.insert(ignore_permissions=True)
	return entry.name


def expire_due():
	expired = []
	for row in frappe.get_all(
		"Probe Release",
		filters={"state": "Pending Approval"},
		pluck="name",
	):
		try:
			if expire_one(row):
				expired.append(row)
			frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title=f"probe expiry failed for {row}")
	return expired


def snapshot(release_codes=None, pool_names=None):
	return {
		"releases": [
			{
				"name": r["name"],
				"state": r["state"],
				"pool": r["pool"],
				"qty_kg": flt(r["qty_kg"], 6),
				"deadline": str(r["deadline"]) if r["deadline"] else None,
				"revision": r["revision"],
				"cohort_key": r["cohort_key"],
			}
			for r in frappe.get_all(
				"Probe Release",
				filters={"name": ["in", release_codes]} if release_codes else None,
				fields=["name", "state", "pool", "qty_kg", "deadline", "revision", "cohort_key"],
			)
		],
		"pools": [
			{
				"name": p["name"],
				"supplier": p["supplier"],
				"available_kg": stock_kg(p["available_warehouse"], p["item_code"]),
				"held_kg": stock_kg(p["held_warehouse"], p["item_code"]),
				"committed_kg": stock_kg(p["committed_warehouse"], p["item_code"]),
			}
			for p in frappe.get_all(
				"Probe Pool",
				filters={"name": ["in", pool_names]} if pool_names else None,
				fields=["name", "supplier", "item_code", "available_warehouse", "held_warehouse", "committed_warehouse"],
			)
		],
		"operations": [
			{"operation_key": o["name"], "state": o["state"], "revision": o["revision"]}
			for o in frappe.get_all("Probe Op", fields=["name", "state", "revision"])
		],
	}
