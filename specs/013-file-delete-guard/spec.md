# Fix: a File row can't delete a file it doesn't own

Spec sections: 3.4 (every access path stays inside the clinic), 11 (isolation: one clinic never
touches another's data). Found while reviewing PR 15 (per-clinic export and purge); fixed on
`main` on its own so it doesn't wait for that PR.

## The bug

- `File.on_trash` queues `_delete_file_on_disk` for after the commit, and a rolled-back insert
  runs it as well. It calls `delete_file(thumbnail_url)` every time, and `delete_file(file_url)`
  unless another row has the same `content_hash` (`frappe/core/doctype/file/file.py`).
- `delete_file` ignores the URL's scheme and folders. For a URL starting `/files/` it removes
  `public/files/<last segment>`, and for any other URL it removes `private/files/<last segment>`
  (`frappe/core/doctype/file/utils.py`).
- `file_url` and `thumbnail_url` are read-only in the form only, so an API save can set them.
  Upstream normalises `file_url` on insert only, and never checks `thumbnail_url`.
- Scenario: a Clinic A member sets `thumbnail_url = "https://x.test/<B's file name>"` (or a
  `file_url` like it) on their own File, then deletes the File. Clinic B's stored file is gone.

## The fix (`clinic_network/file_guard.py`, hooks part `file_guard`)

1. **`before_validate`** runs for every save, ahead of upstream's own validate:
   - A `thumbnail_url` sent with a new row is dropped first, before any refusal: a refused
     insert's rollback deletes the thumbnail it names. Upstream makes thumbnails itself, with
     `db_set`; `create_attachment_copy` copies the source's thumbnail, which the copy doesn't
     need.
   - On an existing row, any change to `file_url` is refused, remote included: remote to remote
     too, so a link-only File's URL can't be edited (#15's hook allowed that one). So is a new or
     changed `thumbnail_url`; clearing it is fine.
   - On an existing row, a change to `content_hash` is refused unless the new value is the MD5
     of the bytes at the row's own canonical URL. Upstream decides whether the stored file is
     shared by `content_hash` alone: if a row with another clinic's content rewrote its hash and
     was deleted, upstream would delete that content. The exception is upstream's own rewrite in
     place (`optimize_file`, which recomputes the hash and saves). Optimizing an image another
     row shares writes a new file under a new name, so its `file_url` changes and it stays
     refused. A hash change in the same save as a private/public move is refused: the file is
     still in the old folder, so the new hash can't be checked. Clearing the hash with the move
     is refused too: with no hash, the toggle's shared-content check below finds no other row,
     and upstream would move another clinic's file.
   - The private/public toggle is refused when another clinic's row has the same content.
     Upstream's move (`update_existing_file_docs`) rewrites every row with that hash, so A's
     toggle would make B's file public. Only a move that will happen counts: a file on a clinic
     record stays private anyway (`scope.ClinicFileMixin`), so unticking Private there is still
     ignored, not refused.
   - Upstream's own changes still work: the private/public move rewrites `file_url` later, in
     validate, and thumbnails use `db_set`.
   - A local URL with a control character is refused, because a NUL makes `realpath` raise.
   - A refused value, and the thumbnail, are cleared before the error. Otherwise, on a refused
     insert, upstream's rollback would delete what they name.
2. **`on_trash`** runs after upstream's own `on_trash` and before its after-commit delete, which
   reads the same document. It clears any URL that isn't the row's own stored file, so upstream
   deletes nothing for it:
   - `file_url` is the row's own when it's the canonical URL of its folder (`/private/files/<name>`
     when private, `/files/<name>` when public) and names a file directly in that folder (a
     symlink out of it isn't the row's own, nor hashed). When the row has a `content_hash`, the
     stored content must also match it, because upstream deletes `file_url` only in that case.
   - `thumbnail_url` is the row's own only when it's exactly `<the file's name without its
     extension>_small.<its extension>` in a files folder, as `File.make_thumbnail` names it with
     its default suffix. A file name without an extension gets the extension upstream detects. Any
     other thumbnail is left on disk: at worst an orphan, never another file deleted. For a local
     file upstream keeps the extension as written (`photo.JPG` gets `photo_small.JPG`); one it
     takes from elsewhere (a web image's Content-Type) may not match, and that thumbnail stays on
     disk, the safe direction.
   - This also makes rows changed before the fix harmless, so no patch is needed.

## Tests (`tests/test_file_guard.py`, acting as a Clinic A staff member)

- A remote `thumbnail_url` naming B's file is refused. Deleting the File leaves B's file.
- A `file_url` change on an existing row is refused: remote, B's canonical URL, or `//`.
- A change to a local `thumbnail_url` is refused.
- A thumbnail sent with a new row is dropped.
- A control character is refused. An insert refused for one, with a remote thumbnail naming B's
  file, leaves B's file when upstream's rollback cleanup runs.
- A's upload of bytes identical to B's file shares B's stored file. Rewriting its
  `content_hash` is refused, and a planted hash followed by a delete leaves B's file.
- Unticking Private on that shared row stays a no-op on A's patient; on a file attached to nothing
  it's refused, and B's row stays private.
- Rows changed before the fix with `db_set` (remote or local, either field): deleting them
  leaves B's file. So does a planted thumbnail named `<the row's stem>_2024.txt` that is B's
  file.
- What upstream does on its own still works:
  - an upload's own file is deleted with its row;
  - Optimize on the clinic's own image (in place, new `content_hash`);
  - a thumbnail is made;
  - the private↔public move works;
  - deleting removes the file and its thumbnail.

## Not done

- A legacy public file on a clinic record (from before `ClinicFileMixin`) whose content another
  clinic's row shares can't be saved: the mixin makes it private, which is a shared move, and
  the guard refuses it with the shared-content error. A one-off patch that makes such rows
  private through upstream's own move, clinic by clinic, is a separate decision.
