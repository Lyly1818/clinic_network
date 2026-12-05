# Directory: open slots and booking requests (`046-directory-booking`)

Source: change spec "Lumen Solo Therapist Pivot", Change 2 and card A6; spec 3.5 (Directory), 2
(Platform: no access to clinic data). Builds on `specs/035-public-profile` (A2: the published
therapist, the Guest endpoints, their host and rate-limit rules). The other half is mental_health's
card A6 (`specs/020-booking-request` there): slots, MH Booking Request and the therapist's confirm.
Changes nothing in `clinic_network.api`.

## Decision (a person, 2026-12-05)

The Guest knows a therapist only by the public slug, and the "published" rule lives here. So the
directory owns the Guest endpoints for slots and booking requests, resolves the published
therapist, and calls hooks a clinical app implements with that therapist's `(company,
practitioner)`. A2 anticipated this ("through a hook clinic_network will define then").

## Hooks (defined here, implemented by clinical apps)

Each is a list of dotted paths in `hooks.py`; the directory calls them in order and uses the first
answer that isn't None. They get only the published therapist's `company` and `practitioner`
(never a Guest's input for those) and run as the request's user (Guest).

| Hook | Called with | Answer |
| --- | --- | --- |
| `clinic_directory_availability` | `(company, practitioner)` | `{"rules": [...], "exceptions": [...]}` (the web client's `WeeklyRule` and `AvailabilityException`), or None |
| `clinic_directory_slots` | `(company, practitioner, from_date, to_date, minutes)` | `[{"starts_at", "ends_at"}]` ISO UTC, or None |
| `clinic_directory_booking_request` | `(company, practitioner, values)` | `{"reference", "held_until"}`; a `frappe.ValidationError` carries the client's message |

With no app answering, a therapist has no hours and no slots, and a booking request is refused.
Only a Guest's request reaches the hooks: they run as the caller, and swapping the session user
mid-request isn't safe, so a signed-in caller gets no hours, no slots and no booking.

What the directory keeps of an answer (review of 5ebf60d): rule and exception rows with only the
web client's keys, each of its type (`weekday` 1-7, `HH:MM` times, a zone name, a `YYYY-MM-DD`
date, `kind` `off` or `extra`), at most 200 rows; slots whose `starts_at` and `ends_at` are short
strings, at most 1000. A read hook that fails is logged and answers as if empty. A booking hook's
plain `frappe.ValidationError` (`frappe.throw`) reaches the Guest as it is; any other error is
logged and answered "We couldn't record your request", so no DocType or record name leaks.

## Endpoints

The A2 rules hold for every one: platform host only, the published therapist only (unknown and
unpublished answer alike), the cached projection only.

**`list_therapists`, `get_therapist`** fill `availability_rules` and `availability_exceptions` from
`clinic_directory_availability`, read per request (not cached: hours and time off change outside
the directory's documents).

**`get_slots(slug, from_date=None, to_date=None, service=None)`** (Guest, GET, counted in the
reads limit): the published therapist's open slots for one of their active session types
(`service`, a session type's `id`; default the first), `[]` when there are none or the therapist
isn't published, doesn't accept new clients or uses an outside booking link. `minutes` is the
session type's, never the Guest's. Dates are `YYYY-MM-DD`; the range starts no earlier than today
and spans at most 31 days (default: today and 30 more); anything else answers `[]`.

**`request_booking(slug, service, starts_at, client_name, whatsapp_number, email=None,
consent_to_contact=0, challenge=None)`** (Guest, POST):

- rate-limited per IP (`BOOKINGS_PER_HOUR`, the IPv4 address or IPv6 /64, as signup; every
  address that doesn't parse shares one count) and for the whole platform
  (`BOOKINGS_PER_PLATFORM_HOUR`), then the signup challenge hook (`clinic_signup_challenge`, a
  CAPTCHA or Turnstile adapter) as signup does;
- name, number, email and start are strings of at most 140, 32, 140 and 40 characters;
- then per therapist (`BOOKINGS_PER_THERAPIST_HOUR`, 10): a script can't hold all of one
  therapist's times;
- the published therapist must accept new clients and use Lumen booking (no `booking_link`);
- `service` must be one of their active session types: its minutes, name and format go to the
  hook, with the Guest's name, number, email, start and consent;
- returns the hook's `{"reference", "held_until"}` and nothing else; a refusal is one message,
  the same for unknown, unpublished and not accepting ("This therapist can't take booking
  requests here.").

The built projection keeps each therapist's practitioner beside the entry (like its photo), never
in it, so the public shape is unchanged.

## Acceptance

- [ ] `get_therapist` carries the clinical app's weekly hours and time off; with no app, empty.
- [ ] `get_slots` answers only for a published therapist on the platform host, with the session
      type's minutes; an unpublished or unknown slug, another host, or an unknown service gets `[]`.
- [ ] `request_booking` reaches the hook with the published therapist's company and practitioner,
      never the Guest's; it is refused for an unpublished therapist, one not accepting new clients
      or using an outside booking link, an unknown service, a failed challenge, and past the IP
      limit.
- [ ] Neither endpoint's answer holds anything beyond the shapes above (no company, practitioner
      or other clinic data).
- [ ] clinic_network names no clinical app (rule 2): the tests register a stand-in hook.

## For a person

- `list_therapists` calls the availability hook once per therapist per request: fine for launch,
  a cache keyed on the schedules later.
- The booking limit counts per IP, like signup; the web client's server posts from one address, so
  the proxy must overwrite `X-Forwarded-For` with the client's IP (A2's L5 applies; the devbench
  nginx appends instead). Until then the per-therapist and platform limits are what hold.
- **No challenge hook, no challenge** (review H1): like signup, booking runs without a CAPTCHA
  until a `clinic_signup_challenge` adapter is installed. Refusing bookings without one is safer
  but blocks booking at launch: a person's decision. The challenge isn't tied to an action, so a
  token solved for signup is accepted for booking.
