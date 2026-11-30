"""Shared helpers for the provisioning and domain tests (synthetic data only)."""

import re
from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.tests.classes.context_managers import set_user

from clinic_network import provisioning

PLATFORM_DOMAIN = "platform.test"
SETTINGS = "Clinic Provisioning Settings"


def configure(**values) -> None:
	settings = frappe.get_single(SETTINGS)
	settings.update(
		{
			"platform_domain": PLATFORM_DOMAIN,
			"url_scheme": "https",
			"signup_enabled": 1,
			"verification_hours": 24,
			"reserved_slugs": "",
			"default_country": "United States",
			"domain_claim_days": 7,
			"max_clinics_per_hour": 1000,
			"max_clinics_per_day": 1000,
			"brand_names": "",
			"signup_countries": "United States\nGermany",
			"activation_days": 7,
			**values,
		}
	)
	settings.save()


def unique_slug(prefix: str = "clinic") -> str:
	return f"{prefix}-{frappe.generate_hash(length=8).lower()}"


def signup_values(slug: str | None = None, **overrides) -> dict:
	slug = slug or unique_slug()
	return {
		"clinic_name": f"Synthetic Clinic {slug}",
		"slug": slug,
		"email": f"admin@{slug}.example",
		"first_name": "Ada",
		"last_name": "Admin",
		**overrides,
	}


class Mailbox:
	"""Captures the emails provisioning sends (provisioning._send_mail)."""

	def __init__(self):
		self.sent: list[dict] = []

	def __call__(self, recipient, subject, message):
		self.sent.append({"to": recipient, "subject": subject, "message": message})

	def to(self, recipient) -> list[dict]:
		return [m for m in self.sent if m["to"] == recipient]

	def token_for(self, recipient) -> str:
		(token,) = {
			t
			for m in self.to(recipient)
			for t in re.findall(r"clinic-signup-verify\?token=([\w-]+)", m["message"])
		}
		return token

	def activation_for(self, recipient) -> tuple[str, str]:
		"""(host, token) of the activation link sent to `recipient`."""
		(match,) = {
			found
			for m in self.to(recipient)
			for found in re.findall(r"https?://([^/\"']+)/clinic-activate\?token=([\w-]+)", m["message"])
		}
		return match


@contextmanager
def mailbox():
	box = Mailbox()
	with patch.object(provisioning, "_send_mail", side_effect=box):
		yield box


def guest_signup(**values):
	with set_user("Guest"):
		return provisioning.signup(**values)


def guest_verify(token: str):
	with set_user("Guest"):
		return provisioning.verify_signup(token)


def signup_by_slug(slug: str):
	return frappe.get_doc("Clinic Signup", {"slug": slug})


def confirmed_signup(box: Mailbox, **overrides) -> str:
	"""A signed-up and confirmed signup (the provisioning job not run). Returns its name."""
	values = signup_values(**overrides)
	guest_signup(**values)
	with patch("frappe.enqueue"):
		guest_verify(box.token_for(values["email"]))
	return frappe.db.get_value("Clinic Signup", {"claimed_slug": values["slug"]}, "name")


def _fresh_transaction() -> None:
	# What a commit or rollback does to Frappe's bookkeeping, without ending the test's
	# transaction: the write count starts again (the job always builds in a fresh transaction;
	# a test class that provisions many clinics would otherwise pass Frappe's 200,000-write limit
	# and trigger its commit-on-many-writes inside a build).
	frappe.db.transaction_writes = 0


def run_job(signup: str) -> None:
	"""The provisioning job inside the test's transaction."""
	with (
		patch.object(provisioning, "_commit", side_effect=_fresh_transaction),
		patch.object(provisioning, "_rollback", side_effect=_fresh_transaction),
	):
		provisioning.provision(signup)


def bulk_release(before_job=None, **filters):
	"""release_held as its caller sees it, then its background job inside the test's transaction.
	`before_job` runs between the two. Returns (the count release_held gave, the job's commits)."""
	with patch("frappe.enqueue") as enqueue:
		count = provisioning.release_held(**filters)
	if not enqueue.called:
		return count, None
	queued = enqueue.call_args.kwargs
	if before_job:
		before_job()
	with patch.object(provisioning, "_commit", side_effect=_fresh_transaction) as commit:
		provisioning.release_held_job(names=queued["names"], requested_by=queued["requested_by"])
	return count, commit
