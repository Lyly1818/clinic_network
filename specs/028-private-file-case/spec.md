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
  `save_file_on_filesystem` is the hook point (an earlier version of this spec said there was none).
- **L2**: when the guard passes without `fid`, it sets `fid` to the row it checked, so the download
  is logged against that row.
- **L1**: see the post-merge review fixes below.

## Post-merge review fixes (`reviews/pr48-private-file-case-post-merge-review-a766251.md`)

PR #48 merged before the fixes above (commit `ee6d3b9`); they land with these, in one PR.

- **H1, with upstream's check kept (L2)**: the override refuses a URL the database confuses with
  another row's (`url_twins`, the same answer as for another clinic's file), then counts only
  rows with the identical URL, then calls `super()` (CLAUDE.md rule 6). Upstream's check can only
  refuse more.
- **H2, PDF engines, for every pair**: Chrome and PlutoPrint (`read_local_resource`) and Typst
  (`_read_site_file`) find a readable row by the database's comparison and read the requested
  path from disk, inside the render, where no auth hook runs. The fix is the invariant: no two
  File rows hold `file_url`s the database confuses. Then every lookup by URL finds only the exact
  file, whatever reads it. The invariant is kept at every point a `file_url` is set:
  - a new upload is renamed (`_avoid_url_twins`, above);
  - attach by URL (and `create_attachment_copy`) to a confusable URL is refused (H1);
  - the private/public move to a confusable URL is refused before the file moves
    (`ClinicFileMixin._refuse_a_move_to_a_twin`; upstream checks only the case-sensitive disk);
  - any other writer (a site's `write_file` hook never calls `save_file_on_filesystem`) is refused
    in `validate`, after upstream's (`_refuse_url_twin`); upstream's rollback removes the file;
  - pairs stored before: patch `v2_0.rename_file_url_twins` renames, in each group the database
    confuses, every spelling but the one stored first (so the earlier clinic keeps its URL). The
    file moves on disk, every row with exactly that URL gets the new one, and so does the
    attached document's field (`attached_to_field`) when it held the old URL. Each rename is
    committed with its move. The groups come from one grouped query (`COUNT(DISTINCT MD5(file_url))
    > 1` per `file_url` group: the database's own grouping, not an approximation; review L4).
    The renames are listed in the Error Log: a link to the old URL inside HTML needs a person.
  Private files only: a public file is served by the web server from the disk, not looked up.
- **L1**: a support user's refused file request is logged. The guard's hook runs before
  `support_access.log_request` (hook parts merge alphabetically), so the guard calls it before
  refusing. The row is queued at once, so a refused request keeps it.
- **L5 (part)**: accent variants (`á` for `a`) in the download, attach and upload tests.

### Review of PR #60

- **Finding 1**: the rename patch reads the attached document's field with `ignore=True`, so a
  DocType or field removed since (an uninstalled app) no longer stops the migration.
- **Finding 2**: every twin check (`private_twins`) applies to `/private/files/` URLs only. An
  external link or a public file named like another is stored as given; refusing it said that a
  similar link was stored. (A link attached to a clinic record is kept private by `_keep_private`,
  and upstream's own check then compares it as a private URL: unchanged, listed below.)
- **Finding 3**: a file on disk that no row names exactly is read through any row whose URL the
  database confuses with it. Upstream leaves one when it deletes a row whose content another row
  shares under another URL. `ClinicFileMixin.on_trash` deletes the private file after the commit
  unless a row still names it exactly; the patch moves such files already left to a free name.
- **Finding 4**: each upload variant in the M1 test has its own content (upstream reuses a stored
  row's URL for the same content).
- **Finding 5**: the tests run the patch on their own files only and undo its moves on disk.
- **Finding 6**: the guard's call to the support-access log can't change its answer: any error
  is logged and the request still ends in the guard's 403.

Not done here (listed in the PR):

- L3 (upload names as a cross-clinic oracle; content-hash reuse across clinics): outside H3.
- L5 (rest): a test through `frappe.app.application` with a werkzeug client for the file guard
  (the L1 test goes through it; the H3 tests call the guard and the download directly).
- Restore (`restore._place_unique`, `_insert`) writes File rows without `validate`; #51 refuses a
  collision with another clinic's row, so a pair it could leave is within one clinic.
- The review's leads outside H3: `pdf_to_base64` in the safe globals, `email_body` embeds.
- The restore half of H3: PR #51 (`031-restore-file-case`).
- An external link attached to a clinic record is kept private, so upstream's own access check
  compares it with other private links by the database's comparison: one in another case that
  another clinic attached is refused (upstream's check, unchanged here).
- A file another app removes from the File table directly (no `on_trash`) is left on disk until
  the next run of a patch like this one.

## Acceptance (tests: `tests/test_private_file_case.py`)

- The setup reproduces the review: A's and B's URLs differ only in case; upstream alone sends A
  B's bytes (kept as a test, so a Frappe change that closes it is noticed).
- Through the guard, A's request for B's exact path is refused with the same answer as a missing
  file, with or without `fid` naming A's row.
- Each clinic still downloads its own file (with and without `fid`).
- Paths that match a row only in the database (trailing space, other case, an accent) are refused.
- The guard is registered in `auth_hooks`; other paths and Guest are left to upstream.
- H1: A can't attach B's exact URL, its upper-case or accented spelling; A still attaches their
  own file by URL; upstream's own check still runs (L2 of the post-merge review).
- M1: an upload named as B's file in another case gets another URL (no twin left).
- L2: the guard pins `fid` to the row it checked.
- H2: for a pair stored before, the Chrome/PlutoPrint and Typst readers give A B's file without
  the rename (kept as a test); after the patch, they give A nothing for B's URL and A's own file at
  its new URL, B still gets B's file, the attached field follows, and a second run changes nothing.
- M1: a public file can't be made private onto a confusable URL (the file stays where it was); an
  upload that skips the rename (a `write_file` hook) is refused.
- L1 (`tests/test_support_access.py`): a refused `/private/files/` request under a grant is logged;
  an error in that log still ends in the guard's refusal.
- Review of PR #60: the patch survives an attachment to a removed DocType or field; external links
  and public files named like another are stored as given; a deleted private file no row names is
  removed from disk, and the patch moves one already left, so the PDF engines read neither.
- Each of these fails with its fix taken out.
