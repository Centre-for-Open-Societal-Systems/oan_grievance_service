# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt
"""Carry the guest access link's site-config keys over to Grievance Settings (STG-535).

Every `guest_access_*` key except `guest_access_pepper` now lives on Grievance Settings, under the
same field name, so a System Manager can change it in Desk. A site keeps the value it had in
force; a key it never set takes the field's default. The old keys are no longer read and can be
removed from `site_config.json`. The pepper stays in site_config.
"""

import frappe
from frappe.utils import cint, sbool

from oan_grievance_service.services import guest_access
from oan_grievance_service.setup.install import WORKFLOW_STATES


def execute():
	frappe.reload_doc("grievance_management", "doctype", "grievance_settings")
	conf = frappe.conf
	settings = frappe.get_single(guest_access.SETTINGS_DOCTYPE)

	base_url = (conf.get("guest_access_base_url") or "").strip()
	if base_url:
		settings.guest_access_base_url = base_url

	# A zero or missing key meant the default before, so only a positive number is carried over.
	# A field with nothing stored (the site saved its settings before the field existed) loads as
	# 0 and takes the default, as a new site would. An empty status list becomes Closed on save.
	for fieldname, default in guest_access.INT_SETTINGS.values():
		if cint(conf.get(fieldname)) > 0:
			settings.set(fieldname, cint(conf.get(fieldname)))
		elif cint(settings.get(fieldname)) < 1:
			settings.set(fieldname, default)

	if conf.get("guest_access_show_on_submit") is not None:
		settings.guest_access_show_on_submit = int(sbool(conf.get("guest_access_show_on_submit")))

	configured = conf.get("guest_access_ending_states")
	if configured:
		if isinstance(configured, str):
			configured = [configured]
		known = {state for state, _style, _sla in WORKFLOW_STATES}
		# A status the workflow does not have could never match a case, so dropping it changes
		# nothing, and keeps the migrate from failing on the settings' validation.
		states = [state for state in configured if state in known]
		if states:
			settings.guest_access_ending_states = "\n".join(states)

	settings.save(ignore_permissions=True)
