// Desk banner for a clinic's lifecycle state (clinic_network.suspension.banner).
// Fetched from the server, never read from boot: Frappe caches bootinfo per user, so a boot value
// would show a frozen "days left", or a stale state after a payment. Re-fetched when the user
// moves to another page (at most once a minute) and every 15 minutes, so an open tab follows the
// clinic's status. The server picks the clinic from the request's address; nothing here names a
// company.
(() => {
	const MIN_GAP_MS = 60 * 1000;
	const EVERY_MS = 15 * 60 * 1000;
	let last = 0;

	function render(banner) {
		let el = document.querySelector(".clinic-banner[data-clinic-banner]");
		if (!banner || !banner.message) {
			if (el) el.remove();
			return;
		}
		if (!el) {
			el = document.createElement("div");
			el.setAttribute("role", "status");
			el.setAttribute("data-clinic-banner", "1");
			document.body.prepend(el);
		}
		el.className = `clinic-banner clinic-banner-${banner.kind}`;
		el.textContent = banner.message;
	}

	function refresh(force) {
		const now = Date.now();
		if (!force && now - last < MIN_GAP_MS) return;
		last = now;
		frappe
			.call({ method: "clinic_network.suspension.banner", type: "GET" })
			.then(({ message }) => render(message));
	}

	$(document).on("startup", () => {
		refresh(true);
		if (frappe.router && frappe.router.on) frappe.router.on("change", () => refresh(false));
		setInterval(() => refresh(true), EVERY_MS);
	});
})();
