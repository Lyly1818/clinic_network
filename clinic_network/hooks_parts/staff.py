"""Clinic staff invites (spec 3.1, 3.2, 3.4, 4.2, 7; specs/011-staff-invites)."""

clinic_scope = {"direct": ["Clinic Staff Invite"]}

# A disabled clinic member is refused on every request, whatever the credential.
auth_hooks = ["clinic_network.staff.check_request"]
# ... and every background job they queued before they were disabled.
before_job = ["clinic_network.staff.check_job"]

scheduler_events = {"daily": ["clinic_network.staff.expire_invites"]}

# A member's own User document: shared only with themselves; re-enabled only by the platform; its
# password set only by the member or the platform.
doc_events = {
	"DocShare": {"validate": "clinic_network.staff.validate_user_share"},
	"User": {"before_validate": "clinic_network.staff.guard_member_account"},
}

# A clinical app lets clinic admins give its roles through clinic_network.staff (contracts/staff.md);
# each is still checked like the allowlist's:
# clinic_staff_roles = ["<role>"]
