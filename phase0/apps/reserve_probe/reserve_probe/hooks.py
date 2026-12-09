app_name = "reserve_probe"
app_title = "Reserve Probe"
app_publisher = "ammantapsERP phase0"
app_description = "Throwaway feasibility probe - not the reserve_governance deliverable"
app_version = "0.0.1"
required_apps = ["erpnext"]

# Phase 0 only: the handoff's expiry probe must run through the real scheduler and an
# independent worker rather than a mocked timer. "All" frequency would inherit
# conf.scheduler_interval, so cron is pinned explicitly and the tick is set in
# common_site_config.json (see results/e-01-scheduler-tick.md).
scheduler_events = {
	"cron": {
		"* * * * *": [
			"reserve_probe.probe.engine.expire_due",
		],
	},
}
