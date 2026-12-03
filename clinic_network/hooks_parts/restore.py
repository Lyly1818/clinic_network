"""Restore of one clinic from a backup copy (spec 3.5, 7, 11; specs/010-restore/contracts/restore.md)."""

clinic_scope = {"platform": ["Clinic Restore Log"]}

doc_events = {"Clinic Restore Log": {"on_trash": "clinic_network.audit.refuse_delete"}}

# Lost restore jobs, and files a restore staged but didn't put in place
scheduler_events = {"daily": ["clinic_network.data.restore.daily"]}
