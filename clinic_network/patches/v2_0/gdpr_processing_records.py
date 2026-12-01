"""Give every existing clinic its Processing Record from the platform template (spec 5.1, 7;
specs/009-gdpr-records). Clinics made from now on get theirs at signup; the daily job repairs a
missing one, so this only saves existing clinics a day."""

import frappe

from clinic_network import gdpr, lifecycle


def execute():
	frappe.reload_doc("clinic_network", "doctype", "processing_record")
	frappe.reload_doc("clinic_network", "doctype", "clinic_gdpr_settings")
	accounts = frappe.get_all(
		"Clinic Account",
		filters={"status": ["!=", lifecycle.ARCHIVED], "purged_on": ["is", "not set"]},
		pluck="name",
	)
	for company in accounts:
		gdpr.ensure_processing_record(company)
