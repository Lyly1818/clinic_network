# Implementation Plan: Desk form load and sign-out on a clinic's address

**Spec**: [spec.md](spec.md)

## Changes (both need a person's security review: permissions and tenancy)

1. `scope.has_permission`: a doc that isn't a `Document` goes to `_probe_allowed(probe, ptype,
   clinic)` before the company check. Only a Comment probe, for read, select or report, naming no
   other clinic, on a `direct` record of the clinic (`company_of`) is allowed. The comment rows are
   read with `frappe.get_all` and nothing filters them by company, so the probe fails closed for
   anything else (review of #21, R1).
3. `desk_load` (new, `override_whitelisted_methods`): wraps `getdoc`, `get_docinfo`,
   `get_communications` and `get_filtered_attachments`. For a clinic user on a record that isn't
   `direct`, each carrier list (Comment, File, Communication, ToDo) keeps the rows whose stored
   `company` is the user's clinic, the clinic's own comments are read and sorted as `add_comments`
   does, shares, view logs and additional timeline content are left out, and `user_info` is rebuilt
   (review of #21, R2). On main the 500 hid these lists; communications on shared records were
   already exposed.
2. `tenancy.check_login`: returns early for Guest. Signing in as Guest gives nothing (Guest is
   refused everywhere a clinic or platform check applies), and `LoginManager.logout` always does it.

## Not changed

Other `has_permission["*"]` hooks (suspension, user links, support access) already handle the probe
(the end-to-end test runs all of them).
