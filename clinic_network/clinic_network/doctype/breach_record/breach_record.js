// The 72-hour authority deadline (GDPR Art. 33), shown until the authority is notified or
// notification is recorded as not required (spec 7; specs/009-gdpr-records).
frappe.ui.form.on("Breach Record", {
	refresh(frm) {
		const open = frm.doc.status === "Open" && !frm.doc.authority_notified_on;
		if (frm.is_new() || !open || frm.doc.authority_notification === "Not required") {
			return;
		}
		const deadline = frappe.datetime.str_to_obj(frm.doc.authority_deadline);
		const hours = Math.floor((deadline - new Date()) / 3600000);
		frm.dashboard.set_headline(
			hours < 0
				? __("The 72 hours for notifying the authority ended {0} hours ago.", [-hours])
				: __("Notify the authority, if required, within {0} hours ({1}).", [
						hours,
						frappe.datetime.str_to_user(frm.doc.authority_deadline),
				  ]),
			hours < 24 ? "red" : "orange"
		);
	},
});
