"""A File row can't be used to delete a file it doesn't own (spec 3.4, 11;
specs/013-file-delete-guard). Written before clinic_network.file_guard existed.

Upstream deletes what a File row's file_url and thumbnail_url name when the row goes, by last path
segment, whatever the scheme. These tests act as a Clinic A staff member through the API's own
save path and check that Clinic B's stored file survives.
"""

import io
import os

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user

from clinic_network.tests.fixtures import make_two_clinics


def attach(doctype: str, name: str, file_name: str, content: bytes, is_private: int = 1) -> str:
	values = {"doctype": "File", "file_name": file_name, "content": content, "is_private": is_private}
	if doctype:
		values.update(attached_to_doctype=doctype, attached_to_name=name)
	return frappe.get_doc(values).insert().name


def deleted(name: str, user: str | None = None) -> None:
	"""Delete the File as `user`, then run what upstream queued for after the commit: its
	File._delete_file_on_disk, bound to the document delete_doc loaded (tests don't commit)."""
	queue = frappe.db.after_commit._functions
	before = list(queue)
	if user:
		with set_user(user):
			frappe.delete_doc("File", name)
	else:
		frappe.delete_doc("File", name)
	queued = [
		fn for fn in queue if fn not in before and getattr(fn, "__name__", "") == "_delete_file_on_disk"
	]
	assert queued, "upstream queued no delete"
	for fn in queued:
		queue.remove(fn)
		fn()


class TestFileGuard(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def setUp(self):
		# Clinic B's file, one per test: a test that deletes it can't hide what the next one does
		key = frappe.generate_hash(length=8)
		self.b_file = attach(
			"Patient", self.f.B.patient, f"victim-{key}-B.txt", f"synthetic victim {key}".encode()
		)
		self.b_url = frappe.db.get_value("File", self.b_file, "file_url")
		self.b_name = os.path.basename(self.b_url)

	def b_exists(self) -> bool:
		return os.path.exists(frappe.get_site_path("private", "files", self.b_name))

	def own(self) -> str:
		"""A file of Clinic A's staff member, attached to A's patient."""
		key = frappe.generate_hash(length=8)
		with set_user(self.f.A.staff):
			return attach("Patient", self.f.A.patient, f"own-{key}.txt", f"synthetic own {key}".encode())

	def test_a_remote_thumbnail_naming_bs_file_is_refused(self):
		name = self.own()
		with set_user(self.f.A.staff), self.assertRaises(frappe.ValidationError):
			frappe.client.set_value("File", name, "thumbnail_url", f"https://x.test/{self.b_name}")
		deleted(name, self.f.A.staff)
		self.assertTrue(self.b_exists())

	def test_a_file_url_change_on_an_existing_row_is_refused(self):
		for value in (f"https://x.test/{self.b_name}", self.b_url, f"/private/files//{self.b_name}"):
			with self.subTest(value=value):
				name = self.own()
				with set_user(self.f.A.staff), self.assertRaises(frappe.ValidationError):
					frappe.client.set_value("File", name, "file_url", value)
				deleted(name, self.f.A.staff)
				self.assertTrue(self.b_exists())

	def test_a_local_thumbnail_change_is_refused(self):
		name = self.own()
		with set_user(self.f.A.staff), self.assertRaises(frappe.ValidationError):
			frappe.client.set_value("File", name, "thumbnail_url", self.b_url)

	def test_a_thumbnail_sent_with_a_new_row_is_dropped(self):
		with set_user(self.f.A.staff):
			doc = frappe.get_doc(
				{
					"doctype": "File",
					"file_name": "thumb-guard-A.txt",
					"attached_to_doctype": "Patient",
					"attached_to_name": self.f.A.patient,
					"content": b"synthetic thumb A",
					"is_private": 1,
					"thumbnail_url": f"https://x.test/{self.b_name}",
				}
			).insert()
		self.assertFalse(frappe.db.get_value("File", doc.name, "thumbnail_url"))
		deleted(doc.name, self.f.A.staff)
		self.assertTrue(self.b_exists())

	def test_a_control_character_is_refused(self):
		name = self.own()
		with set_user(self.f.A.staff), self.assertRaises(frappe.ValidationError):
			frappe.client.set_value("File", name, "file_url", "/private/files/\x00/report.pdf")

	def shared_with_b(self, on_patient: bool = True) -> str:
		"""A file of A's with the same bytes as B's: Frappe stores it once, so A's row gets B's
		file_url and content_hash. On A's patient, or attached to nothing."""
		content = frappe.get_doc("File", self.b_file).get_content()
		with set_user(self.f.A.staff):
			if on_patient:
				name = attach("Patient", self.f.A.patient, "same-as-B.txt", content)
			else:
				name = attach(None, None, "same-as-B.txt", content)
		row = frappe.db.get_value("File", name, ["file_url", "content_hash"], as_dict=True)
		self.assertEqual(row.file_url, self.b_url)
		return name

	def test_a_rewritten_content_hash_is_refused_and_harmless(self):
		name = self.shared_with_b()
		with set_user(self.f.A.staff), self.assertRaises(frappe.ValidationError):
			frappe.client.set_value("File", name, "content_hash", "0" * 32)
		frappe.db.set_value("File", name, "content_hash", "0" * 32, update_modified=False)  # planted
		deleted(name, self.f.A.staff)
		self.assertTrue(self.b_exists())

	def test_shared_content_cant_be_made_public(self):
		# a file on a clinic record stays private anyway (scope.ClinicFileMixin): no error, no move
		on_patient = self.shared_with_b()
		with set_user(self.f.A.staff):
			frappe.client.set_value("File", on_patient, "is_private", 0)
		self.assertEqual(frappe.db.get_value("File", on_patient, "is_private"), 1)
		# a file attached to nothing would move, and upstream would move B's row with it
		name = self.shared_with_b(on_patient=False)
		with set_user(self.f.A.staff), self.assertRaises(frappe.ValidationError):
			frappe.client.set_value("File", name, "is_private", 0)
		self.assertEqual(
			frappe.db.get_value("File", self.b_file, ["is_private", "file_url"]), (1, self.b_url)
		)
		self.assertTrue(self.b_exists())

	def test_rows_changed_before_the_guard_are_harmless(self):
		# as an update before this fix would have left them (db_set skips every check)
		planted = (
			("thumbnail_url", f"https://x.test/{self.b_name}"),
			("thumbnail_url", self.b_url),
			("file_url", f"https://x.test/{self.b_name}"),
			("file_url", self.b_url),
		)
		for field, value in planted:
			with self.subTest(field=field, value=value):
				name = self.own()
				frappe.db.set_value("File", name, field, value, update_modified=False)
				deleted(name, self.f.A.staff)
				self.assertTrue(self.b_exists())

	def test_upload_and_delete_still_remove_the_rows_own_file(self):
		name = self.own()
		path = frappe.get_doc("File", name).get_full_path()
		self.assertTrue(os.path.exists(path))
		deleted(name, self.f.A.staff)
		self.assertFalse(os.path.exists(path))

	def test_thumbnails_and_the_private_public_move_still_work(self):
		from PIL import Image

		# upstream's rollback callbacks from this test would undo the moves on files it deleted: drop
		# just those (the others delete the class's uploads when it rolls back)
		queue = frappe.db.after_rollback._functions
		before = list(queue)
		self.addCleanup(lambda: [queue.remove(fn) for fn in list(queue) if fn not in before])

		buffer = io.BytesIO()
		Image.new("RGB", (400, 400), (10, 120, 200)).save(buffer, format="PNG")
		key = frappe.generate_hash(length=8)
		name = attach(None, None, f"guard-image-{key}.png", buffer.getvalue(), is_private=0)
		doc = frappe.get_doc("File", name)
		thumb = doc.make_thumbnail()
		self.assertTrue(thumb)
		thumb_path = frappe.get_site_path("public", thumb.lstrip("/"))
		self.assertTrue(os.path.exists(thumb_path))
		# upstream's own move: private, then public again
		doc = frappe.get_doc("File", name)
		doc.is_private = 1
		doc.save()
		self.assertTrue(doc.file_url.startswith("/private/files/"))
		self.assertTrue(os.path.exists(doc.get_full_path()))
		doc = frappe.get_doc("File", name)
		doc.is_private = 0
		doc.save()
		self.assertTrue(doc.file_url.startswith("/files/"))
		path = doc.get_full_path()
		deleted(name)
		self.assertFalse(os.path.exists(path))
		self.assertFalse(os.path.exists(thumb_path))
