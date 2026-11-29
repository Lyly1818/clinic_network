// Desk banner for a clinic's lifecycle state (clinic_network.suspension.banner_for, via boot).
// The server picks the clinic from the request's address; nothing here names a company.
$(document).on("startup", () => {
	const banner = frappe.boot && frappe.boot.clinic_banner;
	if (!banner || !banner.message) return;
	const el = document.createElement("div");
	el.className = `clinic-banner clinic-banner-${banner.kind}`;
	el.setAttribute("role", "status");
	el.textContent = banner.message;
	document.body.prepend(el);
});
