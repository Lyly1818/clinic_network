// Desk banner for a clinic's lifecycle state (clinic_network.suspension.banner).
// Fetched on every Desk load, not read from boot: Frappe caches bootinfo per user, so a boot value
// would show a frozen "days left", or a stale state after a payment. The server picks the clinic
// from the request's address; nothing here names a company.
$(document).on("startup", () => {
	frappe
		.call({ method: "clinic_network.suspension.banner", type: "GET" })
		.then(({ message: banner }) => {
			if (!banner || !banner.message) return;
			const el = document.createElement("div");
			el.className = `clinic-banner clinic-banner-${banner.kind}`;
			el.setAttribute("role", "status");
			el.textContent = banner.message;
			document.body.prepend(el);
		});
});
