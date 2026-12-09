# Probe 1b — what the §6 error contract actually gets on Frappe 16.11.0

§6 fixes a BFF mapping (`UNAUTHENTICATED`→401 … `RETRYABLE_CONFLICT`→409 …) and says "native
Frappe exception HTTP codes may differ: require machine-code mapping and sanitize internals".
Measured against the live gunicorn tier (`reserve_probe.probe.api.error_contract`, site
`probe.localhost`, `developer_mode` absent from `site_config.json` → off).

## Raise style → what the client receives

| Raised by the handler | HTTP | Body |
|---|---|---|
| custom `class ProbeError(Exception)` carrying `code="STALE_REVISION", http=409` | **500** | JSON, full traceback |
| `frappe.ValidationError` | **417** | JSON + `_server_messages` |
| `frappe.PermissionError` | 403 | JSON |
| `frappe.AuthenticationError` | 401 | JSON |
| `frappe.DoesNotExistError` | **404** | JSON, `{"exc_type":"DoesNotExistError"}` only |
| `frappe.local.response["http_status_code"] = 409` then **return** | **409** | JSON envelope |
| `frappe.local.response["http_status_code"] = 409` then **raise** | **500** | status discarded |
| unhandled exception inside a transaction that already aborted | **500** | **`<html>Internal Server Error</html>`** |

## Consequences

1. **An app-defined exception cannot carry an HTTP status.** The `http` attribute is inert;
   every custom class is a 500. To produce the §6 codes the implementation must either use
   the matching `frappe.exceptions` class (and accept `ValidationError` → 417, which is not in
   the §6 table at all) or catch its own error at the boundary and
   `frappe.local.response["http_status_code"] = …` **before returning normally**. Raising after
   setting the status loses it.
2. **`DoesNotExistError` is the only case that already matches** §6's "NOT_FOUND (including
   hidden resources) → 404", and it is body-less, which satisfies "hide unauthorized names".
3. **Tracebacks leak to the client by default.** Even with `developer_mode` off, a failed
   whitelisted call returns `exc` containing the whole Python stack with repo-relative paths
   (`apps/reserve_probe/reserve_probe/probe/engine.py`, line numbers, the raise statement) and
   `exception` with the message. §6's "sanitize internals" is therefore not optional hardening:
   the platform ships the internals.
4. **The worst case is unmappable.** When a statement fails inside an already-aborted
   transaction, Frappe emits a 141-byte **HTML** 500 with no JSON at all (measured in E-07).
   A BFF cannot read a machine code from that; it can only treat "500 + non-JSON" as
   `UNAVAILABLE`/retryable, which is exactly the classification §5 warns against doing blind.
5. Guest access to a `@frappe.whitelist()` function is refused with 403 whose message reads
   *"… is not whitelisted"*, i.e. the wording for a different condition; the status is right,
   the text is misleading for a support path.

## Auth finding worth carrying into Phase 1

`Authorization: token <key>:<secret>` worked, then **stopped working (401) after the User
document was re-saved** for an unrelated reason (promoting it to System User). Readback showed
`tabUser.api_key` still set while **`__Auth` had zero rows** — the Fernet-encrypted api_secret
was dropped by the document write. Restoring it required re-running
`frappe.utils.password.set_encrypted_password`.

For the handoff this means §5's "keys stay server-side, one pair works from every stack" needs
an explicit invariant: **any Document-level save of `User` must be followed by an `__Auth`
existence check**, otherwise a routine Desk edit silently revokes a service account's API
secret while `api_key` still looks valid, and the caller sees only 401. `entrypoint.sh`'s
`set-api-key` mode is already idempotent for exactly this reason; the Phase 1 membership sync
(`sync_membership`) needs the same property.
