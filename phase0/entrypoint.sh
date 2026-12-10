#!/bin/bash
# Race-safe replacement for the upstream Frappe image entrypoint.
#
# The upstream entrypoint does:
#
#     rm -rf "$ASSETS_PATH"
#     ln -s "$BAKED_PATH" "$ASSETS_PATH"
#
# That is NOT safe when several containers share the `sites` volume and start
# at the same time, which is exactly what `docker compose up -d` does on this
# stack (backend + scheduler + 3 workers all run this entrypoint against one
# shared volume).
#
# Why it breaks: `ln -s TARGET LINK` treats an existing symlink-to-directory
# as a directory, so it creates `LINK/basename(TARGET)` - it writes a
# self-referential `assets/assets` symlink into the baked assets tree instead
# of replacing the link. Two containers racing therefore produce one of two
# outcomes:
#
#   * the second `ln` fails with
#       ln: failed to create symbolic link '.../sites/assets/assets': File exists
#     and because the script runs under `set -e` the container exits 1 and
#     never starts; or
#   * the second `ln` succeeds and leaves the self-referential symlink behind,
#     which turns the NEXT concurrent start into case 1.
#
# Measured on this stack (2026-12-10): the scheduler and worker_default
# containers raced, worker_default died with exit code 1, and the `default`
# queue stopped draining - which silently stalls the reserve expiry SLA rather
# than failing loudly.
#
# The fix: build the link under a private temporary name and move it into
# place with rename(2). rename() replaces an existing symlink atomically and
# never dereferences it, so N containers can start concurrently against one
# shared volume without racing each other, and the link is never momentarily
# absent.
#
# Behaviour is otherwise identical to the upstream entrypoint: same paths, same
# `umask`, same `exec "$@"`.
set -e

umask 0002

ASSETS_PATH="/home/frappe/frappe-bench/sites/assets"
BAKED_PATH="/home/frappe/frappe-bench/assets"

echo "Linking fresh assets to volume..."
mkdir -p "$(dirname "$ASSETS_PATH")"

# A real directory here (as opposed to a symlink) can only come from a volume
# that was populated by something other than this entrypoint. Clear it once;
# after this the path is always a symlink, so the rename below is the only
# operation that matters and it is race-free.
if [ -d "$ASSETS_PATH" ] && [ ! -L "$ASSETS_PATH" ]; then
	rm -rf "$ASSETS_PATH"
fi

tmp_dir="$(mktemp -d)"
ln -s "$BAKED_PATH" "$tmp_dir/assets"
mv -Tf "$tmp_dir/assets" "$ASSETS_PATH"
rmdir "$tmp_dir"

exec "$@"
