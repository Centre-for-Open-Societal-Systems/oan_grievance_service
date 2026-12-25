# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""Seat an officer on their desks from their Staff or DA register record, at sign-in.

Being in a register is not enough. All of these must hold:

- Grievance Settings has "Onboard Officers from the Registry" on,
- their sign-in grants the Grievance Officer role,
- an active desk lists a position carrying their registry codes.

A registry officer's desk rows follow their record (registry_sync): a row added by hand for
them is switched off again. The registry says who the person is and where they work; the desk
says what they handle.
"""

import frappe
from oan_auth_service.api import operational_log as oplog

from oan_grievance_service.grievance_access_control.positions import clear_position_cache
from oan_grievance_service.grievance_management.doctype.grievance_timeline.grievance_timeline import (
	GrievanceTimeline,
)
from oan_grievance_service.services import constants as C
from oan_grievance_service.services import da_profile, notifications, routing, sla
from oan_grievance_service.services.resolvers import resolve_administrative_area

DESK = "Grievance RBAC Assignment"
ROW = "Grievance RBAC Assignment Officer"
DESK_POSITION = "Grievance Desk Position"
POSITION = "Grievance Officer Position"
# When the registry sync last ran cleanly; records approved after it are read again.
SINCE_KEY = "grievance_registry_sync_since"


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
		profile = da_profile.profile_of_principal(principal)
		return bool(profile) and seat(user, profile, principal)
	except Exception:
		frappe.db.rollback(save_point="registry_onboarding")
		frappe.clear_messages()
		_log("failed", user, frappe.get_traceback())
		return False


def seat(user: str, profile: da_profile.Profile, principal: dict) -> bool:
	"""Make the user's desk rows match their record. Shared with registry_sync.

	Returns whether a row changed.
	"""
	wanted = _wanted(user, profile, principal)
	return wanted is not None and _apply(user, wanted)


def unseat(user: str) -> bool:
	"""Switch off the user's desk rows: their account or role is gone."""
	return _apply(user, {})


def _wanted(user: str, profile: da_profile.Profile, principal: dict) -> dict | None:
	"""{desk: (position, area)} for the record, or None when it cannot be decided (logged)."""
	if not profile.active or not profile.position:
		return {}

	matches = _matching_rows(profile, principal)
	positions = {row.position for row in matches}
	if not positions:
		return {}
	if len(positions) > 1:
		# For example a Subject Matter Specialist who could be Crop or Livestock.
		_log("ambiguous position", user, f"{profile.position}: {sorted(positions)}")
		return None

	area = None
	location = profile.location
	code = location.kebele or location.woreda or location.zone or location.region
	if code:
		area = resolve_administrative_area(code, from_mds=True)
		if not area:
			# A blank area means "everywhere", so an unknown code must not become one.
			_log("unknown area", user, code)
			return None

	return {row.parent: (matches[0].position, area) for row in matches}


def _apply(user: str, wanted: dict) -> bool:
	"""Add, update and switch off rows until they match `wanted`, then move the open cases."""
	have = {
		row.parent: row
		for row in frappe.get_all(
			ROW,
			filters={"user": user, "parenttype": DESK},
			fields=["name", "parent", "position", "administrative_area", "active"],
		)
	}
	changed, left = False, []
	for desk_name in sorted(set(have) | set(wanted)):
		row, target = have.get(desk_name), wanted.get(desk_name)
		if target and row and row.active and (row.position, row.administrative_area or None) == target:
			continue
		if not target and not (row and row.active):
			continue

		desk = frappe.get_doc(DESK, desk_name, for_update=True)
		officer = next((o for o in desk.officers if row and o.name == row.name), None)
		if not officer:
			officer = desk.append("officers", {"user": user})
		officer.active = int(bool(target))
		if target:
			officer.position, officer.administrative_area = target
			# Cleared so the desk fills them from the new position.
			officer.designation = officer.role_level = officer.reports_to = None
		desk.save(ignore_permissions=True)
		changed = True
		if row and row.active:
			left.append(desk_name)

	if changed:
		clear_position_cache(user)
	if left:
		_reroute(user, left)
	return changed


def _reroute(user: str, desks: list[str]) -> None:
	"""Route again the open cases the officer held through desks or areas they have left."""
	names = frappe.get_all(
		"Grievance",
		filters={
			"assigned_to": user,
			"routing_rule": ("in", desks),
			"status": ("not in", sla.states_in_category(sla.STOPPED) or [""]),
		},
		pluck="name",
	)
	for name in names:
		case = frappe.get_doc("Grievance", name)
		if not routing.apply_routing(case, commit_status=False) or case.assigned_to == user:
			_log("case not moved", user, case.ticket_number)
			continue
		GrievanceTimeline.record(
			grievance=name,
			entry_type="status_change",
			body=frappe._("Reassigned because the officer's posting changed."),
			author_type="system",
		)
		notifications.queue(case, C.EVENT_ASSIGNED_AUTO)


def _matching_rows(profile: da_profile.Profile, principal: dict) -> list:
	"""(desk, position) rows for this person: a position carrying their codes, on an active desk.

	A position naming their specialisation beats one naming none. When the registry department is
	listed on a grievance department, only that department's desks count, and desks without one;
	an unlisted code narrows nothing. When a client role is named like one of the positions, that
	position is chosen.
	"""
	positions = {
		position.name: position
		for position in frappe.get_all(
			POSITION,
			filters={"registry_designation": profile.position, "active": 1},
			fields=["name", "position_title", "specialisation"],
		)
		if not position.specialisation or position.specialisation == profile.specialisation
	}
	if not positions:
		return []
	specific = {name: p for name, p in positions.items() if p.specialisation}
	positions = specific or positions

	listed = frappe.get_all(
		DESK_POSITION,
		filters={"parenttype": DESK, "position": ("in", list(positions))},
		fields=["parent", "position"],
	)
	desks = dict(
		frappe.get_all(DESK, filters={"active": 1}, fields=["name", "department_scope"], as_list=True)
	)
	departments = _departments_of(profile.department)
	rows = [
		row
		for row in listed
		if row.parent in desks
		and (not departments or not desks[row.parent] or desks[row.parent] in departments)
	]

	roles = {role for held in (principal.get("client_roles") or {}).values() for role in held or []}
	return [row for row in rows if positions[row.position].position_title in roles] or rows


def _departments_of(code: str) -> set[str]:
	"""The grievance departments listing the registry department `code`."""
	if not code:
		return set()
	return {
		department.name
		for department in frappe.get_all(
			"Grievance Department",
			filters={"registry_codes": ("is", "set")},
			fields=["name", "registry_codes"],
		)
		if code in department.registry_codes.split()
	}


def recheck_everyone() -> None:
	"""The next registry sync places everyone again: what maps them to desks has changed."""
	frappe.db.set_global(SINCE_KEY, None)


def _log(what: str, user: str, detail: str) -> None:
	oplog.log_error(
		title=f"oan_grievance_service: registry onboarding {what}",
		message=f"user {oplog.mask_user(user)!r}\n{detail}",
		defer_insert=True,
	)
