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

## Not done here

- Renaming uploads whose name collides ignoring case with an existing row (the review's optional
  write hook). With the guard, a case variant is harmless to download; renaming would change
  upstream's file naming and needs a hook point inside `File.save_file`, which upstream lacks.
  Listed for a person in the PR.
- The restore half of H3 (#45).

## Acceptance (tests: `tests/test_private_file_case.py`)

- The setup reproduces the review: A's and B's URLs differ only in case; upstream alone sends A
  B's bytes (kept as a test, so a Frappe change that closes it is noticed).
- Through the guard, A's request for B's exact path is refused with the same answer as a missing
  file, with or without `fid` naming A's row.
- Each clinic still downloads its own file (with and without `fid`).
- Paths that match a row only in the database (trailing space, other case) are refused.
- The guard is registered in `auth_hooks`; other paths and Guest are left to upstream.
