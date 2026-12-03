# Fix: a private file is served only for an exact `file_url` match

Spec sections: 3.4 (every access path stays inside the clinic), 11 (isolation checks). Finding H3
of the wave 2 automated isolation review (2026-12-01, `reviews/wave2-isolation-review.md`), the
`main` half. The restore half (`restore._files` treating a case-insensitive collision with another
clinic's stored name as a `FileCollision`) belongs to the restore PR (#45, `010-restore`).

## The bug

- Frappe serves `/private/files/<path>` in `frappe.app.application` →
  `frappe.utils.response.download_private_file(request.path)`. It looks the row up with
  `find_file_by_url`: `frappe.get_all("File", filters={"file_url": path})` without permissions,
  then returns the first row whose `is_downloadable()` (read permission) holds, and sends the
  *requested* path from disk.
- The database compares `file_url` with the column's collation (`utf8mb4_unicode_ci`): without
  case, accents or trailing spaces. The disk is case-sensitive, so `Scan.pdf` and `scan.pdf` are
  two files; upstream keeps a new upload's name when no file of exactly that name exists.
- Scenario: Clinic B stores `/private/files/scan.pdf`. A Clinic A member uploads `Scan.pdf` (their
  own row, `/private/files/Scan.pdf`) and requests `/private/files/scan.pdf`. The lookup returns
  both rows; A's own row is downloadable; Frappe sends `private/files/scan.pdf`: B's file.

## The fix (`clinic_network/file_guard.py`, hooks part `file_guard`)

`check_private_file_request`, an `auth_hooks` entry (runs in `validate_auth` on every request,
after cookie, API key or OAuth authentication; the download runs after it):

1. Applies only where upstream would serve a file: not `OPTIONS`, no `cmd`, a path starting
   `/private/files/`, a signed-in user (upstream refuses Guest itself).
2. Looks up the rows upstream would consider (same filter, `fid` included), then keeps only those
   whose `file_url` equals the requested path character for character, and lets the request
   through if one of those is downloadable by the caller (`File.is_downloadable`, the same check
   upstream uses).
3. Otherwise raises upstream's answer for a file it doesn't find: `Forbidden("You don't have
   permission to access this file")`, so the refusal says nothing more.

Why `auth_hooks` and not `before_request` (the review's suggestion): `before_request` runs before
API key and OAuth authentication, when such a request is still Guest; the download itself runs
after `validate_auth`.

## Review fixes (PR #48 review, `reviews/pr48-private-file-case-review-2e7f527.md`)

- **H1. Attach by URL** (`scope.ClinicFileMixin.validate_private_file_access`): upstream lets a new
  row name an existing private `file_url` when the caller owns or may read *any* row the database
  finds for it, so A's own `Scan.pdf` let A attach B's `scan.pdf` and then download it through the
  guard. On a site with clinics, only rows whose `file_url` is identical count.
- **M1 and H2 for new files** (`ClinicFileMixin.save_file_on_filesystem` → `_avoid_url_twins`):
  a new upload never gets a `file_url` the database finds equal to another row's without being
  identical; its name gets a random 6-character suffix, as upstream does for a name already on
  disk. This also closes the Chrome and PlutoPrint PDF engines' lookup (review H2) for new files.
  The section above ("Not done here") was wrong: `save_file_on_filesystem` is the hook point.
- **Pairs stored before this change** (H2): patch `v2_0.report_file_url_twins` lists them in the
  Error Log for a person to rename; it changes nothing. The download guard covers them meanwhile;
  the PDF engines don't (follow-up in the task queue).
- **L2**: when the guard passes without `fid`, it sets `fid` to the row it checked, so the download
  is logged against that row.
- **L1** (the guard runs before `tenancy.check_request`, so a support user's refused file request
  isn't logged there): follow-up in the task queue; hook order across features.
- The restore half of H3: PR #51 (`031-restore-file-case`).

## Acceptance (tests: `tests/test_private_file_case.py`)

- The setup reproduces the review: A's and B's URLs differ only in case; upstream alone sends A
  B's bytes (kept as a test, so a Frappe change that closes it is noticed).
- Through the guard, A's request for B's exact path is refused with the same answer as a missing
  file, with or without `fid` naming A's row.
- Each clinic still downloads its own file (with and without `fid`).
- Paths that match a row only in the database (trailing space, other case) are refused.
- The guard is registered in `auth_hooks`; other paths and Guest are left to upstream.
- H1: A can't attach B's exact URL or its upper-case spelling; A still attaches their own file by URL.
- M1: an upload named as B's file in another case gets another URL (no twin left).
- L2: the guard pins `fid` to the row it checked.
- Each of these fails with its fix taken out.
