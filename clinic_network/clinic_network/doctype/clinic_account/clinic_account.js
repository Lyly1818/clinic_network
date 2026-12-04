// Copyright (c) 2026, Lumen Network
// For license information, please see license.txt

// Status changes go through clinic_network.lifecycle (allowed transitions, with a reason).

frappe.ui.form.on("Clinic Account", {
	refresh(frm) {
		const platform = frappe.user.has_role(["Platform Admin", "System Manager"]);
		if (!frm.is_new() && platform) {
			// Retention Rules from the country profile; the clinic's own rules are kept (specs/037).
			frm.add_custom_button(__("Apply Country Profile"), () =>
				frappe
					.xcall("clinic_network.countries.reapply_profile", { company: frm.doc.name })
					.then((made) =>
						frappe.show_alert(__("{0} Retention Rules added.", [made.length]))
					)
			);
		}
		const next = (frm.doc.__onload && frm.doc.__onload.allowed_next) || [];
		if (frm.is_new() || !next.length || !platform) {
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
