# Probe 4 — expiry through the real scheduler and a real queue worker

## Configuration the numbers were taken under

`phase0/compose.yaml` project `rgp`: one `bench schedule` container, one `bench worker
--queue default`, one `--queue short`, one `--queue long`, gunicorn backend 2x4.
`common_site_config.json` carries **both** keys found necessary in E-01:
`scheduler_tick_interval: 60` and `scheduler_interval: 60`; `is_scheduler_disabled()` = False
and `get_scheduler_tick()` = 60 measured over the live process.

The job is the `hooks.scheduler_events` cron row, discovered in DB:

```
Scheduled Job Type 57tbbdvfvl  frequency=Cron  cron_format=* * * * *  stopped=0
```

`Scheduled Job Type.get_queue_name()` (scheduled_job_type.py:184) returns `"long"` only when the
frequency contains *Long* or *Maintenance*, so a `Cron` entry - every minute-granularity job -
runs on the **default** queue, not `long`, with the default queue timeout of 300 s
(`background_jobs.get_queues_timeout`: short/default 300, long 1500).

RQ names are bench-path scoped, not site scoped: `generate_qname()` produced
`home-frappe-frappe-bench:default`, and the dedup key is
`probe.localhost||scheduled_job||57tbbdvfvl` (`create_job_id()`).

`create_log` is **0 by default for a Cron job** (`validate()` only forces it for frequencies
other than All/Cron), so there were no per-run records at all; the harness row was flipped to 1
for this measurement. `Scheduled Job Log` has no start/end columns - the timestamps had to come
from `creation`/`modified` and from RQ's own `enqueued_at`/`started_at`/`ended_at`.

## Clock finding that affects every deadline

```
container local: 2026-12-09 09:05:39 | container UTC: 09:05:39+00:00 | docker date -u: 09:05:39
frappe now_datetime(): 2026-12-09 14:35:39 | db now() at UTC: 09:05:39
```

The site clock is **+05:30** (Asia/Kolkata inherited from System Settings;
`frappe.db.get_default("time_zone")` is None, so it is not visible as a default). All `Datetime`
columns the app writes (`deadline`, `last_allocated_at`) are **naive site-time**, while Postgres
`now()` and every RQ timestamp are UTC-aware. Inside Frappe the comparison is consistent
(`get_datetime(release.deadline) <= now_datetime()`), but any `reserve_governance` code that
mixes a SQL `now()`/`CURRENT_TIMESTAMP` comparison with a stored deadline would be 5 h 30 min
wrong, and changing the site time zone silently reinterprets every existing deadline.

## Phase A - overdue release expires via cron -> worker, system idle

```
hold E1 -> http=200 {'status':'ok','allocation_time':'2026-12-09 14:39:25.348082',
                     'deadline':'2026-12-09 18:39:25.348082','revision':1}   # +4h = SLA_HOURS
E1 deadline set to 2026-12-09 14:39:23.505868
observed Expired at 2026-12-09T09:10:15.552+00:00
due -> stock released = 52.05s
[idle] status=FINISHED origin=home-frappe-frappe-bench:default
       enqueued=09:10:13.691 started=09:10:14.973 ended=09:10:15.343
       enqueue->start = 1.28s   start->end = 0.37s
job log 3d71auev7m status=Complete start=14:40:15.022 complete=14:40:15.341 runtime=0.32s
release row: {'name':'E1','state':'Expired','pool':'A','deadline':None,'revision':2}
expiry movements: (('MAT-STE-2026-00045', 14:40:15.237418),)  sle 66->68  notifications=1
[after expiry] A Available=10 | A Held=64 | B Available=7 | C Available=0
```

Four repetitions: **due → released = 47.05 s, 52.05 s, 57.05 s, 27.02 s**; enqueue → start
0.01-1.28 s; start → end 0.32-0.67 s. Exactly 2 ledger rows (Held −6, Available +6), exactly 1
`Notification Log`, state `Expired`, `deadline` cleared, `revision` 2.

The spread is the tick phase, not jitter: the tick fires on a fixed 60 s cadence, so a release that
becomes overdue just after a tick waits nearly 60 s and one that becomes overdue just before a tick
waits seconds. **The bound, not the mean, is what the SLA has to absorb.**

So on an idle harness the whole latency is the scheduler tick, not the worker: the queue is
never the bottleneck when nothing else is running.

## Phase B - same expiry with a default-queue backlog

```
enqueued 10 x pg_sleep(6) jobs; queue depth now 9
depth trace (2s samples): [9,9,9,9,8,8,8,7,7,7,6,6,6,5,5,10,9,9,9,8,8,8,7,7,7,6,6,6,5,5,5,0]
due -> released = 64.04s
backlog: 10 load jobs, first started 09:17:44.09, last ended 09:18:44.56 -> 60.5s wall,
         mean enqueue->start 27.2s, mean payload 6.0s (pg_sleep(6))
[load] enqueued=09:18:13.841 started=09:18:44.573 ended=09:18:44.921
       enqueue->start = 30.73s   start->end = 0.35s
release row: {'name':'E2','state':'Expired','pool':'A','deadline':None,'revision':2}  notifications=1
```

Decomposition of the 64 s: **31.7 s waiting for the tick + 30.7 s head-of-line blocking behind
the backlog + 0.35 s executing**. A single `bench worker` process is RQ concurrency 1
(no `concurrency` is set anywhere in `frappe.commands.utils` / `bench_helper`), so jobs are
strictly serialized and the expiry job waits its FIFO turn.

A repetition of the same experiment measured due → released 64.03 s again, but with
enqueue → start only **2.93 s**: by the time that tick fired the backlog had almost drained. The
two contributions are independent - the tick adds up to 60 s, the queue adds
(jobs ahead) x (their runtime) - and only the second one grows with traffic.

Throughput measured from RQ's own timestamps: 10 jobs of `pg_sleep(6)` drained in 60.5 s, i.e.
~0.05 s of per-job overhead on top of the payload - the worker does not re-bootstrap the site
expensively, the queue is simply single-threaded.

The trace also shows the **platform burst**: `5 -> 10` mid-sample (and `9 -> 21` in an earlier
sample of the same experiment) at a minute boundary, without my doing anything. The site carries
79 `Scheduled Job Type` rows, of which these land on the *same default queue*:

```
('All','' ,4)  ('Cron','0/5 * * * *',1)  ('Cron','0/10 * * * *',1)  ('Cron','0/15 * * * *',7)
('Cron','0/30 * * * *',1)  ('Cron','30 * * * *',1)  ('Cron','* * * * *',1)   # <- reserve
```

plus 15 `Hourly Maintenance` and 36 `Daily Maintenance` rows, which per the same function go to
`long` rather than `default`. At the top of the hour, `Scheduled Job Log` recorded **17 distinct
job types in one minute**.
`frappe.email.queue.flush`, `frappe.email.queue.retry_sending_emails`, `frappe.monitor.flush` and
`google_calendar.sync` are the four `All` jobs that share `default` with the reserve sweep, and
they are due on exactly the same boundary as a `* * * * *` cron.

## Phase C - worker container stopped, then restarted

```
docker stop rgp-worker_default-1   (E3 armed and overdue at 14:49:04)
E3: [{'state':'Pending Approval','pool':'A','deadline':14:49:04.858617,'revision':1}]
sle: 94  notices: 0
depth: 9 deferred: 0 started: 0 scheduled_registry: 0
our job: ('JobStatus.QUEUED', enqueued=09:19:13.858, started=None)
SJT last_execution: 14:48:44 | py now: 14:51:04
# rgp-scheduler-1 sites/probe.localhost/logs/scheduler.log
09:20:13 ERROR scheduler Skipped queueing reserve_probe.probe.engine.expire_due because it was found in queue for probe.localhost
09:20:13 ERROR scheduler Skipped queueing frappe.email.queue.flush because it was found in queue ...

docker start rgp-worker_default-1
release row: {'name':'E3','state':'Expired','pool':'A','deadline':None,'revision':2}
[backlog] enqueued=09:19:13.858 started=09:21:14.020 ended=09:21:14.394 -> enqueue->start = 120.16s
hold=1 expire=1 approve=0 notifications=1 sle=96
[after restart] A Available=10 | A Held=64
```

Three conclusions:

1. **The pending intent survives** - the job sits in Redis (`QUEUED`) and the deadline is not
   lost; the release is recovered exactly once when a worker returns, with one movement and one
   notification.
2. **Missed ticks do not stack**: the deterministic `job_id` makes every later tick log
   "Skipped queueing ... found in queue". Confirms E-01 #4 empirically.
3. **`last_execution` is not an enqueue marker** - it stayed frozen at 14:48:44 for the whole
   outage because `update_scheduler_log()` stamps it at job *start*. Alerting on staleness must
   therefore use it as "last time work actually began", not "last time it was queued".

## Phase C2 - scheduler container stopped, then restarted

```
docker stop rgp-scheduler-1 (~09:25:25Z; E7 armed overdue at 14:55:28)
after 70s:  E7 state=Pending Approval, expire=0, notices=0, queue depth=0
            last job log rows: 14:55:14 / 14:54:14 / 14:53:14      <- nothing new
docker start rgp-scheduler-1
after 75s:  [backlog] enqueued=09:28:07.390 started=09:28:07.567 ended=09:28:07.929
            hold=1 expire=1 approve=0 notifications=1 sle=118
            A Available=10 (was 4)
```

With the enqueuer itself gone, **nothing is queued at all** - no row, no retry, no backfill:
after a 130 s outage only **one** run happened (09:28:07), not two or three, and the tick phase
moved from the `:13` boundary to `:07` because the loop is relative to process start. Late
expiry is the failure mode of a dead scheduler; lost stock movement is not.

## Phase D - approval versus real expiry: one outcome, both directions

*D1 - approvals fired after the deadline (tick had not even run yet):*

```
E5 deadline 14:52:59.483 (already past)
approve#0 09:22:59.489Z -> http=500 ProbeError: E5 is past its deadline
... #1..#7 every 0.4s -> same rejection
then the tick: enqueued=09:23:13.939 started=09:23:14.452 ended=09:23:14.810
readback: hold=1 expire=1 approve=0 notices=1  state=Expired revision=2
```

*D2 - deadline passed *during* an 8-request storm, so requests straddle it:*

```
E6 deadline set to 14:54:11.263345 (0.4s ahead of the storm)
approve#0 09:24:10.864Z -> http=200 {'state':'Committed','revision':2, native_refs MAT-STE-2026-00068}
approve#1..#7 (every 0.12s) -> http=500 ProbeError: E6 is Committed
readback for this run: hold=1 expire=0 approve=1 notices=0, state=Committed
```

The 09:24:13 expiry tick then ran and **skipped** the committed release
(`expire_one` re-reads after taking the advisory pool lock, `engine.py:357-363`).

So the invariant holds in both directions, and it does **not** depend on scheduler promptness:
`approve` refuses any release whose deadline has already passed (guard at `engine.py:351`), and
the expiry job refuses any release that is no longer `Pending Approval`. A held release cannot
be both committed and expired; the pool lock serializes the two transactions rather than letting
them interleave.

## Phase E - late approval after expiry

```
late approve -> http=500 ProbeError: E5 is Expired
second pass: [{'name':'E5','state':'Expired','pool':'A','deadline':None,'revision':2}] sle 104->104 notices=1
```

Rejected, no revision bump, no ledger row, no second notification.

## Two schedulers on separate filesystems - correction to E-01 #5

E-01 predicted that a second `bench schedule` on a different container (its own
`config/scheduler_process` file lock) would double-enqueue. Measured instead, with a second
scheduler running inside `rgp-bench-1` for ~115 s alongside `rgp-scheduler-1`:

```
reserve job log rows: 14:58:07 / 14:59:07 / 15:00:08          <- one per minute, not two
E8: Expired  hold=1 expire=1 notices=1
```

`Scheduled Job Type.rq_job_id` (`scheduled_job||<name>`) is passed as RQ's `job_id`, and RQ
refuses to place the same job id twice, so the dedup happens at the queue rather than at the
file lock. **Two concurrent schedulers do not double-post stock.** They do still duplicate the
*enqueue attempts* and any non-deterministic `frappe.enqueue()` call made outside that path, so
single-instance scheduler remains the right operating rule - but the specific "double-enqueue"
risk in E-01 #5 is refuted for `hooks.scheduler_events` jobs.

## Bugs found in my own probe tooling while measuring this

Recording these because they initially produced wrong readbacks:

- `Stock Entry` has no `remark` field in ERPNext 16 - it is `remarks`. `engine._stock_entry()`
  set `entry.remark`, which Frappe silently accepted and never persisted, so every movement
  attribution query returned nothing and the first expiry run looked like it had produced no
  Stock Entry at all. Fixed in `engine.py:98`; the numbers above are post-fix.
- `rq.Job` in this env exposes `ended_at`, not `end_date`.
- Polling the release from an open Frappe transaction never saw the worker's commit, because
  Frappe pins REPEATABLE READ (E-07): the poll loop has to `frappe.db.commit()` between reads.
- `Frappe.enqueue()` returns a tuple, not a Job; the backlog statistics had to be read from the
  queue's `FinishedJobRegistry` filtered on `job.kwargs["method"]` (every Frappe job's
  `func_name` is the wrapper `frappe.utils.background_jobs.execute_job`).

## What §7.4 asks and what it now costs

| Clause | Result |
| --- | --- |
| Expiry through the real scheduler + independent worker | PASS - cron row enqueued by `bench schedule`, executed by `bench worker --queue default` |
| Enqueue/start/release lag, idle | enqueue→start 0.01-1.28 s, run 0.32-0.67 s, **due→released 47-57 s** |
| Enqueue/start/release lag, load | enqueue→start **30.73 s**, run 0.35 s, due→released **64.04 s** behind a 10-job backlog |
| Restart recovery (worker) | PASS - job survives 120 s in Redis, expires once, one notification, stock restored |
| Restart recovery (scheduler) | PASS with a caveat - no backfill of missed ticks; expiry is only as late as the outage |
| Approval/expiry race | PASS both directions - late approval rejected, expiry skips a committed release |
| Durable notification intent | PASS for the in-transaction case - `Notification Log` written in the expiry transaction and never repeated |
| Notification intent surviving a *lost* enqueue | NOT COVERED by the probe app - there is no outbox row; recovery relies on the release still being `Pending Approval` with its deadline. A real outbox/latch model must be probed in Phase 1, and `expire_due`'s per-release `frappe.db.commit()` is what makes re-running it safe |

**SLA consequence.** The four-hour deadline is a business promise; the *stock* stays blocked until
`deadline + tick + queue wait + run`. With the harness's own numbers the worst measured over-run
was 64 s, all of it tick + backlog, and the backlog is shared with Frappe/ERPNext's own
per-minute and per-15-minute jobs on the same single-concurrency `default` queue. Two levers
follow: keep the sweep cheap and chunked (the `default` queue kills a job at 300 s), and never let
the sweep be the only protection - the request-time deadline guard already makes late approvals
impossible, which is why a slow worker costs blocked stock but never a wrong hold.
