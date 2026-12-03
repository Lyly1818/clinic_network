# Test cases for clinic_rules.yml: `semgrep --test .semgrep/`
import frappe
from clinic_network import api
from clinic_network.api import cross_clinic


def raw_sql():
	# ruleid: clinic-raw-sql-outside-cross-clinic
	frappe.db.sql("select name from `tabPatient`")
	# ruleid: clinic-raw-sql-outside-cross-clinic
	frappe.db.sql_list("select name from `tabPatient`")
	# ok: clinic-raw-sql-outside-cross-clinic
	frappe.get_all("Patient", pluck="name")
	with api.cross_clinic("nightly purge of cancelled clinics"):
		# ok: clinic-raw-sql-outside-cross-clinic
		frappe.db.sql("delete from `tabPatient` where company=%s", "Clinic A")
	with cross_clinic("platform report"):
		# ok: clinic-raw-sql-outside-cross-clinic
		frappe.db.sql("select count(*) from `tabPatient`")


def ignore_permissions(doc):
	# ruleid: clinic-ignore-permissions-outside-cross-clinic
	doc.insert(ignore_permissions=True)
	# ruleid: clinic-ignore-permissions-outside-cross-clinic
	frappe.get_doc({"doctype": "Patient"}).save(ignore_version=True, ignore_permissions=True)
	# ruleid: clinic-ignore-permissions-outside-cross-clinic
	doc.flags.ignore_permissions = True
	# ok: clinic-ignore-permissions-outside-cross-clinic
	doc.insert()
	# ok: clinic-ignore-permissions-outside-cross-clinic
	doc.insert(ignore_permissions=False)
	with api.cross_clinic("provisioning a new clinic"):
		# ok: clinic-ignore-permissions-outside-cross-clinic
		doc.insert(ignore_permissions=True)


def lifecycle_fields(doc, account):
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	frappe.db.set_value("Clinic Account", "Clinic A", "status", "Active")
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	frappe.db.set_value("Clinic Account", "Clinic A", {"clinic_name": "A", "purge_due_on": None})
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	frappe.db.set_value("Clinic Account", "Clinic A", "grace_ends_on", "2030-01-01")
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	account.db_set("purged_on", "2030-01-01")
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	account.db_set({"suspended_on": None})
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	frappe.qb.update("Clinic Account").set("status", "Active").run()
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	frappe.qb.update(frappe.qb.DocType("Clinic Account")).set("customer", "X").run()
	# ok: clinic-lifecycle-fields-outside-lifecycle
	frappe.db.set_value("Clinic Account", "Clinic A", "customer", "Customer A")
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	frappe.db.set_value("Clinic Account", "Clinic A", {"status": "Active"})
	values = {"status": "Active"}
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	frappe.db.set_value("Clinic Account", "Clinic A", values)
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	frappe.db.set_value("Clinic Account", "Clinic A", field="status", val="Active")
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	frappe.db.set_value(dt="Clinic Account", dn="Clinic A", field="customer", val="X")
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	frappe.db.bulk_update("Clinic Account", {"Clinic A": {"status": "Active"}})
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	account.flags.lifecycle_change = True
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	account.flags["lifecycle_change"] = True
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	doc.flags.from_lifecycle = True
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	doc.flags.update({"from_lifecycle": True})
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	setattr(doc.flags, "lifecycle_change", True)
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	doc.flags.setdefault("from_lifecycle", True)
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	doc.flags = frappe._dict({"lifecycle_change": True})
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	doc.flags = frappe._dict(from_lifecycle=True)
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	doc.flags = {"from_lifecycle": True}
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	doc.flags.update(lifecycle_change=True)
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	frappe.get_doc({"doctype": "Clinic Lifecycle Event", "company": "Clinic A"}).insert()
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	frappe.get_doc(doctype="Clinic Lifecycle Event", company="Clinic A")
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	frappe.new_doc("Clinic Lifecycle Event")
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	frappe.db.bulk_insert("Clinic Lifecycle Event", ["name"], [["x"]])
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	doc.db_insert()
	# ruleid: clinic-lifecycle-fields-outside-lifecycle
	account.db_update()
	# ok: clinic-lifecycle-fields-outside-lifecycle
	frappe.get_doc("Clinic Lifecycle Event", "abc123")
	# ok: clinic-lifecycle-fields-outside-lifecycle
	setattr(doc.flags, "ignore_links", True)
	# ok: clinic-lifecycle-fields-outside-lifecycle
	doc.flags.ignore_links = True
	# a generic field name: not matched here; ClinicAccount.db_set refuses it at runtime
	# ok: clinic-lifecycle-fields-outside-lifecycle
	doc.db_set("status", "Closed")
	# ok: clinic-lifecycle-fields-outside-lifecycle
	frappe.db.set_value("Patient", "P-1", "status", "Active")


# ruleid: clinic-whitelist-in-tests
@frappe.whitelist()
def test_stand_in(patient):
	return patient


# ok: clinic-whitelist-in-tests
def test_stand_in_not_whitelisted(patient):
	return patient


def whitelist_by_call(fn):
	# ruleid: clinic-whitelist-in-tests
	frappe.whitelist()(fn)


def platform_action():
	# ruleid: clinic-only-for-outside-tenancy
	frappe.only_for(["Platform Admin"])
	# ok: clinic-only-for-outside-tenancy
	tenancy.only_platform(["Platform Admin"])
