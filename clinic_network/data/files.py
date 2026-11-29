"""Where a File row's content is stored, checked before the export reads it or the purge deletes it
(spec 11: per-clinic export and purge touch only their clinic).

Upstream's `File.get_full_path` joins whatever follows `/private/files/` and only checks that the
result stays inside the site folder, so a File whose `file_url` or `thumbnail_url` was changed to
`/private/files/../../site_config.json`, or to `/private/files//<another clinic's file>`, would
lead the purge to delete, and the export to copy, a file that isn't the clinic's. Here a local
URL counts only when it names a direct child of the site's `private/files` or `public/files`
folder, resolved with `realpath`; and a stored file counts as used by another row only when that
row names it by its canonical URL (all Frappe writes).
"""

import hashlib
import os

import frappe
from frappe import _
from frappe.utils import get_url

FOLDERS = (("/private/files/", ("private", "files")), ("/files/", ("public", "files")))
REMOTE = ("http://", "https://")
CHUNK = 500


def _split(url: str | None) -> tuple[str, str] | None:
	"""(folder on disk, rest of the URL) of a local file URL, else None. A URL with a control
	character (NUL makes `realpath` raise) is never local."""
	if not url or url.startswith(REMOTE) or any(ord(c) < 32 or ord(c) == 127 for c in url):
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


def urls_for(path: str) -> list[str]:
	"""The URLs under which Frappe stores a reference to `path`: its canonical `/private/files/<name>`
	or `/files/<name>` (upstream normalises file_url on insert, and builds thumbnail_url the same
	way), and that URL on the site's own address."""
	name = os.path.basename(path)
	for prefix, folder in FOLDERS:
		if os.path.dirname(path) == os.path.realpath(frappe.get_site_path(*folder)):
			return [f"{prefix}{name}", f"{get_url()}{prefix}{name}"]
	return []


def usage(paths) -> dict[str, list[dict]]:
	"""For each stored path, the File rows (name, company) whose file_url or thumbnail_url names it.
	One exact-match query per field and chunk of paths, never one table scan per file. A row with
	a non-canonical URL (planted by an update before the File check) isn't counted: its file is
	never treated as that row's (stored_path refuses it). Query builder: the caller runs inside
	`api.cross_clinic` and must see every clinic's rows."""
	by_url = {url: path for path in paths for url in urls_for(path)}
	found: dict[str, dict[str, dict]] = {path: {} for path in paths}
	urls = sorted(by_url)
	for start in range(0, len(urls), CHUNK):
		chunk = urls[start : start + CHUNK]
		for field in ("file_url", "thumbnail_url"):
			for row in _query_urls(field, chunk):
				found[by_url[row[field]]][row["name"]] = row
	return {path: list(rows.values()) for path, rows in found.items()}


def _query_urls(field: str, urls: list[str]) -> list[dict]:
	return frappe.qb.get_query("File", fields=["name", "company", field], filters={field: ["in", urls]}).run(
		as_dict=True
	)


def content_hash(path: str) -> str:
	"""Frappe's `content_hash` of a stored file (MD5, as `File.get_content_hash`)."""
	digest = hashlib.md5(usedforsecurity=False)
	# `path` comes from stored_path(): a file directly in the site's files folder.
	with open(path, "rb") as f:  # nosemgrep: frappe-security-file-traversal
		for block in iter(lambda: f.read(1 << 20), b""):
			digest.update(block)
	return digest.hexdigest()


def validate(doc, method=None) -> None:
	"""doc_events File before_validate (before upstream's own checks, so a bad URL is a
	ValidationError, not a crash). Upstream deletes a File's `file_url` and `thumbnail_url` from disk
	when the row is deleted, by base name and without asking whether another row uses them, so:

	- `thumbnail_url` is never set through a save, on insert or update (upstream writes its own
	  thumbnails with `db_set`); a remote URL or clearing it is fine;
	- a changed local `file_url` must be one file directly in the files folder with the same name:
	  upstream's own change, moving the file between the private and public folder;
	- a local URL with a control character is refused."""
	if doc.is_folder:
		return
	new = doc.is_new()
	before = None if new else doc.get_doc_before_save()
	thumb = doc.get("thumbnail_url")
	if thumb and not thumb.startswith(REMOTE) and (new or (before and before.thumbnail_url != thumb)):
		_refuse(doc, "thumbnail_url")
	url = doc.get("file_url")
	if url and not url.startswith(REMOTE):
		if any(ord(c) < 32 or ord(c) == 127 for c in url):
			_refuse(doc, "file_url")
		if before and before.file_url != url:
			old = before.file_url or ""
			if not stored_path(url) or os.path.basename(url) != os.path.basename(old):
				_refuse(doc, "file_url")


def _refuse(doc, field: str) -> None:
	# Cleared first: on a refused insert, upstream's rollback deletes the row's file and thumbnail
	# from disk, and would follow this value (`//<name>` to another clinic's file).
	doc.set(field, None)
	frappe.throw(_("A file's address must name one file in the files folder."), frappe.ValidationError)
