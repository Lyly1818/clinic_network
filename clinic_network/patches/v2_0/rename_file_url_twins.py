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
URL. Each rename is committed with its move.

A file on disk that no row names exactly, but whose URL the database confuses with a row's, is read
the same way through that row. Upstream leaves such files when it deletes a row whose content
another row shares under another URL (clinic_network now deletes them: `ClinicFileMixin.on_trash`).
Each is moved to a free name; no row names it, so nothing else changes (review of PR #60).

The renames and moves are listed in the Error Log: a link to an old URL elsewhere (in a text
field's HTML, say) needs a person. On a site without clinics, nothing.
"""

import os

import frappe
from frappe.query_builder.functions import Count, Function

from clinic_network import scope, tenancy

PRIVATE = "/private/files/"


def execute():
	if not tenancy.clinic_companies():
		return
	done = [line for spellings in _twin_groups() for line in _rename_later_spellings(spellings)]
	done += [line for name in _confusable_orphans() if (line := _move_orphan(name))]
	if done:
		frappe.log_error(
			title="clinic_network: private File URLs renamed (differed only in case, accents or spaces)",
			message="\n".join(done),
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


def _confusable_orphans() -> list[str]:
	"""Names of files directly in private/files that no row names exactly but whose URL the database
	finds equal to a row's."""
	folder = _folder()
	named = set(frappe.get_all("File", filters={"file_url": ["like", PRIVATE + "%"]}, pluck="file_url"))
	found = []
	for name in sorted(os.listdir(folder)):
		if PRIVATE + name in named or not os.path.isfile(os.path.join(folder, name)):
			continue
		try:
			name.encode()
		except UnicodeEncodeError:
			continue  # not a name a URL can hold
		if frappe.db.exists("File", {"file_url": PRIVATE + name}):
			found.append(name)
	return found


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
	folder = _folder()
	source = os.path.realpath(os.path.join(folder, name))
	if os.path.dirname(source) != folder:
		return f"{url}: not renamed (not a file directly in private/files)"
	new_name = _free_name(folder, name)
	if not new_name:
		return f"{url}: not renamed (no free name)"
	new_url = PRIVATE + new_name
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
			# ignore: a DocType or field removed since (an uninstalled app) has nothing to update
			held = frappe.db.get_value(row.attached_to_doctype, row.attached_to_name, field, ignore=True)
			if held == url:
				frappe.db.set_value(
					row.attached_to_doctype, row.attached_to_name, field, new_url, update_modified=False
				)
	if os.path.isfile(source):
		_move(source, os.path.join(folder, new_name))
	frappe.db.commit()  # with the move: the rows and the disk agree whatever happens next
	return f"{url} -> {new_url} ({len(rows)} File rows)"


def _move_orphan(name: str) -> str | None:
	folder = _folder()
	new_name = _free_name(folder, name)
	if not new_name:
		return f"{PRIVATE}{name}: no File row; not moved (no free name)"
	_move(os.path.join(folder, name), os.path.join(folder, new_name))
	return f"{PRIVATE}{name}: no File row; moved to {PRIVATE}{new_name}"


def _free_name(folder: str, name: str) -> str | None:
	"""`name` with a random suffix that no row's URL is confused with and no file has."""
	base, ext = os.path.splitext(name)
	for _attempt in range(10):
		new_name = f"{base}-{frappe.generate_hash(length=6)}{ext}"
		if not frappe.db.exists("File", {"file_url": PRIVATE + new_name}) and not os.path.lexists(
			os.path.join(folder, new_name)
		):
			return new_name
	return None


def _folder() -> str:
	return os.path.realpath(frappe.get_site_path("private", "files"))


def _move(source: str, target: str) -> None:
	os.rename(source, target)
