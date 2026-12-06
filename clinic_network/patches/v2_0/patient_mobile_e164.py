"""Patient.mobile_e164 on sites from before it (spec 048): the field, then every patient's value.
Running it again changes nothing."""

from clinic_network import messaging


def execute():
	messaging.ensure_setup()
	messaging.resync_mobile_numbers()
