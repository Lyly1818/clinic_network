"""The optional public directory (spec 3.5; specs/007-directory/contracts/directory.md)."""

clinic_scope = {
	"direct": ["Clinic Directory Listing", "Clinic Directory Consent"],
	"via_parent": ["Clinic Directory Provider", "Clinic Directory Session Type", "Clinic Directory Licence"],
}

_DROP = "clinic_network.directory.clear_cache"
_CHANGED = {"on_update": _DROP, "on_trash": _DROP, "after_rename": _DROP}

# What the cached public view is built from; Clinic Account status is read live, not cached.
# User and User Permission: a consenting user who is disabled or stops being the clinic's staff.
doc_events = {
	"Clinic Directory Listing": dict(_CHANGED),
	"Clinic Directory Consent": dict(_CHANGED),
	"Healthcare Practitioner": dict(_CHANGED),
	"User": dict(_CHANGED),
	"User Permission": dict(_CHANGED),
}

# Kept by frappe.clear_cache() (which runs at the end of every rename, on DocType changes and on
# deploys): a counter reset to 0 would reuse generations, so a rebuild that read the data before a
# change and stored it after a clear could be served again (specs/045, review M1). Same string as
# directory.GENERATION_KEY (this module can't import it: hooks load without a site). The Guest
# rate limiter (`rl:clinic_network.directory.reads:*`) is kept by Frappe's own "rl:*" entry.
persistent_cache_keys = ["clinic_network:directory:generation"]
