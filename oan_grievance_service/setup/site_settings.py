"""Settings the oan-grievance-service chart writes into the DB on every install and upgrade.

The chart's site-settings Job runs `bench execute oan_grievance_service.setup.site_settings.sync` with the
values in an environment variable, as JSON. Nothing is written to site_config.json.
"""

import json
import os

import frappe
from frappe import _
from frappe.utils import cint

IAM_SERVICE_DOCTYPE = "OAN IAM Service"
IAM_SERVICES_ENV = "OAN_IAM_SERVICES"
FARMER_REGISTRY_ENV = "OAN_FARMER_REGISTRY"
DA_REGISTRY_ENV = "OAN_DA_REGISTRY"
MDS_GEOGRAPHY_ENV = "OAN_MDS_GEOGRAPHY"
GUEST_ACCESS_ENV = "OAN_GUEST_ACCESS"
GUEST_ACCESS_PREFIX = "guest_access_"
SETTINGS_DOCTYPE = "Grievance Settings"
ATTACHMENT_SETTINGS_DOCTYPE = "Grievance Attachment Settings"
ATTACHMENT_SETTINGS_ENV = "OAN_ATTACHMENT_SETTINGS"
ATTACHMENT_ENV_PREFIX = "OAN_ATTACHMENT_"
ATTACHMENT_FIELDS = (
	"use_external_storage",
	"s3_endpoint",
	"s3_bucket",
	"s3_region",
	"s3_access_key",
	"s3_secret_key",
	"s3_key_prefix",
)


def sync():
	"""Create or update the `OAN IAM Service` rows given as a JSON list in $OAN_IAM_SERVICES.

	Each entry is matched by `key` and uses the DocType's field names; the fields it names are set and
	the others are left as they are. `default_roles` is a list of role names. Rows that are not listed
	are kept.
	"""
	entries = json.loads(os.environ.get(IAM_SERVICES_ENV) or "[]")
	meta = frappe.get_meta(IAM_SERVICE_DOCTYPE)
	for entry in entries:
		key = entry.get("key")
		if not key:
			frappe.throw(_("Every entry of {0} needs a `key`.").format(IAM_SERVICES_ENV))
		doc = (
			frappe.get_doc(IAM_SERVICE_DOCTYPE, key)
			if frappe.db.exists(IAM_SERVICE_DOCTYPE, key)
			else frappe.new_doc(IAM_SERVICE_DOCTYPE)
		)
		for fieldname, value in entry.items():
			if fieldname == "default_roles":
				doc.set("default_roles", [{"role": role} for role in value or []])
			elif meta.has_field(fieldname):
				doc.set(fieldname, value)
			else:
				frappe.throw(
					_("{0}[{1}]: {2} has no field `{3}`.").format(
						IAM_SERVICES_ENV, key, IAM_SERVICE_DOCTYPE, fieldname
					)
				)
		doc.save(ignore_permissions=True)
	print(f"{IAM_SERVICE_DOCTYPE}: {len(entries)} row(s) written")


def _sync_single(doctype: str, source_label: str, values: dict):
	"""Update fields on a Single DocType after verifying every key exists."""
	if not values:
		return
	meta = frappe.get_meta(doctype)
	for fieldname in values:
		if not meta.has_field(fieldname):
			frappe.throw(_("{0}: {1} has no field `{2}`.").format(source_label, doctype, fieldname))
	settings = frappe.get_doc(doctype)
	settings.update(values)
	settings.save(ignore_permissions=True)
	print(f"{doctype}: {', '.join(values)} written")


def sync_farmer_registry():
	"""Set the `Grievance Settings` fields given as a JSON object in $OAN_FARMER_REGISTRY.

	Keys are the DocType's field names; the fields it names are set and the others are left as they are.
	"""
	values = json.loads(os.environ.get(FARMER_REGISTRY_ENV) or "{}")
	_sync_single(SETTINGS_DOCTYPE, FARMER_REGISTRY_ENV, values)


def sync_da_registry():
	"""Set the DA Registry (Dashboard Scope) fields of `Grievance Settings` from $OAN_DA_REGISTRY (STG-540).

	Keys are the DocType's field names; the fields it names are set and the others are left as they are.
	"""
	values = json.loads(os.environ.get(DA_REGISTRY_ENV) or "{}")
	_sync_single(SETTINGS_DOCTYPE, DA_REGISTRY_ENV, values)


def sync_mds_geography():
	"""Set the MDS geography fields on `Grievance Settings` from $OAN_MDS_GEOGRAPHY."""
	values = json.loads(os.environ.get(MDS_GEOGRAPHY_ENV) or "{}")
	if "mds_geo_sync_enabled" in values:
		values["mds_geo_sync_enabled"] = cint(values["mds_geo_sync_enabled"])
	_sync_single(SETTINGS_DOCTYPE, MDS_GEOGRAPHY_ENV, values)


def sync_guest_access():
	"""Set the Guest Access Link fields of `Grievance Settings` from $OAN_GUEST_ACCESS (STG-535).

	Keys are field names starting `guest_access_`; the fields it names are set and the others are left as a
	System Manager set them. `guest_access_ending_states` may be a list. The pepper is refused: it belongs
	in site_config, never in the database that holds the hashes it keys.
	"""
	from oan_grievance_service.services import guest_access

	values = json.loads(os.environ.get(GUEST_ACCESS_ENV) or "{}")
	for fieldname in values:
		if fieldname == guest_access.PEPPER_KEY:
			frappe.throw(
				_("{0}: {1} goes in site_config, not in {2}.").format(
					GUEST_ACCESS_ENV, fieldname, SETTINGS_DOCTYPE
				)
			)
		if not fieldname.startswith(GUEST_ACCESS_PREFIX):
			frappe.throw(
				_("{0}: `{1}` is not a Guest Access Link field.").format(GUEST_ACCESS_ENV, fieldname)
			)
	if isinstance(values.get("guest_access_ending_states"), list):
		values["guest_access_ending_states"] = "\n".join(values["guest_access_ending_states"])
	if "guest_access_show_on_submit" in values:
		values["guest_access_show_on_submit"] = cint(values["guest_access_show_on_submit"])
	_sync_single(SETTINGS_DOCTYPE, GUEST_ACCESS_ENV, values)


def sync_attachment_settings():
	"""Set `Grievance Attachment Settings` from $OAN_ATTACHMENT_SETTINGS or $OAN_ATTACHMENT_* env vars."""
	values = json.loads(os.environ.get(ATTACHMENT_SETTINGS_ENV) or "{}")
	if not values:
		values = {
			field: os.environ[f"{ATTACHMENT_ENV_PREFIX}{field}"]
			for field in ATTACHMENT_FIELDS
			if os.environ.get(f"{ATTACHMENT_ENV_PREFIX}{field}") is not None
		}
	if not values:
		return
	if "use_external_storage" in values:
		values["use_external_storage"] = cint(values["use_external_storage"])
	_sync_single(ATTACHMENT_SETTINGS_DOCTYPE, ATTACHMENT_SETTINGS_ENV, values)
