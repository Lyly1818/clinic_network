"""Hide reports that can't be restricted to one clinic (research R5)."""

extend_doctype_class = {"Report": "clinic_network.reports.ClinicReportMixin"}
