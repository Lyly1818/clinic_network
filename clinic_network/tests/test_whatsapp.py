"""A3b: frappe_whatsapp on a clinic site and the WhatsApp provider (specs/036-messaging, spec-a3b.md;
contract §2, §5, §6, §7).

Synthetic data only. Meta is never reached: the HTTP layer (`make_post_request`, `requests.get`) is
patched, and the provider refuses to run in tests outside `whatsapp.allow_http_in_tests()`.
"""

import importlib
import json
import pkgutil
from contextlib import contextmanager
from http.client import RemoteDisconnected
from unittest.mock import MagicMock, patch

import frappe
import requests
from frappe.tests.classes.context_managers import set_user
from frappe.tests.test_api import FrappeAPITestCase, make_request
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

from clinic_network import dispatch, scope, tenancy
from clinic_network.messaging import providers, templates, whatsapp
from clinic_network.messaging.providers import mock
from clinic_network.messaging.providers.whatsapp import WhatsAppProvider, classify
from clinic_network.tests.fixtures import grant_clinic, make_user
from clinic_network.tests.test_dispatch import request
from clinic_network.tests.test_messaging import CONTEXT, MARKER, MOBILE, MessagingCase, consent

LOG = "Clinic Message Log"
UPSTREAM = "frappe_whatsapp.frappe_whatsapp.doctype"
MESSAGE_POST = f"{UPSTREAM}.whatsapp_message.whatsapp_message.make_post_request"
TEMPLATE_POST = f"{UPSTREAM}.whatsapp_templates.whatsapp_templates.make_post_request"
WAMID = "wamid.TEST-0001"
FRAPPE_WHATSAPP_DOCTYPES = (
	"WhatsApp Account",
	"WhatsApp Message",
	"WhatsApp Templates",
	"WhatsApp Profiles",
	"WhatsApp Flow",
	"Bulk WhatsApp Message",
	"WhatsApp Recipient List",
	"WhatsApp Notification",
	"WhatsApp Notification Log",
	"WhatsApp Settings",
	"WhatsApp Button",
	"WhatsApp Message Fields",
	"WhatsApp Recipient",
	"WhatsApp Flow Field",
	"WhatsApp Flow Screen",
)
# Every whitelisted function and document method of frappe_whatsapp at the pin (research.md, "Other
# surfaces"). A new one fails test_no_new_whitelisted_method until it is decided (contract §6).
WHITELISTED = {
	"frappe_whatsapp.frappe_whatsapp.api.flow_endpoint.handle_flow_request",
	f"{UPSTREAM}.whatsapp_account.whatsapp_account.WhatsAppAccount.subscribe_app",
	*(
		f"{UPSTREAM}.whatsapp_flow.whatsapp_flow.WhatsAppFlow.{m}"
		for m in (
			"create_on_whatsapp",
			"delete_from_whatsapp",
			"deprecate_flow",
			"get_flow_preview",
			"get_flow_status",
			"publish_flow",
			"send_test",
			"sync_from_whatsapp",
			"upload_flow_json",
		)
	),
	f"{UPSTREAM}.whatsapp_flow.whatsapp_flow.get_whatsapp_flows",
	f"{UPSTREAM}.whatsapp_flow.whatsapp_flow.import_flow_from_whatsapp",
	f"{UPSTREAM}.whatsapp_flow.whatsapp_flow.sync_all_flows",
	f"{UPSTREAM}.whatsapp_message.whatsapp_message.WhatsAppMessage.send_read_receipt",
	f"{UPSTREAM}.whatsapp_message.whatsapp_message.send_template",
	f"{UPSTREAM}.whatsapp_notification.whatsapp_notification.call_trigger_notifications",
	f"{UPSTREAM}.whatsapp_templates.whatsapp_templates.fetch",
	"frappe_whatsapp.utils.bulk_messaging.get_progress",
	"frappe_whatsapp.utils.bulk_messaging.import_recipients",
	"frappe_whatsapp.utils.bulk_messaging.retry_failed",
	"frappe_whatsapp.utils.bulk_messaging.schedule_bulk_messages",
	"frappe_whatsapp.utils.webhook.webhook",
}
GUEST_ENDPOINTS = (
	"frappe_whatsapp.utils.webhook.webhook",
	"frappe_whatsapp.frappe_whatsapp.api.flow_endpoint.handle_flow_request",
)


def _response(status: int, body: dict):
	response = requests.Response()
	response.status_code = status
	response._content = json.dumps(body).encode()
	response.headers["content-type"] = "application/json"
	return response


def http_error(status: int, code: int | None = None, subcode: int | None = None):
	"""What Frappe's make_request raises for an HTTP error, with flags.integration_request set (upstream
	reads Meta's error body from it)."""
	# Meta's error may quote a parameter: the marker checks that no stored row keeps it
	error = {"message": f"synthetic {MARKER}", "code": code, "error_subcode": subcode}
	response = _response(status, {"error": error})

	def raise_it(*args, **kwargs):
		frappe.flags.integration_request = response
		raise requests.HTTPError(f"{status} Error", response=response)

	return raise_it


@contextmanager
def graph(messages=None, templates_status="APPROVED"):
	"""The Graph API's two POSTs, patched; yields (message calls, template calls)."""
	message_post = MagicMock(side_effect=messages or (lambda *a, **k: {"messages": [{"id": WAMID}]}))
	template_post = MagicMock(
		side_effect=lambda *a, **k: {"id": f"tpl-{template_post.call_count}", "status": templates_status}
	)
	with patch(MESSAGE_POST, message_post), patch(TEMPLATE_POST, template_post):
		yield message_post, template_post


class WhatsAppCase(MessagingCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		whatsapp.ensure_setup()
		cls.platform = cls.f.platform
		cls.sysmgr = make_user("whatsapp-sysmgr@platform.test", ["System Manager"])

	def setUp(self):
		super().setUp()
		frappe.flags.integration_request = None
		for doctype in (whatsapp.MESSAGE, whatsapp.TEMPLATES, "WhatsApp Profiles", whatsapp.ACCOUNT):
			frappe.db.delete(doctype)
		frappe.db.delete("WhatsApp Button", {"parenttype": whatsapp.TEMPLATES})

	def account(self, company=None, name=None, status="Active", **values):
		company = self.A if company is None else company
		key = name or f"Account {company}"
		return frappe.get_doc(
			{
				"doctype": whatsapp.ACCOUNT,
				"account_name": key,
				"token": "synthetic-token",
				"url": "https://graph.example.test",
				"version": "v21.0",
				"phone_id": f"phone-{frappe.scrub(key)}",
				"business_id": f"waba-{frappe.scrub(key)}",
				"app_id": "app-1",
				"webhook_verify_token": f"verify-{frappe.scrub(key)}",
				"status": status,
				"company": company,
				**values,
			}
		).insert()

	def approved(self, company=None, status="APPROVED"):
		"""An Active account for the clinic, with its template copies in `status`."""
		account = self.account(company)
		with graph(templates_status=status):
			whatsapp.ensure_templates(account.name)
		return account


# --- classification and isolation ------------------------------------------------------------------


class TestClassification(WhatsAppCase):
	def test_every_frappe_whatsapp_doctype_is_classified(self):
		installed = set(frappe.get_all("DocType", filters={"module": ["like", "%WhatsApp%"]}, pluck="name"))
		self.assertEqual(installed, set(FRAPPE_WHATSAPP_DOCTYPES))
		for doctype in FRAPPE_WHATSAPP_DOCTYPES:
			with self.subTest(doctype=doctype):
				self.assertIsNotNone(scope.scope_of(doctype))
				if scope.scope_of(doctype) == scope.DIRECT:
					self.assertTrue(scope.has_company_field(doctype))
		self.assertEqual(scope.scope_of("WhatsApp Profiles"), "platform")  # review L3
		self.assertEqual(scope.scope_of("WhatsApp Notification Log"), "platform")

	def test_clinic_members_read_no_clinics_whatsapp_rows(self):
		"""Isolation (contract §7): the DocTypes grant System Manager only, and the scope filters
		them to the clinic as well."""
		self.approved(self.B)
		rows = {
			doctype: frappe.get_all(doctype, filters={"company": self.B}, pluck="name")[0]
			for doctype in (whatsapp.ACCOUNT, whatsapp.TEMPLATES)
		}
		for user in (self.f.A.staff, self.admin_a, self.admin_b):
			for doctype, name in rows.items():
				with self.subTest(user=user, doctype=doctype), set_user(user):
					self.assertFalse(frappe.has_permission(doctype, "read", doc=name))
					try:
						listed = frappe.get_list(doctype, pluck="name")
					except frappe.PermissionError:
						listed = []
					self.assertNotIn(name, listed)
		for doctype in (whatsapp.MESSAGE, whatsapp.TEMPLATES, whatsapp.ACCOUNT):
			condition = scope.query_conditions(self.f.A.staff, doctype)
			self.assertIn(frappe.db.escape(self.A), condition)
			self.assertNotIn(frappe.db.escape(self.B), condition)


# --- only send() reaches Meta ----------------------------------------------------------------------


class TestNoSendAroundSend(WhatsAppCase):
	def outgoing(self, **values):
		return frappe.get_doc(
			{
				"doctype": whatsapp.MESSAGE,
				"type": "Outgoing",
				"to": MOBILE,
				"message": MARKER,
				"content_type": "text",
				"whatsapp_account": whatsapp.active_account(self.A) or self.account().name,
				"company": self.A,
				**values,
			}
		)

	def test_an_outgoing_message_without_the_providers_flag_is_refused(self):
		"""Desk, REST and Data Import insert through Document.insert: a flag can't be set from them."""
		with graph() as (posts, _templates):
			for user in ("Administrator", self.sysmgr):
				with self.subTest(user=user), set_user(user), self.assertRaises(frappe.PermissionError):
					self.outgoing().insert()
		posts.assert_not_called()
		self.assertFalse(frappe.db.exists(whatsapp.MESSAGE, {"message": MARKER}))

	def test_send_template_and_bulk_retry_make_no_call(self):
		from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_message.whatsapp_message import send_template

		account = self.approved()
		row = frappe.get_all(whatsapp.TEMPLATES, filters={"whatsapp_account": account.name}, pluck="name")[0]
		with graph() as (posts, _templates):
			with self.assertRaises(frappe.PermissionError):
				send_template(MOBILE, "Patient", self.f.A.patient, row)
			stored = self.outgoing()
			stored.db_insert()  # a Failed message, as bulk retry finds them
			with self.assertRaises(frappe.PermissionError):
				frappe.get_doc(whatsapp.MESSAGE, stored.name).send_outgoing()
		posts.assert_not_called()

	def test_an_incoming_message_is_still_stored(self):
		"""A3c stores inbound messages through the same controller."""
		doc = frappe.get_doc(
			{
				"doctype": whatsapp.MESSAGE,
				"type": "Incoming",
				"from": "15550002222",
				"message": "hello",
				"content_type": "text",
				"whatsapp_account": self.account().name,
				"company": self.A,
			}
		).insert()
		self.assertTrue(frappe.db.exists(whatsapp.MESSAGE, doc.name))

	def test_other_senders_records_are_refused_on_a_clinic_site(self):
		with graph() as (posts, _templates):
			for doctype, values in (
				(
					"WhatsApp Notification",
					{
						"notification_name": "synthetic",
						"reference_doctype": "Patient",
						"notification_type": "DocType Event",
						"template": "x",
					},
				),
				("Bulk WhatsApp Message", {"title": "synthetic"}),
				("WhatsApp Flow", {"flow_name": "synthetic", "whatsapp_account": self.account().name}),
			):
				with self.subTest(doctype=doctype), self.assertRaises(frappe.PermissionError):
					frappe.get_doc({"doctype": doctype, **values}).insert(ignore_links=True)
		posts.assert_not_called()

	def test_a_notification_may_be_saved_only_disabled(self):
		doc = frappe.get_doc(
			{
				"doctype": "WhatsApp Notification",
				"notification_name": "synthetic old rule",
				"reference_doctype": "Patient",
				"field_name": "mobile",
				"notification_type": "DocType Event",
				"template": "x",
				"disabled": 0,
			}
		)
		doc.db_insert()  # a rule from before the site hosted clinics
		doc = frappe.get_doc("WhatsApp Notification", doc.name)
		doc.flags.ignore_links = True
		with self.assertRaises(frappe.PermissionError):
			doc.save()  # enabled
		# while it is enabled, it sends nothing (review L5)
		self.assertIsInstance(doc, whatsapp.ClinicWhatsAppNotification)
		with patch(f"{UPSTREAM}.whatsapp_notification.whatsapp_notification.make_post_request") as post:
			doc.send_template_message(frappe.get_doc("Patient", self.f.A.patient))
			doc.send_simple_template(doc.template)
			doc.notify({"to": "1"})
			self.assertEqual(doc.send_scheduled_message(), {})
		post.assert_not_called()
		# after_migrate disables it and reports it
		with patch.object(frappe, "log_error") as logged:
			whatsapp.report_senders()
		self.assertIn(doc.name, logged.call_args.kwargs["message"])
		self.assertEqual(frappe.db.get_value("WhatsApp Notification", doc.name, "disabled"), 1)
		doc = frappe.get_doc("WhatsApp Notification", doc.name)
		doc.flags.ignore_links = True
		doc.save()  # saved disabled: allowed


# --- closed routes ---------------------------------------------------------------------------------


class TestClosedRoutes(WhatsAppCase):
	def test_the_guards_are_wired(self):
		self.assertIn(f"{whatsapp.__name__}.check_request", frappe.get_hooks("auth_hooks"))
		self.assertEqual(
			frappe.get_hooks("override_doctype_class")[whatsapp.MESSAGE],
			[f"{whatsapp.__name__}.ClinicWhatsAppMessage"],
		)

	def test_no_new_whitelisted_method(self):
		"""A frappe_whatsapp upgrade that adds a whitelisted function or document method fails here,
		so each one is decided (contract §6)."""
		import frappe_whatsapp

		for module in pkgutil.walk_packages(frappe_whatsapp.__path__, "frappe_whatsapp."):
			if ".patches." in module.name or ".test_" in module.name:
				continue
			importlib.import_module(module.name)
		found = {
			dispatch.qualified_name(fn)
			for fn in frappe.whitelisted
			if getattr(fn, "__module__", "").startswith("frappe_whatsapp")
		}
		self.assertEqual(found, WHITELISTED)
		guests = {
			dispatch.qualified_name(fn)
			for fn in frappe.guest_methods
			if getattr(fn, "__module__", "").startswith("frappe_whatsapp")
		}
		self.assertEqual(guests, set(GUEST_ENDPOINTS))

	def routes(self):
		"""(path, form) for every whitelisted name: functions by name, document methods through
		run_doc_method."""
		for name in sorted(WHITELISTED):
			module, attr = name.rsplit(".", 1)
			owner = module.rsplit(".", 1)[-1]
			if owner[:1].isupper():  # a controller class: a document method
				doctype = {
					"WhatsAppAccount": whatsapp.ACCOUNT,
					"WhatsAppFlow": "WhatsApp Flow",
					"WhatsAppMessage": whatsapp.MESSAGE,
				}[owner]
				yield "/api/method/run_doc_method", {"dt": doctype, "dn": "x", "method": attr}
			else:
				yield f"/api/method/{name}", {}

	def test_every_method_is_closed_to_clinic_members_and_platform_users(self):
		for user in (self.f.A.staff, self.admin_a, self.platform):
			for path, form in self.routes():
				with (
					self.subTest(user=user, path=path, form=form),
					set_user(user),
					request(path, **form),
					self.assertRaises(frappe.PermissionError),
				):
					whatsapp.check_request()

	def test_indirect_dispatchers_are_closed(self):
		"""Review H1: upload_file and the mapper call the whitelisted function their `method` names
		(upload_file without override_whitelisted_methods, so `closed` doesn't apply there)."""
		fetch = f"{UPSTREAM}.whatsapp_templates.whatsapp_templates.fetch"
		flows = f"{UPSTREAM}.whatsapp_flow.whatsapp_flow.get_whatsapp_flows"
		routes = (
			("/api/method/upload_file", {"method": GUEST_ENDPOINTS[0]}),
			("/api/method/upload_file", {"method": fetch}),
			("/api/v2/method/upload_file", {"method": fetch}),
			("/", {"cmd": "upload_file", "method": fetch}),
			("/api/method/frappe.model.mapper.make_mapped_doc", {"method": flows, "source_name": "x"}),
			(
				"/api/method/frappe.model.mapper.map_docs",
				{"method": flows, "source_names": "[]", "target_doc": "x"},
			),
		)
		for user in (self.f.A.staff, self.platform, "Guest"):
			for path, form in routes:
				with (
					self.subTest(user=user, path=path, form=form),
					set_user(user),
					request(path, **form),
					self.assertRaises(frappe.PermissionError),
				):
					whatsapp.check_request()
		# an upload that names no frappe_whatsapp function is untouched
		with set_user(self.f.A.staff), request("/api/method/upload_file", method="frappe.ping"):
			whatsapp.check_request()

	def test_upstream_hooks_are_pinned(self):
		"""Review L6: the nightly job installs frappe_whatsapp's master head. A new hook (a doc event,
		a scheduled job, a class override) may call Meta around send(): it fails here first."""
		import frappe_whatsapp.hooks as upstream

		hooks = {
			k: v
			for k, v in vars(upstream).items()
			if not k.startswith("_") and not callable(v) and not isinstance(v, type(upstream))
		}
		self.assertEqual(
			set(hooks),
			{
				"app_name",
				"app_title",
				"app_publisher",
				"app_description",
				"app_email",
				"app_license",
				"app_version",
				"app_include_js",
				"scheduler_events",
				"doc_events",
			},
		)
		handler = "frappe_whatsapp.utils.run_server_script_for_doc_event"
		self.assertEqual(set(hooks["doc_events"]), {"*"})
		self.assertEqual(set(hooks["doc_events"]["*"].values()), {handler})
		jobs = sorted(job for frequency in hooks["scheduler_events"].values() for job in frequency)
		self.assertEqual(
			jobs,
			sorted(
				[
					*(
						f"frappe_whatsapp.utils.trigger_whatsapp_notifications_{f}"
						for f in (
							"all",
							"hourly",
							"hourly_long",
							"daily",
							"daily_long",
							"weekly",
							"weekly_long",
							"monthly",
							"monthly_long",
						)
					),
					"frappe_whatsapp.utils.bulk_messaging.process_scheduled_bulk_messages",
					f"{UPSTREAM}.whatsapp_notification.whatsapp_notification.trigger_notifications",
				]
			),
		)

	def test_unrestricted_users_keep_them(self):
		for user in ("Administrator", self.sysmgr):
			for path, form in self.routes():
				with self.subTest(user=user, path=path), set_user(user), request(path, **form):
					whatsapp.check_request()  # no error

	def test_guest_endpoints_are_overridden_and_refuse(self):
		# What a request runs is the last override listed. An app installed after clinic_network may
		# override these too; it must call through to ours (specs/052-override-chain-rest). The 403
		# over HTTP is checked below.
		overrides = frappe.get_hooks("override_whitelisted_methods")
		for name in GUEST_ENDPOINTS:
			with self.subTest(name=name):
				self.assertIn(f"{whatsapp.__name__}.closed", overrides.get(name, []))
				with (
					set_user("Guest"),
					request(f"/api/method/{name}"),
					self.assertRaises(frappe.PermissionError),
				):
					whatsapp.check_request()
				with (
					patch.object(whatsapp, "closed", wraps=whatsapp.closed) as ours,
					set_user("Guest"),
					self.assertRaises(frappe.PermissionError),
				):
					frappe.get_attr(frappe.override_whitelisted_method(name))()
				ours.assert_called_once()
		with self.assertRaises(frappe.PermissionError):
			whatsapp.closed()

	def test_guest_endpoints_refuse_over_http(self):
		with graph() as (posts, _templates):
			for name in GUEST_ENDPOINTS:
				for http in ("get", "post"):
					with self.subTest(name=name, http=http):
						response = make_request(
							target=getattr(FrappeAPITestCase.TEST_CLIENT, http),
							args=(f"/api/method/{name}",),
							kwargs={
								"headers": {"Host": "platform.test", "X-Frappe-Site-Name": frappe.local.site}
							},
						)
						self.assertEqual(response.status_code, 403)
		posts.assert_not_called()


# --- accounts and roles ----------------------------------------------------------------------------


class TestAccounts(WhatsAppCase):
	def test_an_account_is_never_a_default(self):
		for field in ("is_default_incoming", "is_default_outgoing"):
			with self.subTest(field=field), self.assertRaises(frappe.ValidationError):
				self.account(name=f"Default {field}", **{field: 1})

	def test_an_account_belongs_to_a_clinic(self):
		for company in ("", "_Test Company"):  # none, or a Company that isn't a clinic
			with self.subTest(company=company), self.assertRaises(frappe.ValidationError):
				self.account(company=company, name=f"No clinic {company}")

	def test_one_active_account_per_clinic(self):
		self.account()
		with self.assertRaises(frappe.ValidationError):
			self.account(name="Second")
		self.account(name="Second inactive", status="Inactive")
		self.account(self.B)  # another clinic's

	def test_an_active_account_queues_its_template_copies(self):
		account = self.account()
		self.assertIn(
			(whatsapp.ENSURE_JOB, account.name),
			[(c.args[0], c.kwargs.get("account")) for c in self.enqueued.call_args_list if c.args],
		)

	def test_a_clinic_member_never_holds_whatsapp_manager(self):
		member = make_user("whatsapp-member@clinic-a.test", [])
		grant_clinic(member, self.A)
		user = frappe.get_doc("User", member)
		user.append("roles", {"role": "WhatsApp Manager"})
		with self.assertRaises(frappe.ValidationError):
			user.save()
		holder = make_user("whatsapp-manager@platform.test", ["WhatsApp Manager"])
		with self.assertRaises(frappe.ValidationError):
			grant_clinic(holder, self.B)
		self.assertIn("WhatsApp Manager", tenancy.SENDER_ROLES)


# --- template copies -------------------------------------------------------------------------------


class TestTemplateCopies(WhatsAppCase):
	def test_registry_texts_are_fit_for_meta(self):
		"""Meta refuses a body that starts or ends with a variable; upstream splits samples on commas."""
		for entry in whatsapp.copyable():
			for language, text in entry.text.items():
				with self.subTest(template=entry.name, language=language):
					found = templates.PLACEHOLDER.findall(text)
					self.assertEqual(found, list(entry.variables))  # each once, in order
					self.assertFalse(templates.PLACEHOLDER.match(text.strip()))
					self.assertFalse(text.strip().endswith("}}"))
			for variable in entry.variables:
				self.assertNotIn(",", templates.SAMPLES[variable])

	def test_a_copy_per_template_and_language_named_per_clinic(self):
		account = self.account()
		with graph() as (_posts, created):
			names = whatsapp.ensure_templates(account.name)
		expected = [(t.name, lang) for t in whatsapp.copyable() for lang in t.text]
		self.assertEqual(len(names), len(expected))
		self.assertEqual(created.call_count, len(expected))
		abbr = frappe.db.get_value("Company", self.A, "abbr")
		code = whatsapp.clinic_code(self.A)
		self.assertTrue(
			code and code == code.lower() and set(code) <= set("abcdefghijklmnopqrstuvwxyz0123456789_")
		)
		self.assertTrue(abbr)
		row = frappe.get_doc(
			whatsapp.TEMPLATES,
			{"company": self.A, "clinic_template": "session_reminder_24h", "language": "en"},
		)
		self.assertEqual(
			row.template_name,
			whatsapp.copy_name(templates.get("session_reminder_24h"), self.A, account.name, "en"),
		)
		self.assertTrue(row.template_name.startswith(f"session_reminder_24h_{code}_"))
		self.assertEqual(row.whatsapp_account, account.name)
		self.assertEqual(row.category, "UTILITY")
		self.assertEqual(row.status, "APPROVED")
		self.assertIn("{{1}}", row.template)
		self.assertIn("{{5}}", row.template)
		self.assertNotIn("client_first_name", row.template)
		self.assertEqual(row.field_names, ",".join(templates.get("session_reminder_24h").variables))
		self.assertEqual(len(row.sample_values.split(",")), 5)
		self.assertEqual([b.button_label for b in row.buttons], ["Confirm", "Reschedule"])
		self.assertEqual({b.button_type for b in row.buttons}, {"Quick Reply"})
		payload = json.loads(created.call_args_list[0].kwargs["data"])
		self.assertEqual(payload["category"], "UTILITY")
		# running again creates nothing
		with graph() as (_posts, created):
			self.assertEqual(whatsapp.ensure_templates(account.name), [])
		created.assert_not_called()

	def test_account_templates_are_never_copied(self):
		self.assertTrue(all(t.purpose != "account" for t in whatsapp.copyable()))

	def test_a_template_meta_already_has_is_recorded(self):
		account = self.account()
		with patch(TEMPLATE_POST, side_effect=http_error(400, 100, 2388024)):
			names = whatsapp.ensure_templates(account.name)
		self.assertTrue(names)
		row = frappe.get_doc(whatsapp.TEMPLATES, names[0])
		self.assertEqual(row.status, "PENDING")
		self.assertEqual(row.actual_name, row.template_name)

	def test_another_meta_error_records_nothing(self):
		account = self.account()
		with patch(TEMPLATE_POST, side_effect=http_error(400, 100, 1)), patch.object(frappe, "log_error"):
			self.assertEqual(whatsapp.ensure_templates(account.name), [])
		self.assertFalse(frappe.db.exists(whatsapp.TEMPLATES, {"company": self.A}))

	def test_status_is_read_from_meta(self):
		account = self.approved(status="PENDING")
		rows = frappe.get_all(
			whatsapp.TEMPLATES,
			filters={"company": self.A},
			fields=["template_name", "language_code", "clinic_template", "language"],
			order_by="template_name",
		)
		as_meta_has = lambda r, text=None: {  # noqa: E731
			"name": r.template_name,
			"language": r.language_code,
			"status": "APPROVED",
			"id": f"id-{r.template_name}",
			"components": [
				{"type": "BODY", "text": text or whatsapp.body(templates.get(r.clinic_template), r.language)}
			],
		}
		pages = [
			_response(
				200,
				{
					"data": [
						as_meta_has(rows[0]),
						as_meta_has(rows[1]),
						as_meta_has(rows[2], "Edited at Meta"),
					],
					"paging": {"next": "https://graph.example.test/next"},
				},
			),
			_response(200, {"data": [{"name": "someone_else", "language": "en", "status": "APPROVED"}]}),
		]
		with (
			patch("clinic_network.messaging.whatsapp.requests.get", side_effect=pages) as got,
			patch.object(frappe, "log_error") as logged,
		):
			self.assertEqual(whatsapp.read_status(account.name), 3)
		self.assertEqual(got.call_count, 2)
		self.assertEqual(got.call_args_list[0].kwargs["timeout"], whatsapp.HTTP_TIMEOUT)
		self.assertEqual(frappe.db.count(whatsapp.TEMPLATES, {"company": self.A, "status": "APPROVED"}), 2)
		# a copy whose text at Meta isn't the registry's is never sent (review L4)
		self.assertEqual(
			frappe.db.get_value(whatsapp.TEMPLATES, {"template_name": rows[2].template_name}, "status"),
			"MISMATCH",
		)
		self.assertIn(rows[2].template_name, logged.call_args.kwargs["message"])
		self.assertNotIn("synthetic-token", str(logged.call_args))

	def test_a_failed_status_read_keeps_the_copies(self):
		"""Review L3: the copies are committed before the status read, which is rolled back alone."""
		self.account()
		calls = MagicMock()
		with (
			whatsapp.allow_http_in_tests(),
			patch.object(frappe.db, "commit", calls.commit),
			patch.object(frappe.db, "rollback", calls.rollback),
			patch.object(whatsapp, "ensure_templates", calls.ensure_templates),
			patch.object(whatsapp, "read_status", calls.read_status),
			patch.object(frappe, "log_error", calls.log_error),
		):
			calls.read_status.side_effect = requests.HTTPError("503")
			whatsapp.sync()
		steps = [c[0] for c in calls.mock_calls]
		self.assertEqual(steps[:4], ["ensure_templates", "commit", "read_status", "rollback"])
		self.assertNotIn("token", str(calls.log_error.call_args))

	def test_a_clinic_that_changes_accounts_gets_copies_for_the_new_one(self):
		"""Review M1."""
		old = self.approved()
		old.reload()
		old.status = "Inactive"
		old.save()
		new = self.account(name="Replacement")
		with graph():
			created = whatsapp.ensure_templates(new.name)
		self.assertEqual(len(created), sum(len(t.text) for t in whatsapp.copyable()))
		self.assertTrue(whatsapp.approved_copy(self.A, "session_reminder_24h", "en"))
		self.assertEqual(whatsapp.approved_copy(self.A, "session_reminder_24h", "en")[1], new.name)

	def test_copy_names_never_collide(self):
		"""Review L2: two clinics whose codes collide, or a code that comes out empty."""
		entry = templates.get("session_reminder_1h")
		with patch.object(whatsapp, "clinic_code", return_value="a_b"):
			first = whatsapp.copy_name(entry, self.A, "Account one", "en")
			second = whatsapp.copy_name(entry, self.B, "Account two", "en")
		self.assertNotEqual(first, second)
		with patch.object(whatsapp, "clinic_code", return_value=""):
			name = whatsapp.copy_name(entry, self.A, "Account one", "en")
		self.assertRegex(name, r"^session_reminder_1h_[0-9a-f]{6}_en$")


# --- the provider ----------------------------------------------------------------------------------


class TestProvider(WhatsAppCase):
	def contact(self, number=MOBILE):
		return {"whatsapp": number, "email": None, "language": None, "channels": set()}

	def test_available_only_with_an_approved_copy(self):
		provider = WhatsAppProvider()
		args = (self.contact(), "session_reminder_24h", "en")
		self.assertFalse(provider.available(self.A, *args))  # no account
		self.approved(status="PENDING")
		self.assertFalse(provider.available(self.A, *args))
		frappe.db.set_value(whatsapp.TEMPLATES, {"company": self.A}, "status", "APPROVED")
		self.assertTrue(provider.available(self.A, *args))
		self.assertFalse(provider.available(self.A, self.contact(None), "session_reminder_24h", "en"))
		self.assertFalse(provider.available(self.B, *args))  # another clinic's account

	def test_a_copy_not_yet_approved_sends_by_email(self):
		"""contract §2: no_channel for WhatsApp, so channel=None falls to email."""
		self.approved(status="PENDING")
		with mock.use("email") as m, consent(whatsapp_reminder=True, email_reminder=True):
			log = self.deliver(self.send())
		self.assertEqual((log.status, log.channel), ("Sent", "email"))
		self.assertEqual(len(m["email"].sent), 1)

	def test_the_real_provider_against_frappe_whatsapp(self):
		"""The contract test (contract §5): only make_post_request is patched."""
		self.approved()
		with (
			graph() as (posts, _templates),
			whatsapp.allow_http_in_tests(),
			consent(whatsapp_reminder=True),
			patch("frappe.get_doc", wraps=frappe.get_doc) as get_doc,
		):
			log = self.deliver(self.send())
		self.assertEqual((log.status, log.channel, log.provider_message_id), ("Sent", "whatsapp", WAMID))
		posts.assert_called_once()
		url = posts.call_args.args[0]
		self.assertEqual(
			url, f"https://graph.example.test/v21.0/phone-{frappe.scrub('Account ' + self.A)}/messages"
		)
		payload = json.loads(posts.call_args.kwargs["data"])
		self.assertEqual(payload["to"], MOBILE.lstrip("+"))
		account = whatsapp.active_account(self.A)
		self.assertEqual(
			payload["template"]["name"],
			whatsapp.copy_name(templates.get("session_reminder_24h"), self.A, account, "en"),
		)
		self.assertEqual(payload["template"]["language"], {"code": "en"})
		body = next(c for c in payload["template"]["components"] if c["type"] == "body")
		self.assertEqual(
			[p["text"] for p in body["parameters"]],
			[CONTEXT[v] for v in templates.get("session_reminder_24h").variables],
		)
		# no reference record is loaded (upstream would read its fields): none is named
		self.assertNotIn(None, [c.args[0] for c in get_doc.call_args_list if c.args])
		# the stored rows keep no value
		message = frappe.get_doc(whatsapp.MESSAGE, {"message_id": WAMID})
		self.assertEqual((message.company, message.type), (self.A, "Outgoing"))
		self.assertFalse(message.body_param)
		self.assertFalse(message.template_parameters)
		self.assertFalse(message.reference_doctype or message.reference_name)
		stored = json.dumps(frappe.get_all(whatsapp.MESSAGE, fields=["*"]), default=str)
		self.assertNotIn(MARKER, stored)
		self.assertEqual(message.clinic_message_log, log.name)
		self.assertEqual(frappe.get_all("WhatsApp Profiles"), [])  # review L3, M2: none is made
		self.assertNotIn(MARKER, json.dumps(frappe.get_all(LOG, fields=["*"]), default=str))
		# erasing the log (a GDPR erasure, a purge) takes its WhatsApp row with it (review M2)
		frappe.delete_doc(LOG, log.name)
		self.assertFalse(frappe.db.exists(whatsapp.MESSAGE, message.name))

	def test_closed_in_tests_unless_opened(self):
		self.approved()
		with graph() as (posts, _templates), consent(whatsapp_reminder=True, email_reminder=False):
			log = self.deliver(self.send())
		posts.assert_not_called()
		self.assertEqual((log.status, log.reason), ("Failed", "provider_error"))
		self.assertIn("closed_in_tests", log.error)

	def test_parameters_are_one_line(self):
		self.assertEqual(whatsapp.parameter("a\nb\tc      d"), "a b c   d")
		entry = templates.get("session_reminder_1h")
		param = json.loads(whatsapp.as_body_param(entry, ("A", "B", "10:00", "Room\n1")))
		self.assertEqual(list(param), list(entry.variables))
		self.assertEqual(param["where"], "Room 1")


class TestErrors(WhatsAppCase):
	def test_classification(self):
		def wrapped(cause):
			try:
				try:
					raise cause
				except Exception:
					frappe.throw("upstream's message")
			except Exception as error:
				return classify(error)

		cases = (
			(requests.ReadTimeout(), providers.ProviderTimeout, "timeout"),
			(requests.ConnectTimeout(), providers.TemporaryError, "connection"),
			(
				requests.ConnectionError(MaxRetryError(None, "/", NewConnectionError(None, "refused"))),
				providers.TemporaryError,
				"connection",
			),
			# dropped while reading the answer: the request may have gone (review M3)
			(
				requests.ConnectionError(ProtocolError("Connection aborted.", RemoteDisconnected())),
				providers.ProviderTimeout,
				"connection_lost",
			),
			(requests.ConnectionError(), providers.ProviderTimeout, "connection_lost"),
			(requests.exceptions.ChunkedEncodingError(), providers.ProviderTimeout, "connection_lost"),
			(requests.HTTPError(response=_response(500, {})), providers.TemporaryError, "500"),
			(requests.HTTPError(response=_response(429, {})), providers.TemporaryError, "429"),
			(
				requests.HTTPError(response=_response(400, {"error": {"code": 130429}})),
				providers.TemporaryError,
				"130429",
			),
			(
				requests.HTTPError(response=_response(400, {"error": {"code": 131026}})),
				providers.PermanentError,
				"131026",
			),
			(ValueError("x"), providers.TemporaryError, "error"),
		)
		for cause, kind, code in cases:
			with self.subTest(cause=type(cause).__name__, code=code):
				error = wrapped(cause)
				self.assertIs(type(error), kind)
				self.assertEqual(error.code, code)
				self.assertNotIn("upstream's message", error.text)
		# Meta answered 200 but its answer couldn't be read: it may have gone
		error = classify(KeyError("messages"), _response(200, {}))
		self.assertEqual((type(error), error.code), (providers.ProviderTimeout, "unreadable"))

	def run_failing(self, side_effect, **answers):
		self.approved()
		with (
			graph(messages=side_effect) as (posts, _templates),
			whatsapp.allow_http_in_tests(),
			mock.use("email") as m,
			consent(**answers),
		):
			log = self.deliver(self.send())
		return log, m["email"], posts

	def test_a_timeout_is_not_retried(self):
		def timeout(*args, **kwargs):
			raise requests.ReadTimeout()

		log, email, _posts = self.run_failing(timeout, whatsapp_reminder=True)
		self.assertEqual((log.status, log.reason), ("Failed", "provider_timeout"))
		self.assertEqual(email.sent, [])

	def test_a_permanent_failure_falls_back_to_email(self):
		log, _email, _posts = self.run_failing(
			http_error(400, 131026), whatsapp_reminder=True, email_reminder=True
		)
		self.assertEqual((log.status, log.channel, log.fell_back), ("Queued", "email", 1))
		self.assertFalse(frappe.db.exists(whatsapp.MESSAGE, {"type": "Outgoing"}))
		for doctype in ("WhatsApp Notification Log", "Error Log"):
			self.assertNotIn(MARKER, json.dumps(frappe.get_all(doctype, fields=["*"]), default=str))

	def test_a_temporary_failure_is_retried(self):
		log, _email, _posts = self.run_failing(http_error(503), whatsapp_reminder=True)
		self.assertEqual((log.status, log.attempts, log.in_flight), ("Queued", 1, 0))
		self.assertTrue(log.next_attempt_at)

	def test_a_send_meta_accepted_is_sent_even_if_storing_fails(self):
		"""After Meta answered, a failure to store the row mustn't make a retry send it twice."""
		with patch.object(
			whatsapp.ClinicWhatsAppMessage, "create_whatsapp_profile", side_effect=RuntimeError
		):
			log, _email, posts = self.run_failing(None, whatsapp_reminder=True)
		self.assertEqual((log.status, log.provider_message_id), ("Sent", WAMID))
		posts.assert_called_once()

	def test_a_failure_while_blanking_the_values_is_still_sent_and_keeps_no_value(self):
		"""Review M3: the blanking is inside the same try; the row is rolled back."""
		original = frappe.db.set_value

		def set_value(doctype, *args, **kwargs):
			if doctype == whatsapp.MESSAGE:
				raise frappe.QueryDeadlockError("synthetic")
			return original(doctype, *args, **kwargs)

		with patch.object(frappe.db, "set_value", side_effect=set_value):
			log, _email, _posts = self.run_failing(None, whatsapp_reminder=True)
		self.assertEqual((log.status, log.provider_message_id), ("Sent", WAMID))
		self.assertFalse(frappe.db.exists(whatsapp.MESSAGE, {"type": "Outgoing"}))

	def test_an_answer_that_cant_be_read_is_not_retried(self):
		"""Review M3: Meta said 200 but gave no message id: the message may have gone."""

		def unreadable(*args, **kwargs):
			frappe.flags.integration_request = _response(200, {"unexpected": True})
			return {"unexpected": True}

		log, _email, _posts = self.run_failing(unreadable, whatsapp_reminder=True, email_reminder=True)
		self.assertEqual((log.status, log.reason), ("Failed", "provider_timeout"))
