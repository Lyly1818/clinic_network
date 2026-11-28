"""Backfill `company` on records that existed before clinic_network was installed (finding 11).

For each `direct` DocType that got the clinic_network `company` Custom Field, a record without a
company takes it from the clinic records it links to; failing that, on a site with exactly one
Company, that Company. Anything still unassigned is reported in the Error Log for a person to
decide; it stays invisible to clinic members until then (fail closed), and so do the carriers
(comments, communications, contacts, tags) that reference it.
"""

import frappe

from clinic_network import setup


def execute():
	setup.sync()  # custom fields are normally created after patches, in after_migrate
	setup.backfill_company()
