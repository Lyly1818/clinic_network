# A1c: signup plan choice, "Just me", ZAR for South Africa

- Wave / app: Wave 4 (Solo launch) / `clinic_network`. Third of the four A1 PRs (decided by a
  person 2026-12-04), on top of A1b ([a1b-change-plan.md](a1b-change-plan.md)).
- Spec sections: 3.1 (provisioning), 3.5 (platform billing), 7 and 12 (countries).
- Sources: the Solo Therapist Change Spec, Change 1, "Signup"; [data-model.md](data-model.md)
  ("`plan_code` is set at signup from the default plan unless the signup chose another on-sale
  plan"); `specs/003-provisioning/contracts/provisioning.md`.

## Builds

1. **The plan choice.** `signup(..., plan_code=None)` takes the code of a plan row on sale. Empty
   means the row marked `is_default_for_signup` (Profile). Any other value (no such row, or off
   sale) is refused with one message. Clinic Signup keeps the choice in a new read-only
   `plan_code` field.
2. **The account gets the plan.** The build sets the account's `plan_code` under the `plan_change`
   flag (the only way the field changes). If the chosen row was taken off sale or removed between
   the signup and the build, the clinic gets the default plan instead: the signup is never refused
   for a setting a person changed later, and the default is free. A site without plan rows (before
   the A1a patch) keeps today's account default, Clinic.
   The trial follows the plan row (A1a): Profile has none, so a Profile clinic is Active at once;
   Clinic keeps its trial.
3. **"Just me".** `signup(..., just_me=0)`. With `just_me`, the clinic's name is the person's name
   (first and last), and the `clinic_name` argument is ignored. The clinic's one Healthcare
   Practitioner is linked to the admin's user (`user_id`). Without an address the location is
   Virtual, as for any signup; an address is still accepted (a therapist with a room). Clinic
   Signup keeps the choice in a new read-only `just_me` Check.
4. **ZAR for South Africa.** A signup in South Africa gets a Company in ZAR: the build already takes
   the currency from Frappe's country data. A1c adds the test. It doesn't open the country: see
   below.
5. **The signup page** (`/clinic-signup`): a "Just me" checkbox (hides the clinic name field), and
   the plans on sale as radio buttons, with price and currency, the default selected. "Start a free
   trial" becomes "Choose a plan" text that doesn't promise a trial.

## Decisions in this PR (for the reviewer)

- **The practitioner link restricts the admin.** Marley's `HealthcarePractitioner.on_update` adds a
  User Permission (Healthcare Practitioner, apply to all DocTypes) for a practitioner's `user_id`,
  on every save. A "Just me" admin therefore sees only records that are theirs or have no
  practitioner. For one person that's the intent. A "Just me" clinic that later adds colleagues
  (moves to Clinic) would need that permission changed: listed under "Later" in the task queue,
  not built here. A signup without "Just me" keeps today's unlinked practitioner.
- **South Africa isn't opened here.** `allowed_countries()` reads `signup_countries` in Clinic
  Provisioning Settings, which a person sets after the country's review (spec 7 and 12). A4 (#57,
  merged: ZA country profile, Information Officer, breach notices) built what the review needs and
  says opening ZA is a person's decision. A1c makes sure a ZA signup works once a person adds
  "South Africa" to the list (Clinic Provisioning Settings); it doesn't add it to the shipped
  default or to any site.
- **The three-step setup (profile, availability, WhatsApp) is not in A1c.** The profile step needs
  A2 (public profile), the WhatsApp step A3 (`send()`, frappe_whatsapp). Building the page now would
  mean two placeholder steps. It moves to a later task once A2 and A3 have merged; activation still
  ends at the set-password page, then the Desk.
- **Signups made before A1c** (Pending, Verified or Held when it deploys) have no plan and get the
  default plan, Profile, at their build: free, with fewer features than the Clinic trial the old
  page offered. They can move up with Change Plan. No patch: a person can move any such clinic.
- **A paid plan at signup while billing is off** is accepted, as Clinic is today: on sale is a
  person's setting. `change_plan` refuses a paid move with billing off (A1b) because it would hand an
  existing clinic paid features; a new clinic on Clinic with billing off is today's behaviour.

## Acceptance criteria

- [ ] A signup with no plan gets the default plan (Profile) and is Active at once, with no Customer
      and no Subscription.
- [ ] A signup choosing Clinic gets Clinic and Trial (today's behaviour).
- [ ] A plan that isn't a row, or is off sale, is refused at signup; the answer doesn't depend on
      which.
- [ ] A chosen plan taken off sale before the build gives the default plan.
- [ ] "Just me": the clinic's name is the person's name, the practitioner is linked to the admin's
      user, the location is Virtual without an address; without "Just me" the practitioner stays
      unlinked.
- [ ] A South Africa signup (with South Africa open in the test's settings) gets a ZAR Company.
- [ ] The guest endpoint still refuses everything it refused before; the existing provisioning,
      domain and end-to-end suites pass.
- [ ] Ruff, import-linter and Semgrep pass.

## Not in A1c

The setup steps (after A2 and A3); opening South Africa (a person's setting); Paystack (A1d);
changing the Just-me practitioner permission when the clinic grows (Later).
