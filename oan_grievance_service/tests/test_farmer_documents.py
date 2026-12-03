# Copyright (c) 2026, COSS - Centre for Open Societal Systems and Contributors
# See license.txt

"""STG-530: an optional farmer ID on a grievance, and one farmer's documents across grievances.

The farmer ID names the submitter, so it follows the identity rules: hidden wherever the name
is, and an anonymous case is tied to a farmer only for an administrator and for the submitter
whose own profile is on it.
"""

import json
import random

import frappe
from frappe.tests.utils import FrappeTestCase
from werkzeug.datastructures import Headers

from oan_grievance_service.api.v1 import attachment
from oan_grievance_service.api.v1.grievance import list_grievances
from oan_grievance_service.services import audit
from oan_grievance_service.services import constants as C
from oan_grievance_service.services import ticket_number as tn
from oan_grievance_service.tests.fixtures import (
	a_department,
	a_desk,
	a_grievance,
	a_leaf_area,
	a_service_category,
	a_submitter_type,
	a_user_with_role,
	discard_grievance,
	post_grievance,
)
from oan_grievance_service.tests.test_category_assignment import _keep_transaction

# Fixed upload days, so the date filters never depend on the clock.
JAN_10 = "2026-01-10 09:00:00"
JAN_20 = "2026-01-20 09:00:00"
FEB_01 = "2026-02-01 09:00:00"


def _farmer_id():
	return f"FR-{frappe.generate_hash(length=8)}"


def _attach(grievance, file_name="evidence.pdf", scan_status="Clean", document_type=None, uploaded=JAN_10):
	"""An attachment row on `grievance`, uploaded at `uploaded`. No object is stored."""
	mime_type = "image/jpeg" if file_name.endswith(".jpg") else "application/pdf"
	name = (
		frappe.get_doc(
			{
				"doctype": "Grievance Attachment",
				"grievance": grievance,
				"file_name": file_name,
				"file_url": f"/private/files/{frappe.generate_hash(length=8)}-{file_name}",
				"mime_type": mime_type,
				"size_bytes": 1024,
				"document_type": document_type,
				"scan_status": scan_status,
				"uploaded_by_user": "Administrator",
			}
		)
		.insert(ignore_permissions=True)
		.name
	)
	frappe.db.set_value("Grievance Attachment", name, "creation", uploaded, update_modified=False)
	return name


def _profile_for(user):
	"""A Grievance Submitter Profile owned by `user`."""
	return (
		frappe.get_doc(
			{
				"doctype": "Grievance Submitter Profile",
				"submitter_type": a_submitter_type(),
				"submitter_name": "Farmer Docs Submitter",
				"contact_mobile": "+251911000530",
				"dedupe_key": f"fayda:{random.randrange(10**15, 10**16)}",
				"user": user,
				"active": 1,
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


class TestFarmerIdOnSubmit(FrappeTestCase):
	"""POST /api/v1/grievances, through the real router and request validation."""

	def _file(self, **extra):
		payload = {
			"client_submission_uuid": frappe.generate_hash(length=32),
			"submitter_type": a_submitter_type(),
			"submitter_name": "Test Submitter",
			"contact_mobile": "+251911234567",
			"administrative_area": a_leaf_area(),
			"description": "A description long enough to clear the twenty character minimum.",
			**extra,
		}
		result = post_grievance(**payload)
		if result.get("status") == "success":
			self.addCleanup(discard_grievance, tn.normalize(result["data"]["ticket_number"]))
		return payload["client_submission_uuid"], result

	def test_the_farmer_id_is_stored_trimmed(self):
		farmer = _farmer_id()
		uuid, result = self._file(farmer_id=f"  {farmer}  ")
		self.assertEqual(result["status"], "success", msg=result)
		self.assertEqual(
			frappe.db.get_value("Grievance", {"client_submission_uuid": uuid}, "farmer_id"), farmer
		)

	def test_a_grievance_without_a_farmer_id_is_filed_as_before(self):
		uuid, result = self._file()
		self.assertEqual(result["status"], "success", msg=result)
		self.assertIsNone(frappe.db.get_value("Grievance", {"client_submission_uuid": uuid}, "farmer_id"))

	def test_a_blank_farmer_id_counts_as_none(self):
		uuid, result = self._file(farmer_id="   ")
		self.assertEqual(result["status"], "success", msg=result)
		self.assertIsNone(frappe.db.get_value("Grievance", {"client_submission_uuid": uuid}, "farmer_id"))

	def test_a_malformed_farmer_id_is_refused(self):
		for bad in ("FR 001", "FR/001", "-FR001", "FR" + "1" * 139):
			with self.subTest(farmer_id=bad):
				uuid, result = self._file(farmer_id=bad)
				self.assertEqual(result["code"], "VALIDATION_ERROR", msg=result)
				self.assertIn("farmer_id", str(result.get("details")), msg=result)
				self.assertFalse(frappe.db.exists("Grievance", {"client_submission_uuid": uuid}))


class TestFarmerIdOnTheGrievance(FrappeTestCase):
	"""The Grievance itself holds the rule, for writers that skip the API."""

	def tearDown(self):
		frappe.db.rollback()

	def test_a_direct_insert_is_trimmed_and_a_blank_one_is_none(self):
		self.assertEqual(a_grievance(farmer_id="  FR-1  ").farmer_id, "FR-1")
		self.assertIsNone(a_grievance(farmer_id="   ").farmer_id)

	def test_a_direct_insert_of_a_malformed_farmer_id_is_refused(self):
		for bad in ("FR/001", "FR 001", "-FR001", "F" * 141):
			with self.subTest(farmer_id=bad), self.assertRaises(frappe.ValidationError):
				a_grievance(farmer_id=bad)


class FarmerCasesTestCase(FrappeTestCase):
	"""Two cases of one farmer, one of another farmer, and an anonymous case of the first."""

	def setUp(self):
		frappe.set_user("Administrator")
		self.farmer = _farmer_id()
		self.case_a = a_grievance(farmer_id=self.farmer).name
		self.case_b = a_grievance(farmer_id=self.farmer).name
		self.case_other = a_grievance(farmer_id=_farmer_id()).name
		self.case_anon = a_grievance(farmer_id=self.farmer).name
		frappe.db.set_value("Grievance", self.case_anon, "is_anonymous", 1)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def an_officer_holding(self, *cases):
		officer = a_user_with_role(C.ROLE_OFFICER, "farmer-docs-officer")
		for case in cases:
			frappe.db.set_value("Grievance", case, "assigned_to", officer)
		return officer

	def a_submitter_of(self, *cases):
		"""A submitter whose own profile is on `cases`."""
		user = a_user_with_role(C.ROLE_SUBMITTER, "farmer-docs-submitter")
		profile = _profile_for(user)
		for case in cases:
			frappe.db.set_value("Grievance", case, "submitter", profile)
		return user

	def an_agent_who_filed(self, *cases):
		"""A development agent who filed `cases` on someone else's behalf."""
		agent = a_user_with_role(C.ROLE_ASSISTED_SUBMITTER, "farmer-docs-agent")
		for case in cases:
			frappe.db.set_value("Grievance", case, "assisted_by_officer", agent)
		return agent


class TestFarmerIdOnTheList(FarmerCasesTestCase):
	def listed(self, **filters):
		result = list_grievances(page_size=100, **filters)
		self.assertEqual(result["status"], "success", msg=result)
		return {item["name"]: item for item in result["data"]["items"]}

	def test_an_administrator_finds_every_case_of_the_farmer(self):
		self.assertEqual(set(self.listed(farmer_id=self.farmer)), {self.case_a, self.case_b, self.case_anon})

	def test_an_officer_search_leaves_anonymous_cases_out(self):
		frappe.set_user(self.an_officer_holding(self.case_a, self.case_anon))
		self.assertEqual(set(self.listed(farmer_id=self.farmer)), {self.case_a})

	def test_a_submitter_finds_their_own_anonymous_case(self):
		frappe.set_user(self.a_submitter_of(self.case_a, self.case_anon))
		self.assertEqual(set(self.listed(farmer_id=self.farmer)), {self.case_a, self.case_anon})

	def test_the_farmer_id_is_hidden_with_the_name_of_an_anonymous_submitter(self):
		frappe.set_user(self.an_officer_holding(self.case_a, self.case_anon))
		items = self.listed()
		self.assertEqual(items[self.case_a]["farmer_id"], self.farmer)
		self.assertIsNone(items[self.case_anon]["farmer_id"])


class TestFarmerDocuments(FarmerCasesTestCase):
	def setUp(self):
		super().setUp()
		self.a_clean = _attach(self.case_a, "land.pdf", document_type="Land Certificate", uploaded=JAN_10)
		self.a_pending = _attach(self.case_a, "photo.jpg", scan_status="Pending", uploaded=JAN_20)
		self.b_clean = _attach(self.case_b, "receipt.pdf", document_type="Receipt", uploaded=FEB_01)
		_attach(self.case_other, "someone-else.pdf")
		self.anon_clean = _attach(self.case_anon, "anonymous.pdf", uploaded=JAN_20)

	def documents(self, **params):
		with _keep_transaction():
			return attachment.list_farmer_documents(**{"farmer_id": self.farmer, **params})

	def ids(self, result):
		self.assertEqual(result["status"], "success", msg=result)
		return {item["attachment"] for item in result["data"]["items"]}

	def test_an_administrator_sees_the_documents_of_every_case_of_the_farmer(self):
		result = self.documents()
		self.assertEqual(self.ids(result), {self.a_clean, self.a_pending, self.b_clean, self.anon_clean})
		self.assertEqual(result["data"]["pagination"]["total_count"], 4)

	def test_each_document_names_its_grievance_and_only_a_clean_one_can_be_viewed(self):
		items = {item["attachment"]: item for item in self.documents()["data"]["items"]}
		clean, pending = items[self.a_clean], items[self.a_pending]
		ticket = frappe.db.get_value("Grievance", self.case_a, "ticket_number")
		self.assertEqual(clean["ticket_number"], tn.display(ticket))
		self.assertEqual(clean["view_url"], f"/api/v1/attachments/{self.a_clean}/view")
		self.assertEqual(pending["scan_status"], "Pending")
		self.assertIsNone(pending["view_url"])

	def test_an_officer_sees_only_the_cases_they_may_read_and_no_anonymous_one(self):
		frappe.set_user(self.an_officer_holding(self.case_a, self.case_anon))
		self.assertEqual(self.ids(self.documents()), {self.a_clean, self.a_pending})

	def test_a_placed_review_officer_sees_only_their_desk_and_no_anonymous_case(self):
		reviewer = a_user_with_role(C.ROLE_REVIEW_OFFICER, "farmer-docs-reviewer")
		department = a_department()
		a_desk(department, a_service_category(), "review_officer", (reviewer, a_leaf_area()))
		for case in (self.case_a, self.case_anon):
			frappe.db.set_value("Grievance", case, "assigned_dept", department)
		frappe.set_user(reviewer)
		self.assertEqual(self.ids(self.documents()), {self.a_clean, self.a_pending})

	def test_a_submitter_sees_their_own_cases_including_their_anonymous_one(self):
		frappe.set_user(self.a_submitter_of(self.case_a, self.case_anon))
		self.assertEqual(self.ids(self.documents()), {self.a_clean, self.a_pending, self.anon_clean})

	def test_a_development_agent_sees_the_cases_they_filed_but_no_anonymous_one(self):
		frappe.set_user(self.an_agent_who_filed(self.case_b, self.case_anon))
		self.assertEqual(self.ids(self.documents()), {self.b_clean})

	def test_documents_are_paged_newest_first(self):
		first = self.documents(page=1, page_size=3)
		second = self.documents(page=2, page_size=3)
		self.assertEqual(len(first["data"]["items"]), 3)
		self.assertTrue(first["data"]["pagination"]["has_next"])
		self.assertEqual(len(second["data"]["items"]), 1)
		uploaded = [item["uploaded_on"] for item in first["data"]["items"] + second["data"]["items"]]
		self.assertEqual(uploaded, sorted(uploaded, reverse=True))

	def test_filters_narrow_the_list(self):
		self.assertEqual(self.ids(self.documents(scan_status="Pending")), {self.a_pending})
		self.assertEqual(self.ids(self.documents(document_type="Receipt")), {self.b_clean})
		self.assertEqual(
			self.ids(self.documents(from_date="2026-01-20", to_date="2026-01-20")),
			{self.a_pending, self.anon_clean},
		)
		self.assertEqual(self.ids(self.documents(from_date="2026-01-21")), {self.b_clean})
		self.assertEqual(self.ids(self.documents(to_date="2026-01-10")), {self.a_clean})

	def test_a_reversed_date_range_is_refused(self):
		result = self.documents(from_date="2026-01-20", to_date="2026-01-10")
		self.assertEqual(result["code"], "VALIDATION_ERROR", msg=result)

	def test_an_unknown_query_parameter_is_refused(self):
		result = self.documents(scan_stauts="Pending")
		self.assertEqual(result["code"], "VALIDATION_ERROR", msg=result)

	def test_an_unknown_farmer_has_no_documents(self):
		result = self.documents(farmer_id=_farmer_id())
		self.assertEqual(self.ids(result), set())
		self.assertEqual(result["data"]["pagination"]["total_count"], 0)

	def test_a_malformed_farmer_id_is_refused(self):
		result = self.documents(farmer_id="bad id")
		self.assertEqual(result["code"], "VALIDATION_ERROR", msg=result)

	def test_a_user_without_a_case_role_is_refused(self):
		frappe.set_user(a_user_with_role(C.ROLE_DASHBOARD_READER, "farmer-docs-outsider"))
		result = self.documents()
		self.assertEqual(result["code"], "PERMISSION_DENIED", msg=result)

	def test_the_answer_is_marked_never_to_be_cached(self):
		# Frappe's process_response copies these onto the response, over its own default.
		frappe.local.response_headers = Headers()
		self.documents()
		self.assertEqual(frappe.local.response_headers.get("Cache-Control"), "private, no-store")

	def test_the_rest_route_binds_the_farmer_from_the_path(self):
		from oan_auth_service.testing import api_request
		from oan_auth_service.tests.utils import configured_keys

		from oan_grievance_service.api.router import ensure_routes_registered

		ensure_routes_registered()
		with configured_keys(), _keep_transaction():
			response = api_request(
				frappe.api.handle,
				"GET",
				f"/api/v1/farmers/{self.farmer}/documents",
				query={"scan_status": "Pending"},
				user="Administrator",
			)
		self.assertEqual(self.ids(json.loads(response.get_data(as_text=True))), {self.a_pending})

	def test_the_listing_is_audited_with_the_farmer(self):
		self.documents()
		self.assertTrue(
			frappe.db.exists(
				"Grievance Access Audit Event",
				{
					"action": audit.ACTION_VIEW_FARMER_DOCUMENTS,
					"scope_evaluated": f"farmer_id={self.farmer}",
					"user": "Administrator",
				},
			)
		)
