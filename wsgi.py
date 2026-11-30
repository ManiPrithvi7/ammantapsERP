"""WSGI entry for the managed stack: static /assets + /files, and timeouts that a
managed Postgres and Upstash actually need.

Frappe 16's Postgres backend connects with psycopg2 (frappe/database/postgres/
database.py -> psycopg2.connect), NOT psycopg 3 - the v16 image ships psycopg2
2.9.11 and has no `psycopg` module at all. Patching `psycopg` silently does nothing.
"""

import os
import time

# frappe/app.py reads SITES_PATH once at import and resolves the site directory
# against it, so this must be the sites dir itself - not the bench root where this
# module lives. Getting it wrong answers "does not exist" for every request.
os.environ.setdefault(
    "SITES_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "sites")
)

import redis
from redis.backoff import ExponentialBackoff
from redis.retry import Retry

# Upstash closes idle TLS connections and Frappe's clients default to no socket
# timeout, so a stale socket would hang the worker until gunicorn kills it.
_orig_from_url = redis.Redis.from_url.__func__


def _from_url_with_timeouts(cls, url, **kwargs):
    kwargs.setdefault("socket_timeout", 30)
    kwargs.setdefault("socket_connect_timeout", 15)
    kwargs.setdefault("socket_keepalive", True)
    kwargs.setdefault("health_check_interval", 15)
    kwargs.setdefault("retry_on_timeout", True)
    kwargs.setdefault("retry", Retry(ExponentialBackoff(cap=5, base=1), 3))
    return _orig_from_url(cls, url, **kwargs)


redis.Redis.from_url = classmethod(_from_url_with_timeouts)
redis.from_url = redis.Redis.from_url

import psycopg2

# Neon scales idle compute to zero; the first connect after a wake is refused or
# times out, and Frappe surfaces that as a plain 500. It opens a connection per
# request, so there is no pooled session to keep warm and no reconnect-retry.
# Auth and syntax errors are DatabaseError, not OperationalError, so a wrong
# password still fails on the first attempt.
_orig_connect = psycopg2.connect
_WAKE_BACKOFF = (0.5, 1.5)


def _connect_with_wake_retry(*args, **kwargs):
    for attempt in range(len(_WAKE_BACKOFF) + 1):
        try:
            return _orig_connect(*args, **kwargs)
        except psycopg2.OperationalError:
            if attempt >= len(_WAKE_BACKOFF):
                raise
            time.sleep(_WAKE_BACKOFF[attempt])


psycopg2.connect = _connect_with_wake_retry

from frappe.app import application_with_statics

application = application_with_statics()
