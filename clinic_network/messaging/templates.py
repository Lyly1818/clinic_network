"""The message template registry (specs/036-messaging, contract §2).

clinic_network owns every template: a clinical app can't add one; it asks the platform. Template
text carries no diagnosis, scale name, medication or clinical detail (spec 8), and no variable is a
credential (review M7): a link points to a page where the client signs in, never signs them in.

Each template has one plain text per language, with `{{ variable }}` placeholders, filled by plain
substitution (no template engine: a value is never read as template code). A subject is fixed text,
never a placeholder: Frappe's redaction after sending keeps the email's headers (review M1). Email renders it as the
body (each line a paragraph, every value escaped); WhatsApp submits a copy per clinic to Meta, with
positional placeholders (messaging/whatsapp.py).

Meta refuses a WhatsApp body that starts or ends with a variable, so every text ends with a fixed
sentence (spec-a3b, difference 1). SAMPLES holds an example per variable, which Meta's review needs;
upstream splits them on commas, so none has one.
"""

import re
from dataclasses import dataclass, field

from frappe.utils import escape_html

DEFAULT_LANGUAGE = "en"
PLACEHOLDER = re.compile(r"\{\{\s*(\w+)\s*\}\}")


@dataclass(frozen=True)
class Template:
	name: str
	purpose: str
	variables: tuple[str, ...]
	subject: dict[str, str]  # language -> subject: fixed text, no placeholder
	text: dict[str, str]  # language -> text
	buttons: tuple[tuple[str, dict[str, str]], ...] = field(default=())  # (action id, language -> label)


@dataclass(frozen=True)
class Rendered:
	subject: str
	text: str
	html: str
	values: tuple[str, ...] = ()  # in the order of the template's variables (WhatsApp sends these)


_REMINDER_24H = Template(
	name="session_reminder_24h",
	purpose="reminder",
	variables=("client_first_name", "therapist_name", "session_date", "session_time", "where"),
	subject={"en": "A reminder of your session"},
	text={
		"en": "Hi {{ client_first_name }},\n"
		"This is a reminder of your session with {{ therapist_name }} on {{ session_date }} at "
		"{{ session_time }}.\n"
		"Where: {{ where }}\n"
		"See you then."
	},
	buttons=(("confirm", {"en": "Confirm"}), ("reschedule", {"en": "Reschedule"})),
)
_REMINDER_1H = Template(
	name="session_reminder_1h",
	purpose="reminder",
	variables=("client_first_name", "therapist_name", "session_time", "where"),
	subject={"en": "Your session starts soon"},
	text={
		"en": "Hi {{ client_first_name }},\n"
		"Your session with {{ therapist_name }} starts at {{ session_time }}.\n"
		"Where: {{ where }}\n"
		"See you soon."
	},
)
_REQUEST_RECEIVED = Template(
	name="booking_request_received",
	purpose="booking",
	variables=("client_first_name", "therapist_name", "booking_reference"),
	subject={"en": "We received your booking request"},
	text={
		"en": "Hi {{ client_first_name }},\n"
		"{{ therapist_name }} received your booking request and will reply soon.\n"
		"Your reference: {{ booking_reference }}\n"
		"Keep it for your records."
	},
)
_BOOKING_CONFIRMED = Template(
	name="booking_confirmed",
	purpose="booking",
	variables=("client_first_name", "therapist_name", "session_date", "session_time", "where"),
	subject={"en": "Your session is booked"},
	text={
		"en": "Hi {{ client_first_name }},\n"
		"Your session with {{ therapist_name }} is booked for {{ session_date }} at {{ session_time }}.\n"
		"Where: {{ where }}\n"
		"See you then."
	},
	buttons=(("reschedule", {"en": "Reschedule"}),),
)
_CHECKIN_DUE = Template(
	name="checkin_due",
	purpose="checkin",
	variables=("client_first_name", "therapist_name", "checkin_link"),
	subject={"en": "A short check-in for you"},
	text={
		"en": "Hi {{ client_first_name }},\n"
		"{{ therapist_name }} has sent you a short check-in.\n"
		"Open it here: {{ checkin_link }}\n"
		"It takes a few minutes."
	},
)
_MISSED_FOLLOWUP = Template(
	name="missed_session_followup",
	purpose="followup",
	variables=("client_first_name", "therapist_name", "rebook_link"),
	subject={"en": "Book your next session"},
	text={
		"en": "Hi {{ client_first_name }},\n"
		"We missed you at your session with {{ therapist_name }}. When you are ready, you can book "
		"another time here: {{ rebook_link }}\n"
		"Take care."
	},
)
# `account` (specs/050-code-sign-in): email only, never copied to WhatsApp, never through api.send.
# The one kind of template whose variable is a credential: the person asked for it, and the email is
# redacted once sent (contract §1).
_SIGN_IN_CODE = Template(
	name="sign_in_code",
	purpose="account",
	variables=("code",),
	subject={"en": "Your sign-in code"},
	text={
		"en": "Your sign-in code is {{ code }}\n"
		"It works for 10 minutes, once. Never share it: nobody from your clinic will ask you for it.\n"
		"If you didn't ask for it, you can ignore this email."
	},
)

TEMPLATES: dict[str, Template] = {
	t.name: t
	for t in (
		_REMINDER_24H,
		_REMINDER_1H,
		_REQUEST_RECEIVED,
		_BOOKING_CONFIRMED,
		_CHECKIN_DUE,
		_MISSED_FOLLOWUP,
		_SIGN_IN_CODE,
	)
}


# An example per variable, for Meta's review of each clinic's copy (synthetic; no commas).
SAMPLES = {
	"client_first_name": "Ama",
	"therapist_name": "Kofi Mensah",
	"session_date": "Monday 11 January",
	"session_time": "10:00",
	"where": "Online https://meet.example.com/abc-defg",
	"booking_reference": "K7Q2MX",
	"checkin_link": "https://clinic.example.com/checkin",
	"rebook_link": "https://clinic.example.com/book",
}


def get(name: str) -> Template | None:
	return TEMPLATES.get(name)


def language_for(template: Template, language: str | None) -> str:
	"""The recipient's language when the template has it, else English."""
	language = (language or "").split("-")[0].lower()
	return language if language in template.text else DEFAULT_LANGUAGE


def fill(text: str, values: dict[str, str]) -> str:
	"""`text` with each `{{ variable }}` replaced by its value, in one pass (a value containing a
	placeholder stays as it is)."""
	return PLACEHOLDER.sub(lambda m: values[m.group(1)], text)


def render(template: Template, language: str, values: dict[str, str]) -> Rendered:
	"""The template's subject (fixed), text and HTML body with `values` (escaped in the HTML)."""
	subject = template.subject[language]
	if PLACEHOLDER.search(subject):
		raise ValueError(f"The subject of {template.name!r} has a placeholder")
	text = fill(template.text[language], values)
	escaped = {k: escape_html(v) for k, v in values.items()}
	html = "".join(
		f"<p>{fill(escape_html(line), escaped)}</p>" for line in template.text[language].split("\n")
	)
	return Rendered(
		subject=" ".join(subject.split()),
		text=text,
		html=html,
		values=tuple(values[v] for v in template.variables),
	)
