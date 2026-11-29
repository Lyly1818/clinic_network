"""Remove shares of clinic members' User documents made before staff.validate_user_share (specs/011,
review of PR #17).

A share of a member's own User document gives write on `enabled` and the password. From now on
they are refused, except Frappe's self-share; this patch removes the ones already there. The User
guard (staff.guard_member_account) already blocks the dangerous writes through them. On a site
without clinics it does nothing.
"""

import frappe

from clinic_network import tenancy


def execute():
	if not tenancy.clinic_companies():
		return
	shares = frappe.get_all(
		"DocShare", filters={"share_doctype": "User"}, fields=["name", "user", "share_name", "everyone"]
	)
	others = [
		s.name
		for s in shares
		if (s.user != s.share_name or s.everyone) and tenancy.user_clinics(s.share_name)
	]
	if others:
		frappe.db.delete("DocShare", {"name": ["in", others]})
