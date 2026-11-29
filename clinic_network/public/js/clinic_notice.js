// Portal notice for patients and visitors on a clinic's address (neutral wording, no billing detail).
// The server takes the clinic from the address (api.current_clinic()), never from this request.
document.addEventListener("DOMContentLoaded", () => {
	if (document.querySelector(".clinic-export")) return; // the export page shows its own notice
	fetch("/api/method/clinic_network.suspension.banner", { headers: { Accept: "application/json" } })
		.then((r) => (r.ok ? r.json() : {}))
		.then(({ message }) => {
			if (!message || !message.message) return;
			const el = document.createElement("div");
			el.className = `clinic-banner clinic-banner-${message.kind}`;
			el.setAttribute("role", "status");
			el.textContent = message.message;
			document.body.prepend(el);
		})
		.catch(() => {});
});
