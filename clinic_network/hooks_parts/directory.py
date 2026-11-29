"""The optional public directory (spec 3.5; specs/007-directory/contracts/directory.md)."""

clinic_scope = {"direct": ["Clinic Directory Listing"], "via_parent": ["Clinic Directory Provider"]}

_DROP = "clinic_network.directory.clear_cache"
_CHANGED = {"on_update": _DROP, "on_trash": _DROP, "after_rename": _DROP}

# What the cached public view is built from; Clinic Account status is read live, not cached.
doc_events = {
	"Clinic Directory Listing": dict(_CHANGED),
	"Healthcare Practitioner": dict(_CHANGED),
	"Medical Department": dict(_CHANGED),
}
