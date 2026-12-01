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
