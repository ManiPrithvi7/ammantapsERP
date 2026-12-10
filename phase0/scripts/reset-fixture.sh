#!/usr/bin/env bash
# Reset the probe fixture to a known state, in-process.
#
#   scripts/reset-fixture.sh
#
# Clears every probe stock movement and probe document, then re-seeds the three pools:
# A = 10 kg, B = 7 kg, C = 0 kg. Leaves masters in place.
set -euo pipefail
cd "$(dirname "$0")/.."
exec ./scripts/px.sh <<'PY'
from reserve_probe.fixtures import provision
print(provision.reset())
print(provision.make_pools([
    {"code": "A", "supplier": "Probe Supplier A", "baseline_kg": 10},
    {"code": "B", "supplier": "Probe Supplier B", "baseline_kg": 10},
    {"code": "C", "supplier": "Probe Supplier C", "baseline_kg": 10},
]))
print(provision.set_balances({"A": 10, "B": 7, "C": 0}))
PY
