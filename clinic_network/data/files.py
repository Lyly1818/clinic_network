"""Where a File row's content is stored, checked before the export reads it or the purge deletes it
(spec 11: per-clinic export and purge touch only their clinic).

Upstream's `File.get_full_path` joins whatever follows `/private/files/` and only checks that the
result stays inside the site folder, so a File whose `file_url` or `thumbnail_url` was changed to
`/private/files/../../site_config.json`, or to `/private/files//<another clinic's file>`, would
lead the purge to delete, and the export to copy, a file that isn't the clinic's. Here a local
URL counts only when it names a direct child of the site's `private/files` or `public/files`
folder, resolved with `realpath`; and stored files are compared by resolved path, never by string.
"""

import hashlib
import os

import frappe
from frappe import _

FOLDERS = (("/private/files/", ("private", "files")), ("/files/", ("public", "files")))
REMOTE = ("http://", "https://")


def _split(url: str | None) -> tuple[str, str] | None:
	"""(folder on disk, rest of the URL) of a local file URL, else None."""
	if not url or url.startswith(REMOTE):
		return None
	for prefix, folder in FOLDERS:
		if url.startswith(prefix):
			return os.path.realpath(frappe.get_site_path(*folder)), url[len(prefix) :]
	return None


def stored_path(url: str | None) -> str | None:
	"""The stored file a local File URL names, or None when it isn't exactly one file directly in
	the files folder (`..`, doubled slashes, subfolders, symlinks out of the folder)."""
	split = _split(url)
	if not split:
		return None
	base, name = split
	if not name or "/" in name or "\\" in name or name in (".", ".."):
		return None
	path = os.path.realpath(os.path.join(base, name))
	return path if os.path.dirname(path) == base else None


def resolved(url: str | None) -> str | None:
	"""Where upstream would look for a local URL's file (loose: what another row actually uses)."""
	split = _split(url)
	if not split:
		return None
	base, rest = split
	return os.path.realpath(os.path.join(base, *[p for p in rest.split("/") if p]))


def rows_using(path: str) -> list[dict]:
	"""Every File row (name, company) whose file_url or thumbnail_url resolves to `path`. Query
	builder: the caller runs inside `api.cross_clinic` and must see every clinic's rows."""
	found = {}
	pattern = "%" + os.path.basename(path).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
	for field in ("file_url", "thumbnail_url"):
		for row in frappe.qb.get_query(
			"File", fields=["name", "company", field], filters={field: ["like", pattern]}
		).run(as_dict=True):
			if resolved(row[field]) == path:
				found[row["name"]] = row
	return list(found.values())


def content_hash(path: str) -> str:
	"""Frappe's `content_hash` of a stored file (MD5, as `File.get_content_hash`)."""
	digest = hashlib.md5(usedforsecurity=False)
	# `path` comes from stored_path(): a file directly in the site's files folder.
	with open(path, "rb") as f:  # nosemgrep: frappe-security-file-traversal
		for block in iter(lambda: f.read(1 << 20), b""):
			digest.update(block)
	return digest.hexdigest()


def validate(doc, method=None) -> None:
	"""doc_events File validate: a changed local `file_url` or `thumbnail_url` must name one file
	directly in the files folder. Upstream normalises only new rows; this closes updates."""
	if doc.is_new() or doc.is_folder:
		return
	for field in ("file_url", "thumbnail_url"):
		value = doc.get(field)
		if not doc.has_value_changed(field) or not value or value.startswith(REMOTE):
			continue
		if not stored_path(value):
			frappe.throw(
				_("A file's address must name one file in the files folder."), frappe.ValidationError
			)
