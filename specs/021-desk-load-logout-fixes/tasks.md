# Tasks: Desk form load and sign-out on a clinic's address

- [X] T001 Tests first (`tests/test_tenancy.py`, `TestDeskAndSignOutEndToEnd`): form load with
  comments on own and another clinic's record; the comment probe; sign-out by v1 and v2. Run
  failing on main (500 and 401).
- [X] T002 `scope.has_permission`: plain-dict probes answered for the record they refer to
- [X] T003 `tenancy.check_login`: Guest isn't refused
- [X] T004 Ruff, import-linter, Semgrep; full suite on the dev bench; PR flagged for a person's
  security review
