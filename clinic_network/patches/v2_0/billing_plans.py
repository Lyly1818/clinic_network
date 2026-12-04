"""Plan rows and `plan_code` for sites from before plans (A1a; specs/034-solo-plans, data model).

Seeds Profile, Practice and Clinic. The Clinic row takes the settings' old price, currency,
Subscription Plan and trial, with all six features, so current subscriptions keep their plan and
price. Every Clinic Account without a plan is on Clinic: paid, every feature, as before. Running it
again changes nothing.
"""

import frappe

from clinic_network.billing import plans


def execute():
	frappe.reload_doc("clinic_network", "doctype", "clinic_billing_plan")
	frappe.reload_doc("clinic_network", "doctype", "clinic_billing_settings")
	frappe.reload_doc("clinic_network", "doctype", "clinic_account")
	plans.ensure_plans_seeded()
	# A direct write: the plan fields are guarded on save, and the patch is the one writer allowed.
	frappe.db.set_value(
		"Clinic Account",
		{"plan_code": ["is", "not set"]},
		"plan_code",
		plans.CLINIC,
		update_modified=False,
	)
	plans.clear_feature_cache()
