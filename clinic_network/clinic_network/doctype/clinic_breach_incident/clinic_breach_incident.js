// Platform: tell each listed clinic, with its own Breach Record (spec 7; specs/009-gdpr-records).
frappe.ui.form.on("Clinic Breach Incident", {
	refresh(frm) {
		const pending = (frm.doc.clinics || []).filter((row) => !row.breach_record).length;
		if (frm.is_new() || frm.is_dirty() || !pending) {
			return;
		}
		frm.add_custom_button(__("Notify {0} Clinics", [pending]), () =>
			frappe.confirm(
				__("Send the description to each clinic not yet notified? It can't be changed after."),
				() =>
					frappe
						.xcall("clinic_network.gdpr.notify_breach", { incident: frm.doc.name })
						.then(() => frm.reload_doc())
			)
		);
	},
});
