"""The desk's form load on records shared between clinics (clinic_network.desk_load; specs/021)."""

override_whitelisted_methods = {
	"frappe.desk.form.load.getdoc": "clinic_network.desk_load.getdoc",
	"frappe.desk.form.load.get_docinfo": "clinic_network.desk_load.get_docinfo",
	"frappe.desk.form.load.get_communications": "clinic_network.desk_load.get_communications",
	"frappe.desk.form.load.get_filtered_attachments": "clinic_network.desk_load.get_filtered_attachments",
	# the docinfo a save sends back (send_updated_docs calls get_docinfo directly)
	"frappe.desk.form.save.savedocs": "clinic_network.desk_load.savedocs",
	"frappe.desk.form.save.cancel": "clinic_network.desk_load.cancel",
	"frappe.desk.form.save.discard": "clinic_network.desk_load.discard",
	# the activity timeline
	"frappe.desk.form.activity.get_activity_timeline": "clinic_network.desk_load.get_activity_timeline",
	"frappe.desk.form.activity.get_more_email_activities": "clinic_network.desk_load.get_more_email_activities",
	"frappe.desk.form.activity.get_more_milestone_activities": (
		"clinic_network.desk_load.get_more_milestone_activities"
	),
}
