// Clinic admin: the clinic's invoices from the platform, payment status, and cancellation.
// Every call is checked on the server (clinic_network.billing.portal); the clinic is the
// address the page is opened on, never something this page sends.
const BILLING = "clinic_network.billing.portal";

frappe.pages["clinic-billing"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("Clinic Billing"), single_column: true });
	const $body = $('<div class="clinic-billing"></div>').appendTo(page.main);

	page.set_primary_action(__("Add Payment Method"), () =>
		frappe.call({ method: `${BILLING}.payment_method_url` }).then((r) => {
			if (r.message) window.location.href = r.message;
		})
	);
	page.add_menu_item(__("Cancel Subscription"), () =>
		frappe.call({ method: `${BILLING}.cancel_terms`, type: "GET" }).then((r) =>
			frappe.confirm(frappe.utils.escape_html(r.message.message), () =>
				frappe
					.call({ method: `${BILLING}.cancel_subscription`, args: { acknowledge_export_window: 1 } })
					.then(() => load())
			)
		)
	);

	function load() {
		frappe.call({ method: `${BILLING}.overview`, type: "GET" }).then((r) => render(r.message));
	}

	function render(data) {
		const esc = frappe.utils.escape_html;
		const rows = (data.invoices || [])
			.map(
				(inv) => `<tr>
					<td>${esc(inv.name)}</td>
					<td>${frappe.datetime.str_to_user(inv.from_date)} – ${frappe.datetime.str_to_user(inv.to_date)}</td>
					<td class="text-right">${format_currency(inv.grand_total, inv.currency)}</td>
					<td class="text-right">${format_currency(inv.outstanding_amount, inv.currency)}</td>
					<td>${esc(__(inv.status))}</td>
				</tr>`
			)
			.join("");
		$body.html(`
			<p>${__("Status")}: <b>${esc(__(data.status || ""))}</b>
			· ${__("Payment method on file")}: <b>${data.payment_method_on_file ? esc(data.payment_method_label || __("Yes")) : __("No")}</b>
			${data.last_payment_status ? `· ${__("Last payment")}: <b>${esc(__(data.last_payment_status))}</b>` : ""}</p>
			<table class="table table-bordered">
				<thead><tr><th>${__("Invoice")}</th><th>${__("Period")}</th><th class="text-right">${__("Amount")}</th>
				<th class="text-right">${__("Outstanding")}</th><th>${__("Status")}</th></tr></thead>
				<tbody>${rows || `<tr><td colspan="5" class="text-muted">${__("No invoices yet.")}</td></tr>`}</tbody>
			</table>`);
	}

	load();
};
