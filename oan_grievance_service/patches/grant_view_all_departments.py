import frappe
from frappe.permissions import update_permission_property

from oan_grievance_service.services import constants as C


def execute():
	"""Give the admin roles `view_all_departments` on a site with its own Grievance permission rows.

	The DocType's rows grant it, but Frappe ignores them once Custom DocPerm rows exist.
	"""
	rows = frappe.get_all(
		"Custom DocPerm",
		filters={
			"parent": "Grievance",
			"permlevel": 0,
			"if_owner": 0,
			"role": ("in", (C.ROLE_ADMIN, "System Manager")),
		},
		pluck="role",
	)
	for role in rows:
		update_permission_property("Grievance", role, 0, "view_all_departments", 1)
