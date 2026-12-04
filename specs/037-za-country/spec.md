# A4: South Africa country profile, Information Officer, breach notices

- **Wave / app:** 4 (Solo launch) / `clinic_network`.
- **Sources:**
  - Solo Therapist Change Spec, Change 6 (POPIA), card A4.
  - [spec](../../docs/spec.md) sections 1 (per-country review), 5.1 and 7 (GDPR baseline).
  - `specs/009-gdpr-records` (Breach Record, Retention Rule, Processing Record).
- **Depends on:** none.
- **Counsel:** the POPIA consequences below are engineering readings, and South African counsel
  confirms them before launch (Change 6). So every legal value is data a Platform Admin can
  change, and none is fixed in code.

## Scope

### 1. Clinic Country Profile (new DocType, `platform`)

One record per country, named by the country. Platform Admins write it, and clinic members can't
read it.

| Field | Type | Rule |
| --- | --- | --- |
| `country` | Link Country | Unique; the name |
| `law_name` | Data | e.g. "POPIA", "GDPR". Used in notices |
| `regulator_name` | Data | e.g. "Information Regulator (South Africa)" |
| `regulator_contact` | Small Text | How to notify the regulator. Shown in the notice; set after the country review |
| `authority_notice_hours` | Int | The internal deadline for notifying the regulator, from awareness. Above 0 |
| `currency` | Link Currency | |
| `time_zone` | Data | An IANA zone that `zoneinfo` knows |
| `minor_age` | Int | Under this age, a guardian consents. 0 to 21 |
| `consent_template_set` | Data | A code a clinical app uses to pick its consent wording for the country (no app is named here) |
| `retention_defaults` | Table, Clinic Country Retention Default | `document_type` (a clinic DocType), `retention_years` (0 or more), `counted_from` (Retention Rule's options), `legal_basis` |

- **Validation:** the country and currency exist; the time zone is valid; the ages and hours are
  in range; each default's DocType holds clinic records (`data.clinic_doctypes()`); there is one
  default per DocType.
- **Shipped profile:** migrate creates the **ZA** profile if it's missing and never overwrites
  edits.
  - Values: ZAR; Africa/Johannesburg; `minor_age` 18; `law_name` "POPIA"; `regulator_name`
    "Information Regulator (South Africa)"; `authority_notice_hours` 72; `consent_template_set`
    "ZA".
  - **The 72 hours is an internal target.** POPIA s22 says "as soon as reasonably possible", and
    counsel may set another value.
  - Retention defaults for the upstream clinic DocTypes: 6 years from the patient's last record
    (HPCSA Booklet 9, a guideline; to confirm in the country review). They cover Patient
    Encounter, Patient Appointment, Vital Signs, Lab Test and Clinical Procedure.
- **Apps' own defaults:** a clinical app adds defaults for its own DocTypes through the hook
  `clinic_retention_defaults = {"<country>": [{"document_type", "retention_years",
  "counted_from", "legal_basis"}]}`. A profile row for the same DocType wins over the hook.

### 2. Applying a profile to a clinic

When a Clinic Account is inserted, the profile for its Company's country (if any) creates the
clinic's Retention Rules from the defaults:

- `country` set on each rule;
- skipped for a DocType that already has a rule, active or disabled, so a rule the clinic turned
  off stays off;
- done as a platform write inside `api.cross_clinic`.

A Clinic Admin can still change or disable each rule. `countries.apply_profile(company)` is
idempotent. A Platform Admin can run it again with `countries.reapply_profile(company)` (the
"Apply Country Profile" button on the Clinic Account). A failure while the account is inserted is
logged and never blocks the clinic's creation.

### 3. Information Officer (Clinic Account)

- **New field:** `information_officer` (Link User). It is empty until set, and then
  `primary_contact` stands in for it.
- **Validation:** the user must be an enabled staff member of this clinic (a System User with the
  clinic's Company permission), and of no other. A portal client, platform staff, a superuser or a
  support account is refused. The field is checked when it is set or changed, so an officer
  deactivated later never stops the account from saving.
- **Who sets it:**
  - A Clinic Admin sets it with `clinic_network.countries.set_information_officer(user)`, for
    their own clinic only. The clinic comes from the request's address, never from an argument,
    as with exports.
  - A Platform Admin sets it on the form.
- **Who acts as Information Officer:** `countries.information_officer(company)` returns the field
  when it names an enabled staff member of the clinic, and otherwise `primary_contact` on the same
  condition, or none. That way a deactivated officer never leaves the clinic without one, and a
  disabled or departed contact is never told about a breach.

### 4. Breach Record: country deadline and notices

- **Deadline:** `authority_deadline` = aware-on plus the company's country profile's
  `authority_notice_hours`. With no profile, 72 (GDPR Art. 33, unchanged). It is recomputed on
  every save while the record is open and the authority not yet notified, so the clinic can't set
  it and a changed profile applies at the next save. Once settled, it is kept.
- **The platform's notice** to a clinic (`_tell_clinic`) names the country's regulator and
  deadline, and goes to the Information Officer as well as today's recipients.
- **New fields** (all optional, written by the clinic): `consequences` (Text, possible
  consequences for the people affected), `recommendations` (Text, what they should do), and
  `unauthorised_party` (Small Text, who got the data, if known).
- **`gdpr.breach_notice(record, audience)`**, whitelisted, with `audience` "authority" or
  "people":
  - It returns HTML for the clinic to send: the regulator's name and contact, the law, the clinic
    and its Information Officer, when it happened and when the clinic became aware, what data,
    how many people, the consequences, the measures taken (`actions`), the recommendations, and
    the unauthorised party.
  - The caller needs read permission on the record, so another clinic gets "not found".
  - Every value is escaped.
  - Sending to the people affected comes later, through messaging (A3).
- **The form** gets two buttons, "Notice to the regulator" and "Notice to the people affected",
  each showing the HTML in a dialog to copy or print.

## Acceptance criteria

- [ ] After migrate, the ZA profile exists with the values above, and running migrate again
  leaves an edited profile unchanged.
- [ ] A profile with an unknown time zone, a negative age, an hour count of 0, or a default for a
  DocType that holds no clinic records is refused.
- [ ] A clinic member can't read a Clinic Country Profile. A Platform Admin can.
- [ ] A Clinic Account inserted for a South African Company gets its Retention Rules, and an
  existing rule for a DocType is kept. A Company in a country without a profile gets none.
- [ ] A hook default is applied. A profile row for the same DocType wins over it.
- [ ] `information_officer` refuses a user of another clinic and a non-member.
  `set_information_officer` works for the clinic's admin on its address and refuses everyone
  else. A deactivated officer falls back to the primary contact.
- [ ] A Breach Record of a South African clinic gets the profile's deadline. One without a
  profile gets 72 hours.
- [ ] `breach_notice` returns the regulator's name, the Information Officer and the recorded
  facts, all escaped. Another clinic's admin gets `PermissionError`.
- [ ] The platform's breach notice names the regulator and reaches the Information Officer.
- [ ] Classification: Clinic Country Profile is `platform`, and its child table is `via_parent`.

## May touch

- `clinic_network/countries.py` (new) and `hooks_parts/countries.py` (new)
- `clinic_network/clinic_network/doctype/clinic_country_profile*/` (new)
- Clinic Account and Breach Record (JSON, controller, form script)
- `gdpr.py` (the breach deadline, `_tell_clinic`, `breach_notice`)
- `tests/test_countries.py` (new)
- `patches.txt` (only if needed)

## Must not touch

- `api.py`: exposing the profile (time zone, minor age, consent set) to clinical apps needs an
  ADR. Listed as a follow-up.
- Signup: opening ZA is a person's decision after the country review (A1 adds it to the list).
- Other features' hooks parts, and upstream apps.

## Out of scope (follow-ups)

- **Consent wording for ZA:** a clinical app's, through `consent_template_set`.
- **`followup` opt-in:** ADR-005 and the messaging contract.
- **Processors and transfers in the Processing Record** (Meta, Paystack, hosting location): with
  A3 and payments, once the hosting location is decided.
- **Messaging the people affected** by a breach: after A3.
- **An `api` function for clinical apps to read the clinic's country profile:** an ADR, needed
  by A7 (reminder times in the clinic's time zone) and the consent templates.
