"""A File row can't be used to delete a file it doesn't own, nor to download one it doesn't name exactly
(spec 3.4, 11; specs/013-file-delete-guard, specs/028-private-file-case)."""

# a /private/files/ download needs a readable row with exactly the requested file_url (review H3)
auth_hooks = ["clinic_network.file_guard.check_private_file_request"]

doc_events = {
	"File": {
		# ahead of upstream's validate: no client change to file_url or thumbnail_url
		"before_validate": "clinic_network.file_guard.before_validate",
		# after upstream's on_trash, before its after-commit delete reads this same document
		"on_trash": "clinic_network.file_guard.on_trash",
	}
}
