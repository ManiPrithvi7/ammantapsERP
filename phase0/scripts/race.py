# Phase 0 probe 2: two genuinely independent clients, one shared pool.
#
# Runs inside rgp-bench-1 and talks to the gunicorn tier over HTTP, so the two requests land
# on separate worker processes with separate database transactions - the only way to exercise
# the multiprocess race s7.2 asks for. Threading.Barrier releases both at the same instant.
# Raw status + body length are kept because a failed Frappe 500 can carry no JSON at all, and
# "what does the BFF actually receive" is part of the question.
import json
import threading
import urllib.error
import urllib.request

BASE = "http://backend:8000/api/method/reserve_probe.probe.api"
TOKEN = open("/tmp/probe_api_token").read().strip()
SECRET = open("/tmp/probe_api_secret").read().strip()
HOST = "probe.localhost"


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


def hold(cohort, release, operation_key):
	return call("hold", {
		"cohort_key": cohort,
		"releases": [{"code": release, "company": "Probe Co", "item_code": "PROBE-STOCK", "qty_kg": 7}],
		"operation_key": operation_key,
	})


def race(tag, pairs):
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

	for op, (status, raw) in sorted(out.items()):
		try:
			msg = json.loads(raw).get("message")
			brief = f"cohort={msg.get('cohort_key')} refs={[r['name'] for r in msg.get('native_refs', [])]}"
		except Exception:
			brief = f"RAW[{len(raw)}]={raw[:400]!r}"
		print(f"{tag} {op}: http={status} {brief}")
	return out


def main():
	for code in ("R5", "R6"):
		print("seed", code, call("seed_release", {
			"code": code, "company": "Probe Co", "item_code": "PROBE-STOCK", "qty_kg": 7
		}))

	results = {}
	for attempt in range(1, int(__import__("os").environ.get("RACE_ATTEMPTS", "1")) + 1):
		results[f"attempt{attempt}"] = race(
			f"[attempt {attempt}]",
			[("P5", "R5", f"OP5-{attempt}"), ("P6", "R6", f"OP6-{attempt}")],
		)

	# One retry of everything that came back non-200, with the same operation key.
	retried = {}
	for attempt, pairs in results.items():
		for op, (status, _) in pairs.items():
			if status != 200:
				cohort, release = ("P5", "R5") if op.startswith("OP5") else ("P6", "R6")
				# the first attempt may actually have committed, so re-derive the release
				retried[op] = hold(cohort, release, op)
				print(f"retry {op}: http={retried[op][0]} body[:120]={retried[op][1][:120]}")


main()
