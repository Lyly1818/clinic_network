// Copyright (c) 2026, Lumen Network
// For license information, please see license.txt

frappe.ui.form.on("Clinic Signup", {
	refresh(frm) {
		if (!frappe.user.has_role(["Platform Admin", "System Manager"])) return;
		const call = (method) =>
			frappe.xcall(`clinic_network.provisioning.${method}`, { signup: frm.doc.name }).then(() => frm.reload_doc());
		if (frm.doc.status === "Provisioned" && !frm.doc.activated_on) {
			frm.add_custom_button(__("Resend Activation Link"), () => call("resend_activation"));
		}
		if (!["Failed", "Held"].includes(frm.doc.status)) return;
		frm.add_custom_button(frm.doc.status === "Held" ? __("Provision Now") : __("Retry Provisioning"), () =>
			call("retry")
		);
		frm.add_custom_button(__("Release Address"), () =>
			frappe.confirm(__("Free this signup's address and clinic name for someone else?"), () => call("release"))
		);
	},
});
