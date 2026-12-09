# Copyright (c) Phase 0 feasibility probe. Throwaway - not the reserve_governance deliverable.
#
# Deliberately thin and fixture-scoped: it exists so the probes exercise the real
# HTTP/gunicorn/multiprocess path, not a bench-internal shortcut. Errors are left to
# propagate so phase0/results records what native Frappe actually returns, which is
# what the handoff's machine-code mapping requirement is about.
import frappe
from frappe.utils import cint, flt

from reserve_probe.probe import engine
from reserve_probe.probe.engine import ProbeError


def _require_manager():
	if not frappe.has_permission("Probe Pool", ptype="read"):
		raise ProbeError("FORBIDDEN", "caller lacks probe scope", 403)


@frappe.whitelist(methods=["POST"])
def hold(cohort_key=None, releases=None, operation_key=None):
	_require_manager()
	if not cohort_key or not releases:
		raise ProbeError("INVALID_INPUT", "cohort_key and releases are required", 422)
	for spec in releases:
		if flt(spec.get("qty_kg")) <= 0 or not spec.get("item_code") or not spec.get("code"):
			raise ProbeError("INVALID_INPUT", "each release needs code, item_code and positive qty_kg", 422)
		if not spec.get("company"):
			raise ProbeError("INVALID_INPUT", "company is required", 422)
	result = engine.cohort_hold(cohort_key, releases, operation_key)
	frappe.local.response["http_status_code"] = 200
	return result


@frappe.whitelist(methods=["POST"])
def execute(release_code=None, action=None, operation_key=None, expected_revision=None, payload=None):
	_require_manager()
	payload = payload or {}
	if payload and set(payload) - {"target_pool", "reason", "inject_failure"}:
		raise ProbeError("INVALID_INPUT", "unknown payload fields", 422)
	release = frappe.get_doc("Probe Release", release_code)
	# s5 requires that a replayed operation_key returns the committed receipt. The revision
	# guard runs first here, so the replay surfaces as STALE_REVISION instead: check the
	# receipt before any state validation.
	digest = engine.request_hash(
		{"release_code": release_code, "action": action, "expected_revision": expected_revision, "payload": payload}
	)
	prior = engine.existing_operation(operation_key, digest)
	if prior:
		return frappe.parse_json(prior["result"])
	if expected_revision is not None and cint(release.revision) != cint(expected_revision):
		raise ProbeError("STALE_REVISION", f"revision is {release.revision}", 409)

	if action == "approve":
		return engine.approve(release_code, operation_key, digest)
	if action == "reassign_and_approve":
		if not payload.get("target_pool") or not payload.get("reason"):
			raise ProbeError("INVALID_INPUT", "target_pool and nonempty reason are required", 422)
		return engine.reassign_and_approve(
			release_code,
			payload["target_pool"],
			payload["reason"],
			operation_key,
			digest,
			inject_failure=bool(payload.get("inject_failure")),
		)
	if action == "expire_due":
		raise ProbeError("INVALID_INPUT", "expiry is internal only", 422)
	raise ProbeError("INVALID_INPUT", f"unknown action {action}", 422)


@frappe.whitelist(methods=["POST"])
def error_contract(kind=None):
	"""s6: which HTTP status does each raise style actually produce on this release?"""
	_require_manager()
	if kind == "probe":
		raise ProbeError("STALE_REVISION", "machine code STALE_REVISION", 409)
	if kind == "validation":
		frappe.throw("native ValidationError")
	if kind == "permission":
		raise frappe.PermissionError("native PermissionError")
	if kind == "authentication":
		raise frappe.AuthenticationError("native AuthenticationError")
	if kind == "notfound":
		raise frappe.DoesNotExistError("native DoesNotExistError")
	if kind == "status_then_return":
		frappe.local.response["http_status_code"] = 409
		return {"code": "STALE_REVISION"}
	if kind == "status_then_raise":
		frappe.local.response["http_status_code"] = 409
		raise ProbeError("STALE_REVISION", "status set before raise", 409)
	raise ProbeError("INVALID_INPUT", f"unknown kind {kind}", 422)


@frappe.whitelist()
def snapshot(release_codes=None, pool_names=None):
	_require_manager()
	return engine.snapshot(release_codes, pool_names)


@frappe.whitelist(methods=["POST"])
def seed_release(code=None, company=None, item_code=None, qty_kg=None, state="Waiting"):
	_require_manager()
	if frappe.db.exists("Probe Release", code):
		frappe.delete_doc("Probe Release", code, force=True, ignore_permissions=True)
	doc = frappe.new_doc("Probe Release")
	doc.code = code
	doc.company = company
	doc.item_code = item_code
	doc.qty_kg = flt(qty_kg, 6)
	doc.state = state
	doc.insert(ignore_permissions=True)
	return {"name": doc.name, "revision": doc.revision}


@frappe.whitelist()
def runtime():
	"""Version surface the handoff demands, read from the live request process."""
	import os

	from frappe.utils import scheduler

	return {
		"frappe_version": frappe.__version__,
		"site": frappe.local.site,
		"db_type": frappe.conf.db_type,
		"db_version": frappe.db.sql("show server_version")[0][0],
		"float_precision": frappe.conf.float_precision,
		"number_format": frappe.db.get_single_value("System Settings", "number_format")
		if frappe.db.exists("DocType", "System Settings")
		else None,
		"scheduler_inactive": scheduler.is_scheduler_inactive(),
		"worker_pid": os.getpid(),
	}

