"""One farmer's documents across all their grievances (STG-530).

A single join of Grievance Attachment to Grievance, filtered by the grievance's `farmer_id`
and by the same SQL that scopes the grievance list (`permissions.grievance_query_conditions`),
plus `permissions.farmer_anonymity_clause`. Filtering, ordering, counting and paging all
happen in the database.
"""

import frappe
from frappe.utils import add_days
from oan_auth_service.api.utils import to_tz_aware_iso

from oan_grievance_service import permissions
from oan_grievance_service.grievance_management.doctype.grievance_attachment.grievance_attachment import (
	SCAN_CLEAN,
)
from oan_grievance_service.services import ticket_number as tn

FIELDS = (
	"att.name",
	"`tabGrievance`.ticket_number",
	"att.file_name",
	"att.mime_type",
	"att.size_bytes",
	"att.document_type",
	"att.timeline_entry",
	"att.scan_status",
	"att.scanned_at",
	"att.uploaded_by_user",
	"att.uploaded_by_submitter",
	"att.creation",
)


def list_documents(
	farmer_id: str,
	*,
	page: int = 1,
	page_size: int = 20,
	document_type: str | None = None,
	scan_status: str | None = None,
	from_date=None,
	to_date=None,
	user: str | None = None,
) -> tuple[list[dict], int]:
	"""The page of `farmer_id`'s documents `user` may see, newest first, and how many in all.

	`from_date` and `to_date` are whole days in the site's time zone, the zone `creation` is
	stored in and `uploaded_on` is reported in.
	"""
	user = user or frappe.session.user
	conditions = ["`tabGrievance`.farmer_id = %(farmer_id)s"]
	values = {"farmer_id": farmer_id}
	for clause in (
		permissions.grievance_query_conditions(user),
		permissions.farmer_anonymity_clause(user),
	):
		if clause:
			conditions.append(clause)
	if not permissions.is_staff(user):
		# As the timeline and detail views: files on an internal entry are for staff only.
		conditions.append(
			"not exists (select 1 from `tabGrievance Timeline` entry "
			"where entry.name = att.timeline_entry and entry.is_internal = 1)"
		)
	if document_type:
		conditions.append("att.document_type = %(document_type)s")
		values["document_type"] = document_type
	if scan_status:
		conditions.append("att.scan_status = %(scan_status)s")
		values["scan_status"] = scan_status
	if from_date:
		conditions.append("att.creation >= %(from_ts)s")
		values["from_ts"] = f"{from_date} 00:00:00"
	if to_date:
		conditions.append("att.creation < %(to_ts)s")
		values["to_ts"] = f"{add_days(to_date, 1)} 00:00:00"

	source = (
		"from `tabGrievance Attachment` att "
		"inner join `tabGrievance` on `tabGrievance`.name = att.grievance "
		f"where {' and '.join(conditions)}"
	)
	total = frappe.db.sql(f"select count(*) {source}", values)[0][0]  # nosemgrep
	rows = frappe.db.sql(  # nosemgrep
		f"select {', '.join(FIELDS)} {source} "
		"order by att.creation desc, att.name desc limit %(limit)s offset %(offset)s",
		{**values, "limit": page_size, "offset": (page - 1) * page_size},
		as_dict=True,
	)
	return [_item(row) for row in rows], int(total or 0)


def _item(row) -> dict:
	return {
		"attachment": row.name,
		"ticket_number": tn.display(row.ticket_number),
		"file_name": row.file_name,
		"mime_type": row.mime_type,
		"size_bytes": row.size_bytes,
		"document_type": row.document_type,
		"timeline_entry": row.timeline_entry,
		"scan_status": row.scan_status,
		"scanned_at": to_tz_aware_iso(row.scanned_at),
		"uploaded_by_user": row.uploaded_by_user,
		"uploaded_by_submitter": row.uploaded_by_submitter,
		"uploaded_on": to_tz_aware_iso(row.creation),
		"view_url": f"/api/v1/attachments/{row.name}/view" if row.scan_status == SCAN_CLEAN else None,
	}
