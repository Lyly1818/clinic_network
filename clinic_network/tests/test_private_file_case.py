"""A `/private/files/` download serves only a file whose row the caller may read names it exactly
(wave 2 isolation review H3; spec 3.4, 11; specs/028-private-file-case).

Frappe's `download_private_file` finds the File row with `find_file_by_url`, a database filter
compared without case, then sends the requested path from a case-sensitive disk. Clinic B stores
`/private/files/<x>.txt`; a Clinic A member uploads the name in another case (kept: a new file on
disk) and requests B's exact path: the lookup finds A's own row, which A may read, and Frappe sends
B's bytes. Each test acts on the clinic's own address, as the request would.
"""

from contextlib import contextmanager
from unittest.mock import patch
from urllib.parse import quote

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user
from frappe.utils.response import download_private_file
from werkzeug.exceptions import Forbidden
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from clinic_network import file_guard, scope
from clinic_network.tests.data_helpers import on_host
from clinic_network.tests.fixtures import make_two_clinics


def attach(doctype: str, name: str, file_name: str, content: bytes) -> str:
	values = {"doctype": "File", "file_name": file_name, "content": content, "is_private": 1}
	values.update(attached_to_doctype=doctype, attached_to_name=name)
	return frappe.get_doc(values).insert().name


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
		# a pair stored before uploads were renamed away from each other (PR #48 review M1)
		with (
			set_user(self.f.A.staff),
			patch.object(scope.ClinicFileMixin, "_avoid_url_twins", lambda self: None),
		):
			self.a_file = attach("Patient", self.f.A.patient, f"Scan-{key}.txt", self.a_bytes)
		self.a_url = frappe.db.get_value("File", self.a_file, "file_url")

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
		"""The database also ignores trailing spaces; any path not stored exactly is refused."""
		prefix, name = self.a_url.rsplit("/", 1)
		with on_host(self.f.A.company, self.f.A.staff):
			for path in (f"{self.a_url} ", f"{prefix}/{name.upper()}", f"{prefix}/{name.swapcase()}"):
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
		review H1); the guard then served it."""
		# the upper-case URL is refused by upstream already ("Cannot access file path": it names no
		# folder on a case-sensitive disk); B's exact URL by the clinic check
		for url, refusal in (
			(self.b_url, frappe.PermissionError),
			(self.b_url.upper(), frappe.ValidationError),
		):
			with self.subTest(url=url), set_user(self.f.A.staff), self.assertRaises(refusal):
				frappe.get_doc(
					{
						"doctype": "File",
						"file_url": url,
						"is_private": 1,
						"attached_to_doctype": "Patient",
						"attached_to_name": self.f.A.patient,
					}
				).insert()
		# exact comparison: the database's own also finds A's case-variant row
		self.assertFalse(
			[
				r
				for r in frappe.get_all("File", filters={"owner": self.f.A.staff}, pluck="file_url")
				if r in (self.b_url, self.b_url.upper())
			]
		)

	def test_h1_attaching_ones_own_file_by_url_still_works(self):
		with set_user(self.f.A.staff):
			copy = frappe.get_doc(
				{
					"doctype": "File",
					"file_url": self.a_url,
					"is_private": 1,
					"attached_to_doctype": "Patient",
					"attached_to_name": self.f.A.patient,
				}
			).insert()
		self.assertEqual(copy.file_url, self.a_url)

	def test_m1_a_new_upload_never_twins_another_clinics_url(self):
		"""Renamed away from any URL the database finds equal (PR #48 review M1), so neither the
		download, attach-by-URL nor the PDF engines (review H2) can confuse the two."""
		name = self.b_url.rsplit("/", 1)[1]
		for variant in (name.upper(), name.swapcase(), name.capitalize()):
			with self.subTest(variant=variant), set_user(self.f.A.staff):
				url = frappe.db.get_value(
					"File", attach("Patient", self.f.A.patient, variant, b"synthetic A twin"), "file_url"
				)
				self.assertNotEqual(url.casefold(), self.b_url.casefold())
				self.assertEqual(scope.url_twins(url), [])

	def test_l2_the_download_is_pinned_to_the_checked_row(self):
		with on_host(self.f.A.company, self.f.A.staff), requesting(self.a_url):
			file_guard.check_private_file_request()
			self.assertEqual(frappe.form_dict.fid, self.a_file)
