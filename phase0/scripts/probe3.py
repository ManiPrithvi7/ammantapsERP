# Phase 0 probe 3: whole-cohort all-or-none, replenishment, shared deadline.
#
# Runs inside rgp-bench-1 with the site bound (same bootstrap as scripts/px.sh) so the fixture
# writes and the HTTP attempts happen in one place and are reported together. Every hold goes
# over HTTP to the 2-worker gunicorn so the transaction boundaries are the real ones.
import json
import sys
import threading
import urllib.error
import urllib.request

import frappe

frappe.init(site=sys.argv[1] if len(sys.argv) > 1 else "probe.localhost")
frappe.connect()
frappe.set_user("Administrator")

from reserve_probe.fixtures import provision
from reserve_probe.probe import engine

BASE = "http://backend:8000/api/method/reserve_probe.probe.api"
TOKEN = open("/tmp/probe_api_token").read().strip()
SECRET = open("/tmp/probe_api_secret").read().strip()


def http(method, body):
	req = urllib.request.Request(
		f"{BASE}.{method}",
		data=json.dumps(body).encode(),
		headers={
			"Host": "probe.localhost",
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


def stock(label):
	rows = frappe.db.sql(
		"""
		select warehouse, sum(actual_qty) from `tabStock Ledger Entry`
		where item_code='PROBE-STOCK' and is_cancelled=0
		group by warehouse order by warehouse
		"""
	)
	print(f"  [{label}] " + " | ".join(f"{w.replace(' - PRB','')}={float(q):g}" for w, q in rows))


def state():
	return frappe.db.get_values(
		"Probe Release",
		{"name": ["in", ["R8", "R9"]]},
		["name", "state", "pool", "deadline", "revision"],
		as_dict=True,
	)


def counts():
	# `["is", "set"]` is not usable here on this release: it compiles to `<> ''`, which
	# Postgres rejects on a timestamp column (InvalidDatetimeFormat). Raw SQL instead.
	return {
		"sle": frappe.db.count("Stock Ledger Entry"),
		"ops": frappe.db.count("Probe Op"),
		"fairness": frappe.db.sql(
			"select count(*) from `tabProbe Pool` where last_allocated_at is not null"
		)[0][0],
	}


def reset(balances, releases):
	"""Return the fixture to a clean state: no ops, no releases, no stock movements.

	Every phase has to start from the same state, otherwise the previous phase's
	held quantities leak into the next phase's stock readback and the printed
	kg numbers stop meaning anything. Cancelling the fixture Stock Entries also
	exercises the Stock Entry cancel path (Stock Ledger repost), which is where
	the blocker-F `get_items_to_be_repost()` GroupingError used to kill the run.
	"""
	for dt in ("Probe Release", "Probe Op"):
		for n in frappe.get_all(dt, pluck="name"):
			frappe.delete_doc(dt, n, force=True, ignore_permissions=True)
	for n in frappe.get_all("Stock Entry", filters={"company": "Probe Co", "docstatus": ["!=", 2]}, pluck="name"):
		entry = frappe.get_doc("Stock Entry", n)
		if entry.docstatus == 1:
			entry.cancel()
		frappe.delete_doc("Stock Entry", n, force=True, ignore_permissions=True)
	frappe.db.commit()
	for n in frappe.get_all("Probe Pool", pluck="name"):
		frappe.db.set_value("Probe Pool", n, "last_allocated_at", None)
	frappe.db.commit()
	provision.make_pools(
		[
			{"code": "A", "supplier": "Probe Supplier A", "baseline_kg": 10},
			{"code": "B", "supplier": "Probe Supplier B", "baseline_kg": 10},
			{"code": "C", "supplier": "Probe Supplier C", "baseline_kg": 10},
		]
	)
	provision.set_balances(balances)
	for code, qty in releases:
		print(" ", http("seed_release", {
			"code": code, "company": "Probe Co", "item_code": "PROBE-STOCK", "qty_kg": qty
		}))


def cohort(key, spec):
	return {"cohort_key": key, "releases": spec, "operation_key": None}


def phase_a():
	print("\n=== A. A5/B4 shortage on a 9 kg cohort: nothing may be acquired ===")
	reset({"A": 5, "B": 4, "C": 0}, [("R8", 9)])
	before = counts()
	stock("after fixture")
	status, raw = http("hold", {
		"cohort_key": "P8",
		"releases": [{"code": "R8", "company": "Probe Co", "item_code": "PROBE-STOCK", "qty_kg": 9}],
		"operation_key": "OP-P8-1",
	})
	print(f"  hold -> http={status} {json.loads(raw).get('exception','')[:90]}")
	after = counts()
	print(f"  release rows: {state()}")
	print(f"  sle {before['sle']}->{after['sle']}  ops {before['ops']}->{after['ops']}  pools_with_fairness {before['fairness']}->{after['fairness']}")
	stock("after attempt")


def phase_b():
	print("\n=== B. replenish, then two concurrent retries must acquire exactly once ===")
	reset({"A": 10, "B": 4, "C": 0}, [("R8", 9)])
	before = counts()
	body = {
		"cohort_key": "P8",
		"releases": [{"code": "R8", "company": "Probe Co", "item_code": "PROBE-STOCK", "qty_kg": 9}],
	}
	barrier = threading.Barrier(2)
	got = {}

	def run(op):
		barrier.wait()
		got[op] = http("hold", {**body, "operation_key": op})

	ts = [threading.Thread(target=run, args=(f"OP-P8-{i}",)) for i in (2, 3)]
	for t in ts:
		t.start()
	for t in ts:
		t.join()
	for op, (status, raw) in sorted(got.items()):
		try:
			doc = json.loads(raw)
		except Exception:
			doc = {"_non_json": f"{len(raw)} bytes: {raw[:60]!r}"}
		msg = doc.get("message") or {}
		print(f"  {op}: http={status} deadline={msg.get('deadline')} exc={doc.get('exception', doc.get('_non_json',''))[:80]}")
	print(f"  release rows: {state()}")
	print(f"  sle delta={counts()['sle'] - before['sle']} ops={counts()['ops']} fairness_writes={counts()['fairness']}")
	stock("after race")


def phase_c():
	print("\n=== C. inject failure on the later SKU of a two-SKU cohort ===")
	# R8 takes 7 from A (10 -> 3 left); R9 needs 8, which no pool has, so the whole
	# cohort - including R8's already-built movement - must roll back.
	reset({"A": 10, "B": 4, "C": 0}, [("R8", 7), ("R9", 8)])
	before = counts()
	specs = [
		{"code": "R8", "company": "Probe Co", "item_code": "PROBE-STOCK", "qty_kg": 7},
		{"code": "R9", "company": "Probe Co", "item_code": "PROBE-STOCK", "qty_kg": 8},
	]
	status, raw = http("hold", {"cohort_key": "P9", "releases": specs, "operation_key": "OP-P9-1"})
	print(f"  hold -> http={status} {json.loads(raw).get('exception','')[:90]}")
	after = counts()
	print(f"  release rows: {state()}")
	print(f"  sle {before['sle']}->{after['sle']}  ops {before['ops']}->{after['ops']}  fairness {before['fairness']}->{after['fairness']}")
	stock("after attempt")


def phase_d():
	print("\n=== D. failure raised AFTER the first movement exists ===")
	# R9 is stored at 3 kg but the request claims 2, so planning succeeds (A has room once R8
	# has taken its 7) and the equality guard fires after R8's Stock Entry is already built.
	# Only a real transaction rollback can make R8's hold disappear again.
	reset({"A": 10, "B": 4, "C": 0}, [("R8", 7), ("R9", 3)])
	before = counts()
	stock("after fixture")
	status, raw = http("hold", {
		"cohort_key": "P10",
		"releases": [
			{"code": "R8", "company": "Probe Co", "item_code": "PROBE-STOCK", "qty_kg": 7},
			{"code": "R9", "company": "Probe Co", "item_code": "PROBE-STOCK", "qty_kg": 2},
		],
		"operation_key": "OP-P10-1",
	})
	print(f"  hold -> http={status} {json.loads(raw).get('exception','')[:90]}")
	after = counts()
	print(f"  release rows: {state()}")
	print(f"  sle {before['sle']}->{after['sle']}  ops {before['ops']}->{after['ops']}  fairness {before['fairness']}->{after['fairness']}")
	stock("after attempt")


phase_a()
phase_b()
phase_c()
phase_d()
