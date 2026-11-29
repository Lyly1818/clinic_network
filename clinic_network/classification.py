"""Explicit DocType classification (spec 3.3; research R6).

Rules cover the unambiguous cases (child tables, singles, standard `company` field, Frappe's own
DocTypes; see scope.scope_of). Everything here is a reviewed decision for an upstream DocType that
the rules can't decide. Checked against ERPNext v16.61.0 and Marley v16.9.0.

`direct` DocTypes without a standard `company` field get the clinic_network `company` Custom Field
(setup.py). REFERENCE_FIELDS / CHILD_REFERENCES say where a record's clinic can be read from when
it isn't a plain Link (scope.infer_company).
"""

# --- Marley (healthcare) -------------------------------------------------------------------------

HEALTHCARE_DIRECT = [
	"Patient",
	"Healthcare Practitioner",
	"ABDM Request",
	"Clinical Note",
	"Fee Validity",
	"Healthcare Payment Record",
	"Medication Alert Log",
	"Patient Allergy",
	"Patient Insurance Policy",
	"Patient Medical Record",
	"Practitioner Availability",
	"Practitioner Schedule",
	"Specimen",
]

HEALTHCARE_GLOBAL = [
	"Allergy",
	"Antibiotic",
	"Appointment Type",
	"Body Part",
	"Clinical Note Type",
	"Clinical Procedure Template",
	"Code System",
	"Code Value",
	"Code Value Set",
	"Complaint",
	"Diagnosis",
	"Dosage Form",
	"Exercise Difficulty Level",
	"Exercise Type",
	"Healthcare Activity",
	"Healthcare Service Unit Type",
	"Insurance Payor",
	"Insurance Payor Eligibility Plan",
	"Intake Output Type",
	"Item Insurance Eligibility",
	"Lab Test Sample",
	"Lab Test Template",
	"Lab Test UOM",
	"Medical Department",
	"Medication",
	"Medication Class",
	"Medication Interaction",
	"Nursing Checklist Template",
	"Observation Template",
	"Organism",
	"Patient Assessment Parameter",
	"Patient Assessment Template",
	"Patient Care Type",
	"Prescription Dosage",
	"Prescription Duration",
	"Sample Type",
	"Sensitivity",
	"Service Request Category",
	"Service Request Reason",
	"Therapy Plan Template",
	"Therapy Type",
	"Treatment Plan Template",
	"Triage Level",
]

# --- ERPNext ---------------------------------------------------------------------------------------

ERPNEXT_DIRECT = [
	# parties and their documents: a clinic's customers are its patients
	"Customer",
	"Appointment",
	"Bank Guarantee",
	"Call Log",
	"Contract",
	"Coupon Code",
	"Email Campaign",
	"Party Link",
	"Party Specific Item",
	"Shipment",
	# records of company-owned documents (Asset, Employee, Project, Sales Order, ...)
	"Activity Cost",
	"Asset Activity",
	"Asset Maintenance Log",
	"Asset Shift Allocation",
	"Bank Statement Import Log",
	"BOM Update Log",
	"Bulk Transaction Log Detail",
	"Cashier Closing",
	"Delivery Schedule Item",
	"Downtime Entry",
	"Driver",
	"Ledger Health",
	"Packing Slip",
	"Process Payment Reconciliation Log",
	"Process Period Closing Voucher",
	"Process Subscription",
	"Project Update",
	# quality records of a clinic (templates and procedures stay global)
	"Non Conformance",
	"Quality Action",
	"Quality Feedback",
	"Quality Meeting",
	"Quality Review",
]

ERPNEXT_PLATFORM = [
	"Bisect Nodes",  # accounting debug tool across the whole ledger
	# Point of sale, closed to clinics: POS Opening Entry.on_cancel and POS Closing Entry.on_submit
	# publish realtime with a docname but no doctype, which lands in the site-wide "all" room every
	# desk user joins; closing sends the whole entry (customers, totals). Reopen once upstream sends
	# them to the record's room. Clinics bill through Sales Invoice.
	"POS Profile",
	"POS Opening Entry",
	"POS Invoice",
	"POS Closing Entry",
	"POS Invoice Merge Log",
]

ERPNEXT_GLOBAL = [
	"Account Category",
	"Accounting Dimension",
	"Bank",
	"Bank Account Subtype",
	"Bank Account Type",
	"Batch",
	"Branch",
	"Brand",
	"Campaign",
	"Cheque Print Template",
	"Code List",
	"Common Code",
	"Communication Medium",
	"Company",  # members see their own Company through their Company User Permission
	"Competitor",
	"Contract Template",
	"Currency Exchange",
	"Customer Group",
	"Customs Tariff Number",
	"Designation",
	"Employee Group",
	"Finance Book",
	"Financial Report Template",
	"Fiscal Year",
	"Holiday List",
	"Incoming Call Settings",
	"Incoterm",
	"Industry Type",
	"Inventory Dimension",
	"Issue Priority",
	"Issue Type",
	"Item",
	"Item Alternative",
	"Item Attribute",
	"Item Group",
	"Item Lead Time",
	"Item Manufacturer",
	"Item Price",
	"Location",
	"Manufacturer",
	"Market Segment",
	"Mode of Payment",
	"Monthly Distribution",
	"Operation",
	"Opportunity Lost Reason",
	"Opportunity Type",
	"Party Type",
	"Payment Term",
	"Payment Terms Template",
	"Price List",
	"Product Bundle",
	"Project Template",
	"Project Type",
	"Quality Feedback Template",
	"Quality Goal",
	"Quality Inspection Parameter",
	"Quality Inspection Parameter Group",
	"Quality Inspection Template",
	"Quality Procedure",
	"Quotation Lost Reason",
	"Routing",
	"Sales Partner",
	"Sales Partner Type",
	"Sales Person",
	"Sales Stage",
	"Service Level Agreement",
	"Share Type",
	"Shipment Parcel Template",
	"Stock Entry Type",
	"Subcontracting BOM",
	"Subscription Plan",
	"Supplier",
	"Supplier Group",
	"Supplier Scorecard",
	"Supplier Scorecard Criteria",
	"Supplier Scorecard Period",
	"Supplier Scorecard Standing",
	"Supplier Scorecard Variable",
	"Task Type",
	"Tax Category",
	"Tax Withholding Category",
	"Tax Withholding Group",
	"Telephony Call Type",
	"Terms and Conditions",
	"Territory",
	"UOM",
	"UOM Category",
	"UOM Conversion Factor",
	"Video",
	"Voice Call Settings",
	"Warehouse Type",
	"Workstation",
	"Workstation Operating Component",
	"Workstation Type",
	"Activity Type",
	"Asset Category",
	"Asset Shift Factor",
]

# --- Frappe: records that carry another record's data (research R5) --------------------------------

# A carrier with no company is hidden from clinic members (fail closed): it may reference a record
# whose clinic isn't known yet. Only SHARED_WHEN_UNSTAMPED below are shared, read-only.
FRAPPE_CARRIERS = [
	"File",
	"Comment",
	"Communication",
	"ToDo",
	"Contact",
	"Address",
	"Event",
	"Prepared Report",
	# found by the Wave 1 review: readable by All / Desk User and holding clinic data
	"Tag Link",  # title = the tagged record's title (patient names)
	"Note",
	"Document Follow",
	"Auto Repeat",
	"Email Account",
	"Letter Head",
	"Print Format",
]

# --- clinic_network's own DocTypes -------------------------------------------------------------------

CLINIC_NETWORK_DIRECT = ["Clinic Audit Log"]
CLINIC_NETWORK_PLATFORM = ["Clinic Account", "Clinic Domain", "Clinic Audit Seal", "Cross Clinic Access Log"]

# Carriers whose unstamped rows are platform-owned (standard print formats and letter heads,
# system files attached to nothing): shared and read-only for clinic members.
SHARED_WHEN_UNSTAMPED = {
	"Print Format": "",
	"Letter Head": "",
	"File": "ifnull(`tabFile`.`attached_to_doctype`, '') = ''",
}

# Where a carrier's clinic is read from when the reference name isn't a Dynamic Link field.
REFERENCE_FIELDS = {
	"File": ("attached_to_doctype", "attached_to_name"),
}

# Child tables whose rows reference other records: (table fieldname, doctype field, name field).
CHILD_REFERENCES = {
	"Contact": ("links", "link_doctype", "link_name"),
	"Address": ("links", "link_doctype", "link_name"),
	"Event": ("event_participants", "reference_doctype", "reference_docname"),
	"Communication": ("timeline_links", "link_doctype", "link_name"),
}

# DocTypes whose `company` Custom Field is mandatory (source spec 5.1).
MANDATORY_COMPANY = ["Patient", "Healthcare Practitioner"]

clinic_scope = {
	"direct": HEALTHCARE_DIRECT + ERPNEXT_DIRECT + FRAPPE_CARRIERS + CLINIC_NETWORK_DIRECT,
	"global": HEALTHCARE_GLOBAL + ERPNEXT_GLOBAL,
	"platform": ERPNEXT_PLATFORM + CLINIC_NETWORK_PLATFORM,
}
