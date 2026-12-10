# Phase 0 probe 4: expiry driven by the real scheduler and the real default-queue worker.
#
# Nothing here calls expire_due()/expire_one() to make a release expire. The only fixture
# manipulation is the deadline value; the trigger is `bench schedule` ticking a
# `* * * * *` Scheduled Job Type and `bench worker --queue default` consuming the RQ job.
#
# Run from rgp-bench-1: python /tmp/probe4.py <prep|idle|load|backlog|verify|race|late>
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import frappe
from frappe.utils import now_datetime
from frappe.utils.background_jobs import enqueue as frappe_enqueue, get_job, get_queue

frappe.init(site="probe.localhost")
frappe.connect()
frappe.set_user("Administrator")

from reserve_probe.fixtures import provision

BASE = "http://backend:8000/api/method/reserve_probe.probe.api"
TOKEN = open("/tmp/probe_api_token").read().strip()
SECRET = open("/tmp/probe_api_secret").read().strip()
METHOD = "reserve_probe.probe.engine.expire_due"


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


def short(raw, n=110):
	try:
		doc = json.loads(raw)
	except Exception:
		return f"non-json[{len(raw)}]: {raw[:60]!r}"
	return str(doc.get("exception") or doc.get("message") or doc)[:n]


def sjt():
	return frappe.db.get_values(
		"Scheduled Job Type",
		{"method": METHOD},
		["name", "frequency", "cron_format", "last_execution", "create_log", "stopped"],
		as_dict=True,
	)


def utc_offset():
	"""Site clock minus UTC: the app writes naive site-time datetimes, RQ/PG use UTC."""
	return now_datetime() - datetime.now(timezone.utc).replace(tzinfo=None)


def to_utc(naive):
	return naive.replace(tzinfo=timezone.utc) - timedelta(seconds=utc_offset().total_seconds())


def finished_jobs(func_name, since=None):
	"""RQ keeps finished jobs per queue; their timestamps are the measurement."""
	from rq.job import Job
	from rq.registry import FinishedJobRegistry

	q = get_queue("default")
	reg = FinishedJobRegistry(queue=q, connection=q.connection)
	out = []
	for jid in reg.get_job_ids():
		try:
			job = Job.fetch(jid, connection=q.connection)
		except Exception:
			continue
		if (job.kwargs or {}).get("method") == func_name and (not since or job.enqueued_at >= since):
			out.append(job)
	return out


def job_info(tag=""):
	"""RQ timestamps for the scheduled job, in UTC (RQ stores aware, the site stores naive UTC)."""
	rows = sjt()
	if not rows:
		print(f"  [{tag}] no Scheduled Job Type row for {METHOD}")
		return None
	job = get_job(f"scheduled_job||{rows[0]['name']}")
	if not job:
		print(f"  [{tag}] no RQ job yet for scheduled_job||{rows[0]['name']}")
		return None
	ended = getattr(job, "ended_at", None) or getattr(job, "end_date", None)
	print(
		f"  [{tag}] status={job.get_status()} origin={job.origin} "
		f"enqueued={job.enqueued_at} started={job.started_at} ended={ended}"
	)
	if job.enqueued_at and job.started_at:
		print(f"  [{tag}] enqueue->start = {(job.started_at - job.enqueued_at).total_seconds():.2f}s", end=" ")
	if job.started_at and ended:
		print(f"  [{tag}] start->end = {(ended - job.started_at).total_seconds():.2f}s")
	else:
		print()
	return job


def stock(label=""):
	rows = frappe.db.sql(
		"""
		select warehouse, sum(actual_qty) from `tabStock Ledger Entry`
		where item_code='PROBE-STOCK' and is_cancelled=0
		group by warehouse order by warehouse
		"""
	)
	print(f"  [{label}] " + " | ".join(f"{w.replace(' - PRB', '')}={float(q):g}" for w, q in rows))


def release_row(code):
	return frappe.db.get_values(
		"Probe Release", code, ["name", "state", "pool", "deadline", "revision"], as_dict=True
	)


def moves(kind, code):
	# holds are remarked "probe hold <cohort>/<code>", expiries and approvals "probe <kind> <code>".
	pattern = f"probe hold %/{code}" if kind == "hold" else f"probe {kind} {code}"
	return frappe.db.sql(
		"select name, creation from `tabStock Entry` where remarks like %s order by creation",
		(pattern,),
	)


def notices(code):
	return frappe.db.count("Notification Log", {"document_type": "Probe Release", "document_name": code})


def reset(balances, seeds):
	"""Clean fixture: no ops, no releases, no stock movements, no notices.

	The expiry phases count Stock Entry movements by remark, so a movement left
	behind by an earlier phase would be counted as if it belonged to this one.
	Cancelling the fixture Stock Entries also exercises the Stock Entry cancel
	path (Stock Ledger repost), which is where the blocker-F
	`get_items_to_be_repost()` GroupingError used to kill the run.
	"""
	for dt in ("Probe Release", "Probe Op"):
		for n in frappe.get_all(dt, pluck="name"):
			frappe.delete_doc(dt, n, force=True, ignore_permissions=True)
	for n in frappe.get_all("Stock Entry", filters={"company": "Probe Co", "docstatus": ["!=", 2]}, pluck="name"):
		entry = frappe.get_doc("Stock Entry", n)
		if entry.docstatus == 1:
			entry.cancel()
		frappe.delete_doc("Stock Entry", n, force=True, ignore_permissions=True)
	for n in frappe.get_all("Probe Pool", pluck="name"):
		frappe.db.set_value("Probe Pool", n, "last_allocated_at", None)
	frappe.db.delete("Notification Log", {"document_type": "Probe Release"})
	frappe.db.commit()
	provision.make_pools(
		[
			{"code": "A", "supplier": "Probe Supplier A", "baseline_kg": 10},
			{"code": "B", "supplier": "Probe Supplier B", "baseline_kg": 10},
			{"code": "C", "supplier": "Probe Supplier C", "baseline_kg": 10},
		]
	)
	provision.set_balances(balances)
	for code, qty in seeds:
		http("seed_release", {
			"code": code, "company": "Probe Co", "item_code": "PROBE-STOCK", "qty_kg": qty
		})


def hold(code, qty, op):
	status, raw = http("hold", {
		"cohort_key": f"PC4-{code}",
		"releases": [{"code": code, "company": "Probe Co", "item_code": "PROBE-STOCK", "qty_kg": qty}],
		"operation_key": op,
	})
	print(f"  hold {code} -> http={status} {short(raw)}")
	return status, raw


def backdate(code, seconds=2):
	"""Only the deadline is pre-dated; expiry itself waits for the real scheduler tick."""
	due = now_datetime() - timedelta(seconds=seconds)
	frappe.db.set_value("Probe Release", code, "deadline", due, update_modified=False)
	frappe.db.commit()
	print(f"  {code} deadline set to {due} (naive site clock)")
	return due


def wait_for_expiry(code, timeout=200):
	start = time.time()
	while time.time() - start < timeout:
		# Frappe pins REPEATABLE READ on Postgres, so a poll that keeps the same transaction
		# open would read its own snapshot forever. Commit first, then read.
		frappe.db.commit()
		row = release_row(code)
		if row and row[0]["state"] != "Pending Approval":
			return row[0], datetime.now(timezone.utc)
		time.sleep(1)
	return None, None


def prep():
	print("=== clock / scheduler preconditions ===")
	sysname = frappe.db.get_default("time_zone")
	print(f"  site time_zone default: {sysname} | container local: {datetime.now()} | container UTC: {datetime.now(timezone.utc)}")
	print(f"  frappe now_datetime(): {now_datetime()} | db now() at UTC: {frappe.db.sql('select (now() at time zone %s)', ('UTC',))[0][0]}")
	print(f"  docker date -u: {subprocess.run(['date', '-u', '+%Y-%m-%d %H:%M:%S'], capture_output=True, text=True).stdout.strip()}")
	rows = sjt()
	print(f"  Scheduled Job Type: {rows}")
	if rows:
		row = rows[0]
		if not row["create_log"]:
			frappe.db.set_value("Scheduled Job Type", row["name"], "create_log", 1, update_modified=False)
			frappe.db.commit()
			print("  create_log flipped to 1 (fixture change; gives per-run Start/Complete rows)")
		else:
			print("  create_log already 1")
	from frappe.utils import scheduler as sch

	print(f"  scheduler disabled? {sch.is_scheduler_disabled()} | tick={sch.get_scheduler_tick()}s")
	print(f"  queues: default={get_queue('default').name} depth={get_queue('default').count}")
	job_info("prep")


def idle():
	print("\n=== A. overdue release expires via cron -> default worker, system idle ===")
	reset({"A": 10, "B": 7, "C": 0}, [("E1", 6)])
	hold("E1", 6, "OP-E1")
	before = frappe.db.count("Stock Ledger Entry")
	due = backdate("E1")
	row, seen = wait_for_expiry("E1")
	if not row:
		print("  TIMED OUT waiting for the scheduler to expire E1")
		job_info("idle-timeout")
		return
	print(f"  observed Expired at {seen.isoformat(timespec='milliseconds')}")
	print(f"  due -> stock released = {(seen - to_utc(due)).total_seconds():.2f}s (site clock is {utc_offset()} ahead of UTC)")
	job_info("idle")
	logs = frappe.db.sql(
		"select name, status, creation, modified from `tabScheduled Job Log` order by creation desc limit 2"
	)
	for n, st, c, m in logs:
		print(f"  job log {n} status={st} start={c} complete={m} runtime={(m - c).total_seconds():.2f}s")
	print(f"  release row: {row}")
	print(f"  expiry movements: {moves('expire', 'E1')}  sle {before}->{frappe.db.count('Stock Ledger Entry')}  notifications={notices('E1')}")
	stock("after expiry")


def load():
	print("\n=== B. same expiry with a default-queue backlog ===")
	reset({"A": 10, "B": 7, "C": 0}, [("E2", 6)])
	hold("E2", 6, "OP-E2")
	# Captured after the hold, so the delta below is the expiry movement alone.
	before = frappe.db.count("Stock Ledger Entry")
	q = get_queue("default")
	since = datetime.now(timezone.utc)
	for i in range(10):
		frappe_enqueue(
			"reserve_probe.fixtures.provision.load_job", seconds=6, queue="default", timeout=120
		)
	print(f"  enqueued 10 x pg_sleep(6) jobs; queue depth now {q.count}")
	due = backdate("E2")
	t0 = datetime.now(timezone.utc)
	depths = []
	row = None
	seen = None
	while (datetime.now(timezone.utc) - t0).total_seconds() < 300:
		depths.append(q.count)
		frappe.db.commit()
		r = release_row("E2")
		if r and r[0]["state"] != "Pending Approval":
			row, seen = r[0], datetime.now(timezone.utc)
			break
		time.sleep(2)
	print(f"  depth trace (2s samples): {depths}")
	if not row:
		print("  TIMED OUT under load")
		return
	sle0 = frappe.db.count("Stock Ledger Entry")
	print(f"  due -> released = {(seen - to_utc(due)).total_seconds():.2f}s")
	drains = [j for j in finished_jobs("reserve_probe.fixtures.provision.load_job", since) if j.started_at and j.ended_at]
	if drains:
		drains.sort(key=lambda j: j.started_at)
		first, last = drains[0], drains[-1]
		print(
			f"  backlog: {len(drains)} load jobs, first started {first.started_at}, last ended {last.ended_at}"
			f" -> {(last.ended_at - first.enqueued_at).total_seconds():.1f}s wall"
			f", mean enqueue->start {(sum((j.started_at - j.enqueued_at).total_seconds() for j in drains) / len(drains)):.1f}s"
			f", mean payload {(sum((j.ended_at - j.started_at).total_seconds() for j in drains) / len(drains)):.1f}s (pg_sleep(6))"
		)
	print(f"  observed Expired at {seen.isoformat(timespec='milliseconds')} -> wait after backdate {(seen - t0).total_seconds():.1f}s")
	job_info("load")
	print(f"  release row: {row}  sle {before}->{sle0}  notifications={notices('E2')}")
	stock("after load expiry")


def backlog():
	print("\n=== C. outage recovery: overdue release must not expire; after restart exactly once ===")
	code = sys.argv[2] if len(sys.argv) > 2 else "E3"
	row = release_row(code)
	if not row:
		reset({"A": 10, "B": 7, "C": 0}, [(code, 6)])
		hold(code, 6, f"OP-{code}")
		backdate(code, seconds=0)
		print(f"  {code} armed and overdue; driver may now stop the worker/scheduler container")
		return
	print(f"  release row: {row[0]}")
	job_info("backlog")
	print(f"  queue depth: default={get_queue('default').count}")
	print(f"  hold={len(moves('hold', code))} expire={len(moves('expire', code))} approve={len(moves('approve', code))}"
	      f" notifications={notices(code)} sle={frappe.db.count('Stock Ledger Entry')}")
	print(f"  job logs this run window: {frappe.db.sql('select status, creation, modified from `tabScheduled Job Log` order by creation desc limit 3')}")
	stock("readback")


def verify():
	print("\n=== readback ===")
	print(f"  releases: {frappe.db.get_values('Probe Release', {}, ['name', 'state', 'pool', 'deadline', 'revision'], as_dict=True)}")
	for code in ("E1", "E2", "E3", "E4", "E5"):
		if frappe.db.exists("Probe Release", code):
			print(f"  {code}: hold_moves={len(moves('hold', code))} expire_moves={len(moves('expire', code))} approve_moves={len(moves('approve', code))} notices={notices(code)}")
	job_info("verify")
	print(f"  depth: default={get_queue('default').count} long={get_queue('long').count} short={get_queue('short').count}")
	stock("verify")


def race():
	print("\n=== D. approval vs real expiry race (fires approve the moment the job is enqueued) ===")
	code = sys.argv[2] if len(sys.argv) > 2 else "E4"
	reset({"A": 10, "B": 7, "C": 0}, [(code, 6)])
	hold(code, 6, f"OP-{code}")
	row = sjt()[0]
	rq_id = f"scheduled_job||{row['name']}"
	mode = sys.argv[3] if len(sys.argv) > 3 else "past"
	if mode == "cross":
		# The deadline passes ~0.4 s from now, while the approval storm is already in flight, so
		# a request can be inside its transaction on both sides of the deadline and must collide
		# with the worker's expiry transaction on the pool advisory lock.
		due = now_datetime() + timedelta(seconds=0.4)
		frappe.db.set_value("Probe Release", code, "deadline", due, update_modified=False)
		frappe.db.commit()
		print(f"  {code} deadline set to {due} (passes mid-storm)")
	else:
		backdate(code, seconds=0)
		print(f"  waiting for the scheduler to enqueue {rq_id} ...")
		t0 = time.time()
		while time.time() - t0 < 120:
			if get_job(rq_id):
				break
			time.sleep(0.05)
	def fire(i):
		t = datetime.now(timezone.utc)
		st, rw = http("execute", {"release_code": code, "action": "approve", "operation_key": f"OP-{code}-A{i}"})
		results.append((i, t, st, short(rw)))

	storm = mode in ("storm", "cross")
	results = []
	if storm:
		# eight approvals spread over the tick + run window, so the pool advisory lock is
		# genuinely contended with the worker's expiry transaction.
		ts = [threading.Thread(target=fire, args=(i,)) for i in range(8)]
		for t in ts:
			t.start()
			time.sleep(0.4 if mode == "storm" else 0.12)
		for t in ts:
			t.join()
		for i, t, st, msg in sorted(results):
			print(f"  approve#{i} at {t.strftime('%H:%M:%S.%f')[:-3]}Z -> http={st} {msg[:90]}")
	else:
		fire(0)
		i, t, st, msg = results[0]
		print(f"  approve fired at {t.isoformat(timespec='milliseconds')} -> http={st} {msg[:110]}")
	time.sleep(12)
	frappe.db.commit()
	print(f"  release row: {release_row(code)}")
	print(f"  hold={len(moves('hold', code))} expire={len(moves('expire', code))} approve={len(moves('approve', code))} notices={notices(code)}")
	stock("after race")


def late():
	print("\n=== E. approval after expiry must fail, and re-running expiry must not repeat stock ===")
	code = sys.argv[2] if len(sys.argv) > 2 else "E1"
	before = frappe.db.count("Stock Ledger Entry")
	status, raw = http("execute", {"release_code": code, "action": "approve", "operation_key": f"OP-{code}-LATE"})
	print(f"  late approve -> http={status} {short(raw)}")
	print(f"  second pass: {release_row(code)} sle {before}->{frappe.db.count('Stock Ledger Entry')} notices={notices(code)}")


phase = sys.argv[1] if len(sys.argv) > 1 else "prep"
{"prep": prep, "idle": idle, "load": load, "backlog": backlog, "verify": verify, "race": race, "late": late}[phase]()
