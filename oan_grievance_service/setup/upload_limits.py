# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt
"""Site configuration the attachment limits need."""

import frappe
from frappe.installer import update_site_config
from frappe.utils import cint

# 5 files of 5 MB plus multipart overhead, the same as the gateway's upload routes.
MAX_REQUEST_BYTES = 27 * 1024 * 1024
MAX_FILE_MB = 5


def ensure_request_limit():
	"""Let Frappe accept a whole response. Its own default, 25 MB, leaves no room for the form.

	`max_file_size` in the site config caps the request body; System Settings caps one file.
	"""
	if cint(frappe.conf.get("max_file_size")) < MAX_REQUEST_BYTES:
		update_site_config("max_file_size", MAX_REQUEST_BYTES)


def set_file_size_limit():
	"""Set System Settings' Max File Size to the evidence limit. Run once: a site may change it."""
	frappe.db.set_single_value("System Settings", "max_file_size", MAX_FILE_MB)
