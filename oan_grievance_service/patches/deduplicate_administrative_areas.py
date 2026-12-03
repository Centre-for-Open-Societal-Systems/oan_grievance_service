# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""Deduplicate Grievance Administrative Area rows sharing the same `code`.

Repeated seeds with different `name` conventions (`ET14`, `region-ET14`, `ET.ET14`)
left multiple rows for the same administrative code. Keep one canonical row per
`code` (preferring `name == code`), re-point all Link references to it, delete the
duplicates, and rebuild the nested-set tree so `code` can be marked unique.
"""

import frappe
from frappe.utils.nestedset import rebuild_tree

DOCTYPE = "Grievance Administrative Area"
CHUNK_SIZE = 500


def execute():
	if not frappe.db.table_exists(DOCTYPE):
		return

	# Empty strings collide under a UNIQUE index; store missing codes as NULL.
	frappe.db.sql("UPDATE `tabGrievance Administrative Area` SET code = NULL WHERE code = ''")

	rows = frappe.db.sql(
		"""
		SELECT name, code, ticket_code
		FROM `tabGrievance Administrative Area`
		WHERE code IS NOT NULL AND code != ''
		ORDER BY creation ASC, name ASC
		""",
		as_dict=True,
	)

	by_code: dict[str, list] = {}
	for row in rows:
		by_code.setdefault(row.code, []).append(row)

	dup_to_keep: dict[str, str] = {}
	for code, group in by_code.items():
		if len(group) < 2:
			continue
		keep = next((r for r in group if r.name == code), group[0])
		if not keep.ticket_code:
			donor_ticket = next((r.ticket_code for r in group if r.ticket_code), None)
			if donor_ticket:
				frappe.db.set_value(DOCTYPE, keep.name, "ticket_code", donor_ticket, update_modified=False)
		for row in group:
			if row.name != keep.name:
				dup_to_keep[row.name] = keep.name

	if not dup_to_keep:
		return

	# Each column and delete chunk commits, so an interrupted run resumes on the next migrate.
	link_fields = frappe.get_all(
		"DocField", filters={"fieldtype": "Link", "options": DOCTYPE}, fields=["parent", "fieldname"]
	)
	for link in link_fields:
		doctype, field = link.parent, link.fieldname
		if not frappe.db.table_exists(doctype) or not frappe.db.has_column(doctype, field):
			continue
		table = f"`tab{doctype}`"
		distinct = frappe.db.sql(  # nosemgrep
			f"SELECT DISTINCT {field} FROM {table} WHERE {field} IS NOT NULL AND {field} != ''"  # nosemgrep
		)
		to_update = [(val, dup_to_keep[val]) for (val,) in distinct if val in dup_to_keep]
		for start in range(0, len(to_update), CHUNK_SIZE):
			chunk = to_update[start : start + CHUNK_SIZE]
			cases = " ".join(["WHEN %s THEN %s"] * len(chunk))
			params: list = [value for pair in chunk for value in pair]
			params.append(tuple(old_val for old_val, _ in chunk))
			frappe.db.sql(  # nosemgrep
				f"UPDATE {table} SET {field} = CASE {field} {cases} ELSE {field} END WHERE {field} IN %s",  # nosemgrep
				tuple(params),
			)
			frappe.db.commit()

	dup_names = list(dup_to_keep.keys())
	for start in range(0, len(dup_names), CHUNK_SIZE):
		chunk = tuple(dup_names[start : start + CHUNK_SIZE])
		frappe.db.sql("DELETE FROM `tabGrievance Administrative Area` WHERE name IN %s", (chunk,))
		frappe.db.commit()

	rebuild_tree(DOCTYPE)
