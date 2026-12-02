# Copyright (c) 2026, COSS - Centre for Open Societal Systems and Contributors
# See license.txt

"""STG-530: an optional farmer ID on a grievance, and one farmer's documents across grievances.

The farmer ID names the submitter, so it follows the identity rules: hidden wherever the name
is, and never a way to tie an anonymous case to a farmer for anyone but an administrator.
"""

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from oan_grievance_service.api.v1 import attachment
from oan_grievance_service.api.v1.grievance import list_grievances
from oan_grievance_service.services import audit
from oan_grievance_service.services import constants as C
from oan_grievance_service.services import ticket_number as tn
from oan_grievance_service.tests.fixtures import (
	a_grievance,
	a_leaf_area,
	a_submitter_type,
	a_user_with_role,
	discard_grievance,
	post_grievance,
)
from oan_grievance_service.tests.test_category_assignment import _keep_transaction


def _farmer_id():
	return f"FR-{frappe.generate_hash(length=8)}"


def _attach(grievance, file_name="evidence.pdf", scan_status="Clean", document_type=None):
	"""An attachment row on `grievance`. No object is stored: these tests read rows only."""
	mime_type = "image/jpeg" if file_name.endswith(".jpg") else "application/pdf"
	return (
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


def _anonymous(grievance):
	frappe.db.set_value("Grievance", grievance, "is_anonymous", 1)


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


class FarmerCasesTestCase(FrappeTestCase):
	"""Two cases of one farmer, one of another farmer, and an anonymous case of the first."""

	def setUp(self):
		frappe.set_user("Administrator")
		self.farmer = _farmer_id()
		self.case_a = a_grievance(farmer_id=self.farmer).name
		self.case_b = a_grievance(farmer_id=self.farmer).name
		self.case_other = a_grievance(farmer_id=_farmer_id()).name
		self.case_anon = a_grievance(farmer_id=self.farmer).name
		_anonymous(self.case_anon)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def an_officer_holding(self, *cases):
		officer = a_user_with_role(C.ROLE_OFFICER, "farmer-docs-officer")
		for case in cases:
			frappe.db.set_value("Grievance", case, "assigned_to", officer)
		return officer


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

	def test_the_farmer_id_is_hidden_with_the_name_of_an_anonymous_submitter(self):
		frappe.set_user(self.an_officer_holding(self.case_a, self.case_anon))
		items = self.listed()
		self.assertEqual(items[self.case_a]["farmer_id"], self.farmer)
		self.assertIsNone(items[self.case_anon]["farmer_id"])


class TestFarmerDocuments(FarmerCasesTestCase):
	def setUp(self):
		super().setUp()
		self.a_clean = _attach(self.case_a, "land.pdf", document_type="Land Certificate")
		self.a_pending = _attach(self.case_a, "photo.jpg", scan_status="Pending")
		self.b_clean = _attach(self.case_b, "receipt.pdf", document_type="Receipt")
		_attach(self.case_other, "someone-else.pdf")
		self.anon_clean = _attach(self.case_anon, "anonymous.pdf")

	def documents(self, **params):
		with _keep_transaction():
			return attachment.list_farmer_documents(farmer_id=self.farmer, **params)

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
		self.assertEqual(
			clean["ticket_number"], tn.display(frappe.db.get_value("Grievance", self.case_a, "ticket_number"))
		)
		self.assertEqual(clean["view_url"], f"/api/v1/attachments/{self.a_clean}/view")
		self.assertEqual(pending["scan_status"], "Pending")
		self.assertIsNone(pending["view_url"])

	def test_an_officer_sees_only_the_cases_they_may_read_and_no_anonymous_one(self):
		frappe.set_user(self.an_officer_holding(self.case_a, self.case_anon))
		self.assertEqual(self.ids(self.documents()), {self.a_clean, self.a_pending})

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
		self.assertEqual(len(self.ids(self.documents(from_date=today(), to_date=today()))), 4)
		self.assertEqual(self.ids(self.documents(to_date=add_days(today(), -1))), set())

	def test_a_reversed_date_range_is_refused(self):
		result = self.documents(from_date=today(), to_date=add_days(today(), -1))
		self.assertEqual(result["code"], "VALIDATION_ERROR", msg=result)

	def test_an_unknown_farmer_has_no_documents(self):
		with _keep_transaction():
			result = attachment.list_farmer_documents(farmer_id=_farmer_id())
		self.assertEqual(self.ids(result), set())
		self.assertEqual(result["data"]["pagination"]["total_count"], 0)

	def test_a_malformed_farmer_id_is_refused(self):
		with _keep_transaction():
			result = attachment.list_farmer_documents(farmer_id="bad id")
		self.assertEqual(result["code"], "VALIDATION_ERROR", msg=result)

	def test_a_submitter_may_not_list_a_farmers_documents(self):
		frappe.set_user(a_user_with_role(C.ROLE_SUBMITTER, "farmer-docs-submitter"))
		result = self.documents()
		self.assertEqual(result["code"], "PERMISSION_DENIED", msg=result)

	def test_the_rest_route_binds_the_farmer_from_the_path(self):
		import json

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
