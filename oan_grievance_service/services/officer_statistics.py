# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""Officer performance statistics, computed live from Grievance and its RBAC desks.

Nothing here is stored. The roster (officers across active role levels) comes from the
officer rows of active Grievance RBAC Assignments. The numbers come from one aggregate over
Grievance per page of officers:

- assigned: grievances whose `assigned_to` is the officer right now. A case moved to
  another officer counts for the new one only.
- resolved: those of them now at Resolved or Closed.
- avg_resolution_hours: mean of creation to `resolved_at` over the resolved ones, the same
  clock the dashboard rollups use. None while the officer has resolved nothing.
- resolution_rate: resolved / assigned as a percentage, 0 when nothing is assigned.
"""

import frappe
from frappe import _
from frappe.query_builder import Case
from frappe.query_builder.functions import Avg, Count, Max, Sum, UnixTimestamp

from oan_grievance_service.services import constants as C
from oan_grievance_service.services.officer import (
	CODE_LEVELS as LEVEL_BY_CODE,
)
from oan_grievance_service.services.officer import (
	get_level_codes,
	resolve_level_code,
)

DESK = "Grievance RBAC Assignment"
OFFICER_ROW = "Grievance RBAC Assignment Officer"


def _roster(level: str | None, department: str | None):
	"""Query over officer rows on active desks, joined to the user for the name."""
	Officer = frappe.qb.DocType(OFFICER_ROW)
	Desk = frappe.qb.DocType(DESK)
	User = frappe.qb.DocType("User")
	if level:
		code = resolve_level_code(level)
		if not code:
			frappe.throw(_("Unknown role level: {0}").format(level), frappe.ValidationError)
		codes = [code]
	else:
		codes = list(get_level_codes().values())
	query = (
		frappe.qb.from_(Officer)
		.join(Desk)
		.on((Desk.name == Officer.parent) & (Officer.parenttype == DESK))
		.left_join(User)
		.on(User.name == Officer.user)
		.where((Officer.active == 1) & (Desk.active == 1) & Officer.role_level.isin(codes))
	)
	if department:
		query = query.where(Desk.department_scope == department)
	return query, Officer, User


def list_officers(*, level: str | None, department: str | None, start: int, limit: int):
	"""One page of officers and the total, ordered by name then user id."""
	query, Officer, User = _roster(level, department)
	pairs = query.select(Officer.user, Officer.role_level).groupby(Officer.user, Officer.role_level)
	total = frappe.qb.from_(pairs.as_("pairs")).select(Count("*")).run()[0][0]
	rows = (
		query.select(Officer.user, Officer.role_level, Max(User.full_name).as_("full_name"))
		.groupby(Officer.user, Officer.role_level)
		.orderby(Max(User.full_name))
		.orderby(Officer.user)
		.limit(limit)
		.offset(start)
		.run(as_dict=True)
	)
	return rows, total


def statistics_for(users: list[str], department: str | None = None) -> dict[str, dict]:
	"""assigned, resolved and average resolution hours for each user, in one query.

	With a department, only the grievances assigned to that department count, so a row on
	a department's tab shows that department's workload, not the officer's total.
	"""
	if not users:
		return {}
	G = frappe.qb.DocType("Grievance")
	is_resolved = G.workflow_state.isin(list(C.RESOLVED_STATES))
	is_active = ~G.workflow_state.isin([C.STATE_REJECTED, C.STATE_RESOLVED, C.STATE_CLOSED])
	seconds = UnixTimestamp(G.resolved_at) - UnixTimestamp(G.creation)
	query = (
		frappe.qb.from_(G)
		.select(
			G.assigned_to.as_("user"),
			Count("*").as_("assigned"),
			Sum(Case().when(is_active, 1).else_(0)).as_("active_assigned"),
			Sum(Case().when(is_resolved, 1).else_(0)).as_("resolved"),
			(Avg(Case().when(is_resolved & G.resolved_at.notnull(), seconds)) / 3600).as_("avg_hours"),
		)
		.where(G.assigned_to.isin(users))
		.groupby(G.assigned_to)
	)
	if department:
		query = query.where(G.assigned_dept == department)
	rows = query.run(as_dict=True)
	return {row.user: row for row in rows}


def build_records(officers: list, department: str | None = None) -> list[dict]:
	"""Join the roster page with live statistics into API records."""
	stats = statistics_for(list({row.user for row in officers}), department)
	records = []
	for officer in officers:
		row = stats.get(officer.user)
		assigned = int(row.assigned) if row else 0
		active_assigned = int(row.active_assigned or 0) if row else 0
		resolved = int(row.resolved or 0) if row else 0
		avg_hours = row.avg_hours if row and row.avg_hours is not None else None
		records.append(
			{
				"user": officer.user,
				"full_name": officer.full_name,
				"level": LEVEL_BY_CODE.get(officer.role_level, officer.role_level),
				"role_level": officer.role_level,
				"assigned": assigned,
				"active_assigned": active_assigned,
				"resolved": resolved,
				"avg_resolution_hours": round(float(avg_hours), 2) if avg_hours is not None else None,
				"resolution_rate": round(resolved * 100 / assigned, 1) if assigned else 0.0,
			}
		)
	return records
