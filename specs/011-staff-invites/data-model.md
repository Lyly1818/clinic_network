# Data model: Clinic staff invites

## Clinic Staff Invite (new, `direct` scope)

| Field | Type | Notes |
| --- | --- | --- |
| company | Link Company, reqd | the inviting clinic (stamped from the session, immutable) |
| email | Data (Email), reqd | lower-cased |
| first_name, last_name | Data | first_name reqd; become the User's names |
| roles | Small Text | one role per line; each assignable when invited and when accepted |
| status | Select | Pending, Accepted, Revoked, Expired |
| invited_by | Link User | the admin who last sent it |
| token_hash | Data, hidden | SHA-256 of the activation token; empty when the email already had an account, and once used, revoked or expired |
| expires_on | Datetime | now + `activation_days` at each send |
| accepted_on | Datetime | |
| user | Link User | the account created on acceptance |

Permissions: no DocPerm for clinic roles (System Manager only, for platform support through
`cross_clinic`): clinic admins read and change invites only through `clinic_network.staff`.
Autoname: hash. One pending invite per clinic and email (enforced by `invite`).

## Clinic Audit Log.action (changed)

New option `staff` (after `cross_clinic`), and `audit.ACTIONS` gains it.

## No other schema change

Membership stays Wave 1's: a Company User Permission (`apply_to_all_doctypes`, `is_default`) per
staff user, checked by `tenancy.validate_user_permission`. Roles are Frappe's Has Role rows.
