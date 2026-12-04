# Fix: Patient.user_id and three profile and email probes tell a clinic member nothing (post-merge review of PR #47)

Spec sections: 3.4 (every access path stays inside the clinic), 7 (clinic isolation: one clinic
never learns that another clinic's accounts exist), 11 (isolation tests). Findings H1, M1, M2 and
M3 of the post-merge review of PR #47 (`reviews/pr47-user-enumeration-post-merge-review-a766251.md`,
2026-12-03, `main` at `a766251`). Extends specs/012-user-link-fixes (User Story 2) and
specs/027-user-enumeration. No change to `clinic_network.api`.

## The bugs (Frappe v16.61.0, Marley v16.9.0)

- **H1. `Patient.user_id`.** Marley's field is fieldtype "Read Only", options User
  (`test_upstream_contract` pins it). Frappe doesn't enforce read-only on the server and validates
  no link for it, and spec 012's guard collected only `Link` fields. A clinic member with Patient
  write (Physician, Nursing User) sent `PUT /api/resource/Patient/<own patient>` with
  `{"user_id": "<address>"}` and `tenancy.validate_patient_portal_user` answered:
  - "x can't be a portal client." for a platform account, Administrator or Guest;
  - "x belongs to another clinic or is clinic staff." for another clinic's staff or client;
  - saved for an address with no account (which also claimed it for this clinic before its owner
    joined any), and saved **and linked** for an account of no clinic.
  Unlimited tries, nothing audited: on a mental-health network, "this address is a client
  somewhere" is the fact spec 027 closed for "Invite as User".
- **M1. Contact `modified_by`.** `keep_foreign_user_details_out` restored the Contact's fields, but
  the save still wrote `modified` and `modified_by` (whoever saved the User: the account itself
  after a password reset) and told the clinic's open forms and lists. The Contact showed "edited by
  <the other clinic's account>, 2 minutes ago".
- **M2. `User.mobile_no` and `username`** are unique site-wide. A clinic member saving their own
  profile got "Mobile No must be unique" or "Username x already exists" when any account on the
  platform held the value.
- **M3. Communication timeline links.** For an email, Frappe links every Contact with a sender's or
  recipient's address, site-wide, and the records each Contact links; `scope.validate_clinic` then
  refused "A record can't link to another clinic's records" for an address another clinic's
  Contact holds, and accepted any other. Frappe's "New Email"
  (`frappe.core.doctype.communication.email.make`) inserts with permissions off, and with
  `send_email=0` nothing is sent: a silent probe.

## Decision: who may set `Patient.user_id`

Options considered:

1. **Clinic members never set `user_id` directly**; only "Invite as User" (Marley's `db_set`) and a
   future accepted portal invite set it. Closes the field completely, but breaks what other apps on
   the platform rely on: a clinic links one of its own existing portal accounts to a Patient by hand
   (a clinic's clinical app does this today, with its own rules on who may, and tests it), and
   Administrator links an account that already exists.
2. **Treat `user_id` like a Link-to-User for clinic members (chosen).** Spec 012's rule: a new or
   changed value must be a member of exactly the member's own clinic; anything else (another
   clinic's staff or client, a platform account, Administrator, Guest, an account of no clinic, an
   address with no account, another spelling) gets the one answer `user_links.refuse()` gives,
   "This user can't be linked here." (403), inside `has_permission`, before any validate hook. The
   clinic's own accounts are not secret from its staff, so what follows for them (own staff
   refused as before) tells nothing about other clinics.
3. A permlevel on `user_id` for clinic roles. Moves the decision into role setup per site and
   still needs option 2 for whoever holds the permlevel.

Option 2 keeps every existing flow and closes the oracle. If a person prefers option 1, it is a
small change on top (refuse any change of `user_id` by a clinic member in the same guard), once the
apps that link by hand have the portal invite (specs/027 "Remaining") to use instead.

## The fix

- **H1.** `user_links.user_link_fields` also returns fields of type "Read Only" or "Data" whose
  options are User (today only `Patient.user_id`; a new one is covered without a list). The
  wildcard `has_permission` guard (spec 012 FR-004) checks them like Links. `affected_doctypes()`
  now includes Patient, so spec 012's metadata probe test covers it.
- **H1, every caller.** `tenancy.validate_patient_portal_user` refuses a `user_id` that isn't the
  exact name of an existing account, for every caller (Administrator and platform users included),
  so an address can't be claimed before its owner joins a clinic. Restore already checked this.
- **M1.** `keep_foreign_user_details_out` also restores `modified` and `modified_by` and sets
  `flags.notify_update = False`, so the save leaves no name, no time and no realtime event.
- **M2.** `user_links.refuse_unique_profile_values` (User `before_validate`): for a clinic member
  (staff or portal client, not `cross_clinic`), any new non-empty `mobile_no` or `username` is
  refused with one answer, "Mobile numbers and usernames are set by the platform." (403), whoever
  holds it or not. Removing one's own is allowed. Platform users, Administrator and
  `cross_clinic` flows keep upstream behaviour.
- **M3.** `user_links.drop_other_clinics_contacts` (Communication `validate`; a DocType hook runs
  before the `"*"` `scope.validate_clinic`): for a clinic member, Contacts of another clinic in the
  timeline links, and every record Frappe added from a Contact that belongs to another clinic, are
  dropped. Every address gets the same outcome; the email is still recorded on the member's own
  record. A link to another clinic's record that no Contact brought is still refused.

## Tests

- `tests/test_patient_user_id.py`, two-clinic fixture, real requests on Clinic A's address with
  A's staff API key:
  - `PUT /api/resource/Patient/<A patient>` with `user_id` = B's staff, B's portal client, B's
    staff in upper case, the platform admin, Administrator, Guest, an account of no clinic, an
    address with no account: every answer is the same 403, the message names none of them, and
    nothing is stored.
  - `POST /api/resource/Patient` with the same values: the same single answer, no Patient created.
  - An address with no account isn't claimed (`user_clinics` stays empty).
  - Unchanged: A's staff link a portal account of Clinic A; other edits of a linked Patient save.
  - Administrator can't link an address with no account or another spelling of one, and still
    links an existing account. `user_link_fields("Patient")` includes `user_id`.
- `tests/test_user_enumeration.py`:
  - M1: `create_contact` for B's staff, as Guest and as the platform admin, leaves A's Contact's
    `modified` and `modified_by` unchanged and publishes no realtime event for it.
  - M2: through `PUT /api/resource/User/<A staff>`, a mobile number B's staff holds and a free one
    get the same answer, and so do a taken and a free username; nothing changes. Other profile
    edits save, and clearing one's mobile number saves.
  - M3: "New Email" (`send_email=0`) on A's Patient to an address of B's Contact and to an unknown
    address: the same answer and the same timeline links, none of B's records. An address of A's
    own Contact is still linked, with A's Patient.

## Remaining

Decisions for a person:

- **Option 1 above** (no direct `user_id` writes by clinic members at all), once the portal invite
  exists.
- **Who sets a clinic member's mobile number or username** now that clinic members can't: the
  platform today. A clinic-facing flow that can't be used as a probe (for example, a number
  verified by a code sent to it) is a feature of its own.

Follow-ups (not fixed here):

- **Stored values from before this fix.** A Patient whose `user_id` names no account (planted, or
  left by a rename) stays as it is; `tenancy.user_clinics` still reads it. A patch that clears
  such values, or a check in `user_clinics` that the User exists, is a small follow-up.
- **"admin+Doctype+name@" addresses** (`parse_email_for_timeline_links`): a record of another
  clinic named this way is refused, a missing one is ignored. It tells whether a record *name*
  exists in another clinic (names such as `PID-00012`), not whether an account or address does.
- The review's Low items L1 (mentions fail open for `nobody`), L2 (Contact hooks treat any
  Company as a clinic), L3 (test gaps: the savepoint branch, the Administrator-in-job branch, User
  Groups in mentions, a site without clinics), L4 (two queries per staff member per mention
  keystroke), L5 (`get_recipient_avatars` timing), and its nits (`clear_messages` clears the whole
  request's messages; spec 027's wording on mention lists).
