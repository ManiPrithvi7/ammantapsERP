# Phase 0 probe 1: two-leg transfer atomicity under an injected post-submit failure.
#
# Runs inside rgp-bench-1 and submits over HTTP to the 2-worker gunicorn tier, so the
# request path is the real one. Every readback goes through a SEPARATE psql connection
# (not the Frappe transaction, not the ORM), because s7.1 asks for an independent readback
# and because a rolled-back transaction that is read back through the same connection
# proves nothing.
#
# On the previous target (frappe/erpnext:v16.9.1) this probe was BLOCKED for "applicable
# GL": no GL row could ever be written on PostgreSQL, so there was nothing to roll back.
# The GL leg below is the whole point of re-running it on the patched image.
#
# Prints one JSON object on stdout.
import json
import pathlib
import subprocess
import urllib.error
import urllib.request

BASE = "http://backend:8000/api/method/reserve_probe.probe.api"
HOST = "probe.localhost"
TOKEN = open("/tmp/probe_api_token").read().strip()
SECRET = open("/tmp/probe_api_secret").read().strip()
# The site database name is generated at install time, so it is read from the
# site's own config rather than hard-coded.
SITE_CONFIG = json.load(
	open("/home/frappe/frappe-bench/sites/probe.localhost/site_config.json", encoding="utf-8")
)
DB = SITE_CONFIG["db_name"]
DB_USER = SITE_CONFIG["db_user"]
DB_PASSWORD = SITE_CONFIG["db_password"]
DB_HOST = SITE_CONFIG["db_host"]

FAILURES = []


def call(method, body):
	req = urllib.request.Request(
		f"{BASE}.{method}",
		data=json.dumps(body).encode(),
		headers={
			"Host": HOST,
			"Authorization": f"token {TOKEN}:{SECRET}",
			"Content-Type": "application/json",
		},
		method="POST",
	)
	try:
		with urllib.request.urlopen(req, timeout=180) as r:
			return r.status, r.read().decode("utf-8", "replace")
	except urllib.error.HTTPError as e:
		return e.code, (e.read() or b"").decode("utf-8", "replace")


def sql(query):
	"""Independent readback over a fresh psql connection.

	The query is written with MySQL-style backticks for readability; psql is
	PostgreSQL, so the backticks are translated to double-quoted identifiers.
	"""
	query = query.replace("`", '"')
	out = subprocess.run(
		[
			"psql",
			"-h", DB_HOST,
			"-U", DB_USER,
			"-d", DB,
			"-t",
			"-A",
			"-F", "\x1f",
			"-c", query,
		],
		capture_output=True,
		text=True,
		env={"PGPASSWORD": DB_PASSWORD, "PATH": "/usr/bin:/bin:/usr/local/bin"},
	)
	if out.returncode != 0:
		raise RuntimeError(f"psql failed: {out.stderr.strip()}")
	rows = []
	for line in out.stdout.splitlines():
		if line == "":
			continue
		rows.append(line.split("\x1f"))
	return rows


def scalar(query):
	rows = sql(query)
	return rows[0][0] if rows else None


def snapshot():
	return {
		"stock_entries": int(scalar("select count(*) from `tabStock Entry`")),
		"stock_entry_names": [r[0] for r in sql("select name from `tabStock Entry` order by creation")],
		"sle_rows": int(scalar("select count(*) from `tabStock Ledger Entry`")),
		"gl_rows": int(scalar("select count(*) from `tabGL Entry`")),
		"gl_debit": scalar("select coalesce(sum(debit),0) from `tabGL Entry`"),
		"gl_credit": scalar("select coalesce(sum(credit),0) from `tabGL Entry`"),
		"ops": [r[0] for r in sql("select name from `tabProbe Op` order by creation")],
		"release": [
			{
				"name": r[0],
				"state": r[1],
				"pool": r[2],
				"revision": r[3],
				"deadline": r[4],
			}
			for r in sql(
				"select name, state, pool, revision, deadline from `tabProbe Release` order by creation"
			)
		],
		"warehouse_kg": [
			{"warehouse": r[0], "item": r[1], "kg": r[2]}
			for r in sql(
				"""
				select warehouse, item_code, round(coalesce(sum(actual_qty),0)::numeric, 6)
				from `tabStock Ledger Entry`
				where is_cancelled = 0
				group by warehouse, item_code
				order by warehouse
				"""
			)
		],
		"gl_by_voucher": [
			{"voucher": r[0], "account": r[1], "debit": r[2], "credit": r[3]}
			for r in sql(
				"""
				select voucher_no, account, debit, credit
				from `tabGL Entry`
				order by creation
				"""
			)
		],
	}


def main():
	result = {"probe": "probe1_two_leg_atomicity", "steps": []}

	# The caller resets the probe state and the pool balances before invoking this
	# script (see scripts/run-probes.sh): the reset needs an in-process transaction,
	# not an HTTP request, and it has to happen before the first snapshot.

	# --- seed: three pools, A=10, B=7, C=0 --------------------------------------
	seed = call(
		"seed_release",
		{"code": "R1", "company": "Probe Co", "item_code": "PROBE-STOCK", "qty_kg": 7},
	)
	result["steps"].append({"step": "seed_release", "http": seed[0]})
	if seed[0] != 200:
		FAILURES.append(f"seed_release failed: http={seed[0]} body={seed[1][:300]}")
		result["status"] = "FAIL"
		result["failures"] = FAILURES
		print(json.dumps(result, indent=1))
		return

	before = snapshot()
	result["steps"].append({"step": "before_hold", "snapshot": before})

	# --- 1. the hold ------------------------------------------------------------
	status, raw = call(
		"hold",
		{
			"cohort_key": "P1",
			"releases": [
				{"code": "R1", "company": "Probe Co", "item_code": "PROBE-STOCK", "qty_kg": 7}
			],
			"operation_key": "OP-P1-1",
		},
	)
	result["steps"].append({"step": "hold", "http": status, "body": raw[:600]})
	if status != 200:
		FAILURES.append(f"hold failed: http={status} body={raw[:400]}")

	after_hold = snapshot()
	result["steps"].append({"step": "after_hold", "snapshot": after_hold})

	# --- 2. the injected failure ------------------------------------------------
	inject_body = {
		"release_code": "R1",
		"action": "reassign_and_approve",
		"operation_key": "OP-P1-2",
		"expected_revision": 1,
		"payload": {"target_pool": "B", "reason": "probe1 injected failure", "inject_failure": True},
	}
	status, raw = call("execute", inject_body)
	result["steps"].append({"step": "execute_injected_failure", "http": status, "body": raw[:600]})
	if status == 200:
		FAILURES.append("the injected post-submit failure returned HTTP 200 - it must not")

	after_failure = snapshot()
	result["steps"].append({"step": "after_injected_failure", "snapshot": after_failure})

	# --- 3. what must NOT have changed ------------------------------------------
	unchanged = {
		"stock_entries": after_failure["stock_entries"] == after_hold["stock_entries"],
		"stock_entry_names": after_failure["stock_entry_names"] == after_hold["stock_entry_names"],
		"sle_rows": after_failure["sle_rows"] == after_hold["sle_rows"],
		"gl_rows": after_failure["gl_rows"] == after_hold["gl_rows"],
		"gl_debit": after_failure["gl_debit"] == after_hold["gl_debit"],
		"gl_credit": after_failure["gl_credit"] == after_hold["gl_credit"],
		"release_unchanged": after_failure["release"] == after_hold["release"],
		"warehouse_kg_unchanged": after_failure["warehouse_kg"] == after_hold["warehouse_kg"],
		"marker_absent": not any("MARKER-R1-2" in op for op in after_failure["ops"]),
	}
	result["rollback_checks"] = unchanged
	for key, ok in unchanged.items():
		if not ok:
			FAILURES.append(f"rollback check failed: {key}")

	# --- 4. the same request without the injected failure ------------------------
	ok_body = dict(inject_body)
	ok_body["operation_key"] = "OP-P1-3"
	ok_body["payload"] = {"target_pool": "B", "reason": "probe1 success path"}
	status, raw = call("execute", ok_body)
	result["steps"].append({"step": "execute_success", "http": status, "body": raw[:600]})
	if status != 200:
		FAILURES.append(f"execute (success) failed: http={status} body={raw[:400]}")

	after_success = snapshot()
	result["steps"].append({"step": "after_success", "snapshot": after_success})

	# --- 5. what MUST have changed ----------------------------------------------
	# A two-leg Material Transfer writes one Stock Entry with two rows, and each
	# row produces two Stock Ledger Entries (the outbound negative and the
	# inbound positive), so four SLE rows and four GL rows are expected.
	success_checks = {
		"one_new_stock_entry": after_success["stock_entries"] == after_hold["stock_entries"] + 1,
		"four_new_sle_rows": after_success["sle_rows"] == after_hold["sle_rows"] + 4,
		"gl_rows_increased": after_success["gl_rows"] == after_hold["gl_rows"] + 4,
		"gl_balanced": abs(float(after_success["gl_debit"]) - float(after_success["gl_credit"])) < 0.000001,
		"marker_present": any("MARKER-R1-2" in op for op in after_success["ops"]),
		"release_committed": any(
			r["state"] == "Committed" and r["pool"] == "B" for r in after_success["release"]
		),
		"old_hold_released": any(
			w["warehouse"].startswith("Probe Supplier A Held") and float(w["kg"]) == 0.0
			for w in after_success["warehouse_kg"]
		),
		"new_pool_committed": any(
			w["warehouse"].startswith("Probe Supplier B Committed") and float(w["kg"]) == 7.0
			for w in after_success["warehouse_kg"]
		),
	}
	result["success_checks"] = success_checks
	for key, ok in success_checks.items():
		if not ok:
			FAILURES.append(f"success check failed: {key}")

	# --- 6. idempotency: byte-identical replay ---------------------------------
	status, raw = call("execute", ok_body)
	result["steps"].append({"step": "execute_replay", "http": status, "body": raw[:400]})
	after_replay = snapshot()
	result["replay_checks"] = {
		"http_200": status == 200,
		"no_new_stock_entry": after_replay["stock_entries"] == after_success["stock_entries"],
		"no_new_sle_rows": after_replay["sle_rows"] == after_success["sle_rows"],
		"no_new_gl_rows": after_replay["gl_rows"] == after_success["gl_rows"],
	}
	for key, ok in result["replay_checks"].items():
		if not ok:
			FAILURES.append(f"replay check failed: {key}")

	# --- 7. same key, different body --------------------------------------------
	conflict_body = dict(ok_body)
	conflict_body["payload"] = {"target_pool": "C", "reason": "probe1 different body"}
	status, raw = call("execute", conflict_body)
	result["steps"].append({"step": "execute_conflict", "http": status, "body": raw[:400]})
	result["conflict_http"] = status
	result["conflict_note"] = (
		"An app-defined exception cannot set an HTTP status in Frappe, so the "
		"IDEMPOTENCY_CONFLICT surfaces as 500 with the machine code in the body. "
		"That is the measured behaviour, and it is what handoff s6 requires the "
		"BFF to normalise into 409."
	)
	if status == 200:
		FAILURES.append("the same operation_key with a different body returned HTTP 200")

	# --- 8. the two-leg Stock Entry really carries both legs --------------------
	two_leg = sql(
		"""
		select ste.name, se.s_warehouse, se.t_warehouse, se.qty
		from "tabStock Entry Detail" se
		join "tabStock Entry" ste on ste.name = se.parent
		where ste.name = (
			select name from "tabStock Entry"
			where remarks like 'probe reassign%%' order by creation desc limit 1
		)
		order by se.idx
		"""
	)
	result["two_leg_entry"] = [
		{"entry": r[0], "from": r[1], "to": r[2], "qty": r[3]} for r in two_leg
	]
	if len(two_leg) != 2:
		FAILURES.append(f"the reassign Stock Entry has {len(two_leg)} rows, expected 2")

	result["failures"] = FAILURES
	result["status"] = "PASS" if not FAILURES else "FAIL"
	print(json.dumps(result, indent=1))


main()
