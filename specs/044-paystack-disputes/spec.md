# 044: Paystack disputes

- Wave / app: Later list (not blocking a gate) / `clinic_network`.
- From: A1d ([../034-solo-plans/a1d-paystack.md](../034-solo-plans/a1d-paystack.md), "For a
  person": "Disputes (`charge.dispute.*`) are recorded as ignored: nothing tells a person yet").
- Spec sections: 3.5 (platform billing), spec 8 "Platform billing" (webhooks verify signatures, are
  idempotent, resolve the clinic from the payload).
- Depends on: A1d (#71), 043 (#76; this branch starts from 043's branch, as both change the billing code).
- Paystack: the dispute webhooks `charge.dispute.create` (a customer disputed a charge),
  `charge.dispute.remind` (a dispute not yet answered) and `charge.dispute.resolve`; their `data` is
  the dispute object of the Dispute API (`id`, `refund_amount`, `currency`, `status`,
  `resolution`, `category`, `dueAt`, `resolvedAt`, `transaction` with its `reference` and
  `metadata`, `customer` with its `customer_code`). Shape read from Paystack's OpenAPI description
  (github.com/PaystackOSS/openapi); the docs site refused automated reading. HTTP is mocked in
  the tests.

## Decided by a person (2026-12-05)

- **Who is told:** every enabled **Platform Billing** and **Platform Admin** user acting as platform
  staff, on create, on each reminder and on resolve: an in-app alert (Notification Log) and an
  email. If no one holds those roles, an Error Log instead.
- **What a dispute does:** nothing automatic. It is recorded and a person is told. Answering it in
  the Paystack dashboard, a lost dispute's refund, the invoice's Payment Entry and the clinic's
  status stay a person's call.

## Builds

1. **Event mapping** (`paystack._event_from`): `charge.dispute.create` → `dispute.opened`,
   `charge.dispute.remind` → `dispute.reminder`, `charge.dispute.resolve` → `dispute.resolved`.
   - `customer` from `data.customer.customer_code`, `payment` from `data.transaction.reference`,
     `invoice` from the transaction's `metadata.invoice`, `amount` from `refund_amount` (shown to a
     person, never booked: one that isn't an integer is "not given", not a reason to refuse).
   - `GatewayEvent` gains `dispute` (the gateway's dispute id), `dispute_status`,
     `dispute_resolution`, `respond_by` (unix time) and `dispute_category`.
   - Event ids: `<event>:<dispute id>` for create and resolve; a reminder's adds the day of its
     signature timestamp (`charge.dispute.remind:<id>:<YYYY-MM-DD>`), so each day's reminder is
     told once while Paystack's retries of it stay duplicates. The day is the delivery's (UTC), not
     the reminder's own: a retry signed again after UTC midnight tells once more (accepted; review
     of 044, L2).
2. **Clinic Billing Dispute** (new DocType, `platform` scope; System Manager, Platform Admin and
   Platform Billing read; written only by billing): one row per gateway dispute, name
   `<gateway>:<dispute id>`, created by whichever of its events arrives first and updated by each:
   `company`, `invoice`, `payment`, `amount`, `currency`, `status` (Open / Resolved),
   `gateway_status`, `resolution`, `category`, `respond_by`, `opened_at`, `resolved_at`,
   `last_event`.
3. **`billing.apply_event`**: a dispute event is recorded and told **whatever the customer**: a
   dispute for a customer no clinic holds is still money at stake. The Clinic Billing Event's
   outcome is Applied ("Dispute recorded; platform billing told"). A duplicate delivery tells no one
   again (the event id).
   - **Clinic and invoice from this site's own record of the charge**, never from the payload
     alone: the platform's Payment Entry booked with the payment as its reference (its clinic's
     profile, its invoice), else the charge attempt (043) with that payment. One Paystack account
     (one webhook URL) may serve other sites, whose customers (one per email) and invoice names can
     match this site's. A charge this site has no record of is recorded and told with no clinic and
     no invoice, saying so ("not a charge this site made").
   - A late event (create or reminder) of a resolved dispute keeps it resolved and tells no one.
   - Two events of one dispute at once: the row is read with a lock; one that finds the row
     inserted meanwhile applies itself to it (never answered "Duplicate").
   - A dispute event without a dispute id (only the Test gateway could send one) is Ignored.
4. **The alert**: subject "Paystack dispute: <clinic>, respond by <date>" (reminder: "Reminder: ...",
   resolve: "Paystack dispute resolved: <clinic>, <resolution>"); body: clinic, invoice, gateway
   payment, amount, category, Paystack's status, respond-by, and what to do (answer in the Paystack
   dashboard; on a lost dispute, decide the Payment Entry and the clinic). Never the card or the
   card holder's details. Linked to the Clinic Billing Dispute.
   - Recipients are found before billing's `_system` block: inside `api.cross_clinic` every user
     reads as cross-clinic, so a clinic member holding a platform role couldn't be left out.

## Not changed

- No refund, no Payment Entry change, no lifecycle change (decided above).
- `clinic_network.api`, the webhook endpoint and its signature checks, the Test gateway.
- No Dispute API calls (accept, evidence): answering happens in the Paystack dashboard.

## Acceptance criteria

- [ ] A signed `charge.dispute.create` for a clinic's invoice records an Open dispute with its
      clinic, invoice, payment, amount and respond-by, and alerts and emails every Platform Billing
      and Platform Admin user; a clinic member holding neither role gets nothing.
- [ ] Its resend is a duplicate: no second alert.
- [ ] A reminder alerts again, once a day; a resolve marks the dispute Resolved with its resolution
      and alerts.
- [ ] A dispute whose resolve (or reminder) arrives first is still recorded.
- [ ] A dispute for an unknown customer is recorded and alerted; its clinic and invoice come from
      this site's record of the charge (Payment Entry or charge attempt), and a charge this site
      didn't make names no clinic and no invoice.
- [ ] A create or reminder after the resolve keeps the dispute resolved and tells no one; two events
      of one dispute at once are both applied.
- [ ] With no Platform Billing or Platform Admin user, an Error Log is written. A clinic member
      holding one of those roles anyway, and a disabled user, are not told.
- [ ] Nothing else changes: the invoice's Payment Entry, its outstanding amount and the clinic's
      status are as before.
- [ ] A forged or stale dispute webhook is rejected (401), as every webhook is.
- [ ] No clinic member reaches a Clinic Billing Dispute.
- [ ] Ruff, import-linter, Semgrep (the app's rules and Frappe's) pass.

## For a person

- Billing change: a person reviews before merge.
- In the Paystack dashboard, the webhook already receives all events (A1d); nothing to add.
- Give at least one person Platform Billing or Platform Admin with a working email, and an outgoing
  email account on the site, or alerts stay in the desk.
- Review: `reviews/cn-044-paystack-disputes-review-d143d3b.md` (M1, M2, L1, L3, I1, nits and test
  gaps fixed; L2 accepted above; I3 is older, from A1d).
