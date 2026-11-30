"""Dashboard Chart data inside each clinic (spec 3.4; clinic_network.dashboards; specs/024)."""

override_whitelisted_methods = {
	"frappe.desk.doctype.dashboard_chart.dashboard_chart.get": "clinic_network.dashboards.get",
}
