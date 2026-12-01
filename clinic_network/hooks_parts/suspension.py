"""Enforce the Clinic Account capability matrix and show banners (spec 3.6;
specs/005-suspension/contracts/suspension.md). Adds refusals to Wave 1's; never loosens them."""

on_login = ["clinic_network.suspension.check_login"]
auth_hooks = ["clinic_network.suspension.check_request"]

permission_query_conditions = {"*": "clinic_network.suspension.query_conditions"}
has_permission = {"*": "clinic_network.suspension.has_permission"}

_S = "clinic_network.suspension."
# Every write path of a clinic record (suspension.DOC_EVENTS; test_hooks_are_registered checks both agree)
doc_events = {
	"*": {
		"before_insert": _S + "check_insert",
		"validate": _S + "check_save",
		"before_cancel": _S + "check_cancel",
		"before_update_after_submit": _S + "check_update_after_submit",
		"on_trash": _S + "check_delete",
		"before_rename": _S + "check_rename",
		"on_update": _S + "backstop",
		"on_cancel": _S + "backstop",
		"on_update_after_submit": _S + "backstop",
	}
}

app_include_js = ["/assets/clinic_network/js/clinic_banner.js"]
app_include_css = ["/assets/clinic_network/css/clinic_banner.css"]
web_include_js = ["/assets/clinic_network/js/clinic_notice.js"]
web_include_css = ["/assets/clinic_network/css/clinic_banner.css"]

# Recurring documents from the scheduler (access class `all`): none for a clinic that can't `write`
# (wave 2 isolation review M2; specs/030-suspension-recurring).
extend_doctype_class = {
	"Auto Repeat": "clinic_network.suspension.ClinicAutoRepeatMixin",
	"Subscription": "clinic_network.suspension.ClinicSubscriptionMixin",
}
