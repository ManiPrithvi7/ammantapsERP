# e-01: Scheduler tick and frequency granularity (Frappe 16.11.0)

Measured by reading `/home/frappe/frappe-bench/apps/frappe/frappe/utils/scheduler.py`
and `frappe/core/doctype/scheduled_job_type/scheduled_job_type.py` inside
`rgp-bench-1` (image `rgp-bench:local`, derived from
`frappe/erpnext@sha256:c4c18c8126da2a6058b76c9be4b79953b995ed5ce204724e55cd2d13317eefed`).
Captured 2026-12-09.

## Findings

1. **There is no minutely scheduler bucket.**
   `Scheduled Job Type.frequency` options are exactly:
   `All, Hourly, Hourly Long, Hourly Maintenance, Daily, Daily Long, Daily Maintenance,
   Weekly, Weekly Long, Monthly, Monthly Long, Cron, Yearly, Annual`.
   A minute-granularity job must therefore use `Cron` with `* * * * *`, or `All`.

2. **The scheduler process wakes every 4 minutes by default, not every minute.**
   `DEFAULT_SCHEDULER_TICK = 4 * 60` and
   `get_scheduler_tick() = cint(conf.scheduler_tick_interval) or DEFAULT_SCHEDULER_TICK`.
   `start_scheduler()` loops `time.sleep(sleep_duration(tick))`, so *nothing* is
   enqueued more often than the tick, whatever the cron expression says.

3. **Two different config keys govern the same interval.**
   - `scheduler_tick_interval` -> the process wake (scheduler.py `get_scheduler_tick`)
   - `scheduler_interval`      -> the `"All"` frequency cron, via
     `CRON_MAP["All"] = f"*/{(frappe.get_conf().scheduler_interval or 240) // 60} * * * *"`

   Setting only `scheduler_tick_interval: 60` makes the process wake every 60 s while an
   `All` job is still only due every 4 minutes. Sub-minute behaviour requires **both**
   keys set to 60. This is precisely the handoff's warning that cron alone does not
   ensure minute execution.

4. **Enqueue is deduplicated and can be silently skipped.**
   `Scheduled Job Type.enqueue()` skips with a log line
   `"Skipped queueing {method} because it was found in queue"` when
   `is_job_in_queue(rq_job_id)` is true, where `rq_job_id = f"scheduled_job||{name}"`.
   `get_next_execution()` uses `croniter.get_next(start_time=last_execution)`, so a
   missed tick is *not* replayed as N back-to-back runs; it is simply one run late.

5. **The scheduler is single-instance per bench via a file lock**, not a DB lock:
   `FileLock(<bench>/config/scheduler_process)`, `lock.acquire(blocking=False)`.
   On the harness the `config/` directory is container-local while `sites/` is a shared
   volume, so exactly one scheduler container is required; two schedulers on separate
   filesystems would both acquire their own lock and double-enqueue.

6. **Enqueueing is additionally gated by activity.** `enqueue_events()` returns early
   unless `schedule_jobs_based_on_activity()`, which is `redis_cache`d with a 1 h TTL.
   `is_dormant()` only ever returns True on Frappe Cloud, so self-hosted sites are
   treated as active - but the 1 h Redis cache means the gate is evaluated at most
   hourly, which must be considered when measuring first-run latency after a restart.

## Consequences for the design

- UAT 5's "releases through the real scheduler/worker" is achievable, but the worst-case
  release latency is `scheduler_tick + queue wait + job runtime`, not one minute. The
  production SLA must be stated as a budget across those three, and the four-hour approval
  deadline must be evaluated server-side against the deadline itself (which the engine
  does), not against scheduler promptness.
- `hooks.scheduler_events` is still the supported way to declare the job: a dict value is
  treated as cron formats, a list value as a frequency name
  (`insert_events` -> `insert_cron_jobs` / `insert_event_jobs`).
- A `Cron`-frequency job is only created if `frappe.get_attr(event)` resolves at migrate
  time; a bad dotted path is swallowed with a yellow console warning, so the presence of
  the `Scheduled Job Type` row must be asserted rather than assumed.
