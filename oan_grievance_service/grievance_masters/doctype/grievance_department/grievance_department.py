# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

# import frappe
from frappe.model.document import Document


class GrievanceDepartment(Document):
	def on_update(self):
		if self.has_value_changed("registry_codes"):
			from oan_grievance_service.services.registry_onboarding import recheck_everyone

			recheck_everyone()
