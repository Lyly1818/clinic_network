// Data subject requests (spec 5.1, 7; specs/009-gdpr-records): the export for access and
// portability, and the erasure review and erasure. Each action is checked on the server.
frappe.ui.form.on("Data Subject Request", {
	refresh(frm) {
		if (frm.is_new() || ["Completed", "Refused"].includes(frm.doc.status)) {
			return;
		}
		if (frm.doc.due_on) {
			const days = frappe.datetime.get_day_diff(frm.doc.due_on, frappe.datetime.get_today());
			frm.dashboard.set_headline(
				days < 0
					? __("Overdue by {0} days (due {1}).", [-days, frappe.datetime.str_to_user(frm.doc.due_on)])
					: __("Due in {0} days ({1}).", [days, frappe.datetime.str_to_user(frm.doc.due_on)]),
				days < 0 ? "red" : days <= 7 ? "orange" : "blue"
			);
		}
		const call = (method, message) =>
			frappe.xcall(`clinic_network.gdpr.${method}`, { request: frm.doc.name }).then(() => {
				frappe.show_alert({ message, indicator: "blue" });
				frm.reload_doc();
			});
		if (["Access", "Portability"].includes(frm.doc.right) && frm.doc.patient) {
			frm.add_custom_button(__("Prepare Export"), () =>
				call("request_export", __("The export is being prepared."))
			);
			if (frm.doc.export) {
				frm.add_custom_button(__("Download Export"), () =>
					window.open(
						"/api/method/clinic_network.data.export.download?export=" +
							encodeURIComponent(frm.doc.export)
					)
				);
			}
		}
		if (frm.doc.right === "Erasure" && frm.doc.patient) {
			frm.add_custom_button(__("Review Erasure"), () =>
				call("review_erasure", __("Review recorded below."))
			);
			if (frm.doc.erasure_reviewed_on) {
				frm.add_custom_button(__("Erase"), () =>
					frappe.confirm(
						__(
							"Permanently delete the records no Retention Rule keeps? This can't be undone."
						),
						() => call("erase", __("Erasure recorded below."))
					)
				);
			}
		}
	},
});
