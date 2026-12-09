#!/usr/bin/env bash
# Run a python snippet inside the harness bench with the site already bound.
#
#   scripts/px.sh <<'PY'
#   print(frappe.db.sql("select count(*) from `tabDocType`")[0][0])
#   PY
#
# bench execute cannot do this: it eval()s the dotted path in a namespace holding only
# already-imported modules, so a freshly added app raises NameError.
set -euo pipefail
exec docker exec -i rgp-bench-1 bash -c \
  'cd /home/frappe/frappe-bench/sites && exec /home/frappe/frappe-bench/env/bin/python -c '"'"'
import sys
import frappe

site = sys.argv[1]
frappe.init(site=site)
frappe.connect()
frappe.set_user("Administrator")
exec(compile(sys.stdin.read(), "<probe>", "exec"))
'"'"' "${RGP_SITE:-probe.localhost}"'
