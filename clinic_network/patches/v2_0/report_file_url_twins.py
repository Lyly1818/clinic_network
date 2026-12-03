"""Report File URLs stored before uploads were renamed away from each other (specs/028, PR #48
review M1). Two rows whose `file_url`s the database finds equal but that differ (`Scan.pdf`,
`scan.pdf`) can still be confused by upstream's lookups that don't pass through clinic_network's
guards (the Chrome and PlutoPrint PDF engines, review H2). The patch changes nothing: it lists
the pairs in the Error Log for a person to rename. On a site without clinics it does nothing.
"""

import frappe

from clinic_network import scope, tenancy


def execute():
	if not tenancy.clinic_companies():
		return
	urls = frappe.get_all("File", filters={"is_folder": 0, "file_url": ["is", "set"]}, pluck="file_url")
	twins = sorted({u for u in urls if scope.url_twins(u)})
	if twins:
		frappe.log_error(
			title="clinic_network: File URLs that differ only in case, accents or trailing spaces",
			message="\n".join(twins),
		)
