"""Dashboard Chart data inside each clinic (spec 3.4; clinic_network.dashboards; specs/024, specs/026)."""

_SOURCES = {
	"healthcare.healthcare.dashboard_chart_source": (
		"department_wise_patient_appointments",
		"insurance_claim_status",
		"service_unit_type_wise_admission_status",
		"admissions_vs_discharges",  # Marley v16.10.0 on; nothing calls it on an older Marley
	),
	"healthcare.emergency.dashboard_chart_source": ("ed_arrivals_by_triage_level",),
	"erpnext.stock.dashboard_chart_source": ("warehouse_wise_stock_value", "stock_value_by_item_group"),
	"erpnext.accounts.dashboard_chart_source": ("account_balance_timeline",),
}

override_whitelisted_methods = {
	"frappe.desk.doctype.dashboard_chart.dashboard_chart.get": "clinic_network.dashboards.get",
	# every whitelisted chart source upstream (specs/026; the upstream-contract test checks the list)
	**{
		f"{package}.{source}.{source}.get": f"clinic_network.dashboards.{source}"
		for package, sources in _SOURCES.items()
		for source in sources
	},
}
