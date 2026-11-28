"""Per-clinic field encryption (spec 7; research R9).

AES-256-GCM. Each clinic has a 32-byte data key, stored in Clinic Account.wrapped_data_key wrapped
by the master key; the Company name is the associated data of both the wrapped key and every
value, so a value moved to another clinic fails to authenticate.
"""

import base64
import hashlib
import hmac
import os

import frappe
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from frappe import _

from clinic_network import tenancy

PREFIX = "enc:v1:"
NONCE_BYTES = 12


class ClinicDecryptionError(frappe.ValidationError):
	pass


def _master_key() -> bytes:
	encoded = os.environ.get("CLINIC_MASTER_KEY") or frappe.conf.get("clinic_master_key")
	if not encoded:
		frappe.throw(_("The clinic master key is not configured."))
	try:
		key = base64.b64decode(encoded, validate=True)
	except ValueError:
		key = b""
	if len(key) != 32:
		frappe.throw(_("The clinic master key must be 32 bytes, base64-encoded."))
	return key


def _master() -> AESGCM:
	return AESGCM(_master_key())


def derived_key(label: str) -> bytes:
	"""A key for another purpose (for example the audit chain), derived from the master key so it
	is never stored in the database."""
	return hmac.new(_master_key(), f"clinic-network:{label}".encode(), hashlib.sha256).digest()


def _key_aad(company: str) -> bytes:
	return b"clinic-data-key:" + company.encode()


def new_wrapped_key(company: str) -> str:
	"""A fresh data key for `company`, wrapped by the master key."""
	nonce = os.urandom(NONCE_BYTES)
	wrapped = _master().encrypt(nonce, AESGCM.generate_key(bit_length=256), _key_aad(company))
	return base64.b64encode(nonce + wrapped).decode()


def _clinic_key(company: str) -> AESGCM:
	cache = tenancy.local_cache("clinic_data_keys")
	if company not in cache:
		wrapped = frappe.db.get_value("Clinic Account", {"company": company}, "wrapped_data_key")
		if not wrapped:
			frappe.throw(_("Clinic {0} has no data key.").format(company))
		raw = base64.b64decode(wrapped)
		try:
			key = _master().decrypt(raw[:NONCE_BYTES], raw[NONCE_BYTES:], _key_aad(company))
		except InvalidTag:
			raise ClinicDecryptionError(_("The data key of clinic {0} can't be unwrapped.").format(company))
		cache[company] = AESGCM(key)
	return cache[company]


def encrypt(text: str | None, company: str) -> str | None:
	if not text or text.startswith(PREFIX):
		return text
	nonce = os.urandom(NONCE_BYTES)
	ciphertext = _clinic_key(company).encrypt(nonce, text.encode(), company.encode())
	return PREFIX + base64.b64encode(nonce + ciphertext).decode()


def decrypt(value: str | None, company: str) -> str | None:
	if not value or not value.startswith(PREFIX):
		return value
	try:
		raw = base64.b64decode(value[len(PREFIX) :], validate=True)
		plain = _clinic_key(company).decrypt(raw[:NONCE_BYTES], raw[NONCE_BYTES:], company.encode())
	except InvalidTag, ValueError:
		raise ClinicDecryptionError(_("This value can't be decrypted for clinic {0}.").format(company))
	return plain.decode()
