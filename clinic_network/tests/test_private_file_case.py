"""A `/private/files/` download serves only a file whose row the caller may read names it exactly
(wave 2 isolation review H3; spec 3.4, 11; specs/028-private-file-case).

Frappe's `download_private_file` finds the File row with `find_file_by_url`, a database filter
compared without case, then sends the requested path from a case-sensitive disk. Clinic B stores
`/private/files/<x>.txt`; a Clinic A member uploads the name in another case (kept: a new file on
disk) and requests B's exact path: the lookup finds A's own row, which A may read, and Frappe sends
B's bytes. Each test acts on the clinic's own address, as the request would.
"""

import base64
import os
from contextlib import contextmanager
from unittest.mock import patch
from urllib.parse import quote

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user
from frappe.utils.pdf_generator.page import read_local_resource
from frappe.utils.response import download_private_file
from frappe.utils.typst_emitter import TypstEmitter
from werkzeug.exceptions import Forbidden
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from clinic_network import file_guard, scope
from clinic_network.patches.v2_0 import rename_file_url_twins
from clinic_network.tests.data_helpers import on_host
from clinic_network.tests.fixtures import make_two_clinics

PRIVATE = "/private/files/"


def attach(doctype: str, name: str, file_name: str, content: bytes) -> str:
	values = {"doctype": "File", "file_name": file_name, "content": content, "is_private": 1}
	values.update(attached_to_doctype=doctype, attached_to_name=name)
	return frappe.get_doc(values).insert().name


def attach_by_url(file_url: str, patient: str):
	values = {"doctype": "File", "file_url": file_url, "is_private": 1}
	values.update(attached_to_doctype="Patient", attached_to_name=patient)
	return frappe.get_doc(values).insert()


def link(file_url: str, user: str, patient: str | None = None):
	"""A File row naming `file_url` (an external link, or a public file by URL)."""
	values = {"doctype": "File", "file_url": file_url, "is_private": 0}
	if patient:
		values.update(attached_to_doctype="Patient", attached_to_name=patient)
	with set_user(user):
		return frappe.get_doc(values).insert()


@contextmanager
def requesting(path: str, fid: str | None = None):
	"""frappe.local.request and form_dict as Frappe sets them for a GET of `path`."""
	query = {"fid": fid} if fid else {}
	environ = EnvironBuilder(path=quote(path), method="GET", query_string=query).get_environ()
	saved = getattr(frappe.local, "request", None), frappe.local.form_dict
	frappe.local.request = Request(environ)
	frappe.local.form_dict = frappe._dict(query)
	try:
		yield frappe.local.request
	finally:
		frappe.local.request, frappe.local.form_dict = saved


def served(path: str, fid: str | None = None) -> bytes:
	"""What a request for `path` sends back: the clinic_network guard, then Frappe's download (the
	order of frappe.app.application: auth hooks run in validate_auth, before the download)."""
	with requesting(path, fid) as request:
		file_guard.check_private_file_request()
		response = download_private_file(request.path)
		response.direct_passthrough = False
		return response.get_data()


def unguarded(path: str) -> bytes:
	with requesting(path) as request:
		response = download_private_file(request.path)
		response.direct_passthrough = False
		return response.get_data()


def stored_before_this_fix(name: str, file_url: str) -> str:
	"""Give File `name` the URL `file_url`, as uploads were stored before they were renamed away
	from each other (PR #48 review M1): the file moves on disk and the row takes the URL."""
	old = frappe.db.get_value("File", name, "file_url")
	folder = frappe.get_site_path("private", "files")
	os.rename(os.path.join(folder, old.rsplit("/", 1)[1]), os.path.join(folder, file_url.rsplit("/", 1)[1]))
	frappe.db.set_value("File", name, "file_url", file_url, update_modified=False)
	return file_url


def pdf_engines_read(url: str) -> dict[str, bytes | None]:
	"""What each PDF engine that reads site files itself embeds for `url`: Chrome and PlutoPrint
	(`read_local_resource`) and Typst (`_read_site_file`). wkhtmltopdf fetches over HTTP, through
	the download guard."""
	found = read_local_resource(url)
	return {
		"chrome_and_plutoprint": base64.b64decode(found[0]) if found else None,
		"typst": TypstEmitter.__new__(TypstEmitter)._read_site_file(url),
	}


class TestPrivateFileCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def setUp(self):
		key = frappe.generate_hash(length=8)
		self.b_bytes = f"synthetic clinic B scan {key}".encode()
		with set_user(self.f.B.staff):
			self.b_file = attach("Patient", self.f.B.patient, f"scan-{key}.txt", self.b_bytes)
		self.b_url = frappe.db.get_value("File", self.b_file, "file_url")
		self.a_bytes = f"synthetic clinic A upload {key}".encode()
		with set_user(self.f.A.staff):
			self.a_file = attach("Patient", self.f.A.patient, f"Scan-{key}.txt", self.a_bytes)
		# a pair stored before uploads were renamed away from each other (PR #48 review M1)
		prefix, name = self.b_url.rsplit("/", 1)
		self.a_url = stored_before_this_fix(self.a_file, f"{prefix}/{name.capitalize()}")

	def test_setup_is_the_reviews_scenario(self):
		self.assertEqual(self.a_url.casefold(), self.b_url.casefold())
		self.assertNotEqual(self.a_url, self.b_url)  # kept: the disk is case-sensitive

	def test_upstream_alone_sends_another_clinics_file(self):
		"""Why the guard exists: without it, A's own row lets A download B's bytes."""
		with on_host(self.f.A.company, self.f.A.staff):
			self.assertEqual(unguarded(self.b_url), self.b_bytes)

	def test_a_case_variant_of_another_clinics_file_is_refused(self):
		with on_host(self.f.A.company, self.f.A.staff):
			with self.assertRaises(Forbidden) as refused:
				served(self.b_url)
			with self.assertRaises(Forbidden) as missing:
				served("/private/files/no-such-file-anywhere.txt")
		self.assertEqual(refused.exception.description, missing.exception.description)

	def test_the_fid_argument_does_not_open_it_either(self):
		with on_host(self.f.A.company, self.f.A.staff), self.assertRaises(Forbidden):
			served(self.b_url, fid=self.a_file)

	def test_each_clinic_still_downloads_its_own_file(self):
		with on_host(self.f.A.company, self.f.A.staff):
			self.assertEqual(served(self.a_url), self.a_bytes)
			self.assertEqual(served(self.a_url, fid=self.a_file), self.a_bytes)
		with on_host(self.f.B.company, self.f.B.staff):
			self.assertEqual(served(self.b_url), self.b_bytes)

	def test_other_variants_matching_only_in_the_database_are_refused(self):
		"""The database also ignores accents and trailing spaces; any path not stored exactly is
		refused (B's own spelling is `name.lower()`)."""
		prefix, name = self.a_url.rsplit("/", 1)
		with on_host(self.f.A.company, self.f.A.staff):
			variants = (name.upper(), name.swapcase(), name.lower(), name.replace("a", "\u00e1", 1))
			for path in (f"{self.a_url} ", *(f"{prefix}/{v}" for v in variants)):
				with self.subTest(path=path), self.assertRaises(Forbidden):
					served(path)

	def test_the_guard_runs_on_every_authenticated_request(self):
		self.assertIn("clinic_network.file_guard.check_private_file_request", frappe.get_hooks("auth_hooks"))

	def test_other_paths_and_guest_are_left_to_upstream(self):
		with on_host(self.f.A.company, self.f.A.staff), requesting("/api/method/ping"):
			file_guard.check_private_file_request()
		with set_user("Guest"), requesting(self.b_url):
			file_guard.check_private_file_request()  # upstream refuses Guest itself

	def test_h1_attaching_another_clinics_file_by_url_is_refused(self):
		"""Upstream's check found A's own case-variant row and let A attach B's exact URL (PR #48
		review H1); the guard then served it. Any spelling the database confuses with a stored URL is
		refused too, with the same answer."""
		prefix, name = self.b_url.rsplit("/", 1)
		for url in (self.b_url, f"{prefix}/{name.upper()}", f"{prefix}/{name.replace('a', 'á', 1)}"):
			with self.subTest(url=url), set_user(self.f.A.staff), self.assertRaises(frappe.PermissionError):
				attach_by_url(url, self.f.A.patient)
		# exact comparison: the database's own also finds A's case-variant row
		self.assertFalse(
			[
				r
				for r in frappe.get_all("File", filters={"owner": self.f.A.staff}, pluck="file_url")
				if r.casefold() == self.b_url.casefold() and r != self.a_url
			]
		)

	def test_h1_attaching_ones_own_file_by_url_still_works(self):
		with set_user(self.f.A.staff):
			own = frappe.db.get_value(
				"File", attach("Patient", self.f.A.patient, "own-scan.txt", b"synthetic A own"), "file_url"
			)
			copy = attach_by_url(own, self.f.A.patient)
		self.assertEqual(copy.file_url, own)

	def test_l2_the_override_still_runs_upstreams_check(self):
		"""CLAUDE.md rule 6 (PR #48 post-merge review L2): the clinic check comes first, then
		upstream's, which can only refuse more."""
		from frappe.core.doctype.file.file import File

		with set_user(self.f.A.staff):
			own = frappe.db.get_value(
				"File", attach("Patient", self.f.A.patient, "own-scan.txt", b"synthetic A own"), "file_url"
			)
			with patch.object(File, "validate_private_file_access", autospec=True) as upstream:
				attach_by_url(own, self.f.A.patient)
		upstream.assert_called_once()

	def test_m1_a_new_upload_never_twins_another_clinics_url(self):
		"""Renamed away from any URL the database finds equal (PR #48 review M1), so neither the
		download, attach-by-URL nor the PDF engines (review H2) can confuse the two."""
		name = self.b_url.rsplit("/", 1)[1]
		for variant in (name.upper(), name.swapcase(), name.capitalize(), name.replace("a", "\u00e1", 1)):
			# its own content: upstream gives an upload with a stored row's content that row's URL
			content = f"synthetic A twin {variant}".encode()
			with self.subTest(variant=variant), set_user(self.f.A.staff):
				url = frappe.db.get_value(
					"File", attach("Patient", self.f.A.patient, variant, content), "file_url"
				)
				self.assertNotEqual(url.casefold(), self.b_url.casefold())
				self.assertEqual(scope.url_twins(url), [])

	def test_l2_the_download_is_pinned_to_the_checked_row(self):
		with on_host(self.f.A.company, self.f.A.staff), requesting(self.a_url):
			file_guard.check_private_file_request()
			self.assertEqual(frappe.form_dict.fid, self.a_file)

	def test_h2_upstream_pdf_engines_alone_embed_another_clinics_file(self):
		"""Why stored pairs are renamed (post-merge review of PR #48, H2): the PDF engines that read
		site files themselves find A's own row for B's URL and read B's file. No HTTP request, so the
		download guard never sees it; `download_pdf?pdf_generator=PlutoPrint` reaches it."""
		with on_host(self.f.A.company, self.f.A.staff):
			read = pdf_engines_read(self.b_url)
		self.assertEqual(read, {"chrome_and_plutoprint": self.b_bytes, "typst": self.b_bytes})

	def test_h2_after_the_rename_the_pdf_engines_refuse_another_clinics_file(self):
		frappe.db.set_value("Patient", self.f.A.patient, "image", self.a_url, update_modified=False)
		frappe.db.set_value("File", self.a_file, "attached_to_field", "image", update_modified=False)
		self.assertIn(sorted([self.a_url, self.b_url]), rename_file_url_twins._twin_groups())
		self.run_rename_patch()
		new_a_url = frappe.db.get_value("File", self.a_file, "file_url")
		# the URL stored first (B's) is kept; A's later spelling is renamed, with its field
		self.assertEqual(frappe.db.get_value("File", self.b_file, "file_url"), self.b_url)
		self.assertNotEqual(new_a_url.casefold(), self.b_url.casefold())
		self.assertEqual(frappe.db.get_value("Patient", self.f.A.patient, "image"), new_a_url)
		self.assertEqual((scope.url_twins(self.b_url), scope.url_twins(new_a_url)), ([], []))
		with on_host(self.f.A.company, self.f.A.staff), patch.object(frappe, "log_error"):
			self.assertEqual(pdf_engines_read(self.b_url), {"chrome_and_plutoprint": None, "typst": None})
			self.assertEqual(
				pdf_engines_read(new_a_url), {"chrome_and_plutoprint": self.a_bytes, "typst": self.a_bytes}
			)
			self.assertEqual(served(new_a_url), self.a_bytes)
		with on_host(self.f.B.company, self.f.B.staff):
			self.assertEqual(
				pdf_engines_read(self.b_url), {"chrome_and_plutoprint": self.b_bytes, "typst": self.b_bytes}
			)

	def test_h2_the_rename_leaves_a_site_without_twins_alone(self):
		self.assertTrue(self.run_rename_patch())
		before = frappe.get_all("File", fields=["name", "file_url"], order_by="name")
		self.assertEqual(self.run_rename_patch(), [])
		self.assertEqual(frappe.get_all("File", fields=["name", "file_url"], order_by="name"), before)

	def test_h2_the_rename_skips_an_attached_doctype_that_no_longer_exists(self):
		self.rename_with_attachment("Clinic Network Removed DocType", "image")

	def test_h2_the_rename_skips_an_attached_field_that_no_longer_exists(self):
		self.rename_with_attachment("Patient", "clinic_network_removed_field")

	def rename_with_attachment(self, doctype: str, field: str):
		"""A row attached to a DocType or field removed since (an uninstalled app) doesn't stop the
		migration (review of PR #60, finding 1): the row is renamed, the missing field left alone."""
		values = {"attached_to_doctype": doctype, "attached_to_field": field}
		frappe.db.set_value("File", self.a_file, values, update_modified=False)
		self.run_rename_patch()
		new_a_url = frappe.db.get_value("File", self.a_file, "file_url")
		self.assertNotEqual(new_a_url.casefold(), self.b_url.casefold())
		self.assertEqual(scope.url_twins(self.b_url), [])

	def test_h2_a_deleted_file_leaves_nothing_on_disk_for_a_twin_to_read(self):
		"""Upstream keeps a deleted row's file while any row has the same content, under any URL (a
		public copy, say): the file stays with no row naming it, and a row the database confuses
		with its URL let the PDF engines read it (review of PR #60, finding 3)."""
		with set_user("Administrator"):
			copy = {
				"doctype": "File",
				"file_name": "public-copy.txt",
				"content": self.b_bytes,
				"is_private": 0,
			}
			frappe.get_doc(copy).insert()
			frappe.delete_doc("File", self.b_file)
		frappe.db.after_commit.run()  # as the commit would
		self.assertFalse(
			os.path.exists(frappe.get_site_path("private", "files", self.b_url.rsplit("/", 1)[1]))
		)
		with on_host(self.f.A.company, self.f.A.staff):
			self.assertEqual(pdf_engines_read(self.b_url), {"chrome_and_plutoprint": None, "typst": None})

	def test_h2_the_patch_moves_a_file_no_row_names_that_a_row_twins(self):
		"""A file left on disk before deletions removed it (above): moved to a name no row's URL is
		confused with, so the PDF engines can't reach it through A's row (review of PR #60, finding 3)."""
		with set_user("Administrator"):
			frappe.delete_doc("File", self.b_file)  # no commit: the file stays, as upstream left it
		with on_host(self.f.A.company, self.f.A.staff):
			self.assertEqual(pdf_engines_read(self.b_url)["typst"], self.b_bytes)  # the route
		self.assertTrue(self.run_rename_patch())
		self.assertEqual(frappe.db.get_value("File", self.a_file, "file_url"), self.a_url)
		with on_host(self.f.A.company, self.f.A.staff):
			self.assertEqual(pdf_engines_read(self.b_url), {"chrome_and_plutoprint": None, "typst": None})
			self.assertEqual(served(self.a_url), self.a_bytes)

	def run_rename_patch(self) -> list[tuple[str, str]]:
		"""The patch on this test's own files only; its moves on disk outlive the rollback, so the rest
		of the test site is left alone and the moves are undone after the test (review of PR #60,
		finding 5). Returns the moves."""
		ours = {self.a_url, self.b_url}
		groups = [g for g in rename_file_url_twins._twin_groups() if ours & set(g)]
		orphans = [n for n in rename_file_url_twins._confusable_orphans() if PRIVATE + n in ours]
		moved, move = [], rename_file_url_twins._move

		def recorded(source, target):
			move(source, target)
			moved.append((source, target))
			self.addCleanup(os.rename, target, source)

		with (
			patch.object(frappe.db, "commit"),  # the test's transaction is rolled back after
			patch.object(frappe, "log_error"),
			patch.object(rename_file_url_twins, "_twin_groups", lambda: groups),
			patch.object(rename_file_url_twins, "_confusable_orphans", lambda: orphans),
			patch.object(rename_file_url_twins, "_move", recorded),
		):
			rename_file_url_twins.execute()
		return moved

	def test_h1_external_links_that_differ_only_in_case_are_attached(self):
		"""Only private URLs are looked up by the database's comparison (review of PR #60, finding
		2): another link in another case is a different link, and refusing it would tell A that it
		is stored. Unattached, so public (a link on a clinic record is kept private, and upstream's
		own check then compares it as a private URL)."""
		key = frappe.generate_hash(length=8)
		link(f"https://example.test/Report-{key}.pdf", self.f.B.staff)
		row = link(f"https://example.test/report-{key}.pdf", self.f.A.staff)
		self.assertEqual(row.file_url, f"https://example.test/report-{key}.pdf")

	def test_h1_public_files_named_alike_are_uploaded_and_attached_as_named(self):
		key = frappe.generate_hash(length=8)
		urls = []
		with set_user("Administrator"):
			for name in (f"Logo-{key}.txt", f"logo-{key}.txt"):
				upload = {"doctype": "File", "file_name": name, "content": name.encode(), "is_private": 0}
				urls.append(frappe.get_doc(upload).insert().file_url)
				self.addCleanup(os.remove, frappe.get_site_path("public", urls[-1].lstrip("/")))
		self.assertEqual(urls, [f"/files/Logo-{key}.txt", f"/files/logo-{key}.txt"])
		self.assertEqual(link(urls[1], "Administrator").file_url, urls[1])

	def test_l1_an_audit_failure_still_ends_in_the_guards_refusal(self):
		"""Whatever the support-access log raises, the answer stays the guard's (review of PR #60,
		finding 6)."""
		path = f"/private/files/no-such-file-{frappe.generate_hash(length=8)}.txt"
		failing = patch(
			"clinic_network.support_access.log_request", side_effect=frappe.ValidationError("synthetic")
		)
		with (
			on_host(self.f.A.company, self.f.A.staff),
			requesting(path),
			failing,
			patch.object(frappe, "log_error") as logged,
			self.assertRaises(Forbidden),
		):
			file_guard.check_private_file_request()
		logged.assert_called_once()

	def test_m1_making_a_public_file_private_never_twins_another_clinics_url(self):
		"""Upstream's private/public move checks only the case-sensitive disk (post-merge review of
		PR #48, M1): a public `Scan.txt` made private would twin B's `scan.txt`."""
		name = self.b_url.rsplit("/", 1)[1]
		with set_user(self.f.A.staff):
			public = frappe.get_doc(
				{
					"doctype": "File",
					"file_name": name.upper(),
					"content": b"synthetic A public",
					"is_private": 0,
				}
			).insert()
			self.assertEqual(public.file_url, f"/files/{name.upper()}")
			public.is_private = 1
			with self.assertRaises(frappe.ValidationError):
				public.save()
		self.assertEqual(frappe.db.get_value("File", public.name, "file_url"), f"/files/{name.upper()}")
		self.assertTrue(os.path.isfile(frappe.get_site_path("public", "files", name.upper())))

	def test_m1_an_upload_that_skips_the_rename_is_refused(self):
		"""A site's `write_file` hook (an object-storage app) never calls `save_file_on_filesystem`,
		so the rename doesn't run; the row is refused before it is saved. New content: upstream
		reuses the URL of a row with the same content (an earlier test's)."""
		name = self.b_url.rsplit("/", 1)[1]
		with (
			set_user(self.f.A.staff),
			patch.object(scope.ClinicFileMixin, "_avoid_url_twins", lambda self: None),
			self.assertRaises(frappe.ValidationError),
		):
			attach("Patient", self.f.A.patient, name.upper(), f"synthetic A {name}".encode())
