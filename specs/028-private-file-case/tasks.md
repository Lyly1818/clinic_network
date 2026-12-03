# Tasks: 028-private-file-case

- [x] T1 Tests reproducing H3 (fail before the guard)
- [x] T2 `check_private_file_request` in `file_guard.py`
- [x] T3 `auth_hooks` entry in `hooks_parts/file_guard.py`
- [ ] T4 Full suite (CI on the PR; the local run did not finish). Ruff passes on the changed files
- [ ] T5 (person) Decide on renaming case-colliding uploads
- [ ] T6 (#45) Restore half of H3: case-insensitive `FileCollision` in `restore._files`
