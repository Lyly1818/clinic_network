"""Dashboard Chart data inside each clinic (spec 3.4; specs/024-heatmap-isolation).

`frappe.desk.doctype.dashboard_chart.dashboard_chart.get` is whitelisted, takes the chart as
caller-supplied JSON and checks no permission itself. Its Heatmap branch counted rows with
`frappe.qb.get_query`, which skips permissions by default: any signed-in user got per-day counts
for any filter on any DocType, across every clinic.

`get` replaces it (override_whitelisted_methods): it requires read on the chart's DocType (and on
the parent DocType a child-table chart names) and counts the heatmap with the permission-applying
query. The other branches already use frappe.get_list.

It calls upstream's function without `cache_source`. In v16.61.0 that decorator reads a site-wide
`chart-data:<chart name>` key that nothing writes, then records `last_synced_on` on the chart on
every view. A result kept under the chart's name alone would be shared by every clinic, so this
endpoint never reads one, whatever a later Frappe or another app puts there.
"""

import inspect
from typing import Any

import frappe
from frappe import _
from frappe.desk.doctype.dashboard_chart import dashboard_chart as upstream
from frappe.query_builder.functions import Date, UnixTimestamp
from frappe.utils import cint, getdate, nowdate

# upstream `get` without `whitelist`'s type check and `cache_source` (see above)
_UNCACHED = inspect.unwrap(upstream.get)


@frappe.whitelist()
def get(
	chart_name: str | None = None,
	chart: str | dict[str, Any] | None = None,
	no_cache: bool | int | None = None,
	filters: str | list | dict[str, Any] | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	timespan: str | None = None,
	time_interval: str | None = None,
	heatmap_year: str | int | None = None,
	refresh: bool | int | None = None,
):
	"""upstream `get`, computed for the caller every time (no shared cache) and only from rows the
	caller may read. `no_cache` and `refresh` are accepted for the desk's calls and ignored."""
	# The desk sends unset arguments as "". Upstream's cache_source passes `x or None` on to `get`,
	# which expects None: `to_date=""` would reach add_to_date and fail on every time-series chart.
	filters, from_date, to_date = filters or None, from_date or None, to_date or None
	timespan, time_interval, heatmap_year = timespan or None, time_interval or None, heatmap_year or None

	if chart_name:
		doc = frappe.get_doc("Dashboard Chart", chart_name)
		doc.check_permission("read")
	else:
		doc = frappe._dict(frappe.parse_json(chart) or {})
	check_chart_read(doc)

	if doc.chart_type != "Group By" and doc.type == "Heatmap":
		filters = frappe.parse_json(filters) or frappe.parse_json(doc.filters_json) or []
		filters.append([doc.document_type, "docstatus", "<", 2])  # as upstream: no cancelled documents
		return heatmap(doc, filters, heatmap_year or doc.heatmap_year)

	return _UNCACHED(
		chart_name=chart_name,
		chart=None if chart_name else doc,
		filters=filters,
		from_date=from_date,
		to_date=to_date,
		timespan=timespan,
		time_interval=time_interval,
		heatmap_year=heatmap_year,
	)


def check_chart_read(chart) -> None:
	"""Read on the DocType a chart counts, and on the parent it names for a child table."""
	doctype, parent = chart.get("document_type"), chart.get("parent_document_type") or None
	if not _is_doctype(doctype) or (parent is not None and not _is_doctype(parent)):
		frappe.throw(_("Invalid chart."), frappe.PermissionError)
	if parent and not frappe.has_permission(parent, "read"):
		_refuse(parent)
	if not frappe.has_permission(doctype, "read", parent_doctype=parent):
		_refuse(doctype)


def _is_doctype(name) -> bool:
	return isinstance(name, str) and bool(name) and bool(frappe.db.exists("DocType", name))


def _refuse(doctype: str):
	frappe.throw(_("Insufficient Permission for {0}").format(frappe.bold(doctype)), frappe.PermissionError)


def heatmap(chart, filters: list, heatmap_year) -> dict:
	"""upstream get_heatmap_chart_config, with the query applying the caller's permissions: role,
	user permissions, shares, field permlevels, and every app's permission_query_conditions (clinic
	scope among them)."""
	aggregate = upstream.get_aggregate_function(chart.chart_type)
	value_field = chart.value_based_on or "1"
	doctype, datefield = chart.document_type, chart.based_on
	year = cint(heatmap_year) if heatmap_year else getdate(nowdate()).year

	# as filters, the date field goes through the query's field permission check
	filters.append([doctype, datefield, ">", f"{year}-01-01"])
	filters.append([doctype, datefield, "<", f"{year + 1}-01-01"])

	day = UnixTimestamp(Date(frappe.qb.DocType(doctype)[datefield]))
	query = frappe.qb.get_query(
		doctype,
		fields=[day, {aggregate: value_field}],
		filters=filters,
		parent_doctype=chart.parent_document_type or None,
		ignore_permissions=False,
	)
	return {"labels": [], "dataPoints": dict(query.groupby(day).orderby(day).run(as_list=True))}


# --- dashboard chart sources (H1, wave 2 isolation review; specs/026-chart-source-isolation) ---------
#
# A chart of type Custom names a Dashboard Chart Source, and the desk calls that source's whitelisted
# `get` directly. Every upstream source is decorated with `cache_source`, which reads a site-wide
# `chart-data:<chart name>` key (nothing writes it in v16.61.0; see `get` above), and three of
# Marley's sources count without permissions:
# `department_wise_patient_appointments` with `frappe.db.count`, `insurance_claim_status` and
# `service_unit_type_wise_admission_status` with queries filtered only by a caller-supplied company.
#
# Every whitelisted source of frappe, erpnext and healthcare is replaced (override_whitelisted_methods;
# the upstream-contract test fails on one that isn't). Marley's three are counted again here through
# frappe.get_list; the others already read through get_list or behind a permission check and run
# unwrapped, never reading that key. For a clinic member the `company` filter is always their clinic.

MARLEY_SOURCE = "healthcare.healthcare.dashboard_chart_source.{0}.{0}.get"
APPOINTMENT_STATUSES = ("Open", "Scheduled", "Closed", "Cancelled")
ADMISSION_STATUSES = {
	"admitted": "Admitted",
	"discharged": "Discharged",
	"admission_scheduled": "Admission Scheduled",
	"discharge_scheduled": "Discharge Scheduled",
}


def source_filters(filters) -> dict | list:
	"""The caller's filters, with `company` set to the caller's clinic for a clinic member."""
	from clinic_network import tenancy

	filters = frappe.parse_json(filters) or {}
	kind, clinic = tenancy.access()
	if kind != tenancy.CLINIC:
		return filters
	if isinstance(filters, dict):
		return {**filters, "company": clinic}
	return [f for f in filters if not _names_company(f)] + [["company", "=", clinic]]


def _names_company(condition) -> bool:
	return _names_any(condition, ("company",))


def _names_any(condition, fields) -> bool:
	if isinstance(condition, dict):
		return any(f in condition for f in fields)
	return isinstance(condition, list | tuple) and len(condition) >= 3 and condition[-3] in fields


def source_company(filters) -> str | None:
	"""The company a source counts: the caller's clinic for a clinic member, whatever the shape of
	the filters (PR #46 review L1), else the filter's."""
	from clinic_network import tenancy

	kind, clinic = tenancy.access()
	if kind == tenancy.CLINIC:
		return clinic
	filters = frappe.parse_json(filters) or {}
	return filters.get("company") if isinstance(filters, dict) else None


def caller_filters(filters, chart_name: str | None):
	"""Upstream's `parse_json(filters) or parse_json(chart.filters_json)`, then source_filters: a
	clinic member's forced `company` mustn't hide the chart's saved filters (PR #46 review L2)."""
	parsed = (frappe.parse_json(filters) if filters else None) or None
	if not parsed and chart_name:
		parsed = frappe.parse_json(frappe.db.get_value("Dashboard Chart", chart_name, "filters_json"))
	return source_filters(parsed)


def unrestricted() -> bool:
	"""Administrator, a System Manager outside clinics, everyone on a site without clinics: they see
	every clinic, so Marley's own count answers them exactly as upstream (PR #46 review M1)."""
	from clinic_network import tenancy

	return tenancy.access()[0] == tenancy.ALL


def upstream_source(name: str, **kwargs):
	return inspect.unwrap(frappe.get_attr(MARLEY_SOURCE.format(name)))(**kwargs)


def _check_saved_chart(chart_name) -> None:
	if chart_name:
		frappe.get_doc("Dashboard Chart", chart_name).check_permission("read")


def passthrough_source(path: str):
	"""The upstream source at `path`, run unwrapped (no shared cache) with the caller's filters."""

	@frappe.whitelist()
	def get(
		chart_name: str | None = None,
		chart: str | dict[str, Any] | None = None,
		no_cache: bool | int | None = None,
		filters: str | list | dict[str, Any] | None = None,
		from_date: str | None = None,
		to_date: str | None = None,
		timespan: str | None = None,
		time_interval: str | None = None,
		heatmap_year: str | int | None = None,
		refresh: bool | int | None = None,
	):
		_check_saved_chart(chart_name)
		return inspect.unwrap(frappe.get_attr(path))(
			chart_name=chart_name or None,
			chart=chart or None,
			filters=caller_filters(filters, chart_name) or None,
			from_date=from_date or None,
			to_date=to_date or None,
			timespan=timespan or None,
			time_interval=time_interval or None,
			heatmap_year=heatmap_year or None,
		)

	get.__qualname__ = get.__name__ = path.rsplit(".", 2)[-2]
	return get


warehouse_wise_stock_value = passthrough_source(
	"erpnext.stock.dashboard_chart_source.warehouse_wise_stock_value.warehouse_wise_stock_value.get"
)
stock_value_by_item_group = passthrough_source(
	"erpnext.stock.dashboard_chart_source.stock_value_by_item_group.stock_value_by_item_group.get"
)
account_balance_timeline = passthrough_source(
	"erpnext.accounts.dashboard_chart_source.account_balance_timeline.account_balance_timeline.get"
)
ed_arrivals_by_triage_level = passthrough_source(
	"healthcare.emergency.dashboard_chart_source.ed_arrivals_by_triage_level.ed_arrivals_by_triage_level.get"
)


@frappe.whitelist()
def department_wise_patient_appointments(
	chart_name: str | None = None,
	chart: str | dict[str, Any] | None = None,
	no_cache: bool | int | None = None,
	filters: str | list | dict[str, Any] | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	timespan: str | None = None,
	time_interval: str | None = None,
	heatmap_year: str | int | None = None,
	refresh: bool | int | None = None,
):
	"""Marley's source, counted from the Patient Appointments the caller may read: the ten Medical
	Departments with the most appointments, by status."""
	_check_saved_chart(chart_name)
	if unrestricted():
		return upstream_source(
			"department_wise_patient_appointments", chart_name=chart_name, chart=chart, filters=filters
		)
	filters = source_filters(filters)
	# upstream sets both per department and per status
	if isinstance(filters, dict):
		filters = {k: v for k, v in filters.items() if k not in ("department", "status")}
	else:
		filters = [f for f in filters if not _names_any(f, ("department", "status"))]
	counts = {}
	for row in frappe.get_list(
		"Patient Appointment",
		fields=["department", "status", {"COUNT": "*", "as": "appointments"}],
		filters=filters,
		group_by="department, status",
	):
		counts[row.department, row.status] = row.appointments

	departments = []
	for department in frappe.get_list("Medical Department", pluck="name"):
		total = sum(n for (dept, _status), n in counts.items() if dept == department)
		departments.append((total, department))
	top = [d for _total, d in sorted(departments, key=lambda d: d[0], reverse=True)[:10]]
	return {
		"labels": top,
		"datasets": [
			{"name": _(status), "values": [counts.get((d, status), 0) for d in top]}
			for status in APPOINTMENT_STATUSES
		],
		"type": "bar",
	}


@frappe.whitelist()
def insurance_claim_status(
	chart_name: str | None = None,
	chart: str | dict[str, Any] | None = None,
	no_cache: bool | int | None = None,
	filters: str | list | dict[str, Any] | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	timespan: str | None = None,
	time_interval: str | None = None,
	heatmap_year: str | int | None = None,
	refresh: bool | int | None = None,
):
	"""Marley's source, summed from the submitted Insurance Claims the caller may read."""
	_check_saved_chart(chart_name)
	company = source_company(filters) or frappe.db.get_single_value("Global Defaults", "default_company")
	amounts = ("approved", "outstanding", "paid", "rejected")
	rows = frappe.get_list(
		"Insurance Claim",
		fields=["insurance_payor", *({"SUM": f"{a}_amount", "as": a} for a in amounts)],
		filters={"docstatus": 1, "company": company},
		group_by="insurance_payor",
		order_by="insurance_payor",
	)
	return {
		"labels": [row.insurance_payor for row in rows],
		"datasets": [{"name": _(a.title()), "values": [row[a] for row in rows]} for a in amounts],
		"type": "bar",
	}


@frappe.whitelist()
def service_unit_type_wise_admission_status(
	chart_name: str | None = None,
	chart: str | dict[str, Any] | None = None,
	no_cache: bool | int | None = None,
	filters: str | list | dict[str, Any] | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	timespan: str | None = None,
	time_interval: str | None = None,
	heatmap_year: str | int | None = None,
	refresh: bool | int | None = None,
):
	"""Marley's source, counted from the Inpatient Records the caller may read."""
	_check_saved_chart(chart_name)
	if unrestricted():
		return upstream_source(
			"service_unit_type_wise_admission_status", chart_name=chart_name, chart=chart, filters=filters
		)
	company = source_company(filters) or frappe.db.get_single_value("Global Defaults", "default_company")
	counts: dict[str, dict[str, int]] = {}
	for row in frappe.get_list(
		"Inpatient Record",
		fields=["admission_service_unit_type", "status", {"COUNT": "*", "as": "records"}],
		filters=[
			["status", "!=", "Cancelled"],
			["admission_service_unit_type", "is", "set"],
			["company", "=", company],
		],
		group_by="admission_service_unit_type, status",
		order_by="admission_service_unit_type",
	):
		counts.setdefault(row.admission_service_unit_type, {})[row.status] = row.records
	labels = list(counts)
	series = {
		"admitted": _("Admitted"),
		"discharged": _("Discharged"),
		"admission_scheduled": _("To Admit"),
		"discharge_scheduled": _("To Discharge"),
	}
	return {
		"labels": labels,
		"datasets": [
			{"name": name, "values": [counts[t].get(ADMISSION_STATUSES[key], 0) for t in labels]}
			for key, name in series.items()
		],
		"type": "bar",
	}
