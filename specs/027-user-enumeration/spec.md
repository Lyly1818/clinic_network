# Fix: no account lookups by email or mobile for clinic members (review H2, M5, M6)

Spec sections: 3.4 (every access path stays inside the clinic), 7 (clinic isolation), 11
(isolation tests). Findings H2, M5 and M6 of the Wave 2 automated isolation review
(`reviews/wave2-isolation-review.md`, 2026-12-01, `main` at `ad370ce`). Extends
specs/012-user-link-fixes (User Story 2: a clinic can't learn which users exist in other
clinics) to three paths it didn't cover. No change to `clinic_network.api`.

## The bugs (Frappe v16.61.0, Marley v16.9.0)

- **H2. Patient "Invite as User"** (on by default). `Patient.on_update` calls
  `create_website_user`, which looks up User by email **or** mobile with `frappe.db.get_all` (no
  permissions) and refuses with "User exists with Email x, Mobile y". Any clinic member who can
  create a Patient learns the contact details of any account on the platform, and from a phone
  number, the email of another clinic's staff or portal client (on a mental-health network, that
  the person is a client somewhere). Nothing is saved or audited.
- **M5. `frappe.desk.search.get_names_for_mentions`** reads every enabled System User site-wide
  (cached in `users_for_mentions`), with no permission check: a portal client of Clinic A got the
  names and emails of every clinic's staff and the platform's.
- **M6. `Contact.validate` → `set_user`** fills `Contact.user` from any User whose email matches,
  after spec 012's `has_permission` guard has run: a Contact of Clinic A could be linked to Clinic
  B's account, which also confirms that the account exists.

## The fix (`clinic_network/user_links.py`, hooks part `user_links`)

- **H2.** `extend_doctype_class["Patient"]` → `ClinicPatientMixin.create_website_user`. On a site
  that hosts clinics:
  - an email that already has an account (User name or email, as the database compares them),
    whoever's it is, gets one outcome: nothing is created or linked, nothing is raised or named;
  - otherwise a User with the Patient role is created and linked, as upstream (inside
    `api.cross_clinic`, which audits it). Frappe sets its type from the roles: the pinned stack
    creates the Patient role with desk access, so upstream and this both make a System User;
  - the mobile number never decides anything and is not copied to the new User: `User.mobile_no`
    is unique, so a number another account holds would refuse the insert (the same question by
    another route).
  A site without clinics keeps upstream behaviour.
- **M5.** `override_whitelisted_methods` → `user_links.get_names_for_mentions`. A clinic member
  (staff or portal client) gets only the users that belong to exactly their clinic, and only User
  Groups whose members all do. Platform users, Administrator and sites without clinics get
  upstream's list.
- **M6.** `doc_events["Contact"]["validate"]` → `clear_foreign_contact_user` (after the
  controller's `set_user`): a new or changed `Contact.user` that isn't a member of exactly the
  Contact's clinic (its `company`, else the acting member's clinic) is cleared. A user already
  stored on the record stays. An explicit foreign value from a clinic member is still refused by
  spec 012's `has_permission` hook first.

## Tests (`tests/test_user_enumeration.py`, two-clinic fixture)

- H2: as Clinic A staff, a Patient with Invite as User and the email of B's staff, B's portal
  client, the platform admin, or B's staff in upper case: saved, no `user_id`, and no message
  names B's email or mobile. A new email with B's staff's mobile: a portal user is created for
  the new email, B's email is never named, and the new User doesn't get that mobile. A new email:
  a User with the Patient role, linked, of the type upstream gives (from the Patient role's desk
  access).
- M5: staff and portal client of each clinic see their own clinic's staff and never the other
  clinic's or the platform admin; the platform admin keeps upstream's list.
- M6: a Contact of A with the email of B's staff, B's client or the platform admin gets no
  `user`; with A's own client's email it is linked.

## Remaining (decisions for a person)

- **Existence bit (H2).** Whether `user_id` gets set after the save still tells the clinic member
  whether *an account with that exact email* exists somewhere (one bit, no contact details, no
  lookup by mobile). Closing it needs an invitation the invitee accepts, like staff invites
  (specs/011): nothing is linked until the person uses a link sent to the address. Proposal:
  a "portal invite" built on staff invites' token flow, in its own PR.
- **No mobile on new portal users.** Staff can add it to the User later; or the invite flow above
  lets the person enter it.
- **Own clinic's existing account.** An email that already belongs to a portal client of the same
  clinic isn't linked either (upstream refused it too); linking it is a decision on top of the
  invite flow.
- **Notice to the address.** Staff invites email an existing account a notice; this fix sends
  nothing for an existing account. Worth adding with the invite flow.
