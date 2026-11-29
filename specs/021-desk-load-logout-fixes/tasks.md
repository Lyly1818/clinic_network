# Tasks: Desk form load and sign-out on a clinic's address

- [X] T001 Tests first (`tests/test_tenancy.py`, `TestDeskAndSignOutEndToEnd`): form load with
  comments on own and another clinic's record; the comment probe; sign-out by v1 and v2. Run
  failing on main (500 and 401).
- [X] T002 `scope.has_permission`: plain-dict probes answered for the record they refer to
- [X] T003 `tenancy.check_login`: Guest isn't refused
- [X] T004 Ruff, import-linter, Semgrep; full suite on the dev bench; PR flagged for a person's
  security review

## Review of #21 (head 513721b)

- [X] T005 Tests first: a shared record with comments, a file and an assignment from both clinics
  (fails without the desk overrides); probe cases (another clinic's company, not a Comment probe, no
  reference, no reference name, shared and unclassified records, select and report); sign-out ends
  in 401 for the cookie, and another clinic's session is still refused at sign-out
- [X] T006 R1: the probe fails closed (only a Comment probe on this clinic's `direct` record)
- [X] T007 R2: `desk_load` overrides for the form load on shared records
- [X] T008 S1: `Document` from `frappe.model.document`

## Second review of #21 (head 68513d7)

- [X] T009 Tests: the shared record also carries an email and rows with no company, a tag from
  another clinic, through every overridden route (getdoc, get_docinfo, get_communications,
  get_filtered_attachments, the activity timeline and more emails, v2); the save wrappers filter
  what `send_updated_docs` leaves; a clinic record keeps its rows; no shared record's room
- [X] T010 R3: save and activity overrides; R4: versions, milestones, tags left out; F1: shared
  records' realtime rooms refused to clinic users; S7: `_add_own_comments` notes it skips per-type
  Comment hooks
