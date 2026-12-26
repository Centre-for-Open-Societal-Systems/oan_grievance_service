# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""Access rules when an assisted submitter also holds the Grievance Officer role.

A user who filed a grievance on a farmer's behalf (`assisted_by_officer == user`) keeps
submitter moves on non-sensitive cases, but may take officer actions only when they hold
officer permissions, the case is not escalated, and it is held on the lowest active rung of
`GrievanceRoleLevel.get_chain()`. They need no desk seat and need not be the assignee.
"""

import inspect
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, now_datetime, today

from oan_grievance_service import permissions
from oan_grievance_service.api.v1 import grievance as grievance_api
from oan_grievance_service.grievance_masters.doctype.grievance_role_level.grievance_role_level import (
	GrievanceRoleLevel,
)
from oan_grievance_service.services import constants as C
from oan_grievance_service.services.ticket_number import region_of
from oan_grievance_service.setup.install import seed_role_levels, seed_workflow
from oan_grievance_service.tests.fixtures import (
	a_desk,
	a_grievance,
	a_leaf_area,
	a_service_category,
	a_unique_department,
	a_user_with_role,
	an_administrative_area,
)
from oan_grievance_service.tests.test_classification import a_type


def _a_dual_role_user(prefix: str) -> str:
	user = a_user_with_role(C.ROLE_OFFICER, prefix)
	doc = frappe.get_doc("User", user)
	doc.append("roles", {"role": C.ROLE_ASSISTED_SUBMITTER})
	doc.save(ignore_permissions=True)
	return user


class TestAssistedFilerOfficerAccess(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		seed_role_levels()
		seed_workflow()

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self.savepoint = "assisted_filer_officer"
		frappe.db.savepoint(self.savepoint)

		chain = GrievanceRoleLevel.get_chain()
		self.assertGreaterEqual(len(chain), 2, "Need at least two active role levels")
		self.first_rung = chain[0].name
		self.second_rung = chain[1].name

		region = region_of(a_leaf_area())["name"]
		self.woreda = an_administrative_area(f"Woreda {frappe.generate_hash(length=5)}", region, "Woreda")
		self.kebele = an_administrative_area(
			f"Kebele {frappe.generate_hash(length=5)}", self.woreda, "Kebele"
		)

		self.category = a_service_category()
		self.department = a_unique_department("af")
		self.ordinary_type = a_type(self.category)
		self.sensitive_type = a_type(self.category, sensitive=1)

		self.deskless_filer = _a_dual_role_user("af_deskless")
		self.l1_filer = _a_dual_role_user("af_l1")
		self.l2_filer = _a_dual_role_user("af_l2")
		self.other_officer = a_user_with_role(C.ROLE_OFFICER, "af_other")
		self.admin_user = a_user_with_role(C.ROLE_ADMIN, "af_admin")

		self.desk = a_desk(self.department, self.category, self.first_rung, (self.l1_filer, self.kebele))
		desk_doc = frappe.get_doc("Grievance RBAC Assignment", self.desk)
		desk_doc.append(
			"officers",
			{
				"user": self.l2_filer,
				"role_level": self.second_rung,
				"administrative_area": self.woreda,
				"active": 1,
			},
		)
		desk_doc.append(
			"officers",
			{
				"user": self.other_officer,
				"role_level": self.first_rung,
				"administrative_area": self.kebele,
				"active": 1,
			},
		)
		desk_doc.save(ignore_permissions=True)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point=self.savepoint)
		super().tearDown()

	def _case(
		self,
		*,
		filer=None,
		assigned_to=None,
		state=C.STATE_ASSIGNED,
		escalated=0,
		sensitive=False,
	):
		case = a_grievance(
			grievance_type=self.sensitive_type if sensitive else self.ordinary_type,
			service_category=self.category,
			administrative_area=self.kebele,
		)
		values = {
			"assigned_dept": self.department,
			"assigned_to": assigned_to,
			"assisted_by_officer": filer,
			"owner": filer or "Administrator",
			"workflow_state": state,
			"status": state,
			"escalated": escalated,
			"sla_due_date": add_days(now_datetime(), 3),
		}
		case.db_set(values, update_modified=False)
		case.reload()
		return case

	def _available_action_names(self, case, user):
		frappe.set_user(user)
		return [row["action"] for row in grievance_api._get_available_actions_for_user(case)]

	def test_deskless_filer_allowed_on_a_first_rung_case_assigned_to_someone_else(self):
		case = self._case(filer=self.deskless_filer, assigned_to=self.other_officer)
		self.assertTrue(permissions.can_act_as_officer(self.deskless_filer, case))
		self.assertIn("Resolve", self._available_action_names(case, self.deskless_filer))

		frappe.set_user(self.deskless_filer)
		inspect.unwrap(grievance_api.action)(
			ticket_number=case.ticket_number, action="In Progress", reason="Starting review"
		)
		case.reload()
		self.assertEqual(case.workflow_state, C.STATE_IN_PROGRESS)

	def test_filer_without_officer_permissions_is_blocked(self):
		filer = a_user_with_role(C.ROLE_ASSISTED_SUBMITTER, "af_assisted")
		case = self._case(filer=filer, assigned_to=self.other_officer)
		self.assertFalse(permissions.can_act_as_officer(filer, case))
		self.assertEqual(self._available_action_names(case, filer), [])

	def test_deskless_filer_blocked_from_officer_actions_and_endpoints(self):
		for state, assigned_to, escalated in (
			(C.STATE_ASSIGNED, self.l2_filer, 0),
			(C.STATE_ASSIGNED, self.other_officer, 1),
			(C.STATE_IN_PROGRESS, self.other_officer, 1),
		):
			case = self._case(
				filer=self.deskless_filer,
				assigned_to=assigned_to,
				state=state,
				escalated=escalated,
			)
			self.assertFalse(permissions.can_act_as_officer(self.deskless_filer, case))
			self.assertEqual(self._available_action_names(case, self.deskless_filer), [])

			frappe.set_user(self.deskless_filer)
			with self.assertRaises(frappe.PermissionError):
				grievance_api._assert_can_act_as_officer(case)
			with self.assertRaises(frappe.PermissionError):
				inspect.unwrap(grievance_api.action)(
					ticket_number=case.ticket_number, action="Resolve", reason="Tried self-resolve"
				)
			with self.assertRaises(frappe.PermissionError):
				inspect.unwrap(grievance_api.reassign)(
					ticket_number=case.ticket_number,
					target_department=self.department,
					target_officer=self.other_officer,
				)
			with self.assertRaises(frappe.PermissionError):
				inspect.unwrap(grievance_api.confirm_duplicate)(ticket_number=case.ticket_number, note="dup")
			with self.assertRaises(frappe.PermissionError):
				inspect.unwrap(grievance_api.dismiss_duplicate)(
					ticket_number=case.ticket_number, note="not dup"
				)
			with self.assertRaises(frappe.PermissionError):
				inspect.unwrap(grievance_api.external_referral)(
					ticket_number=case.ticket_number, office="Court"
				)
			with self.assertRaises(frappe.PermissionError):
				inspect.unwrap(grievance_api.field_visit)(
					ticket_number=case.ticket_number, visit_date=add_days(today(), 2), place="Kebele Hall"
				)
			with self.assertRaises(frappe.PermissionError):
				inspect.unwrap(grievance_api.defer_sla)(
					ticket_number=case.ticket_number, additional_days=2, reason="Delay"
				)
			with self.assertRaises(frappe.PermissionError):
				inspect.unwrap(grievance_api.message)(
					ticket_number=case.ticket_number, body="Internal note", is_internal=True
				)

	def test_deskless_filer_keeps_submitter_actions(self):
		case_more_info = self._case(
			filer=self.deskless_filer,
			assigned_to=self.other_officer,
			state=C.STATE_MORE_INFO_NEEDED,
			escalated=1,
		)
		actions = self._available_action_names(case_more_info, self.deskless_filer)
		self.assertIn("Submitter Reply", actions)
		self.assertNotIn("Reject", actions)

		case_resolved = self._case(
			filer=self.deskless_filer,
			assigned_to=self.other_officer,
			state=C.STATE_RESOLVED,
		)
		actions_resolved = self._available_action_names(case_resolved, self.deskless_filer)
		self.assertIn("Reopen", actions_resolved)
		self.assertIn("Close Case", actions_resolved)

		frappe.set_user(self.deskless_filer)
		resp = inspect.unwrap(grievance_api.action)(
			ticket_number=case_more_info.ticket_number,
			action="Submitter Reply",
			reason="Here is the requested info",
		)
		self.assertTrue(resp)

	def test_first_rung_filer_assigned_non_escalated_is_allowed(self):
		case = self._case(
			filer=self.l1_filer,
			assigned_to=self.l1_filer,
			state=C.STATE_ASSIGNED,
			escalated=0,
		)
		self.assertTrue(permissions.can_act_as_officer(self.l1_filer, case))
		actions = self._available_action_names(case, self.l1_filer)
		self.assertIn("In Progress", actions)
		self.assertIn("Resolve", actions)
		self.assertIn("Reject", actions)

		frappe.set_user(self.l1_filer)
		resp = inspect.unwrap(grievance_api.action)(
			ticket_number=case.ticket_number,
			action="In Progress",
			reason="Starting review",
		)
		self.assertTrue(resp)
		case.reload()
		self.assertEqual(case.workflow_state, C.STATE_IN_PROGRESS)

	def test_higher_rung_filer_assigned_is_blocked(self):
		case = self._case(
			filer=self.l2_filer,
			assigned_to=self.l2_filer,
			state=C.STATE_ASSIGNED,
			escalated=0,
		)
		self.assertFalse(permissions.can_act_as_officer(self.l2_filer, case))
		self.assertEqual(self._available_action_names(case, self.l2_filer), [])

	def test_higher_rung_filer_supervising_a_first_rung_case(self):
		case = self._case(filer=self.l2_filer, assigned_to=self.other_officer)
		self.assertTrue(permissions.can_act_as_officer(self.l2_filer, case))

		case.db_set("escalated", 1)
		self.assertFalse(permissions.can_act_as_officer(self.l2_filer, case))
		self.assertEqual(self._available_action_names(case, self.l2_filer), [])

	def test_first_rung_filer_blocked_when_escalated_even_if_still_assigned(self):
		case = self._case(
			filer=self.l1_filer,
			assigned_to=self.l1_filer,
			state=C.STATE_ASSIGNED,
			escalated=1,
		)
		self.assertFalse(permissions.can_act_as_officer(self.l1_filer, case))
		self.assertEqual(self._available_action_names(case, self.l1_filer), [])

	def test_non_filer_officer_unchanged(self):
		case = self._case(
			filer=self.deskless_filer,
			assigned_to=self.other_officer,
			state=C.STATE_ASSIGNED,
			escalated=1,
		)
		self.assertTrue(permissions.can_act_as_officer(self.other_officer, case))
		self.assertIn("In Progress", self._available_action_names(case, self.other_officer))

	def test_sensitive_case_still_blocked(self):
		kebele_case = self._case(
			filer=self.l1_filer,
			assigned_to=self.l1_filer,
			state=C.STATE_ASSIGNED,
			sensitive=True,
		)
		self.assertFalse(permissions.can_act_as_officer(self.l1_filer, kebele_case))

		woreda_case = self._case(
			filer=self.l2_filer,
			assigned_to=self.l2_filer,
			state=C.STATE_ASSIGNED,
			sensitive=True,
		)
		self.assertFalse(permissions.can_act_as_officer(self.l2_filer, woreda_case))

	def test_empty_chain_fails_closed(self):
		case = self._case(
			filer=self.l1_filer,
			assigned_to=self.l1_filer,
			state=C.STATE_ASSIGNED,
			escalated=0,
		)
		with patch.object(GrievanceRoleLevel, "get_chain", return_value=[]):
			self.assertFalse(permissions.can_act_as_officer(self.l1_filer, case))

	def test_admin_bypasses_self_filing_restriction(self):
		case = self._case(
			filer=self.admin_user,
			assigned_to=self.other_officer,
			state=C.STATE_ASSIGNED,
			escalated=1,
		)
		self.assertTrue(permissions.can_act_as_officer(self.admin_user, case))

	def test_generic_save_is_refused_for_a_blocked_filer(self):
		case = self._case(filer=self.l1_filer, assigned_to=self.l1_filer, escalated=1)
		frappe.set_user(self.l1_filer)
		doc = frappe.get_doc("Grievance", case.name)
		# Clearing the flag in the same write does not get past the stored row.
		doc.escalated = 0
		with self.assertRaises(frappe.PermissionError):
			doc.save()

	def test_generic_save_is_allowed_for_a_first_rung_filer(self):
		case = self._case(filer=self.l1_filer, assigned_to=self.l1_filer)
		frappe.set_user(self.l1_filer)
		frappe.get_doc("Grievance", case.name).save()

	def test_change_requests_are_refused_for_a_blocked_filer(self):
		case = self._case(filer=self.l2_filer, assigned_to=self.other_officer, escalated=1)
		request = frappe.get_doc(
			{
				"doctype": "Grievance Change Request",
				"grievance": case.name,
				"subject": "Reassignment",
				"reason": "Move the case",
				"requested_by": self.other_officer,
				"pending_with": self.l2_filer,
				"changes": [{"fieldname": "assigned_to", "new_value": self.l1_filer}],
			}
		)
		with self.assertRaises(frappe.PermissionError):
			request.check_decider(self.l2_filer)
		frappe.set_user(self.l2_filer)
		with self.assertRaises(frappe.PermissionError):
			request.insert()
