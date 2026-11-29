// Clinic admins request a full export of their clinic's data (spec 3.5; specs/006-export-purge).
frappe.listview_settings["Clinic Data Export"] = {
	onload(listview) {
		listview.page.add_inner_button(__("Request Clinic Export"), () => {
			frappe
				.xcall("clinic_network.data.export.request_export")
				.then(() => {
					frappe.show_alert({ message: __("Your export is being prepared."), indicator: "blue" });
					listview.refresh();
				});
		});
	},
	button: {
		show: (doc) => doc.status === "Ready",
		get_label: () => __("Download"),
		get_description: () => __("Download this export"),
		action: (doc) => {
			window.open(
				"/api/method/clinic_network.data.export.download?export=" + encodeURIComponent(doc.name)
			);
		},
	},
};
