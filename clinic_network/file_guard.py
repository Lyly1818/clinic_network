"""A File row can't be used to delete a file it doesn't own (spec 3.4 and 11: one clinic never
touches another's data). Contract: specs/013-file-delete-guard/spec.md.

Upstream deletes stored content when a File row goes: `File.on_trash` queues
`_delete_file_on_disk` for after the commit (and a rolled-back insert runs it too). That calls
`delete_file(thumbnail_url)` always, and `delete_file(file_url)` unless another row has the same
`content_hash`. `delete_file` ignores the URL's scheme and folders: it removes
`public/files/<last segment>` for a URL starting `/files/` and `private/files/<last segment>` for
anything else (`frappe/core/doctype/file/utils.py`). Both fields are read-only in the form only; an
API save sets them. So a clinic member could point their own File at another clinic's file
(`https://x.test/<its name>` will do) and delete it.

- `before_validate` (ahead of upstream's own checks): a `thumbnail_url` sent with a new row is
  dropped (upstream makes thumbnails itself, with `db_set`; `create_attachment_copy` copies the
  source's, which the copy doesn't need); on an existing row, any change to `file_url` or
  `content_hash` and any new `thumbnail_url` is refused, remote included (clearing the thumbnail
  is fine). Upstream decides "shared" by `content_hash` alone, so a rewritten hash would let a
  row delete content another row still uses. The private/public toggle is refused when another
  clinic's row has the same content (upstream's move rewrites every such row). Upstream's own
  changes come later, in validate (the private/public move), or with `db_set`. A local URL with
  a control character is refused.
- `on_trash` (after upstream's, before its after-commit delete, which reads this same document):
  a URL that isn't this row's own stored file is cleared, so upstream deletes nothing for it.
  That also makes rows changed before this guard existed harmless.
"""

import hashlib
import os

import frappe
from frappe import _

REMOTE = ("http://", "https://")


def _control(url: str | None) -> bool:
	return bool(url) and any(ord(c) < 32 or ord(c) == 127 for c in url)


def before_validate(doc, method=None) -> None:
	if doc.is_folder:
		return
	if _control(doc.get("file_url")) and not (doc.file_url or "").startswith(REMOTE):
		_refuse(doc, "file_url")
	if doc.is_new():
		doc.thumbnail_url = None
		return
	before = doc.get_doc_before_save()
	if not before:
		return
	if (before.file_url or None) != (doc.get("file_url") or None):
		_refuse(doc, "file_url")
	if doc.get("thumbnail_url") and before.thumbnail_url != doc.thumbnail_url:
		_refuse(doc, "thumbnail_url")
	# upstream deletes the stored file when no other row has the row's content_hash
	if (before.content_hash or None) != (doc.get("content_hash") or None):
		_refuse(doc, "content_hash")
	# upstream's private/public move rewrites every row with the same content_hash
	# (update_existing_file_docs): never another clinic's. scope.ClinicFileMixin keeps a clinic
	# record's file private in validate; apply that first so only a move that will happen counts.
	if keep_private := getattr(doc, "_keep_private", None):
		keep_private()
	if bool(before.is_private) != bool(doc.is_private) and _shared_with_another_clinic(doc):
		frappe.throw(
			_("This file's content is also used by another clinic, so it can't be made public or private."),
			frappe.ValidationError,
		)


def _shared_with_another_clinic(doc) -> bool:
	"""Another row with the same content whose clinic differs (an unstamped row counts as other).
	Query builder: sees every clinic's rows."""
	if not doc.content_hash:
		return False
	others = frappe.qb.get_query(
		"File",
		fields=["company"],
		filters={"content_hash": doc.content_hash, "name": ["!=", doc.name]},
	).run(pluck=True)
	return any((company or None) != (doc.get("company") or None) for company in others)


def _refuse(doc, field: str) -> None:
	# Cleared first: on a refused insert, upstream's rollback deletes the row's file and thumbnail
	# from disk, and would follow this value.
	doc.set(field, None)
	frappe.throw(_("A file's address can't be changed."), frappe.ValidationError)


def on_trash(doc, method=None) -> None:
	if doc.is_folder:
		return
	if doc.get("file_url") and not _own_file(doc):
		doc.file_url = None
	if doc.get("thumbnail_url") and not _own_thumbnail(doc):
		doc.thumbnail_url = None


def _name(url: str, prefix: str) -> str | None:
	"""The file name of `prefix<name>`, or None if the URL isn't exactly that."""
	if not url.startswith(prefix) or _control(url):
		return None
	name = url[len(prefix) :]
	return name if name and "/" not in name and "\\" not in name and name not in (".", "..") else None


def _own_file(doc) -> bool:
	"""file_url is this row's stored file: the canonical URL of its folder, where upstream will
	delete, and (when upstream would delete it, i.e. the row has a content_hash) the content there
	is the row's own."""
	private = bool(doc.is_private)
	name = _name(doc.file_url, "/private/files/" if private else "/files/")
	if not name:
		return False
	if not doc.content_hash:
		return True  # upstream deletes file_url only for a row with a content hash
	path = frappe.get_site_path("private" if private else "public", "files", name)
	if not os.path.isfile(path):
		return True  # nothing to delete
	return _md5(path) == doc.content_hash


def _own_thumbnail(doc) -> bool:
	"""thumbnail_url is one upstream made for this row's file: `<its file name without the
	extension>_<suffix>.<ext>` in a files folder (File.make_thumbnail; the thumbnail keeps its URL
	when the file later moves between the private and public folders)."""
	url, thumb = doc.get("file_url") or "", doc.thumbnail_url
	if not url or url.startswith(REMOTE) or _control(url):
		return False
	name = _name(thumb, "/files/") or _name(thumb, "/private/files/")
	stem = os.path.splitext(os.path.basename(url))[0]
	return bool(name and stem and name.startswith(stem + "_"))


def _md5(path: str) -> str:
	digest = hashlib.md5(usedforsecurity=False)
	# `path` is a file directly in the site's files folder (_name refuses anything else).
	with open(path, "rb") as f:  # nosemgrep: frappe-security-file-traversal
		for block in iter(lambda: f.read(1 << 20), b""):
			digest.update(block)
	return digest.hexdigest()
