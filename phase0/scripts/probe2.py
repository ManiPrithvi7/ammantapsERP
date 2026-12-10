# Phase 0 probe 2: two genuinely independent clients, one shared pool.
#
# Runs inside rgp-bench-1 and talks to the gunicorn tier over HTTP, so the two requests land
# on separate worker processes with separate database transactions - the only way to exercise
# the multiprocess race s7.2 asks for. threading.Barrier releases both at the same instant.
# Raw status + body length are kept because a failed Frappe 500 can carry no JSON at all, and
# "what does the BFF actually receive" is part of the question.
#
# s7.2 asks for three things and this script measures all three:
#
#   A. preferred vendor has 10 kg, second >= 7 kg; two distinct holds total 14 kg and the
#      first pool retains exactly 3 kg
#   B. sole-vendor case: exactly one of two simultaneous requests succeeds
#   C. the rate at which a barrier-released pair produces one success and one failure
#
# Prints one JSON object on stdout.
import json
import subprocess
import threading
import urllib.error
import urllib.request

import frappe

BASE = "http://backend:8000/api/method/reserve_probe.probe.api"
HOST = "probe.localhost"
TOKEN = open("/tmp/probe_api_token").read().strip()
SECRET = open("/tmp/probe_api_secret").read().strip()
SITE = "probe.localhost"

SITE_CONFIG = json.load(
	open(f"/home/frappe/frappe-bench/sites/{SITE}/site_config.json", encoding="utf-8")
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
			raw = r.read().decode("utf-8", "replace")
			return r.status, raw
	except urllib.error.HTTPError as e:
		return e.code, (e.read() or b"").decode("utf-8", "replace")


def sql(query):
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
	return [line.split("\x1f") for line in out.stdout.splitlines() if line != ""]


def reset_fixture(balances):
	"""Clear probe state and re-seed the pool balances, in-process."""
	from reserve_probe.fixtures import provision

	provision.reset()
	provision.make_pools(
		[
			{"code": "A", "supplier": "Probe Supplier A", "baseline_kg": 10},
			{"code": "B", "supplier": "Probe Supplier B", "baseline_kg": 10},
			{"code": "C", "supplier": "Probe Supplier C", "baseline_kg": 10},
		]
	)
	provision.set_balances(balances)


def seed_release(code, qty=7):
	status, raw = call(
		"seed_release",
		{"code": code, "company": "Probe Co", "item_code": "PROBE-STOCK", "qty_kg": qty},
	)
	return status, raw


def hold(cohort, release, operation_key):
	return call(
		"hold",
		{
			"cohort_key": cohort,
			"releases": [
				{"code": release, "company": "Probe Co", "item_code": "PROBE-STOCK", "qty_kg": 7}
			],
			"operation_key": operation_key,
		},
	)


def race(pairs):
	"""pairs: [(cohort, release, operation_key), ...] fired at one barrier."""
	barrier = threading.Barrier(len(pairs))
	out = {}

	def run(cohort, release, op):
		barrier.wait()
		out[op] = hold(cohort, release, op)

	threads = [threading.Thread(target=run, args=p) for p in pairs]
	for t in threads:
		t.start()
	for t in threads:
		t.join()
	return out


def classify(status, raw):
	"""What the client can actually see."""
	kind = "ok"
	if status != 200:
		kind = "error"
		if "SerializationFailure" in raw or "could not serialize" in raw:
			kind = "serialization_failure"
		elif "ProbeError" in raw and "shortage" in raw:
			kind = "shortage"
		elif "could not serialize access" in raw:
			kind = "serialization_failure"
	return {
		"http": status,
		"kind": kind,
		"body_len": len(raw),
		"body_head": raw[:200],
	}


def readback():
	rows = sql(
		"""
		select warehouse, round(coalesce(sum(actual_qty),0)::numeric, 6)
		from "tabStock Ledger Entry"
		where is_cancelled = 0
		group by warehouse
		order by warehouse
		"""
	)
	kg = {}
	for warehouse, value in rows:
		kg[warehouse.replace(" - PRB", "")] = float(value)
	releases = sql(
		"select name, state, pool, revision from \"tabProbe Release\" order by creation"
	)
	holds = sql(
		"""
		select voucher_no, count(*), sum(actual_qty)
		from "tabStock Ledger Entry"
		where is_cancelled = 0 and warehouse like '%Held%'
		group by voucher_no
		order by voucher_no
		"""
	)
	return {
		"warehouse_kg": kg,
		"releases": [
			{"name": r[0], "state": r[1], "pool": r[2], "revision": r[3]} for r in releases
		],
		"held_by_entry": [{"entry": h[0], "rows": h[1], "kg": h[2]} for h in holds],
		"gl_rows": int(sql('select count(*) from "tabGL Entry"')[0][0]),
	}


def main():
	result = {"probe": "probe2_concurrency", "scenarios": {}}

	# ---------------------------------------------------------------- scenario A
	# Two vendors: A has 10 kg, B has 7 kg. Two simultaneous 7 kg requests.
	reset_fixture({"A": 10, "B": 7, "C": 0})
	seed_release("R5")
	seed_release("R6")
	raced = race([("P5", "R5", "OP5-1"), ("P6", "R6", "OP6-1")])
	scenario_a = {
		"fixture": {"A": 10, "B": 7, "C": 0},
		"race": {op: classify(*res) for op, res in sorted(raced.items())},
	}
	winners = [op for op, res in raced.items() if res[0] == 200]
	losers = [op for op, res in raced.items() if res[0] != 200]
	if len(winners) != 1:
		FAILURES.append(f"scenario A: expected exactly one winner in the race, got {len(winners)}")
	if len(losers) != 1:
		FAILURES.append(f"scenario A: expected exactly one loser in the race, got {len(losers)}")

	# The loser retries with the SAME operation key - the s5 "retry confirmed
	# rolled-back deadlocks with the same key" path.
	if losers:
		op = losers[0]
		cohort, release = ("P5", "R5") if op.startswith("OP5") else ("P6", "R6")
		status, raw = hold(cohort, release, op)
		scenario_a["retry_same_key"] = {
			"operation_key": op,
			**classify(status, raw),
		}
		if status != 200:
			FAILURES.append(f"scenario A: the retry with the same key failed: http={status}")

	read = readback()
	scenario_a["readback"] = read
	a_avail = read["warehouse_kg"].get("Probe Supplier A Available", 0.0)
	a_held = read["warehouse_kg"].get("Probe Supplier A Held", 0.0)
	b_held = read["warehouse_kg"].get("Probe Supplier B Held", 0.0)
	scenario_a["checks"] = {
		"two_holds_total_14kg": abs((a_held + b_held) - 14.0) < 0.000001,
		"first_pool_retains_3kg": abs(a_avail - 3.0) < 0.000001,
		"two_distinct_vendors_held": a_held > 0 and b_held > 0,
		"nothing_negative": all(v >= 0 for v in read["warehouse_kg"].values()),
		"nothing_held_twice": len(read["held_by_entry"]) == 2,
	}
	for key, ok in scenario_a["checks"].items():
		if not ok:
			FAILURES.append(f"scenario A check failed: {key}")
	result["scenarios"]["A_two_vendors"] = scenario_a

	# ---------------------------------------------------------------- scenario B
	# Sole vendor: A has 10 kg, B and C have 0. Exactly one of two must win.
	reset_fixture({"A": 10, "B": 0, "C": 0})
	seed_release("R7")
	seed_release("R8")
	raced = race([("P7", "R7", "OP7-1"), ("P8", "R8", "OP8-1")])
	read = readback()
	scenario_b = {
		"fixture": {"A": 10, "B": 0, "C": 0},
		"race": {op: classify(*res) for op, res in sorted(raced.items())},
		"readback": read,
	}
	winners = [op for op, res in raced.items() if res[0] == 200]
	scenario_b["checks"] = {
		"exactly_one_success": len(winners) == 1,
		"nothing_negative": all(v >= 0 for v in read["warehouse_kg"].values()),
		"held_at_most_7kg": abs(read["warehouse_kg"].get("Probe Supplier A Held", 0.0) - 7.0) < 0.000001,
	}
	for key, ok in scenario_b["checks"].items():
		if not ok:
			FAILURES.append(f"scenario B check failed: {key}")
	result["scenarios"]["B_sole_vendor"] = scenario_b

	# ---------------------------------------------------------------- scenario C
	# The rate. Five barrier-released pairs, each on a freshly seeded fixture.
	rate = []
	for attempt in range(1, 6):
		reset_fixture({"A": 10, "B": 7, "C": 0})
		seed_release(f"RC{attempt}a")
		seed_release(f"RC{attempt}b")
		raced = race(
			[
				(f"PC{attempt}a", f"RC{attempt}a", f"OPC{attempt}a"),
				(f"PC{attempt}b", f"RC{attempt}b", f"OPC{attempt}b"),
			]
		)
		outcomes = {op: classify(*res) for op, res in sorted(raced.items())}
		ok = sum(1 for res in outcomes.values() if res["http"] == 200)
		rate.append({"attempt": attempt, "outcomes": outcomes, "successes": ok})
	result["scenarios"]["C_rate"] = {
		"pairs": rate,
		"pairs_with_exactly_one_success": sum(1 for r in rate if r["successes"] == 1),
		"pairs_with_two_successes": sum(1 for r in rate if r["successes"] == 2),
		"pairs_with_zero_successes": sum(1 for r in rate if r["successes"] == 0),
	}

	result["failures"] = FAILURES
	result["status"] = "PASS" if not FAILURES else "FAIL"
	print(json.dumps(result, indent=1))


frappe.init(site=SITE)
frappe.connect()
frappe.set_user("Administrator")
main()
