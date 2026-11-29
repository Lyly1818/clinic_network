// Copyright (c) 2026, Lumen Network
// For license information, please see license.txt

// Status changes go through clinic_network.lifecycle (allowed transitions, with a reason).

frappe.ui.form.on("Clinic Account", {
	refresh(frm) {
		const next = (frm.doc.__onload && frm.doc.__onload.allowed_next) || [];
		if (frm.is_new() || !next.length || !frappe.user.has_role(["Platform Admin", "System Manager"])) {
			return;
		}
		frm.add_custom_button(__("Change Status"), () => {
			frappe.prompt(
				[
					{
						fieldname: "status",
						fieldtype: "Select",
						label: __("New Status"),
						options: next.join("\n"),
						reqd: 1,
					},
					{ fieldname: "reason", fieldtype: "Small Text", label: __("Reason"), reqd: 1 },
				],
				(values) =>
					frappe
						.xcall("clinic_network.lifecycle.change_status", {
							company: frm.doc.name,
							status: values.status,
							reason: values.reason,
							// the status this form shows: refused if the clinic moved on since
							expected_from: frm.doc.status,
						})
						.then(() => frm.reload_doc()),
				__("Change Status"),
				__("Change")
			);
		});
	},
});
