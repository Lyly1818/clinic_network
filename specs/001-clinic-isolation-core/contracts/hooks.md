# Contract: hooks other apps declare

Declared in an app's `hooks.py` (or a `hooks_parts/` module); merged across installed apps by
Frappe.

## `clinic_scope`

```python
clinic_scope = {
	"direct": ["MH Progress Note", ...],  # has (or gets) a company field
	"via_parent": ["MH Care Team Member", ...],  # child tables (automatic; listing is optional)
	"global": ["MH Scale", ...],  # shared reference data
	"platform": [...],  # platform roles only
	"framework": [...],  # Frappe internals
}
```

- A DocType listed under two different scopes (by one or several apps) fails the classification
  test.
- A `direct` DocType without a standard `company` field gets the clinic_network `company` Custom
  Field on the next migrate.

## `clinic_modules`

```python
clinic_modules = [
	{
		"name": "mental_health",
		"label": "Mental Health",
		"is_active": "mental_health.routing.clinic_uses_mh",  # (company: str) -> bool
	}
]
```

## `clinic_safe_reports`

```python
clinic_safe_reports = ["Report Name", ...]
```

Query and Script reports that have been verified to return only the user's clinic (for example,
they filter by `company` from a user-permission-restricted filter, or use `frappe.get_list`).
Clinic members can run only these and Report Builder reports. Adding a report here needs an
isolation test for it.
