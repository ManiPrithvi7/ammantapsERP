# ERPNext on managed services only.
#
# Base image is the stable release: frappe/erpnext:v16.9.1 carries Frappe 16.11.0,
# whose Postgres backend is complete (frappe/database/postgres/{database,schema,
# setup_db}.py + framework_postgres.sql, psycopg2 2.9.11). No develop build is
# needed. Frappe still prints "PostgreSQL support is currently in development and
# considered experimental" on every new-site - that is a maturity caveat printed by
# frappe/commands/site.py, not a version gate.
FROM frappe/erpnext:v16.9.1

# The image runs as uid 1000 (frappe) and has no ENTRYPOINT; its CMD is a bare
# gunicorn. Both are replaced so the sites directory can be rebuilt from env.
COPY --chown=1000:1000 entrypoint.sh wsgi.py /home/frappe/frappe-bench/

RUN chmod +x /home/frappe/frappe-bench/entrypoint.sh

WORKDIR /home/frappe/frappe-bench
USER 1000

EXPOSE 8000

ENTRYPOINT ["/home/frappe/frappe-bench/entrypoint.sh"]
CMD ["serve"]
