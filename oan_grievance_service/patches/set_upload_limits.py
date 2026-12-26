# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt
"""Set the attachment limits on a site installed before they were settings."""

import frappe

from oan_grievance_service.setup.upload_limits import set_file_size_limit


def execute():
	frappe.reload_doc("grievance_management", "doctype", "grievance_settings")
	set_file_size_limit()
	# A settings record saved before the fields existed has no value for them.
	if frappe.db.get_singles_dict("Grievance Settings"):
		frappe.db.set_single_value("Grievance Settings", "max_files_per_step", 5)
		frappe.db.set_single_value("Grievance Settings", "max_upload_mb_per_step", 25)
