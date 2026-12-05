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

## Endpoints

The A2 rules hold for every one: platform host only, the published therapist only (unknown and
unpublished answer alike), the cached projection only.

**`list_therapists`, `get_therapist`** fill `availability_rules` and `availability_exceptions` from
`clinic_directory_availability`, read per request (not cached: hours and time off change outside
the directory's documents).

**`get_slots(slug, from_date=None, to_date=None, service=None)`** (Guest, GET, counted in the
reads limit): the published therapist's open slots for one of their active session types
(`service`, a session type's `id`; default the first), `[]` when there are none or the therapist
isn't published. `minutes` is the session type's, never the Guest's.

**`request_booking(slug, service, starts_at, client_name, whatsapp_number, email=None,
consent_to_contact=0, challenge=None)`** (Guest, POST):

- rate-limited per IP (`BOOKINGS_PER_HOUR`, the IPv4 address or IPv6 /64, as signup), then the
  signup challenge hook (`clinic_signup_challenge`, a CAPTCHA or Turnstile adapter) as signup does;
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
  the proxy must pass the client's IP in `X-Forwarded-For` (A2's L5 applies).
