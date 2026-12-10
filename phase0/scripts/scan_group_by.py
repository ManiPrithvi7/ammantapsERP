"""Scan every app source for the blocker-F class: a GROUP BY whose SELECT list
contains columns that are not grouped and are not aggregated.

Frappe's `frappe.db.get_all(..., fields=[...], group_by="a, b")` emits
`SELECT <fields> ... GROUP BY a, b`. On MariaDB (without ONLY_FULL_GROUP_BY)
the ungrouped columns are accepted and an arbitrary row of each group supplies
their values. On PostgreSQL the statement is rejected with

    GroupingError: column "tabX.y" must appear in the GROUP BY clause
                    or be used in an aggregate function

The scanner is deliberately conservative: it reports only calls whose selected
fields are plain column references (no aggregate function call, no `as` alias on
an expression), so a caller that already aggregates is not a hit.
"""
import ast
import pathlib
import sys

BENCH = pathlib.Path("/home/frappe/frappe-bench/apps")
APPS = ["frappe", "erpnext", "india_compliance"]
SKIP = {"test", "tests", "node_modules", "__pycache__", ".git", "public", "templates"}


def is_plain_field(expr):
	"""True for `name`, `table.name` - false for `sum(x)`, `count(*)`, `x as y`."""
	if isinstance(expr, ast.Name):
		return True
	if isinstance(expr, ast.Attribute):
		return True
	return False


def field_names(field_expr):
	"""The set of column names a `fields=[...]` entry refers to."""
	names = set()
	for node in ast.walk(field_expr):
		if isinstance(node, ast.Name):
			names.add(node.id)
		elif isinstance(node, ast.Attribute):
			names.add(node.attr)
	return names


def literal_strings(node):
	out = []
	for sub in ast.walk(node):
		if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
			out.append(sub.value)
	return out


def scan_file(path):
	hits = []
	try:
		src = path.read_text(encoding="utf-8", errors="replace")
		tree = ast.parse(src)
	except (SyntaxError, OSError):
		return hits

	for node in ast.walk(tree):
		if not isinstance(node, ast.Call):
			continue
		func = node.func
		name = None
		if isinstance(func, ast.Attribute):
			name = func.attr
		elif isinstance(func, ast.Name):
			name = func.id
		if name not in ("get_all", "get_list"):
			continue

		kwargs = {kw.arg: kw.value for kw in node.keywords if kw.arg}
		group_by = kwargs.get("group_by")
		fields = kwargs.get("fields")
		if group_by is None or fields is None:
			continue
		if not isinstance(group_by, ast.Constant) or not isinstance(group_by.value, str):
			continue
		if not isinstance(fields, (ast.List, ast.Tuple)):
			continue

		grouped = {g.strip().strip('"').strip("`") for g in group_by.value.split(",") if g.strip()}
		selected = []
		for elt in fields.elts:
			if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
				text = elt.value
				# "sum(amount) as total" / "count(name)" carry an aggregate: skip.
				if "(" in text:
					continue
				base = text.split(" as ")[0].strip()
				base = base.split(".")[-1]
				selected.append(base)
			elif is_plain_field(elt):
				selected.append(elt.attr if isinstance(elt, ast.Attribute) else elt.id)
			else:
				selected.append(None)

		ungrouped = sorted({s for s in selected if s and s not in grouped})
		if ungrouped:
			hits.append(
				{
					"file": str(path.relative_to(BENCH)),
					"line": node.lineno,
					"group_by": group_by.value,
					"selected": [s for s in selected if s],
					"ungrouped": ungrouped,
				}
			)
	return hits


def main():
	all_hits = []
	for app in APPS:
		app_dir = BENCH / app
		if not app_dir.exists():
			continue
		for path in sorted(app_dir.rglob("*.py")):
			if any(part in SKIP for part in path.parts):
				continue
			all_hits.extend(scan_file(path))

	for hit in all_hits:
		print(
			f"{hit['file']}:{hit['line']}  group_by=({hit['group_by']})  "
			f"ungrouped={hit['ungrouped']}  selected={hit['selected']}"
		)
	print(f"\nTOTAL {len(all_hits)} candidate(s)", file=sys.stderr)
	return 0


sys.exit(main())
