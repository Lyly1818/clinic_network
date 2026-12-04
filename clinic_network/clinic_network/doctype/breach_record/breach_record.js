// The authority deadline (the clinic's country profile; 72 hours under GDPR Art. 33), shown until
// the authority is notified or notification is recorded as not required, and the drafted notices
// to the regulator and to the people affected (spec 7; specs/009-gdpr-records, 037-za-country).
frappe.ui.form.on("Breach Record", {
	refresh(frm) {
		if (frm.is_new()) {
			return;
		}
		add_notice_buttons(frm);
		const open = frm.doc.status === "Open" && !frm.doc.authority_notified_on;
		if (!open || frm.doc.authority_notification === "Not required") {
			return;
		}
		const deadline = frappe.datetime.str_to_obj(frm.doc.authority_deadline);
		const hours = Math.floor((deadline - new Date()) / 3600000);
		frm.dashboard.set_headline(
			hours < 0
				? __("The time for notifying the authority ended {0} hours ago.", [-hours])
				: __("Notify the authority, if required, within {0} hours ({1}).", [
						hours,
						frappe.datetime.str_to_user(frm.doc.authority_deadline),
				  ]),
			hours < 24 ? "red" : "orange"
		);
	},
});

function add_notice_buttons(frm) {
	const notices = [
		["authority", __("Notice to the regulator")],
		["people", __("Notice to the people affected")],
	];
	for (const [audience, label] of notices) {
		frm.add_custom_button(
			label,
			() =>
				frappe
					.xcall("clinic_network.gdpr.breach_notice", { record: frm.doc.name, audience })
					.then((html) => show_notice(label, html)),
			__("Notices")
		);
	}
}

function show_notice(title, html) {
	// The server escapes every value in the notice.
	const dialog = new frappe.ui.Dialog({
		title,
		size: "large",
		fields: [{ fieldtype: "HTML", fieldname: "notice" }],
		primary_action_label: __("Print"),
		primary_action() {
			const page = window.open("", "_blank");
			page.document.write(html);
			page.document.close();
			page.print();
		},
		secondary_action_label: __("Copy"),
		secondary_action() {
			frappe.utils.copy_to_clipboard(dialog.fields_dict.notice.$wrapper.get(0).innerText);
		},
	});
	dialog.fields_dict.notice.$wrapper.html(html);
	dialog.show();
}
