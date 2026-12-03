# Plan: 028-private-file-case

1. Failing tests first (`tests/test_private_file_case.py`): the review's scenario with the
   two-clinic fixture, a request built as Frappe builds it (werkzeug environ, `form_dict`), run
   through the guard then upstream's `download_private_file`, acting on the clinic's own address.
2. `file_guard.check_private_file_request`: the rows upstream would consider, then an exact
   comparison in Python, then upstream's own read check; upstream's refusal otherwise.
3. Register it in `hooks_parts/file_guard.py` as an `auth_hooks` entry.
4. Full suite, ruff, import-linter, both Semgrep configs.
