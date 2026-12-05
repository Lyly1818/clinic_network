# Clinic Network and Mental Health Apps for Frappe/Marley — Implementation Spec

Nov 28, 2026 · @Lesly Blaise

## 1. Overview

A SaaS platform for a network of independent clinics, built as two custom Frappe apps on one site and one ERPNext installation, with Frappe, ERPNext and Marley Health left untouched.

- **`clinic_network`** turns one site into a multi-clinic platform: each clinic is an ERPNext Company on its own domain, with isolated data, its own encryption key, and a $25 per clinic per month subscription.
- **`mental_health`** adds psychotherapy workflows. It switches on per provider: a mental health professional's appointments and records use it; every other provider uses standard Frappe Health, unchanged.

**Goals**

- One clinic can never see another clinic's data, by default and by test, through any screen, report, file or API.
- Non-mental-health providers get standard Frappe Health behaviour, identical to a site without these apps.
- Therapists run a full session cycle in one screen: today's sessions, open the client, write and sign the note.
- Clinical records meet mental-health privacy expectations: field encryption, read auditing, consent checks, separated psychotherapy notes.
- Practice operations work without workarounds: recurring sessions, no-show fees, couple/family/group sessions, waitlist, physical and Virtual locations.
- Clients get a portal for intake, consents, scheduling, messages and measures.
- A new clinic is live in minutes without a new installation, and every Frappe/ERPNext/Marley update can be tested and applied in under a day.

**Non-goals (v1)**

- Inpatient, residential or crisis-unit workflows.
- Insurance billing and claims at launch (self-pay only); building e-prescribing or video infrastructure in-house, which are integrations.
- ONC certification or Meaningful Use reporting.
- Sharing patient records between clinics.

**Assumptions**

- Frappe, ERPNext and Marley on the same pinned major version (v15 or v16), on release branches.
- Independent outpatient clinics; each has at least one provider and at least one location, physical or Virtual; a clinic may mix mental health and other providers.
- Price: $25 per clinic per month, no per-provider charge. Clients pay their clinic directly (self-pay); no insurance billing at launch. Psychiatric prescribers are in scope.
- International service with GDPR as the baseline for every clinic. Local law (consent wording, minors, retention, prescribing rules) is reviewed by people country by country and configured per clinic.
- Python, MariaDB, Redis and Node versions as required by the pinned Frappe version.

**Glossary**

| Term | Meaning here |
| --- | --- |
| Clinic | An independent practice; one ERPNext Company, one Clinic Account, one or more domains |
| Provider | Marley `Healthcare Practitioner`, belongs to one clinic |
| Location | Marley `Healthcare Service Unit` group with an address, or Virtual |
| Client | Marley `Patient`, belongs to one clinic; UI says "Client" in mental health screens |
| Session | Marley `Patient Appointment` plus its clinical note |
| Progress note | The billable clinical record of a session, part of the designated record set |
| Psychotherapy note | Process notes kept separate from the record; author-only, not exported except for an access request where national law requires it |
| Platform | The operator of the SaaS: billing, provisioning, directory; no access to clinic data |

## 2. Architecture

Three layers in one site: upstream apps at the bottom, `clinic_network` as the platform layer, and clinical modules such as `mental_health` on top. Dependencies point down only.

&#91;embedded content: layers · 2 custom apps over 3 upstream apps, one site\]

**Apps**

| App | Who builds it | Role | Depends on |
| --- | --- | --- | --- |
| Frappe Framework | Upstream | Base framework | — |
| ERPNext | Upstream | Accounting, Company, billing, HR | Frappe |
| Marley Health (`healthcare`) | Upstream | Standard clinical workflows for every provider | ERPNext |
| `clinic_network` | You | Multi-clinic platform layer (section 3) | ERPNext, Marley |
| `mental_health` | You | Mental health module (section 4) | `clinic_network` |

**Deployment: one installation**

- One bench holds the code of all five apps; one site has all five installed; one MariaDB database holds every clinic.
- A new clinic is records plus a domain in that site (Company, Clinic Account, Clinic Domain, first provider, location), never a new installation or database.
- Scaling: more web and worker processes for the same site behind Nginx, then a larger or replicated database.

```bash
bench get-app erpnext
bench get-app healthcare
bench get-app <your-org>/clinic_network
bench get-app <your-org>/mental_health
bench new-site platform.example.com
bench --site platform.example.com install-app erpnext healthcare clinic_network mental_health
```

**Repo layout** (two repos)

```
clinic_network/                     mental_health/
├── clinic_network/                 ├── mental_health/
│   ├── hooks.py                    │   ├── hooks.py
│   ├── api.py        # public      │   ├── routing.py
│   ├── tenancy.py    # resolver    │   ├── permissions.py
│   ├── scope.py      # registry    │   ├── overrides/
│   ├── crypto.py                   │   ├── events/
│   ├── audit.py                    │   ├── scales/
│   ├── platform/     # billing,    │   ├── integrations/
│   │                 # provisioning│   ├── api/
│   ├── data/         # export,     │   ├── mental_health/doctype/
│   │                 # purge       │   ├── fixtures/
│   ├── clinic_network/doctype/     │   ├── patches.txt
│   ├── fixtures/                   │   └── tests/
│   ├── patches.txt                 ├── frontend/     # /clinic, /portal
│   └── tests/                      └── pyproject.toml
└── pyproject.toml
```

**Rules**

1. No file in `frappe`, `erpnext` or `healthcare` is edited. A missing hook point goes upstream as a pull request; a temporary fork is the last resort and is tracked as tech debt.
2. `clinic_network` never imports or names `mental_health`. `mental_health` imports only `clinic_network.api`. Both are checked in CI (section 11).
3. Prefer, in order: new DocType linked to Marley's → Custom Field / Property Setter → `doc_events` → `override_doctype_class` (subclass, call `super()`) → `override_whitelisted_methods`.
4. Every UI customisation is exported with `bench export-fixtures` and committed; each app's fixtures are filtered by its own module (Clinic Network, Mental Health).
5. `clinic_network.api` is versioned: a breaking change is a major version of `clinic_network`.

**Upgrade policy**: track release branches for all upstream apps; minor updates monthly through staging; major upgrades planned, with a full regression run and a review of upstream changes (section 11).

## 3. `clinic_network` app: the multi-clinic platform

`clinic_network` owns everything about which clinic a request belongs to and what it may see. Isolation is secure by default: every DocType must be classified, and unclassified ones are blocked.

&#91;embedded content: request path · domain to clinic to workflow, one site\]

### 3.1 Clinics, domains, providers and locations

- **Clinic Account** (platform-only): clinic name, Company, plan status, billing Customer, primary contact, wrapped data key.
- **Clinic Domain**: domain, Company, is\_primary, DNS verified, TLS status. Every clinic gets a platform subdomain at signup (for example clinic-name.platform-domain) and can add its own domain later. Once its own domain is verified it becomes primary, and the subdomain redirects to it.
- Platform subdomains need no per-clinic server setup: one wildcard DNS record and one wildcard certificate cover them all. Each custom domain is added to the one site with `bench setup add-domain <domain> --site <site>`, then `bench setup nginx` and a certificate per domain (for example `bench setup lets-encrypt <site> --custom-domain <domain>`). The clinic points its DNS at the platform; provisioning verifies DNS before activating the custom domain.
- Provider = Healthcare Practitioner with `company`; at least one active per clinic (disabling the last one is blocked).
- Location = Healthcare Service Unit group with `company` and an Address; a Virtual location sets `is_virtual` and requires a telehealth link on its appointments. At least one per clinic; provisioning creates Virtual if the clinic has no address.

### 3.2 Clinic resolver

- `before_request`: maps the request host to a Company through a cached Clinic Domain lookup and stores it on `frappe.local`. Unknown host → platform landing page.
- `on_session_creation`: staff must hold a Company User Permission for that clinic; portal users must be linked to a Patient of that clinic; platform roles sign in only on the platform domain. Anything else is refused. A provider who works at two clinics has two users.
- Sets the session's default Company, so new records land in the right clinic.
- Chooses branding by clinic: website and portal pages, booking pages, Email Account, print formats, letterheads, logo and colours.

### 3.3 DocType scope registry

Every installed DocType is classified once in `scope.py`, in each app's hooks (`clinic_scope = {...}`), merged at startup.

| Scope | Meaning | Enforcement | Examples |
| --- | --- | --- | --- |
| `direct` | Has its own `company` field | Set on insert from the session, immutable after; reads filtered by Company | Patient, Patient Appointment, Patient Encounter, Healthcare Practitioner, every MH clinical DocType |
| `via_parent` | Child table | Inherits its parent's access | MH Care Team Member, plan goal rows |
| `global` | Shared reference data with no patient data | Read for all, write for platform admins | ICD-10 codes, MH Scale, Medical Department templates |
| `platform` | Platform-only | Platform roles only | Clinic Account, Clinic Domain, platform invoices |
| `framework` | Frappe internals | Frappe defaults | DocType, User, Role, System Settings |

- An unclassified DocType fails CI and, if one slips into production, is readable only by platform admins.
- Marley DocTypes that lack `company` get a Custom Field from `clinic_network` (mandatory, defaulted from the session, read-only after insert).

### 3.4 Isolation enforcement (three layers)

1. **Company User Permissions** for every staff user, applied to all document types: Frappe filters lists, link fields, reports and direct reads.
2. **Generic hooks** for every `direct` DocType: a wildcard `doc_events` sets `company` on insert and refuses changing it; `has_permission` and `permission_query_conditions` add `company = <resolved clinic>` for clinical DocTypes.
3. **Code rules**: no raw SQL or `ignore_permissions=True` on scoped DocTypes outside `clinic_network.api.cross_clinic(reason)`, which logs every use. A CI lint rule enforces it.

Also: a person treated at two clinics has two Patient records; there is no cross-clinic search. Files, comments, communications and audit rows carry their record's Company. Each clinic has its own data-encryption key, wrapped by a master key.

### 3.5 Platform admin area (same site, platform roles only)

| Function | Implementation |
| --- | --- |
| Signup and provisioning | Web form → Clinic Account → background job creates Company, Clinic Domain, first provider, first location (or Virtual), clinic admin user, data key and default settings |
| Billing: $25 per clinic per month | A platform Company in the same site invoices each clinic as a Customer through ERPNext Subscription and a payment gateway; no per-provider charge |
| Directory (optional) | Public page of clinics and providers: name, specialty, location or Virtual, languages, booking link; no patient data |
| Updates | One `bench update` updates every clinic (section 11) |
| Support access | Platform staff hold no clinic User Permission; temporary, clinic-approved, logged grants only |
| Per-clinic data tools | Export (full record set of one Company), restore of one Company from a backup copy, purge 90 days after cancellation |

### 3.6 Subscription lifecycle

| State | Clinic can | Trigger |
| --- | --- | --- |
| Trial | Everything | Signup |
| Active | Everything | Payment succeeds |
| Past due | Everything, with a billing banner | Payment fails; grace period (default 14 days, configurable) |
| Suspended | Read records, export data, sign already-started notes; no new appointments | Grace period ends |
| Cancelled | Download a full export of its data | Clinic cancels, or suspension exceeds the contract term |
| Archived | Nothing; records held encrypted for 90 days, then purged; the clinic is notified at cancellation and 30 and 7 days before purge | Starts at cancellation; purge at 90 days |

Clinical records are never deleted because of non-payment alone: a suspended clinic can still read and export them. After cancellation the clinic has 90 days to export; it remains the data controller with its own legal retention duties, so the contract makes that export the clinic's responsibility, and the platform as processor then deletes the data.

### 3.7 Public interface: `clinic_network.api`

The only module other apps may import. Versioned; breaking changes bump the major version.
Current version: v1.2 (`has_feature` in v1.1, `send` in v1.2; ADR-005).

| Function | Purpose |
| --- | --- |
| `current_clinic() -> str \| None` | Company resolved from the request domain |
| `assert_same_clinic(doc)` | Raises if the record belongs to another clinic |
| `encrypt(text, company)` / `decrypt(value, company)` | Per-clinic field encryption |
| `log_access(doc, action)` | Write a read-audit row |
| `registered_modules(company)` | Lists the clinical modules declared through each app's clinic\_modules hook and whether each is active for a clinic |
| `cross_clinic(reason)` | Context manager for the rare code that must span clinics; every use logged |
| `has_feature(company, feature) -> bool` | v1.1: whether the clinic's plan includes a feature (`directory_profile`, `booking_page`, `messaging`, `reminders`, `checkins`, `clinical_records`); ADR-005 |
| `send(company, to, purpose, template, context, *, channel, key, reference) -> str` | v1.2: queue a message (WhatsApp or email) to a person of a clinic, with consent, lifecycle, plan, log and retries in one place; ADR-005, specs/036-messaging |

## 4. `mental_health` app: routing, roles and permissions

`mental_health` acts only when the appointment's provider is a mental health professional; for every other provider it does nothing, and Marley runs as standard.

### 4.1 Provider routing

- Healthcare Practitioner gets `is_mental_health_provider` (Check) and `mh_discipline` (Psychologist, Clinical social worker, Counselor, Marriage and family therapist, Psychiatrist, Psychiatric nurse practitioner, Other).
- One function, `routing.is_mh_context(doc)`, decides: MH DocTypes always yes; appointments and encounters by their practitioner's flag; Patient by its `has_mh_records` flag.
- Every `mental_health` hook calls it first and returns immediately when it is false.
- Flagging a provider grants their user the MH Clinician role (or Pre-licensed, if `requires_cosign`). Unflagging is blocked once that provider has MH records.
- At a mixed clinic, a patient seen by a GP and a therapist has one Patient record; the GP sees a "sensitive records exist" notice, and MH content opens only for the care team or under break-glass.
- `mental_health` registers itself with `clinic_modules hook`, so the platform can show which clinics use it.

### 4.2 Roles (fixtures, additive to Marley's and ERPNext's roles)

| Role | Can do | Cannot do |
| --- | --- | --- |
| MH Clinician | Own caseload: read/write notes, plans, assessments; sign notes | See other clinicians' clients unless shared; see billing internals |
| MH Clinician (Pre-licensed) | Same as Clinician; notes require co-sign | Finalise notes without supervisor |
| MH Supervisor | Read supervisees' caseloads; co-sign; review risk flags | Read supervisees' psychotherapy notes |
| MH Clinical Director | Read the clinic's MH records; manage templates and scales; approve break-glass | Read psychotherapy notes |
| MH Privacy Officer | The clinic's audit logs, disclosures, break-glass reviews, ROI approvals | Edit clinical content |
| MH Client (portal) | Own intake, consents, appointments, messages, measures | Clinician notes |

**MH Prescriber** (psychiatrists and psychiatric nurse practitioners with prescribing rights): everything an MH Clinician can do, plus medication orders, prescriptions and monitoring plans. Granted only when the provider record has `can_prescribe` set and a valid professional registration for the clinic's country.

Front desk, billers and non-mental-health providers keep Marley's and ERPNext's standard roles; they see MH patients' demographics and scheduling, never MH content. Platform roles (Platform Admin, Platform Billing) come from `clinic_network` and hold no clinic data access.

### 4.3 Field permission levels

| permlevel | Contents | Roles with read |
| --- | --- | --- |
| 0 | Demographics, contact, scheduling, insurance | All clinic staff roles |
| 1 | Diagnosis codes, risk flag, treatment plan summary | MH clinical roles; billers read codes only |
| 2 | Note narrative, assessment answers, safety plan | Treating clinician, Supervisor, Clinical Director |

### 4.4 Row-level rules

- Always on top of `clinic_network` isolation: a record must first belong to the resolved clinic.
- MH DocTypes (Progress Note, Psychotherapy Note, Treatment Plan, Assessment, Safety Plan, Consent, Release of Information): a clinician sees records of clients where they are the primary clinician, a care team member, or the supervisor of either.
- Marley DocTypes keep Marley's permissions; `mental_health` adds none to them.
- `has_permission` repeats the list rule for direct URL and API access.
- Psychotherapy Note: author only, including against System Manager in normal use; break-glass does not open it.
- Portal users are tied to exactly one Patient and see only portal-safe DocTypes through dedicated endpoints.

### 4.5 Break-glass

- A clinician of the same clinic outside the care team can request emergency access with a mandatory reason.
- Granted for 4 hours (configurable), logged, and notified to the clinic's Privacy Officer; implemented as an MH Break Glass Grant checked in `has_permission`.
- Never crosses clinics.

## 5. Data model

Each app owns its DocTypes and the custom fields it adds; none duplicate Marley's Patient, Practitioner or Appointment. Every clinic DocType carries `company`.

### 5.1 Owned by `clinic_network`

**New DocTypes**

| DocType | Scope | Key fields |
| --- | --- | --- |
| Clinic Account | platform | clinic\_name, company, status (Trial, Active, Past due, Suspended, Cancelled, Archived), customer, primary\_contact, wrapped\_data\_key, created\_on |
| Clinic Domain | platform | domain, company, is\_primary, dns\_verified, tls\_status |
| Clinic Audit Log (append-only) | direct | company, user, ip, doctype, docname, patient, action (read, print, export, api\_read, cross\_clinic), reason, timestamp |
| Cross Clinic Access Log (append-only) | platform | user, reason, function, timestamp |
| Support Access Grant | platform | company, platform\_user, approved\_by, expires\_on, reason |

**GDPR records** (per clinic, scope `direct`)

| DocType | Key fields |
| --- | --- |
| Data Subject Request | requester, patient, right (access, rectification, erasure, restriction, portability, objection), received\_on, due\_on (30 days), status, response, handled\_by |
| Breach Record | detected\_on, description, data and people affected, clinics notified\_on, authority notified\_on (by the clinic), actions |
| Processing Record | the clinic's record of processing activities, pre-filled from the platform's template |
| Retention Rule | DocType, retention period, legal basis, country; set per clinic after the country review |

**Custom fields on upstream DocTypes**

| DocType | Field | Type | Purpose |
| --- | --- | --- | --- |
| Patient | `company` | Link Company, mandatory, read-only after insert | Clinic ownership |
| Healthcare Practitioner | `company` (if Marley lacks it) | Link Company | Clinic ownership |
| Any other Marley DocType classified `direct` without `company` | `company` | Link Company | Clinic ownership |
| Healthcare Service Unit | `is_virtual` | Check | Virtual location |
| Patient | `portal_user` | Link User | Portal binding |
| Patient | `preferred_name`, `pronouns` | Data | Display |
| Patient | `guardian` | Link Contact | Minors |

### 5.2 Owned by `mental_health`

**Custom fields on Marley DocTypes** (all hidden with `depends_on` unless the MH context applies)

| DocType | Field | Type | permlevel | Purpose |
| --- | --- | --- | --- | --- |
| Healthcare Practitioner | `is_mental_health_provider`, `mh_discipline` | Check / Select | 0 | Routing |
| Healthcare Practitioner | `registration_number`, `registration_body`, `registration_country`, `registration_expiry` | Data / Date | 0 | Professional registration, per country |
| Healthcare Practitioner | `can_prescribe`, `prescriber_number` | Check / Data | 0 | Prescribing rights |
| Healthcare Practitioner | `requires_cosign`, `supervisor` | Check / Link | 0 | Supervision |
| Patient | `has_mh_records` | Check, read-only | 0 | Set by the first MH appointment or record |
| Patient | `primary_clinician` | Link Healthcare Practitioner | 0 | Caseload |
| Patient | `care_team` | Table (MH Care Team Member) | 0 | Shared access |
| Patient | `episode_status` | Select: Waitlist, Intake, Active, On hold, Discharged | 0 | Lifecycle |
| Patient | `risk_level` | Select: None, Low, Moderate, High | 1 | Chart banner |
| Patient Appointment | `session_series`, `session_format`, `modality`, `telehealth_url` | Link / Select / Data | 0 | Scheduling |
| Patient Appointment | `attendance` | Select: Attended, No-show, Late cancel, Clinician cancel | 0 | Fees, reporting |
| Patient Appointment | `progress_note` | Link MH Progress Note | 1 | One note per attendee |

**New DocTypes** (all `direct` unless noted, each carrying `company`)

**MH Progress Note** (submittable, narrative at permlevel 2)

| Field | Type | Notes |
| --- | --- | --- |
| patient, practitioner, appointment | Link | Required; one note per patient per appointment |
| note\_date, start\_time, end\_time | Date / Time | Duration drives CPT validation |
| note\_format | Select: SOAP, DAP, BIRP, Intake, Discharge | Picks the sections shown |
| subjective / data / behavior, objective / intervention, assessment / response, plan | Long Text (encrypted) | Shown per format |
| mental\_status\_exam | Table (MH MSE Item) | Structured |
| risk\_screened, risk\_level, safety\_plan\_reviewed | Check / Select / Check | Required before signing |
| diagnoses | Table (ICD-10 or ICD-11 code, description, primary) |  |
| treatment\_plan, goals\_addressed | Link / Table MultiSelect | Ties notes to goals |
| service\_code, add\_on\_codes (code set per country, e.g. CPT in the US) | Link Item / Table | Billing |
| signed\_by, signed\_on, cosigned\_by, cosigned\_on | Link User / Datetime | Set by workflow |
| addenda | Table (text, author, datetime) | Only change after signing |

| DocType | Key fields |
| --- | --- |
| MH Psychotherapy Note | patient, practitioner, appointment, content (encrypted); author-only; excluded from exports, prints, reports and the portal; included in an access request only where the clinic's national rules require it |
| MH Treatment Plan (submittable, amended per review) | patient, practitioner, start\_date, review\_due, status; tables for problems, goals, objectives (measure, baseline, target), interventions; client signature |
| MH Assessment (submittable) | patient, practitioner, appointment, scale, answers, total\_score, severity\_band, item\_flags, completed\_by, completed\_on |
| MH Scale (global) | name, version, items with scored options, scoring method, bands, alert rules; ships PHQ-9, GAD-7, PCL-5, C-SSRS screener, AUDIT-C, subject to each instrument's licence terms |
| MH Safety Plan (submittable, versioned) | warning signs, coping strategies, people and places, contacts, professional contacts, means safety, reasons for living, client copy shared |
| MH Consent (submittable) | consent\_type (Treatment, Telehealth, Financial policy, Communication incl. SMS/WhatsApp, Minor treatment, Research), template version, signed\_by, signature, signed\_on, expires\_on, revoked\_on |
| MH Release of Information (submittable, workflow) | recipient, purpose, scope, special\_category\_rules (country-specific wording, e.g. 42 CFR Part 2 for substance-use records in the US), valid\_from, expires\_on, revoked\_on, approved\_by |
| MH Disclosure Log (append-only) | release, disclosed\_by, disclosed\_on, recipient, documents, method |
| MH Session Series | patient(s), practitioner, format, weekday, start\_time, duration, frequency, start/end dates, service unit, status |
| MH Group Session | practitioners, group name, schedule, capacity, members, attendance per occurrence |
| MH Break Glass Grant | practitioner, patient, reason, granted\_on, expires\_on |
| MH Waitlist Entry | patient or prospect, requested modality, availability, priority, status |
| MH Care Team Member (child, via\_parent) | practitioner, role |
| MH Note Template, MH Consent Template (global per clinic) | format sections / consent text and version |

**Medication management (prescribers)** reuses Marley's medication records (the medication master and the drug prescription table on Patient Encounter, or medication requests where the pinned version has them) instead of new prescription DocTypes. `mental_health` adds:

| DocType | Key fields |
| --- | --- |
| MH Medication Monitoring | patient, medication, monitoring type (blood level, blood count, weight and metabolic, ECG, other), frequency, next\_due, last\_result, status |
| MH Medication Review | patient, prescriber, date, current medications (reconciled list), adherence, side effects, changes made, linked encounter |

Check the exact names of Marley's medication DocTypes in the pinned version before building.

## 6. Clinical workflows (`mental_health`)

Eight workflows cover the episode of care; each is a Frappe Workflow fixture plus server-side checks, so the rules hold through the API as well as the UI. All run only in the MH context and inside one clinic.

### 6.1 Progress note lifecycle

&#91;embedded content: progress note lifecycle · 6 states, co-sign branch\]

Pre-licensed authors go through co-sign; the supervisor signs or returns the note. After signing, the narrative is read-only and corrections are dated addenda. Cancel is allowed only for a note written on the wrong client, by the Clinical Director, with a reason; the cancelled note stays in the record.

**Validation before signing**

- Required sections for the chosen format are filled.
- Risk screened is ticked; at Moderate or High risk, safety plan reviewed is ticked or a reason is given.
- Session duration matches the service code's rules, where the clinic's country uses timed codes (e.g. US CPT 90834: 38–52 min).
- At least one diagnosis; the primary diagnosis is on the active treatment plan.
- Treatment plan not past its review date (warning, configurable to block).

**Timeliness**: a daily job flags notes unsigned 24 h after the session and escalates to the supervisor at 72 h (both configurable per clinic).

### 6.2 Referral, waitlist and intake

1. An inquiry from the clinic's website, booking page or front desk creates an MH Waitlist Entry in that clinic.
2. Front desk matches a clinician by modality, availability, specialty and insurance; the entry becomes a Patient with episode status Intake.
3. A portal invite sends the intake packet: demographics, history questionnaire, consents (treatment, telehealth, financial policy, communication), baseline PHQ-9 and GAD-7.
4. Booking the first session is blocked until required consents are signed (override with reason).
5. The intake note plus a draft treatment plan set episode status Active.

### 6.3 Scheduling and attendance

- An MH Session Series generates appointments 8 weeks ahead; a weekly job tops it up. Edits apply to this session only, or this and future ones.
- Conflict check across the clinician's appointments and the location.
- Reminders at 48 h and 2 h by SMS, email or WhatsApp (per the client's communication consent), with a confirm link; Virtual sessions include the join link.
- No-show or late cancel (inside the clinic's policy window, default 24 h) adds a fee line to a draft invoice per the signed financial policy. Clinician cancel never charges.
- Couple, family and group sessions: one appointment per attendee, linked by a group key; each attendee gets their own note.

### 6.4 Treatment plan review

- Created at intake, signed by clinician and client.
- Review due every 90 days (configurable per clinic or payer); a ToDo 14 days ahead and a chart warning when overdue.
- A review amends the plan; scale trends from MH Assessment attach automatically.

### 6.5 Measurement and risk

- Scales go out on a schedule per plan (e.g. PHQ-9 every 4 sessions) through the portal, or are completed in session.
- Scoring runs server-side on submit. Alert rules (e.g. PHQ-9 item 9 above 0, C-SSRS positive) raise the client's risk level, notify the treating clinician at once, and create a same-day ToDo.
- A raised risk level shows as a banner on every view of the client until the clinician reviews it and records the outcome.
- Alerts prompt clinician review; they don't replace the clinic's crisis protocol, which is shown with every alert.

### 6.6 Consent and release of information

- Every disclosure path (print, export, sharing to another portal user, integrations) calls `consent.check_disclosure(patient, recipient, scope)`.
- No active ROI covering the scope = blocked, with a message naming what's missing.
- Records under special national rules (e.g. US 42 CFR Part 2 for substance-use treatment) require an ROI with that country's wording and carry its notices.
- Each allowed disclosure writes an MH Disclosure Log entry.
- Revocation takes effect at once; future Virtual appointments without telehealth consent switch to Needs review.

### 6.7 Discharge

Discharge note, final scale scores and discharge reason; episode status Discharged; session series ended; portal read-only for 30 days, then closed (configurable).

### 6.8 Medication management (prescribers)

- Only users with MH Prescriber, on a provider record with `can_prescribe` and a valid registration, can order or prescribe.
- Medication history is reconciled at intake and at each medication review (MH Medication Review).
- Prescriptions are written in Marley's drug prescription table on the Patient Encounter and issued as a signed PDF or print; national eRx services are added country by country (section 8).
- Medicines marked as controlled in the clinic's country need an extra confirmation and are logged.
- Monitoring plans (for example blood levels for lithium, blood counts for clozapine, weight and metabolic checks for antipsychotics) create MH Medication Monitoring tasks; overdue monitoring alerts the prescriber.
- Side-effect scales (for example AIMS) live in MH Scale and follow the measurement workflow in 6.5.
- Interaction and allergy checks come from a drug database where one is licensed for the clinic's country; without one, the prescriber confirms they checked.

## 7. Security and compliance

Clinic isolation sits in `clinic_network`; mental-health protections sit in `mental_health`. Hosting and policy controls are listed separately because code alone does not make a deployment compliant.

| Control | Owner | Implementation |
| --- | --- | --- |
| Clinic isolation | `clinic_network` | Scope registry, Company User Permissions, generic hooks, CI lint rule (section 3) |
| Field encryption | `clinic_network` (keys), `mental_health` (which fields) | AES-256-GCM; one data key per clinic wrapped by a master key from KMS or environment; the Company is bound into each ciphertext so a value copied to another clinic fails to decrypt; encrypted fields aren't searchable |
| Read audit | `clinic_network` (log), `mental_health` (which DocTypes) | `onload`, list/report API, print and export write Clinic Audit Log rows through a background queue; no role can edit or delete them; a nightly hash chain detects tampering |
| Consent enforcement | `mental_health` | `check_disclosure()` on print, export, sharing and integrations; Disclosure Log |
| Psychotherapy note isolation | `mental_health` | Separate DocType, author-only, excluded from lists, reports, prints and exports |
| Break-glass | `mental_health` | Time-limited, reasoned, logged, notified; never crosses clinics |
| Session security | `clinic_network` | 2FA for staff, 15-minute idle expiry, password policy, lockout; portal one-time codes |
| Platform and support access | `clinic_network` | No standing clinic access; approved, time-limited, logged grants |

**Deployment controls**

- Encrypted disks and encrypted, off-site, tested backups; quarterly restore drill, including restoring a single clinic from a backup copy.
- TLS on every clinic domain; MariaDB and Redis not exposed publicly.
- Staging with synthetic data only.
- Central logs; alerts on repeated failed logins, cross-clinic access calls and audit-queue failures.
- Every external service that touches health data (video, SMS, WhatsApp, e-sign, email, eRx, drug database) is reviewed for GDPR compliance before use, or is kept free of health data.

**GDPR baseline (every clinic, every country)**

- **Lawful basis**: health data is special-category data (Article 9); clinics rely on the health-care basis, and on explicit consent where national law requires it. Consents are recorded in MH Consent.
- **Accountability**: a Data Protection Impact Assessment before launch, updated with each major feature; the platform's record of processing; a Data Protection Officer; each clinic gets a pre-filled Processing Record.
- **Data subject rights**: access, rectification, erasure, restriction, portability and objection are handled per clinic through Data Subject Request records, due within 30 days; erasure respects the clinic's legal duty to keep health records.
- **Breaches**: the platform tells affected clinics without undue delay, so each clinic can notify its authority within 72 hours where required; every incident gets a Breach Record.
- **Data minimisation**: messages carry no clinical content.
- **Local law**: consent wording, minors' age and guardian rules, retention periods (Retention Rule), prescribing and controlled-medicine rules are reviewed by people country by country and configured per clinic before clinics in that country go live.

This spec is not legal advice; confirm the specifics with a data protection advisor and, for each country, a local adviser.

**Access requests**: a per-clinic job exports one client's record (notes, plans, assessments, medications, consents, invoices) as PDF and machine-readable JSON for access and portability requests, and logs the disclosure. Whether psychotherapy process notes are included follows the clinic's national rules: they are personal data under GDPR, and only some countries allow withholding them.

## 8. Integrations

Each integration sits behind a provider interface with per-clinic settings, so vendors can be swapped and each clinic can use its own accounts. PHI leaves the system only through these adapters, and each call is logged.

| Capability | Interface | Owner app | Approach | Phase |
| --- | --- | --- | --- | --- |
| Platform billing | ERPNext Subscription + payment gateway | `clinic_network` | Charges each clinic $25 per month | 2 |
| Client payments (self-pay) | ERPNext Payment Gateway; card kept in the processor's vault | `clinic_network` | Per-clinic gateway account; currencies per clinic | 5 |
| SMS / email | `send(to, template, context)` | `clinic_network` | Per-clinic Email Account; SMS provider | 5 |
| WhatsApp (optional) | Same `send()` interface | `clinic_network` | Frappe WhatsApp app as a provider; reminders, links, scheduling only; no clinical content; per-client opt-in | 5 |
| Telehealth video | `create_room`, `get_join_url`, `end_room` | `mental_health` (reusable later by others) | Self-hosted Jitsi or a video API | 5 |
| E-signature | `request_signature`, webhook `on_signed` | `mental_health` | Built-in signature with audit trail first | 3 |
| e-Prescribing | `send_prescription(encounter)` per country | `mental_health` | Signed PDF or print at launch; national eRx services added country by country | 5 |
| Drug database | `check_interactions(medications, allergies)` | `mental_health` | A drug-interaction database licensed for the clinic's country, where available | 5 |
| Insurance claims | `check_eligibility`, `submit_claim`, `on_remittance` | `mental_health` | Not at launch (self-pay only); per-country clearinghouse or national system later | Later |

**Rules for every adapter**

- Background jobs with retries and a dead-letter list for the clinic admin.
- Webhooks verify signatures, are idempotent, and resolve the clinic from the payload, never from the request domain.
- Message templates carry no diagnoses or clinical details.
- Each adapter has a mock provider for tests and staging.

**Self-pay billing flow**: signed note → draft invoice with the service, price and any no-show or late-cancel fee → payment through the clinic's gateway → receipt. On request, a superbill (an invoice with diagnosis and service codes) lets the client claim reimbursement from their insurer themselves.

## 9. Front ends and API

Two Frappe UI (Vue 3) apps ship inside `mental_health`; Frappe Desk stays for clinic admins, front desk, billers, non-mental-health providers and platform admins. Every page is branded per clinic by the domain it's served on.

**Clinician workspace (`/clinic`)**

- Today view: sessions in time order with status chips (intake due, note unsigned, scale due, risk flag).
- Client chart: name, pronouns, risk banner, active plan goals; tabs for Notes, Plan, Measures (trend chart per scale), Safety plan, Consents, Documents.
- Note editor: format picker, templates, autosave every 10 s, last note and plan goals beside it, a sign button that lists what's missing.
- Inbox: co-sign requests, scale alerts, unsigned-note reminders, portal messages.
- Keyboard-first, tablet-friendly; no PHI in browser storage.

**Client portal (`/portal`)**

- Intake packet and consents with signature; appointments with join link; request or reschedule within the clinic's rules; scales; secure messages (with the clinic's crisis instructions and response-time policy); invoices and payments; download own records.
- Mobile-first, WCAG 2.1 AA, translatable through Frappe's translations.

**API** (`mental_health/api/`, all `@frappe.whitelist()`, all permission-checked, read-audited and clinic-scoped)

| Endpoint | Used by |
| --- | --- |
| `clinic.get_today(practitioner)` | Today view |
| `clinic.get_chart(patient)` | Client chart |
| `notes.save_draft(note)` / `notes.sign(note)` / `notes.add_addendum(note, text)` | Note editor |
| `notes.cosign(note, action, comment)` | Supervisor |
| `measures.get_trend(patient, scale)` | Measures tab |
| `portal.get_home()` / `portal.submit_assessment()` / `portal.sign_consent()` | Portal |
| `schedule.get_slots(practitioner, from, to)` / `schedule.book()` | Portal, booking page, front desk |

Portal users get no generic REST access to clinical DocTypes; they use these endpoints only. Platform endpoints (signup, provisioning, billing) live in `clinic_network/platform/` and answer only on the platform domain.

## 10. Code skeletons

Starting points for the files everything else builds on. None of this has been run; check every hook name and signature, and every Marley import path, against the versions you pin.

### 10.1 `clinic_network/hooks.py`

```python
app_name = "clinic_network"
app_title = "Clinic Network"
required_apps = ["frappe/erpnext", "earthians/marley"]

before_request = ["clinic_network.tenancy.resolve_clinic"]
on_session_creation = ["clinic_network.tenancy.check_clinic_membership"]

# Upstream DocTypes holding clinic data; checked by the classification test (section 11)
CLINIC_UPSTREAM = [
    "Patient", "Patient Appointment", "Patient Encounter", "Healthcare Practitioner",
    "Healthcare Service Unit", "Vital Signs", "Lab Test", "Clinical Procedure",
    "Sales Invoice", "Payment Entry",
]

clinic_scope = {
    "direct": CLINIC_UPSTREAM + ["Clinic Audit Log", "Data Subject Request", "Breach Record",
               "Processing Record", "Retention Rule"],
    "global": ["Medical Department", "Healthcare Service Unit Type"],
    "platform": ["Clinic Account", "Clinic Domain", "Support Access Grant", "Cross Clinic Access Log"],
}

doc_events = {
    "*": {
        "before_insert": "clinic_network.scope.stamp_company",
        "validate": "clinic_network.scope.block_company_change",
    },
    "Clinic Domain": {"on_update": "clinic_network.tenancy.clear_domain_cache"},
}

permission_query_conditions = {dt: "clinic_network.scope.same_clinic_query" for dt in CLINIC_UPSTREAM}
has_permission = {dt: "clinic_network.scope.same_clinic_has_permission" for dt in CLINIC_UPSTREAM}

scheduler_events = {"daily": [
    "clinic_network.platform.billing.sync_subscription_states",
    "clinic_network.platform.support.expire_grants",
    "clinic_network.audit.seal_day",
]}

fixtures = [
    {"dt": "Custom Field", "filters": [["module", "=", "Clinic Network"]]},
    {"dt": "Property Setter", "filters": [["module", "=", "Clinic Network"]]},
    {"dt": "Role", "filters": [["name", "like", "Platform %"]]},
]
```

The DocType lists are examples; the classification test decides the final lists from what the pinned Marley version installs.

### 10.2 `clinic_network/scope.py`

```python
import frappe
from clinic_network import api

def registry() -> dict:
    # frappe.get_hooks merges clinic_scope from every installed app
    merged = frappe.get_hooks("clinic_scope") or {}
    return {dt: scope for scope, doctypes in merged.items() for dt in doctypes}

def scope_of(doctype: str) -> str | None:
    return registry().get(doctype)

def stamp_company(doc, method=None):
    if scope_of(doc.doctype) != "direct" or frappe.flags.in_install or frappe.flags.in_migrate:
        return
    if not doc.get("company"):
        clinic = api.current_clinic()
        if not clinic:
            frappe.throw("No clinic for this request.")
        doc.company = clinic
    api.assert_same_clinic(doc)

def block_company_change(doc, method=None):
    if scope_of(doc.doctype) == "direct" and not doc.is_new() and doc.has_value_changed("company"):
        frappe.throw("A record can't move to another clinic.")

def same_clinic_query(user=None, doctype=None):
    if frappe.flags.get("cross_clinic"):
        return ""
    clinic = frappe.db.escape(api.current_clinic() or "")
    return f"`tab{doctype}`.company = {clinic}"

def same_clinic_has_permission(doc, ptype=None, user=None):
    return bool(frappe.flags.get("cross_clinic")) or doc.get("company") == api.current_clinic()
```

### 10.3 `clinic_network/api.py`

```python
import frappe
from contextlib import contextmanager
from clinic_network import crypto, audit
# re-exported so clinical apps can register them as hooks on their own DocTypes
from clinic_network.scope import same_clinic_query, same_clinic_has_permission  # noqa: F401

def current_clinic() -> str | None:
    return getattr(frappe.local, "clinic_company", None)

def assert_same_clinic(doc) -> None:
    clinic = current_clinic()
    if clinic and doc.get("company") not in (None, clinic) and not frappe.flags.get("cross_clinic"):
        frappe.throw("This record belongs to another clinic.", frappe.PermissionError)

def encrypt(text, company):
    return crypto.encrypt(text, company)

def decrypt(value, company):
    return crypto.decrypt(value, company)

def log_access(doc, action: str) -> None:
    audit.enqueue(doc, action)

def registered_modules(company: str) -> list[dict]:
    mods = []
    for m in frappe.get_hooks("clinic_modules") or []:
        mods.append({**m, "active": bool(frappe.get_attr(m["is_active"])(company))})
    return mods

@contextmanager
def cross_clinic(reason: str):
    frappe.get_doc({"doctype": "Cross Clinic Access Log", "user": frappe.session.user,
                    "reason": reason}).insert(ignore_permissions=True)
    frappe.flags.cross_clinic = True
    try:
        yield
    finally:
        frappe.flags.cross_clinic = False
```

### 10.4 `clinic_network/tenancy.py`

```python
import frappe

CACHE_KEY = "clinic_domains"

def _domain_map() -> dict:
    return frappe.cache.get_value(CACHE_KEY, generator=lambda: {
        d.domain.lower(): d.company
        for d in frappe.get_all("Clinic Domain", filters={"dns_verified": 1},
                                fields=["domain", "company"])
    })

def clear_domain_cache(doc=None, method=None):
    frappe.cache.delete_value(CACHE_KEY)

def resolve_clinic():
    host = (frappe.request.host or "").split(":")[0].lower()
    frappe.local.clinic_company = _domain_map().get(host)  # None = platform domain

def check_clinic_membership(login_manager):
    user, clinic = login_manager.user, frappe.local.clinic_company
    if clinic is None:
        if not {"Platform Admin", "System Manager"} & set(frappe.get_roles(user)):
            frappe.throw("Please sign in on your clinic's address.", frappe.AuthenticationError)
        return
    staff = frappe.db.exists("User Permission", {"user": user, "allow": "Company", "for_value": clinic})
    client = frappe.db.exists("Patient", {"portal_user": user, "company": clinic})
    if not (staff or client):
        frappe.throw("This account does not belong to this clinic.", frappe.AuthenticationError)
    frappe.defaults.set_user_default("company", clinic, user)
```

### 10.5 `clinic_network/crypto.py`

```python
import base64, os, frappe
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PREFIX = "enc:v1:"

def _master() -> AESGCM:
    k = os.environ.get("CLINIC_MASTER_KEY") or frappe.conf.get("clinic_master_key")
    if not k:
        frappe.throw("Master key not configured")
    return AESGCM(base64.b64decode(k))

def _clinic_key(company: str) -> bytes:
    cache = frappe.local.__dict__.setdefault("clinic_keys", {})
    if company not in cache:
        wrapped = base64.b64decode(frappe.db.get_value(
            "Clinic Account", {"company": company}, "wrapped_data_key"))
        cache[company] = _master().decrypt(wrapped[:12], wrapped[12:], company.encode())
    return cache[company]

def encrypt(text, company):
    if not text or text.startswith(PREFIX):
        return text
    nonce = os.urandom(12)
    ct = AESGCM(_clinic_key(company)).encrypt(nonce, text.encode(), company.encode())
    return PREFIX + base64.b64encode(nonce + ct).decode()

def decrypt(value, company):
    if not value or not value.startswith(PREFIX):
        return value
    raw = base64.b64decode(value[len(PREFIX):])
    return AESGCM(_clinic_key(company)).decrypt(raw[:12], raw[12:], company.encode()).decode()
```

### 10.6 `mental_health/hooks.py`

```python
app_name = "mental_health"
app_title = "Mental Health"
required_apps = ["frappe/erpnext", "earthians/marley", "<your-org>/clinic_network"]

MH_CLINICAL = [
    "MH Progress Note", "MH Psychotherapy Note", "MH Treatment Plan", "MH Assessment",
    "MH Safety Plan", "MH Consent", "MH Release of Information",
]

clinic_scope = {
    "direct": MH_CLINICAL + ["MH Disclosure Log", "MH Session Series", "MH Group Session",
                             "MH Break Glass Grant", "MH Waitlist Entry",
                             "MH Medication Monitoring", "MH Medication Review",
                             "MH Note Template", "MH Consent Template"],
    "via_parent": ["MH Care Team Member", "MH MSE Item"],
    "global": ["MH Scale"],
}

clinic_modules = [{"name": "mental_health", "label": "Mental Health",
                   "is_active": "mental_health.routing.clinic_uses_mh"}]

doc_events = {
    **{dt: {"onload": "mental_health.audit.log_read"} for dt in MH_CLINICAL},
    "Patient": {"onload": "mental_health.audit.log_read_if_mh"},
    "Patient Appointment": {
        "validate": "mental_health.events.appointment.validate",
        "on_update": "mental_health.events.appointment.on_update",
    },
    "Healthcare Practitioner": {
        "validate": "mental_health.routing.validate_practitioner_flag",
        "on_update": "mental_health.routing.sync_mh_roles",
    },
    "MH Assessment": {"on_submit": "mental_health.events.assessment.apply_alert_rules"},
}

SAME_CLINIC_Q = "clinic_network.api.same_clinic_query"
SAME_CLINIC_P = "clinic_network.api.same_clinic_has_permission"

# Hook values may be lists; every method listed is applied
permission_query_conditions = {dt: [SAME_CLINIC_Q, "mental_health.permissions.caseload_query"]
                               for dt in MH_CLINICAL}
permission_query_conditions["MH Psychotherapy Note"] = [SAME_CLINIC_Q, "mental_health.permissions.author_only_query"]
has_permission = {dt: [SAME_CLINIC_P, "mental_health.permissions.caseload_has_permission"]
                  for dt in MH_CLINICAL}
has_permission["MH Psychotherapy Note"] = [SAME_CLINIC_P, "mental_health.permissions.author_only_has_permission"]

scheduler_events = {
    "daily": ["mental_health.tasks.flag_unsigned_notes",
              "mental_health.tasks.treatment_plan_reviews_due",
              "mental_health.tasks.expire_consents_and_grants"],
    "weekly": ["mental_health.tasks.extend_session_series"],
    "cron": {"*/15 * * * *": ["mental_health.tasks.send_reminders"]},
}

website_route_rules = [
    {"from_route": "/clinic/<path:app_path>", "to_route": "clinic"},
    {"from_route": "/portal/<path:app_path>", "to_route": "portal"},
]
```

`mental_health` adds no Company logic of its own: `clinic_network`'s query conditions and permission checks run alongside its caseload rules. Confirm on the pinned Frappe version that multiple `permission_query_conditions` and `has_permission` hooks for one DocType are all applied.

### 10.7 `mental_health/routing.py`

```python
import frappe

def is_mh_practitioner(practitioner: str | None) -> bool:
    return bool(practitioner) and bool(frappe.get_cached_value(
        "Healthcare Practitioner", practitioner, "is_mental_health_provider"))

def is_mh_context(doc) -> bool:
    if doc.doctype.startswith("MH "):
        return True
    if doc.doctype == "Patient":
        return bool(doc.get("has_mh_records"))
    return is_mh_practitioner(doc.get("practitioner"))  # Appointment, Encounter

def clinic_uses_mh(company: str) -> bool:
    return bool(frappe.db.exists("Healthcare Practitioner",
                                 {"company": company, "is_mental_health_provider": 1}))

def validate_practitioner_flag(doc, method=None):
    before = doc.get_doc_before_save()
    if before and before.is_mental_health_provider and not doc.is_mental_health_provider:
        if frappe.db.exists("MH Progress Note", {"practitioner": doc.name}):
            frappe.throw("This provider has mental health records; the flag can't be removed.")

def sync_mh_roles(doc, method=None):
    if not doc.user_id or not doc.is_mental_health_provider:
        return
    role = "MH Clinician (Pre-licensed)" if doc.get("requires_cosign") else "MH Clinician"
    user = frappe.get_doc("User", doc.user_id)
    if role not in [r.role for r in user.roles]:
        user.add_roles(role)

def mark_patient(patient: str):
    if not frappe.db.get_value("Patient", patient, "has_mh_records"):
        frappe.db.set_value("Patient", patient, "has_mh_records", 1)
```

### 10.8 `mental_health/events/appointment.py`

```python
import frappe
from mental_health.routing import is_mh_context, mark_patient
from mental_health.consent import missing_required_consents

def validate(doc, method=None):
    if not is_mh_context(doc):
        return                     # other providers: standard Marley only
    missing = missing_required_consents(doc.patient, doc.get("modality"))
    if missing and not doc.get("consent_override_reason"):
        frappe.throw(f"Missing consents: {', '.join(missing)}")
    check_series_conflicts(doc)

def on_update(doc, method=None):
    if not is_mh_context(doc):
        return
    mark_patient(doc.patient)
    apply_attendance_fees(doc)
```

This uses `doc_events` instead of subclassing Marley's Patient Appointment class, so a Marley refactor of that class can't break it.

### 10.9 `mental_health/permissions.py`

```python
import frappe

FULL_ACCESS = {"MH Clinical Director"}   # clinic scoping still applies via clinic_network

def _practitioner(user):
    return frappe.db.get_value("Healthcare Practitioner", {"user_id": user}, "name")

def caseload_query(user=None, doctype=None):
    user = user or frappe.session.user
    if FULL_ACCESS & set(frappe.get_roles(user)):
        return ""
    pr = _practitioner(user)
    if not pr:
        return "1=0"
    pr = frappe.db.escape(pr)
    return f"""`tab{doctype}`.patient in (
        select name from `tabPatient` where primary_clinician = {pr}
        union select parent from `tabMH Care Team Member` where practitioner = {pr}
        union select p.name from `tabPatient` p
          join `tabHealthcare Practitioner` hp on hp.name = p.primary_clinician
          where hp.supervisor = {pr}
        union select patient from `tabMH Break Glass Grant`
          where practitioner = {pr} and docstatus = 1 and expires_on > now())"""

def caseload_has_permission(doc, ptype=None, user=None):
    user = user or frappe.session.user
    if FULL_ACCESS & set(frappe.get_roles(user)):
        return True
    cond = caseload_query(user, "Patient").replace("`tabPatient`.patient", "`tabPatient`.name", 1)
    return bool(frappe.db.sql(f"select 1 from `tabPatient` where name=%s and {cond}", doc.patient))

def author_only_query(user=None, doctype=None):
    return f"`tabMH Psychotherapy Note`.owner = {frappe.db.escape(user or frappe.session.user)}"

def author_only_has_permission(doc, ptype=None, user=None):
    return doc.owner == (user or frappe.session.user)
```

## 11. Testing, CI architecture checks, deployment and upgrades

Tests are the upgrade safety net and the guard on clinic isolation: every hook, override, permission rule and architecture rule has a check that fails if something underneath changes.

**Architecture checks (run on every push)**

| Check | Tool | Fails when |
| --- | --- | --- |
| Layer boundaries | `import-linter` contracts | `clinic_network` imports `mental_health`, or `mental_health` imports any `clinic_network` module except `api` |
| DocType classification | Test over all installed DocTypes | A DocType has no scope, or a `direct` DocType has no `company` field |
| Unsafe queries | Semgrep rule | Raw SQL or `ignore_permissions=True` on scoped DocTypes outside `cross_clinic()` |
| Upstream contract | Import and field tests | A Marley class, hook, field or report the apps depend on changes |

**Test layers**

| Layer | Must cover |
| --- | --- |
| Unit (`bench run-tests --app <app>`) | Scale scoring, CPT duration rules, encryption round-trip, consent checks, domain resolution |
| Cross-clinic isolation (two or more test clinics) | A Clinic A user cannot list, open, link, report, print, export, search or download anything of Clinic B, through Desk, API or files; Clinic A accounts can't sign in on Clinic B's domain; `company` defaults from the domain and can't change; ciphertext copied across clinics fails to decrypt; per-clinic export and purge touch only their clinic |
| Permissions | Each role × each clinical DocType: list, get, print, export; psychotherapy notes author-only; break-glass expiry |
| Non-MH regression | Marley's own tests plus GP workflow tests pass with both apps installed and no MH provider, matching a plain Marley site |
| Mixed clinic | GP and therapist in one clinic: the GP works normally and cannot open MH records; the shared patient shows the sensitive-records notice |
| Workflows | Note lifecycle incl. co-sign and addendum; intake to Active; no-show fee; ROI block; prescriptions only by MH Prescribers; overdue medication monitoring alerts |
| Platform | Provisioning creates a working clinic on its platform subdomain in one job; a verified custom domain becomes primary and the subdomain redirects; purge runs 90 days after cancellation and not before; Data Subject Requests are tracked to their 30-day due date; subscription states (banner, suspension blocks new appointments, export available) |
| Audit | Every read path writes one log row; no role can edit or delete logs |
| End-to-end (Playwright) | On two clinic domains: today view, sign a note, portal intake, scale alert reaches the clinician |
| Security | Dependency scan, `bandit`, external penetration test before go-live and yearly |

Test data is synthetic only.

**CI pipeline**: MariaDB and Redis services, `bench init` on the pinned branch, `bench get-app` erpnext and Marley at pinned versions, install `clinic_network` then `mental_health`, run the architecture checks and all suites. A nightly job runs the same against the latest commits of the upstream release branches, so breaking upstream changes show up before you update.

**Environments**: local (bench), staging (production-like, synthetic data, at least two test clinics on two domains), production. Same deployment method (Docker images from pinned versions, or bench on a VM) for staging and production.

**What to review on every upstream update**

| Change upstream | Risk | Caught by |
| --- | --- | --- |
| Marley adds a DocType | Records not separated by clinic | Classification test fails until it's classified |
| Marley adds its own `company` where a custom field exists | Migrate fails or two fields compete | Classification test; a patch removes the custom field and moves data |
| A new or changed upstream report uses raw SQL | Report shows all clinics | Isolation suite runs every report; unsafe ones are disabled or overridden |
| Frappe changes hook signatures or User Permission behaviour | Resolver, login check or filtering breaks | Isolation and login tests on two domains |
| Marley renames a class or field the apps use | Import or runtime error | Upstream contract tests |

**Upgrade procedure (minor, monthly)**

1. Nightly upstream job green.
2. Back up production; confirm it restores on staging.
3. Update staging (`bench update` or rebuild image, `bench migrate`); run every check and suite.
4. Read Marley's and ERPNext's release notes for the DocTypes in section 5.1.
5. Maintenance window (one update reaches every clinic); update production; `bench migrate`; smoke test on two clinic domains and the platform domain.
6. Rollback: restore the backup and the previous image tag.

**Major version upgrade**: branch both apps for the new version, run CI against it for at least two weeks, migrate a copy of production on staging, then follow the procedure above.

**Releases**: semantic versioning per app; `clinic_network.api` changes follow its major version; schema changes ship with patches; fixtures re-exported in the same pull request.

## 12. Phased roadmap

Eight phases: `clinic_network` first, because every clinic depends on it. Clinics with no mental health providers can go live after phase 2; mental health client data enters only after phase 4. Tick criteria as they pass on staging.

### Phase 0: Foundation

Two repos, pinned upstream versions, CI with the architecture checks, staging with two test clinics on two domains.

- [ ] Both apps install on a fresh site in order (`clinic_network`, then `mental_health`)
- [ ] Layer, classification, lint and upstream-contract checks run on every push, plus the nightly upstream job

### Phase 1: `clinic_network` core (isolation)

Clinic Account, Clinic Domain, resolver, scope registry, `company` fields on Marley DocTypes, generic enforcement, per-clinic keys, audit log, `clinic_network.api`.

- [ ] Every installed DocType is classified; the classification test passes
- [ ] The cross-clinic isolation suite passes on every DocType, report and endpoint
- [ ] A Clinic A account is refused on Clinic B's domain
- [ ] Non-MH regression: Marley's tests pass with `clinic_network` installed

### Phase 2: Platform and billing

Signup and provisioning, $25 per clinic per month billing, subscription lifecycle, support access grants, directory, per-clinic export and purge, deployment controls (backups, restore drill), Data Subject Request, Breach Record and Retention Rule.

- [ ] A new clinic signs up and works on its platform subdomain with no manual steps; adding its own domain needs only the clinic's DNS change
- [ ] A failed payment moves the clinic through Past due to Suspended, with export still available
- [ ] Per-clinic export contains all of that clinic's records and none of another's
- [ ] Go-live gate for standard Frappe Health clinics: DPIA, country review for the first launch countries, penetration test of isolation

### Phase 3: Mental health clinical core

Provider routing, progress notes with co-sign and addenda, treatment plans, diagnoses, psychotherapy notes, built-in e-signature.

- [ ] A GP's appointments at a mixed clinic behave exactly as standard Marley
- [ ] A licensed clinician drafts, signs and adds an addendum; the signed narrative can't be edited
- [ ] A pre-licensed clinician's note is unbillable until co-signed
- [ ] Psychotherapy notes are invisible to everyone but the author, including in reports and exports

### Phase 4: Mental health security hardening (go-live gate for MH data)

Field encryption of MH narratives, read audit on MH DocTypes, break-glass, consent and ROI enforcement, disclosure log.

- [ ] Encrypted fields are ciphertext in the database and readable in the form for permitted users
- [ ] Every read path in the permission matrix writes one audit row
- [ ] Print or export without a matching ROI is blocked
- [ ] Compliance review of the mental health module completed with an advisor

### Phase 5: Practice operations

Session series, attendance and fees, couple/family/group sessions, waitlist and intake, reminders by SMS, email or WhatsApp, self-pay client payments and superbills, telehealth, and medication management for prescribers (prescriptions, monitoring, medication reviews).

- [ ] A weekly series generates 8 weeks ahead; edits apply to one or all future sessions
- [ ] A late cancel creates the fee per the signed financial policy
- [ ] Virtual sessions carry a working join link in reminders and the today view

* [ ] A prescriber issues a signed prescription PDF; a non-prescriber can't
* [ ] A missed lithium level (or other configured monitoring) alerts the prescriber
* [ ] A self-pay client pays online and can download a superbill

### Phase 6: Front ends and measures

Clinician workspace, client portal, scale library, scheduled measures, alerts and risk banner, safety plans, trend charts.

- [ ] A clinician completes a session (open, note, sign) without opening Desk
- [ ] A client completes intake, consents and a PHQ-9 on a phone, on the clinic's own domain and branding
- [ ] A configured alert rule notifies the treating clinician within 1 minute and shows the banner

### Phase 7 (after launch): Insurance billing, where a country needs it

Country-specific service and diagnosis codes on invoices, claims through a clearinghouse or national system, eligibility, remittance posting, denial queue. Not part of launch: clinics are self-pay only.

- [ ] A signed note becomes a claim the clearinghouse accepts in its test environment
- [ ] An 835 remittance posts payments and patient responsibility
- [ ] Claims run only for clinics in countries where the integration exists

**Later**: further specialty modules on `clinic_network` (e.g. dental, physiotherapy), national eRx services for more countries, calendar sync, outcomes dashboards, multi-language portal.

## 13. ADR-001: one site, one Company per clinic, two custom apps

**Status**: Accepted, 28 Nov 2026.

**Context**: The product serves a network of independent clinics at $25 per clinic per month. Each clinic needs its own domain and must never see another clinic's data. Some providers are mental health professionals who need extra workflows and protections; others must get standard Frappe Health unchanged. Upstream apps must stay updatable.

**Options considered**

| Option | For | Against |
| --- | --- | --- |
| A. One Frappe site per clinic | Database-level isolation; per-clinic backup and restore | A site per clinic to provision, migrate and host; network-wide features harder |
| B. One site, one Company per clinic, a domain per clinic | One installation; clinics added as records; network features easy; lowest running cost | Isolation enforced in code; backups span all clinics; one update reaches every clinic |
| C. As B, with tenancy inside `mental_health` | One fewer repo | Every clinic would depend on the mental health module; tenancy mixed with clinical code |

**Decision**: Option B, with tenancy in its own app, `clinic_network`, below `mental_health`.

**Consequences**

- Isolation must be secure by default: scope registry, generic enforcement, lint rule and cross-clinic tests are required, not optional.
- Per-clinic export, restore and purge tools are part of the platform.
- Updates go through staging and a maintenance window.
- New specialty modules reuse `clinic_network` without tenancy work.
- Revisit if a clinic or country requires its own database or in-country storage, or if database load outgrows one cluster.

## 14. Open questions and risks

**Open questions**

**Risks**

| Risk | Impact | Mitigation |
| --- | --- | --- |
| A missing Company filter (new upstream DocType, report or raw query) | One clinic sees another's records | Classification test, generic enforcement, lint rule, isolation suite on every report and endpoint, penetration test |
| An update or outage | Reaches every clinic at once | Nightly upstream job, staging with two clinics, maintenance window, tested rollback |
| Backups span all clinics | One clinic's restore or deletion is hard | Per-clinic export, restore-from-copy and purge tools in phase 2 |
| Database load as clinics grow | Slow pages for everyone | Index `company` on large tables, monitor slow queries, load-test early, then scale web/workers and the database |
| Revenue of $25 per clinic per month vs. hosting, support and compliance costs | Negative margin | Track cost per clinic from phase 2; keep provisioning and support self-service |
| A `mental_health` hook runs for a non-MH provider | Changes standard Frappe Health behaviour | Single `is_mh_context()` guard, non-MH regression suite |
| Marley changes a class, field or hook the apps use | Breakage after update | Upstream contract tests; prefer `doc_events` over class overrides |
| Marley's maintenance pace or direction changes | Stuck on an old version | Keep dependence narrow; new logic in own DocTypes |
| Permission gap inside a clinic | A clinician sees another clinician's clients | Role × DocType permission matrix tests |
| Master or clinic key loss | Unreadable records | Master key in KMS with backup and documented recovery; rotation tested on staging |
| Platform or support staff reach clinic data | Breach, contract violation | No standing access; approved, time-limited, logged grants |
| Audit logging slows reads | Clinician frustration | Background queue, indexes, archive logs older than 1 year |
| Desk UX rejected by clinicians | Low adoption | Phase 6 workspace; test with 3–5 clinicians before building it |
| GPLv3 obligations (Marley) | Licensing conflicts if distributed | Decide the licence of both apps early; GPL-compatible if distributed with Marley |
| Local law differs country by country (consent, minors, retention, prescribing) | A clinic operates against its national rules | GDPR baseline everywhere; a documented country review before any clinic in a new country goes live; per-clinic configuration (Retention Rule, consent templates) |
| Prescribing errors or missed monitoring | Client harm | Prescriber-only rights, monitoring alerts, controlled-medicine confirmation, a drug database where licensed; clinical review of the module before go-live |
