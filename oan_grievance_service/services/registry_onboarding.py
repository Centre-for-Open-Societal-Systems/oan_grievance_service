# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""Seat an officer on their desks from their Staff or DA register record, at sign-in.

Being in a register is not enough. All of these must hold:

- Grievance Settings has "Onboard Officers from the Registry" on,
- their sign-in grants the Grievance Officer role,
- an active desk lists their designation under "Registry Designations",
- they hold no desk row yet. A row an admin added, moved or switched off is never touched.

The registry says who the person is and where they work; the desk says what they handle.
"""

import frappe
from oan_auth_service.api import operational_log as oplog

from oan_grievance_service.grievance_access_control.positions import clear_position_cache
from oan_grievance_service.services import constants as C
from oan_grievance_service.services import da_profile
from oan_grievance_service.services.resolvers import resolve_administrative_area

DESK = "Grievance RBAC Assignment"
ROW = "Grievance RBAC Assignment Officer"
MAPPING = "Grievance Desk Designation"
POSITION = "Grievance Officer Position"


def onboard_on_login(user: str, principal: dict, login_option: str) -> bool:
	"""`oan_auth_on_delegated_login` hook. Returns whether a desk row was added.

	Never refuses the login: a failure is logged and tried again with the next token.
	"""
	if not frappe.db.get_single_value("Grievance Settings", "auto_onboard_from_registry"):
		return False
	if not frappe.db.exists("Has Role", {"parent": user, "parenttype": "User", "role": C.ROLE_OFFICER}):
		return False
	if frappe.db.exists(ROW, {"user": user}):
		return False

	frappe.db.savepoint("registry_onboarding")
	try:
		return _seat(user, principal)
	except Exception:
		frappe.db.rollback(save_point="registry_onboarding")
		frappe.clear_messages()
		_log("failed", user, frappe.get_traceback())
		return False


def _seat(user: str, principal: dict) -> bool:
	profile = da_profile.profile_of_principal(principal)
	if not profile or not profile.active or not profile.position:
		return False

	matches = _matching_rows(profile, principal)
	positions = {row.position for row in matches}
	if len(positions) != 1:
		if positions:
			# For example a Subject Matter Specialist who could be Crop or Livestock.
			_log("ambiguous position", user, f"{profile.position}: {sorted(positions)}")
		return False

	area = None
	location = profile.location
	code = location.kebele or location.woreda or location.zone or location.region
	if code:
		area = resolve_administrative_area(code, from_mds=True)
		if not area:
			# A blank area means "everywhere", so an unknown code must not become one.
			_log("unknown area", user, code)
			return False

	for desk_name in sorted({row.parent for row in matches}):
		desk = frappe.get_doc(DESK, desk_name, for_update=True)
		desk.append(
			"officers",
			{"user": user, "position": matches[0].position, "administrative_area": area, "active": 1},
		)
		desk.save(ignore_permissions=True)
	clear_position_cache(user)
	return True


def _matching_rows(profile: da_profile.Profile, principal: dict) -> list:
	"""The desk mappings for this person's designation.

	A mapping matches when each code it names (department, specialisation) is the person's, and
	the mappings naming the most codes win. When a client role is named like one of their
	positions, that position is chosen.
	"""
	rows = frappe.get_all(
		MAPPING,
		filters={"parenttype": DESK, "designation": profile.position},
		fields=["parent", "position", "registry_department", "specialisation"],
	)
	active_desks = set(frappe.get_all(DESK, filters={"active": 1}, pluck="name"))
	titles = dict(
		frappe.get_all(POSITION, filters={"active": 1}, fields=["name", "position_title"], as_list=True)
	)
	rows = [row for row in rows if row.parent in active_desks and row.position in titles]

	rows = [
		row
		for row in rows
		if (not row.registry_department or row.registry_department == profile.department)
		and (not row.specialisation or row.specialisation == profile.specialisation)
	]
	named = lambda row: bool(row.registry_department) + bool(row.specialisation)  # noqa: E731
	most = max((named(row) for row in rows), default=0)
	rows = [row for row in rows if named(row) == most]

	roles = {role for held in (principal.get("client_roles") or {}).values() for role in held or []}
	return [row for row in rows if titles[row.position] in roles] or rows


def _log(what: str, user: str, detail: str) -> None:
	oplog.log_error(
		title=f"oan_grievance_service: registry onboarding {what}",
		message=f"user {oplog.mask_user(user)!r}\n{detail}",
		defer_insert=True,
	)
