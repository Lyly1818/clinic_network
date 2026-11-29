"""Support access grants (spec 3.5, 5.1, 7; specs/008-support-access/contracts/support-access.md)."""

clinic_scope = {"platform": ["Support Access Grant"]}

# Every request under a grant is logged (the sign-in too: auth_hooks run on a login request once it
# has succeeded), before the other parts' checks run (parts merge alphabetically), so requests they
# refuse are in the clinic's audit trail too.
auth_hooks = ["clinic_network.support_access.log_request"]
# A grant is read-only: the request after the log runs in a read-only transaction, ended here; the
# permission check leaves only reading.
after_request = ["clinic_network.support_access.end_read_only"]
has_permission = {"*": "clinic_network.support_access.has_permission"}

_CHANGED = "clinic_network.support_access.clear_cache"
doc_events = {
	"Support Access Grant": {"after_insert": _CHANGED, "on_update": _CHANGED},
	# approver or support user's roles, membership or account changed: re-check this request
	"User": {"on_update": _CHANGED},
	"User Permission": {"after_insert": _CHANGED, "on_update": _CHANGED, "on_trash": _CHANGED},
}

scheduler_events = {"hourly": ["clinic_network.support_access.expire_grants"]}

# the support role (a dedicated support account holds it; it is not a platform role)
after_install = "clinic_network.support_access.ensure_role"
after_migrate = "clinic_network.support_access.ensure_role"
