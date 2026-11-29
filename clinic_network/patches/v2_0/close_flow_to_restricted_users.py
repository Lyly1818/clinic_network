"""Close Frappe Flow to users who aren't unrestricted (specs/005-suspension, review of PR #8).

Flow runs an agent's tools as the session's owner, or a trigger's `run_as`, through a callback no
request check sees. From now on tenancy refuses such records and the Flow User role to anyone but
access class `all`; this patch brings existing data in line: it switches off enabled triggers that
would run as such a user, fails their sessions' open runs, and takes the role away from them.
On a site without clinics, or without Flow, it does nothing.
"""

import frappe

from clinic_network import tenancy

OPEN_RUNS = ("Running", "Paused")


def execute():
	if not frappe.db.exists("DocType", "Flow Trigger") or not tenancy.clinic_companies():
		return

	def restricted(user):
		return bool(user) and not tenancy.unrestricted(user)

	for trigger in frappe.get_all("Flow Trigger", filters={"enabled": 1}, fields=["name", "run_as", "owner"]):
		if restricted(trigger.run_as or trigger.owner):
			frappe.db.set_value("Flow Trigger", trigger.name, "enabled", 0)

	sessions = [
		s.name for s in frappe.get_all("Flow Session", fields=["name", "owner"]) if restricted(s.owner)
	]
	if sessions:
		runs = frappe.get_all(
			"Flow Run", filters={"session": ["in", sessions], "status": ["in", OPEN_RUNS]}, pluck="name"
		)
		for run in runs:
			frappe.db.set_value(
				"Flow Run", run, {"status": "Failed", "error": "Flow isn't available for this account."}
			)

	holders = frappe.get_all(
		"Has Role", filters={"parenttype": "User", "role": ["in", list(tenancy.FLOW_ROLES)]}, pluck="parent"
	)
	for user in sorted(set(holders)):
		if restricted(user):
			frappe.get_doc("User", user).remove_roles(*tenancy.FLOW_ROLES)

	try:
		from frappe.flow.triggers.triggers import clear_trigger_cache
	except ImportError:
		return
	clear_trigger_cache()
