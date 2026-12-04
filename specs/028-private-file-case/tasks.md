# Tasks: 028-private-file-case

- [x] T1 Tests reproducing H3 (fail before the guard)
- [x] T2 `check_private_file_request` in `file_guard.py`
- [x] T3 `auth_hooks` entry in `hooks_parts/file_guard.py`
- [ ] T4 Full suite (CI on the PR; the local run did not finish). Ruff passes on the changed files
- [x] T5 Rename case-colliding uploads (PR #48 review M1; `_avoid_url_twins`)
- [x] T6 Restore half of H3: done in #51 (`files.usage_alike`)
- [x] T7 Post-merge review H1: `ee6d3b9` brought onto main; the override calls `super()` (L2)
- [x] T8 Post-merge review H2: no confusable pair at any write point, rename patch for stored pairs
- [x] T9 Post-merge review L1: refused file requests under a support grant are logged
- [x] T10 Full suite on CI for this PR
- [x] T11 Review of PR #60: findings 1-6 (patch, private-only checks, unnamed files, tests, guard)
