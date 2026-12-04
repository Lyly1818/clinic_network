"""A File row can't be used to delete a file it doesn't own, nor to download one it doesn't name
exactly (spec 3.4 and 11: one clinic never touches another's data). Contracts:
specs/013-file-delete-guard/spec.md, specs/028-private-file-case/spec.md.

Downloads (`check_private_file_request`, specs/028): Frappe serves `/private/files/<path>` when
`find_file_by_url` finds a readable File row for it, then sends the requested path. That lookup is a
database filter, and the database compares without case, accents or trailing spaces, while the
disk is case-sensitive. So with Clinic B's `/private/files/scan.pdf` stored, a Clinic A member who
uploads `Scan.pdf` (kept as its own file) and requests `/private/files/scan.pdf` matched their own
row and was sent B's file (wave 2 isolation review H3). The guard runs first and lets the request
through only when a row the caller may read has exactly the requested `file_url`.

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
  is fine); a new hash that matches the bytes at the row's own URL is upstream's rewrite in place
  (optimize_file) and is allowed. Upstream decides "shared" by `content_hash` alone, so a rewritten hash would let a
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
PRIVATE_FILES = "/private/files/"


def check_private_file_request() -> None:
	"""auth_hooks: a `/private/files/` download goes ahead only if a File row the caller may read
	has a `file_url` equal to the requested path, character for character. Otherwise the answer is
	upstream's for a file it doesn't find. An auth hook rather than `before_request`: it runs once
	the request is authenticated whatever the method (cookie, API key, OAuth), as the download
	itself does (`frappe.app.application`, after `validate_auth`)."""
	request = getattr(frappe.local, "request", None)
	if not request or request.method == "OPTIONS" or frappe.form_dict.cmd:
		return  # upstream doesn't serve a file for these (frappe.app.application)
	path = request.path
	if not path.startswith(PRIVATE_FILES) or frappe.session.user == "Guest":
		return  # upstream refuses Guest itself
	filters = {"file_url": path}
	if fid := frappe.form_dict.fid:
		filters["name"] = str(fid)
	# the rows upstream's find_file_by_url considers (the database's comparison), then exactly
	for name, file_url in frappe.get_all("File", filters=filters, fields=["name", "file_url"], as_list=True):
		if file_url == path and frappe.get_doc("File", name).is_downloadable():
			# upstream picks its own row from the database's match for the download and its access
			# log; make it this one (PR #48 review L2)
			frappe.form_dict.fid = name
			return
	_log_under_support_access()
	from werkzeug.exceptions import Forbidden

	raise Forbidden(_("You don't have permission to access this file"))


def _log_under_support_access() -> None:
	"""A refused request under a support grant is logged for the clinic too. Hook parts merge in
	alphabetical order, so this guard runs before `support_access.log_request`; its refusal used to
	end the request unlogged (post-merge review of PR #48, L1). The row is queued at once, so it
	stays when the request fails."""
	from clinic_network import support_access

	messages = len(frappe.local.message_log)
	try:
		support_access.log_request()
	except frappe.PermissionError:
		pass  # refused either way, with the guard's own answer
	except Exception:
		# the answer stays the guard's whatever the log raises (review of PR #60, finding 6)
		frappe.log_error(title="clinic_network: support access log of a refused file request")
	del frappe.local.message_log[messages:]


def _control(url: str | None) -> bool:
	return bool(url) and any(ord(c) < 32 or ord(c) == 127 for c in url)


def before_validate(doc, method=None) -> None:
	if doc.is_folder:
		return
	if doc.is_new():
		# first, before any refusal: a refused insert's rollback deletes the thumbnail it names
		doc.thumbnail_url = None
	if _control(doc.get("file_url")) and not (doc.file_url or "").startswith(REMOTE):
		_refuse(doc, "file_url")
	if doc.is_new():
		return
	before = doc.get_doc_before_save()
	if not before:
		return
	if (before.file_url or None) != (doc.get("file_url") or None):
		_refuse(doc, "file_url")
	if doc.get("thumbnail_url") and before.thumbnail_url != doc.thumbnail_url:
		_refuse(doc, "thumbnail_url")
	# upstream deletes the stored file when no other row has the row's content_hash. Its own
	# rewrite in place (optimize_file) changes the hash to that of the bytes now at the row's URL.
	# Never together with a private/public move: the file is still in the old folder.
	content_hash = doc.get("content_hash") or None
	if (before.content_hash or None) != content_hash and (
		bool(before.is_private) != bool(doc.is_private) or content_hash != _stored_md5(doc)
	):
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
	# from disk, and would follow this value (and a thumbnail a later change could have set).
	doc.set(field, None)
	doc.thumbnail_url = None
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


def _stored_path(doc) -> str | None:
	"""Where the row's file is stored, if file_url is the canonical URL of the row's folder
	(`/private/files/<name>` when private, `/files/<name>` when public) and names a file directly
	in it (not a symlink out of it)."""
	private = bool(doc.is_private)
	name = _name(doc.get("file_url") or "", "/private/files/" if private else "/files/")
	if not name:
		return None
	folder = os.path.realpath(frappe.get_site_path("private" if private else "public", "files"))
	path = os.path.realpath(os.path.join(folder, name))
	return path if os.path.dirname(path) == folder else None


def _stored_md5(doc) -> str | None:
	path = _stored_path(doc)
	return _md5(path) if path and os.path.isfile(path) else None


def _own_file(doc) -> bool:
	"""file_url is this row's stored file: the canonical URL of its folder, where upstream will
	delete, and (when upstream would delete it, i.e. the row has a content_hash) the content there
	is the row's own."""
	path = _stored_path(doc)
	if not path:
		return False
	if not doc.content_hash:
		return True  # upstream deletes file_url only for a row with a content hash
	if not os.path.isfile(path):
		return True  # nothing to delete
	return _md5(path) == doc.content_hash


def _own_thumbnail(doc) -> bool:
	"""thumbnail_url is the one upstream made for this row's file: `<its file name without the
	extension>_small.<its extension>` in a files folder (File.make_thumbnail with its default
	suffix; the thumbnail keeps its URL when the file later moves between the private and public
	folders). A file name without an extension gets the one upstream detects from the content.
	Anything else is left on disk, never deleted."""
	url, thumb = doc.get("file_url") or "", doc.thumbnail_url
	if not url or url.startswith(REMOTE) or _control(url):
		return False
	name = _name(thumb, "/files/") or _name(thumb, "/private/files/")
	if not name:
		return False
	base = os.path.basename(url)
	stem, dot, extension = base.rpartition(".")  # as upstream's file_url.rsplit(".", 1)
	if dot:
		return name == f"{stem}_small.{extension}"
	detected = name.removeprefix(f"{base}_small.")
	return detected != name and bool(detected) and "." not in detected


def _md5(path: str) -> str:
	digest = hashlib.md5(usedforsecurity=False)
	# `path` is a file directly in the site's files folder (_name refuses anything else).
	with open(path, "rb") as f:  # nosemgrep: frappe-security-file-traversal
		for block in iter(lambda: f.read(1 << 20), b""):
			digest.update(block)
	return digest.hexdigest()
