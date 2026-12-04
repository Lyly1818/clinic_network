"""Rename private File URLs stored before uploads were renamed away from each other (specs/028,
spec 3.4 and 11; post-merge review of PR #48, H2 and M1).

Two rows whose `file_url`s the database finds equal but that differ (`Scan.png`, `scan.png`) are
two files on the case-sensitive disk. Upstream lookups by URL that don't pass through
clinic_network's download guard take one for the other: the Chrome and PlutoPrint PDF engines
(`read_local_resource`) and Typst (`_read_site_file`) find the caller's own `Scan.png` row and read
`scan.png` from disk. With no such pair left, every lookup by URL finds only the exact file.

In each group of spellings the database confuses, the spelling stored first keeps its URL; every
later spelling gets a random suffix (as new uploads do): its file is moved on disk, every row with
exactly that URL gets the new one, and so does the attached document's field when it held the old
URL. Each rename is committed with its move. The renames are listed in the Error Log: a link to the
old URL elsewhere (in a text field's HTML, say) needs a person. On a site without clinics, nothing.
"""

import os

import frappe
from frappe.query_builder.functions import Count, Function

from clinic_network import scope, tenancy

PRIVATE = "/private/files/"


def execute():
	if not tenancy.clinic_companies():
		return
	renamed = [line for spellings in _twin_groups() for line in _rename_later_spellings(spellings)]
	if renamed:
		frappe.log_error(
			title="clinic_network: private File URLs renamed (differed only in case, accents or spaces)",
			message="\n".join(renamed),
		)


def _twin_groups() -> list[list[str]]:
	"""Each group of private `file_url`s the database finds equal but that differ byte for byte:
	the database's own grouping (one query), then its own comparison for each group found."""
	file = frappe.qb.DocType("File")
	spellings = Count(Function("MD5", file.file_url)).distinct()
	found = (
		frappe.qb.from_(file)
		.select(file.file_url)
		.where((file.is_folder == 0) & file.file_url.like(PRIVATE + "%"))
		.groupby(file.file_url)
		.having(spellings > 1)
		.run(pluck=True)
	)
	return [sorted({url, *scope.url_twins(url)}) for url in found]


def _rename_later_spellings(spellings: list[str]) -> list[str]:
	rows = frappe.get_all(
		"File", filters={"file_url": spellings[0]}, fields=["file_url", "creation"], order_by="creation asc"
	)
	first = {}
	for row in rows:
		first.setdefault(row.file_url, row.creation)
	ordered = sorted((u for u in spellings if u in first), key=lambda u: (first[u], u))
	return [line for url in ordered[1:] if (line := _rename(url))]


def _rename(url: str) -> str | None:
	if not url.startswith(PRIVATE):
		return None
	name = url[len(PRIVATE) :]
	folder = os.path.realpath(frappe.get_site_path("private", "files"))
	source = os.path.realpath(os.path.join(folder, name))
	if os.path.dirname(source) != folder:
		return f"{url}: not renamed (not a file directly in private/files)"
	base, ext = os.path.splitext(name)
	for _attempt in range(10):
		new_name = f"{base}-{frappe.generate_hash(length=6)}{ext}"
		new_url = PRIVATE + new_name
		target = os.path.join(folder, new_name)
		if not frappe.db.exists("File", {"file_url": new_url}) and not os.path.lexists(target):
			break
	else:
		return f"{url}: not renamed (no free name)"
	rows = [
		r
		for r in frappe.get_all(
			"File",
			filters={"file_url": url},
			fields=["name", "file_url", "attached_to_doctype", "attached_to_name", "attached_to_field"],
		)
		if r.file_url == url
	]
	for row in rows:
		frappe.db.set_value("File", row.name, "file_url", new_url, update_modified=False)
		field = row.attached_to_field
		if field and row.attached_to_doctype and row.attached_to_name:
			if frappe.db.get_value(row.attached_to_doctype, row.attached_to_name, field) == url:
				frappe.db.set_value(
					row.attached_to_doctype, row.attached_to_name, field, new_url, update_modified=False
				)
	if os.path.isfile(source):
		os.rename(source, target)
	frappe.db.commit()  # with the move: the rows and the disk agree whatever happens next
	return f"{url} -> {new_url} ({len(rows)} File rows)"
