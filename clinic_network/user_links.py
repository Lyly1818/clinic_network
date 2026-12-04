"""Link-to-User values written by clinic members name only their clinic's users (spec 3.4; specs/012).

Frappe validates links (`Document._validate_links`, "Could not find User x") before any document
event runs, and a successful save answers differently, so every writable Link-to-User field would
tell a clinic member whether an email has an account anywhere on the platform. The permission
check runs just before link validation, so the rule lives in a wildcard `has_permission` hook.
"""

from typing import Any

import frappe
from frappe import _
from frappe.utils import cint

from clinic_network import api, tenancy

CHECKED_PTYPES = frozenset({"create", "write", "submit"})


# Fields that hold a user's name without being a Link: Frappe validates no link for them, and a
# "Read Only" field isn't read-only on the server. Marley's Patient.user_id (the portal login) is one;
# set through the REST API it told a clinic member whether an address had an account, and what kind
# (post-merge review of PR #47, H1; specs/039-patient-user-id).
USER_VALUE_FIELDTYPES = frozenset({"Read Only", "Data"})


def _user_fields(meta) -> list[str]:
	links = [df.fieldname for df in meta.get_link_fields() if df.options == "User"]
	values = [
		df.fieldname for df in meta.fields if df.fieldtype in USER_VALUE_FIELDTYPES and df.options == "User"
	]
	return links + values


def user_link_fields(doctype: str) -> list[tuple[str | None, str]]:
	"""(table fieldname or None, fieldname) of each field that names a user (Link to User, or a Read
	Only or Data field whose options are User) of the DocType and of its child tables, custom fields
	included."""
	meta = frappe.get_meta(doctype)
	fields = [(None, fieldname) for fieldname in _user_fields(meta)]
	for table in meta.get_table_fields():
		fields += [(table.fieldname, fieldname) for fieldname in _user_fields(frappe.get_meta(table.options))]
	return fields


def affected_doctypes() -> list[str]:
	"""Non-child DocTypes with a Link-to-User field of their own or in a child table."""
	return [
		dt
		for dt in frappe.get_all("DocType", filters={"istable": 0}, pluck="name", order_by="name")
		if user_link_fields(dt)
	]


def _values(doc):
	"""(table, fieldname, value) for each user the record names: Link fields, child-table Link
	fields, and Dynamic Links (of the record or its rows) whose type is User."""
	for table, fieldname in user_link_fields(doc.doctype):
		rows = (doc.get(table) or []) if table else [doc]
		for row in rows:
			yield table, fieldname, row.get(fieldname)
	rows = [(None, doc)]
	for df in doc.meta.get_table_fields():
		rows += [(df.fieldname, row) for row in doc.get(df.fieldname) or []]
	for table, row in rows:
		for df in frappe.get_meta(row.doctype).get_dynamic_link_fields():
			if row.get(df.options) == "User":
				yield table, df.fieldname, row.get(df.fieldname)


def _readable(doc) -> bool:
	"""Whether the member may read the stored record: only then may "unchanged" count, or a save
	of a record they can't see would tell them what its fields hold."""
	if doc.is_new() or not doc.name:
		return False
	try:
		return frappe.has_permission(doc.doctype, "read", doc=doc.name)  # the stored record, by name
	except frappe.DoesNotExistError:
		return False


def _stored(doc, table: str | None, fieldname: str) -> set:
	"""Values the field holds in the database (any row of the table, for a child field)."""
	if not table:
		return {frappe.db.get_value(doc.doctype, doc.name, fieldname)}
	child = doc.meta.get_field(table).options
	filters = {"parent": doc.name, "parenttype": doc.doctype, "parentfield": table}
	return set(frappe.get_all(child, filters=filters, pluck=fieldname))


def refuse(exception=frappe.PermissionError):
	"""The one answer to a user value a clinic member may not set, whether that user exists in
	another clinic, is a platform user, doesn't exist, or (for stricter fields such as Healthcare
	Practitioner.user_id) isn't allowed there. Shared, so the guards can't be told apart."""
	frappe.throw(_("This user can't be linked here."), exception)


def has_permission(doc, ptype=None, user=None, debug=False) -> bool:
	"""has_permission["*"]: can only deny. For a clinic member writing as themselves, each new or
	changed user value must belong to the member's own clinic. Never the record's `company`: Frappe
	runs this before `scope.has_permission`, so a payload naming another clinic would otherwise
	learn who belongs to it. A value counts as unchanged only on a stored record the member can
	read."""
	if ptype not in CHECKED_PTYPES or (user and user != frappe.session.user):
		return True
	kind, clinic = tenancy.access(user)
	if kind != tenancy.CLINIC:
		return True
	readable = None
	for table, fieldname, value in _values(doc):
		if not value or not isinstance(value, str) or tenancy.user_clinics(value) == {clinic}:
			continue
		if readable is None:
			readable = _readable(doc)
		if not readable or value not in _stored(doc, table, fieldname):
			refuse()
	return True


# --- endpoints that save with ignore_permissions -----------------------------------------------------
# Assign To and Share insert the ToDo / DocShare with ignore_permissions=True, so `has_permission`
# never sees the user they name, and Frappe's link validation (or the share's clinic check) answers
# differently for an existing and a missing user. Each endpoint checks the users first, then runs
# upstream unchanged (override_whitelisted_methods).


def check_users(users) -> None:
	"""For a clinic member: every named user must belong to their clinic (one answer otherwise)."""
	kind, clinic = tenancy.access()
	if kind != tenancy.CLINIC:
		return
	for user in users:
		if user and (not isinstance(user, str) or tenancy.user_clinics(user) != {clinic}):
			refuse()


def _assignees(request_args) -> list:
	value = (request_args if request_args is not None else frappe.local.form_dict).get("assign_to")
	if isinstance(value, str):
		try:
			value = frappe.parse_json(value)
		except ValueError:
			pass  # upstream refuses it
	return value if isinstance(value, list) else [value]


# The overrides keep upstream's signature, `args` included: Frappe calls them in its place.
@frappe.whitelist()  # nosemgrep: overusing-args
def assign_to_add(args: dict[str, Any] | None = None):
	from frappe.desk.form import assign_to

	check_users(_assignees(args))
	return assign_to.add(args)


@frappe.whitelist()  # nosemgrep: overusing-args
def assign_to_add_multiple(args: dict[str, Any] | None = None):
	from frappe.desk.form import assign_to

	check_users(_assignees(args))
	return assign_to.add_multiple(args)


@frappe.whitelist()
def share_add(doctype: str, name: str | int, user: str | None = None, **kwargs):
	"""Every argument but `user` and `flags` goes to upstream as given (read, write, share, ...).
	Upstream hands `**kwargs` on to `add_docshare(flags=...)`, whose `ignore_share_permission` skips
	the share permission check. Frappe already drops `flags` from request arguments
	(`frappe.get_newargs`); dropping it here too keeps that true for any other caller."""
	from frappe import share

	check_users([user])
	kwargs.pop("flags", None)
	return share.add(doctype, name, user=user, **kwargs)


@frappe.whitelist()
def share_set_permission(
	doctype: str,
	name: str | int,
	user: str | None,
	permission_to: str,
	value: str | bool | int = 1,
	everyone: str | bool | int = 0,
):
	from frappe import share

	if cint(value):  # removing a share needs no check (and may name a user who has left)
		check_users([user])
	return share.set_permission(doctype, name, user, permission_to, value=value, everyone=everyone)


# --- lookups by email or mobile (wave 2 isolation review H2, M5, M6; specs/027-user-enumeration) ------


def normalised_email(email: str | None) -> str:
	"""The address as User.autoname names the account: stripped and lower-cased. Frappe validates
	a Data email field stripped but stores it as sent, so " x@y" and "x@y" are one account."""
	return (email or "").strip().lower()


def has_account(email: str | None) -> bool:
	"""A User of that name or email, in any clinic or none (the database compares without case)."""
	email = normalised_email(email)
	return bool(email) and bool(frappe.db.exists("User", email) or frappe.db.exists("User", {"email": email}))


class ClinicPatientMixin:
	"""Patient (extend_doctype_class). Marley's "Invite as User" (on by default) looked up User by
	email or mobile with no permission check and refused with "User exists with Email x, Mobile y":
	any clinic member who can create a Patient learned the contact details of any account on the
	platform, and from a phone number, its email (review H2)."""

	def create_website_user(self):
		"""On a site that hosts clinics, an email that already has an account, whoever's it is,
		gets one outcome: nothing is created or linked and nothing is named. The mobile number
		never decides anything and isn't copied to the new account (User.mobile_no is unique, so
		a taken number would refuse the insert: the same question by another route)."""
		if not tenancy.clinic_companies():
			return super().create_website_user()
		email = normalised_email(self.email)
		if has_account(email):
			return
		frappe.db.savepoint("clinic_patient_user")
		try:
			user = self._insert_portal_user(email)
		except frappe.DuplicateEntryError, frappe.UniqueValidationError:
			# an account the lookup above didn't match: the same outcome, and nothing named
			# (PR #47 review M1)
			frappe.db.rollback(save_point="clinic_patient_user")
			frappe.clear_messages()
			return
		self.db_set("user_id", user.name)
		tenancy.clear_membership_cache()

	def _insert_portal_user(self, email: str):
		with api.cross_clinic("create a patient's portal user (Invite as User)"):
			user = frappe.get_doc(
				{
					"doctype": "User",
					"first_name": self.first_name,
					"last_name": self.last_name,
					"email": email,
					"user_type": "Website User",
					"gender": self.sex,
					"phone": self.phone,
					"birth_date": self.dob,
				}
			)
			user.flags.ignore_permissions = True  # as upstream: a clinic member can't create Users
			user.enabled = True
			user.send_welcome_email = True
			user.add_roles("Patient")  # saves the new User
		return user


def clear_foreign_contact_user(doc, method=None):
	"""Contact validate (after its controller): Contact.validate fills `user` with any User whose
	email matches, after the has_permission check above has run, linking another clinic's account
	and confirming that it exists (review M6). A user that isn't a member of the Contact's clinic
	is cleared, whatever the reason; a user already stored on the record stays."""
	if not doc.get("user") or not tenancy.clinic_companies():
		return
	if not doc.is_new() and not doc.has_value_changed("user"):
		return
	clinic = doc.get("company") or tenancy.current_clinic()
	if clinic and tenancy.user_clinics(doc.user) != {clinic}:
		doc.user = None


CREATE_CONTACT_JOB = "frappe.core.doctype.user.user.create_contact"


def keep_foreign_user_details_out(doc, method=None):
	"""Contact validate. Frappe's create_contact, queued on every User save, copies the user's name,
	gender, phone and mobile into the newest Contact with their email, site-wide, and saves it with
	permissions off as whoever saved the User: Guest after "forgot password" or an accepted invite,
	a platform user, Administrator. A clinic member who made a Contact with another clinic's
	account's email would get that account's details (PR #47 review H1).

	On an existing Contact of a clinic, a save by someone who isn't acting for that clinic leaves
	the Contact as it was when it holds the email of an account outside the clinic. Administrator
	(and `cross_clinic`) is held to this only inside the create_contact job."""
	if doc.is_new() or not tenancy.clinic_companies():
		return
	clinic = doc.get("company")
	if not clinic:
		return
	kind, own = tenancy.access()
	if kind == tenancy.CLINIC and own == clinic:
		return
	if kind == tenancy.ALL and (getattr(frappe.local, "job", None) or {}).get("method") != CREATE_CONTACT_JOB:
		return
	emails = {normalised_email(row.email_id) for row in doc.get("email_ids") or [] if row.email_id}
	if not emails:
		return
	users = frappe.get_all("User", filters={"name": ["in", list(emails)]}, pluck="name")
	if all(tenancy.user_clinics(user) == {clinic} for user in users):
		return
	before = doc.get_doc_before_save()
	if not before:
		return
	for df in doc.meta.fields:
		if df.fieldtype in frappe.model.table_fields or df.fieldtype not in frappe.model.no_value_fields:
			doc.set(df.fieldname, before.get(df.fieldname))
	# No trace either: `modified_by` would name whoever saved the User, and the clinic's open forms
	# and lists would hear of the save (post-merge review M1).
	doc.modified, doc.modified_by = before.modified, before.modified_by
	doc.flags.notify_update = False


UNIQUE_PROFILE_FIELDS = ("mobile_no", "username")


def refuse_unique_profile_values(doc, method=None):
	"""User before_validate. `mobile_no` and `username` are unique site-wide: a clinic member saving
	their own profile learned whether any account on the platform held a number ("Mobile No must be
	unique") or a username ("Username x already exists") (post-merge review M2). For a clinic member,
	any new value is refused, whoever holds it or not, with one answer; removing one's own is allowed.
	The platform sets them."""
	if frappe.flags.get("cross_clinic") or tenancy.access()[0] != tenancy.CLINIC:
		return
	for fieldname in UNIQUE_PROFILE_FIELDS:
		if doc.get(fieldname) and (doc.is_new() or doc.has_value_changed(fieldname)):
			frappe.throw(_("Mobile numbers and usernames are set by the platform."), frappe.PermissionError)


def drop_other_clinics_contacts(doc, method=None):
	"""Communication validate. For an email, Frappe links every Contact that has a sender's or
	recipient's address, site-wide, and the records each Contact links. `scope.validate_clinic`
	(a "*" hook, so it runs after this one) then refused an address that another clinic's Contact
	holds and accepted any other: a clinic member learned that another clinic knows the address,
	without sending anything (post-merge review M3). For a clinic member, those Contacts and the
	records Frappe added from any Contact that belong to another clinic are dropped, so every
	address gets one outcome. A link the member names that no Contact brought is still refused."""
	if frappe.flags.get("cross_clinic") or not doc.get("timeline_links"):
		return
	kind, clinic = tenancy.access()
	if kind != tenancy.CLINIC:
		return
	from clinic_network.scope import company_of

	others = tenancy.clinic_companies() - {clinic}
	dropped = set()
	for contact in {row.link_name for row in doc.timeline_links if row.link_doctype == "Contact"}:
		links = frappe.get_all(
			"Dynamic Link",
			filters={"parenttype": "Contact", "parent": contact, "parentfield": "links"},
			fields=["link_doctype", "link_name"],
		)
		brought = {(row.link_doctype, row.link_name) for row in links}
		if company_of("Contact", contact) in others:
			dropped |= {("Contact", contact)} | brought
		else:
			dropped |= {link for link in brought if company_of(*link) in others}
	if dropped:
		kept = [row for row in doc.timeline_links if (row.link_doctype, row.link_name) not in dropped]
		doc.set("timeline_links", kept)


def visible_users(users) -> list[str]:
	"""For a clinic member, the named users they may learn of: themselves; for staff, their clinic's
	staff and clients; for a portal client, their clinic's staff. Others get upstream's answer."""
	users = [u for u in users if isinstance(u, str)]
	kind, clinic = tenancy.access()
	if kind in (tenancy.ALL, tenancy.PLATFORM):
		return users
	me = frappe.session.user
	if kind != tenancy.CLINIC:
		return [u for u in users if u == me]
	staff = _clinic_users(clinic)
	if me in staff:
		return [u for u in users if u == me or tenancy.user_clinics(u) == {clinic}]
	return [u for u in users if u == me or u in staff]


@frappe.whitelist()
def get_recipient_avatars(emails: str) -> dict:
	"""frappe.email.get_recipient_avatars returned any account's full name and time zone for an
	email, with no permission check (PR #47 review M2). Accounts a clinic member may not learn of
	are answered as addresses without an account: their contact image, if the caller may read one."""
	from frappe import email as frappe_email

	answer = frappe_email.get_recipient_avatars(emails)
	info = answer.get("user_info") or {}
	hidden = set(info) - set(visible_users(list(info)))
	if not hidden:
		return answer
	for user in hidden:
		info.pop(user)
	images = answer.setdefault("contact_images", {})
	if frappe.has_permission("Contact"):
		for row in frappe.get_list(
			"Contact",
			fields=["`tabContact Email`.email_id", "image"],
			filters=[["Contact Email", "email_id", "in", list(hidden)], ["Contact", "image", "is", "set"]],
			limit_page_length=0,
		):
			if row.email_id:
				images.setdefault(row.email_id.lower(), row.image)
	return answer


@frappe.whitelist()
def get_user_info_for_viewers(users: str | list[str]):
	"""frappe.desk.form.load.get_user_info_for_viewers: the same, for a list of user names."""
	from frappe.desk.form import load

	names = frappe.parse_json(users)
	names = names if isinstance(names, list) else [names]
	return load.get_user_info_for_viewers(visible_users(names))


@frappe.whitelist()
def get_names_for_mentions(search_term: str, page_length: int = 10):
	"""frappe.desk.search.get_names_for_mentions read every enabled System User, site-wide, with no
	permission check (review M5). A clinic member gets only their own clinic's users, and only the
	User Groups whose members all belong to it."""
	from frappe.desk import search

	kind, clinic = tenancy.access()
	if kind != tenancy.CLINIC:
		return search.get_names_for_mentions(search_term, page_length=page_length)
	if not search_term or not search_term.strip():
		return []
	page_length = min(max(cint(page_length), 1), search.MAX_MENTIONS_PAGE_LENGTH)
	term = search_term.lower()
	members = _clinic_users(clinic)

	mentions = []
	for user in frappe.cache.get_value("users_for_mentions", search.get_users_for_mentions):
		if user["id"] in members and term in (user["value"] or "").lower():
			mentions.append({**user, "link": frappe.utils.get_url_to_form("User", user["id"])})
	for group in frappe.cache.get_value("user_groups", search.get_user_groups):
		if term in group["value"].lower() and _group_of(group["id"], members):
			mentions.append({**group, "link": frappe.utils.get_url_to_form("User Group", group["id"])})
	return sorted(mentions, key=lambda d: d["value"])[:page_length]


def _clinic_users(clinic: str) -> set[str]:
	"""Users of exactly this clinic among its User Permission holders (staff)."""
	users = frappe.get_all(
		"User Permission", filters={"allow": "Company", "for_value": clinic}, pluck="user", distinct=True
	)
	return {u for u in users if tenancy.user_clinics(u) == {clinic}}


def _group_of(group: str, members: set[str]) -> bool:
	users = set(frappe.get_all("User Group Member", filters={"parent": group}, pluck="user"))
	return bool(users) and users <= members
