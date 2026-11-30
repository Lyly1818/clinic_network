"""A File row can't be used to delete a file it doesn't own (spec 3.4, 11; specs/013-file-delete-guard)."""

doc_events = {
	"File": {
		# ahead of upstream's validate: no client change to file_url or thumbnail_url
		"before_validate": "clinic_network.file_guard.before_validate",
		# after upstream's on_trash, before its after-commit delete reads this same document
		"on_trash": "clinic_network.file_guard.on_trash",
	}
}
