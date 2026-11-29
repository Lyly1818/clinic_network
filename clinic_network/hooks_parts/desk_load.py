"""The desk's form load on records shared between clinics (clinic_network.desk_load; specs/021)."""

override_whitelisted_methods = {
	"frappe.desk.form.load.getdoc": "clinic_network.desk_load.getdoc",
	"frappe.desk.form.load.get_docinfo": "clinic_network.desk_load.get_docinfo",
	"frappe.desk.form.load.get_communications": "clinic_network.desk_load.get_communications",
	"frappe.desk.form.load.get_filtered_attachments": "clinic_network.desk_load.get_filtered_attachments",
}
