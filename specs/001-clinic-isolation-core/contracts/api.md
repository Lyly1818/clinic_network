# Contract: `clinic_network.api` v1.1

v1.1 adds `has_feature` (ADR-005 §1-2, specs/034-solo-plans). It is additive: v1 callers are
unchanged.

The only module other apps may import (constitution III). Version: tied to the app's major
version; any change below is a breaking change → major version + ADR.

| Function | Signature | Behaviour |
| --- | --- | --- |
| `current_clinic` | `() -> str \| None` | Company of the current request's verified domain; outside a request, the acting user's clinic if they are a clinic member; else `None`. |
| `assert_same_clinic` | `(doc) -> None` | Raises `frappe.PermissionError` if `doc.company` is set and differs from `current_clinic()`, unless inside `cross_clinic`. No-op when there is no current clinic. |
| `encrypt` | `(text: str \| None, company: str) -> str \| None` | Returns `enc:v1:`-prefixed ciphertext bound to `company`. Empty or already-encrypted input is returned unchanged. Raises `frappe.ValidationError` if no master key or no data key. |
| `decrypt` | `(value: str \| None, company: str) -> str \| None` | Inverse of `encrypt`. Non-prefixed input is returned unchanged. Raises `ClinicDecryptionError` (subclass of `frappe.ValidationError`) when the value belongs to another clinic or was tampered with. |
| `log_access` | `(doc, action: str, reason: str \| None = None) -> None` | Queues one Clinic Audit Log row (company from `doc`, user, ip, doctype, name, patient if the doc has one). `action` ∈ read, print, export, api_read, cross_clinic. Never raises into the caller's request for queueing failures. |
| `registered_modules` | `(company: str) -> list[dict]` | One dict per `clinic_modules` hook entry: `{name, label, is_active, active: bool}`. |
| `cross_clinic` | `(reason: str)` context manager | Logs a Cross Clinic Access Log row (user, reason, calling function), then lifts clinic filtering for the block; nested use is allowed; filtering is restored on exit, including on exceptions. Empty reason raises. |
| `same_clinic_query` | `(user=None, doctype=None) -> str` | Re-export for clinical apps that register explicit per-DocType hooks. |
| `same_clinic_has_permission` | `(doc, ptype=None, user=None) -> bool` | Re-export, as above. |
| `ClinicDecryptionError` | exception class | See `decrypt`. |
| `has_feature` (v1.1) | `(company: str, feature: str) -> bool` | Whether the clinic's plan includes `feature`, read from its plan row through `Clinic Account.plan_code`. Features: `directory_profile`, `booking_page`, `messaging`, `reminders`, `checkins`, `clinical_records`; any other name raises `ValueError` (adding one is a minor version). A clinic member (or a support grant) may ask only about `current_clinic()`; Guest and users without a clinic only about `directory_profile` and `booking_page`; Administrator, jobs, `cross_clinic` and platform users about any clinic. Otherwise `frappe.PermissionError`. A Company without a Clinic Account → `False`; an account without a readable plan row → `False` and an Error Log; a site that hosts no clinics → `True`. Lifecycle isn't considered. Cached per request or job. |
