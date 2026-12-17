# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""Resolve a client-supplied identifier (doc name, code, or display name) to a canonical doc name."""

import frappe
from frappe import _

from oan_grievance_service.services import mds_geo_sync


def resolve_administrative_area(area_identifier, from_mds=False):
	"""Resolve an area identifier (ID, path_code, or unique code) to canonical doc name.

	With `from_mds`, a code this site does not hold yet is brought in from MDS first. Only the
	intake paths pass it: a read or a filter should not insert areas.

	Note: area_name is intentionally excluded for lower-level tiers because display names
	recur across regions/woredas (e.g. over 100 kebeles named '1' or '2'). For Region tier,
	display names are unique across the country and safe to match.
	"""
	if not area_identifier:
		return None
	area_identifier = str(area_identifier).strip()
	if frappe.db.exists("Grievance Administrative Area", area_identifier):
		return area_identifier
	return (
		frappe.db.get_value("Grievance Administrative Area", {"path_code": area_identifier}, "name")
		or frappe.db.get_value("Grievance Administrative Area", {"code": area_identifier}, "name")
		or frappe.db.get_value(
			"Grievance Administrative Area", {"area_name": area_identifier, "level_name": "Region"}, "name"
		)
		or (mds_geo_sync.ensure_area(area_identifier) if from_mds else None)
	)


def resolve_grievance_type(type_identifier: str | None, category: str | None = None) -> str | None:
	"""Resolve a grievance type identifier (DocType name or display type_name) to canonical doc name.

	None when nothing matches. The caller decides whether that is an error; handing
	back the raw input instead would let an unknown string reach a Link field.
	"""
	if not type_identifier:
		return None
	type_identifier = str(type_identifier).strip()
	if frappe.db.exists("Grievance Type", type_identifier):
		return type_identifier
	filters = {"type_name": type_identifier}
	if category:
		filters["service_category"] = category
	resolved = frappe.db.get_value("Grievance Type", filters, "name")
	if resolved:
		return resolved
	return frappe.db.get_value("Grievance Type", {"type_name": type_identifier}, "name")


def resolve_service_category(value: str) -> str:
	"""Canonical Grievance Service Category name by id, category_name, or code. Throws when none match."""
	name = (
		frappe.db.get_value("Grievance Service Category", value, "name")
		or frappe.db.get_value("Grievance Service Category", {"category_name": value}, "name")
		or frappe.db.get_value("Grievance Service Category", {"code": value}, "name")
	)
	if not name:
		frappe.throw(_("Service category '{0}' does not exist.").format(value), frappe.ValidationError)
	return name


def find_department(value: str | None) -> str | None:
	"""Canonical Grievance Department name by id, dept_name, or short_name. None when none match."""
	if not value:
		return None
	value = str(value).strip()
	if frappe.db.exists("Grievance Department", value):
		return value
	return frappe.db.get_value("Grievance Department", {"dept_name": value}, "name") or frappe.db.get_value(
		"Grievance Department", {"short_name": value}, "name"
	)


def new_or_resolved_department(value: str, create: bool) -> str:
	"""Create the department when `create`, refusing one that already matches; else resolve it."""
	if not create:
		return resolve_department(value)
	existing = find_department(value)
	if existing:
		frappe.throw(_("Department '{0}' already exists.").format(existing), frappe.DuplicateEntryError)
	return frappe.get_doc({"doctype": "Grievance Department", "dept_name": str(value).strip()}).insert().name


def resolve_department(value: str) -> str:
	"""Canonical Grievance Department name by id, dept_name, or short_name. Throws when none match."""
	name = find_department(value)
	if not name:
		frappe.throw(_("Department '{0}' does not exist.").format(value), frappe.ValidationError)
	return name
