// Copyright (c) 2026, Lumen Network
// For license information, please see license.txt

frappe.ui.form.on("Clinic Signup", {
	refresh(frm) {
		if (frm.doc.status !== "Failed" || !frappe.user.has_role(["Platform Admin", "System Manager"])) {
			return;
		}
		frm.add_custom_button(__("Retry Provisioning"), () =>
			frappe
				.xcall("clinic_network.provisioning.retry", { signup: frm.doc.name })
				.then(() => frm.reload_doc())
		);
	},
});
