# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""Add the Woreda and Kebele to the dashboard rollups and rebuild them before the migrate ends
(STG-540).

A caller scoped to a Woreda or a Kebele (a DA registry Supervisor or OAN Administrator, or an RBAC
desk there) reads every chart over their place, which the rollups could not say until each row
carried both. Every existing row has neither, so such a caller reads zeros until it is rebuilt. The
rebuild therefore runs here, in the migrate, as add_assignee_to_dashboard_rollups does.

A full rebuild gives every daily row, and today's snapshot and area rows, their Woreda and Kebele.
The snapshot rows of earlier days stay without: a past day's status counts cannot be rebuilt from
current data. The rebuild records today as the first day with a Woreda
(dashboard_rollup.woreda_history_from), so a Woreda scope reads an earlier day as "no data".
"""

import frappe

from oan_grievance_service.services import dashboard_rollup


def execute():
	for doctype in ("grievance_stat_daily", "grievance_stat_snapshot", "grievance_stat_area"):
		frappe.reload_doc("grievance_management", "doctype", doctype)
	if not frappe.db.get_value("Grievance", {}, "name"):
		return
	if dashboard_rollup.refresh_now(full=True) is None:
		# A runner held the lock for the whole wait. Queue behind it rather than fail the
		# migrate; it takes the same lock, so the two cannot overlap.
		dashboard_rollup.enqueue(full=True)
