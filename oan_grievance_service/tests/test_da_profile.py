# Copyright (c) 2026, COSS - Centre for Open Societal Systems and Contributors
# See license.txt

"""The DA register profile service (services.da_profile), on its own.

The registry is faked at the HTTP session (`da_profile._forwarded_session`), so the request
envelope and the response parsing run for real. The caller's IAM principal is what the auth
middleware leaves on frappe.local for a delegated token. The helpers here are shared with the
tests of the profile's callers.
"""

import json
import os
from unittest.mock import MagicMock, patch

import frappe
import requests
from frappe.tests.utils import FrappeTestCase

from oan_grievance_service.services import constants as C
from oan_grievance_service.services import da_profile
from oan_grievance_service.setup import site_settings
from oan_grievance_service.tests.fixtures import a_user_with_role

REGISTRY_URL = "https://staff-da-registry.test"


def _response(payload=None, status="SUCCESS", http=200, body=None):
	response = MagicMock(ok=200 <= http < 300, status_code=http, content=b"{}")
	if body is None:
		body = {
			"response_header": {"response_status": status, "response_error_message": "nope"},
			"response_body": {"response_payload": payload},
		}
	response.json.return_value = body
	return response


class FakeRegistry:
	"""The Staff API's search and get_subject_record over a list of records."""

	def __init__(self, *records, fail=None):
		self.records = list(records)
		self.fail = fail
		self.calls = []

	def post(self, url, json=None, timeout=None):
		body = json["request_body"]
		self.calls.append((url.rsplit("/", 1)[-1], body["request_payload"]))
		if self.fail:
			return self.fail(url)
		if url.endswith(da_profile.SEARCH_PATH):
			text = body["pagination_request"]["search_text"]
			hits = [r for r in self.records if text in r.get("functional_record_id", "")]
			# A search item carries the ids and the name, never the location or the contact.
			keep = ("internal_record_id", "functional_record_id", "record_name")
			return _response([{k: r.get(k) for k in keep} for r in hits])
		wanted = body["request_payload"]["subject_record_id"]
		return _response(next((r for r in self.records if r.get("internal_record_id") == wanted), None))

	def names(self):
		return [call for call, _payload in self.calls]


def a_record(da_id, woreda="", kebele="", region="", zone="", **extra):
	return {
		"internal_record_id": f"rec-{da_id}",
		"functional_record_id": da_id,
		"record_status": "ACTIVE",
		"region_code": region,
		"zone_code": zone,
		"woreda_code": woreda,
		"kebele_code": kebele,
		**extra,
	}


def a_chain(*places, prefixed=False, as_text=False):
	"""A geo_code_hierarchy_json value over (level, code) pairs, from the top. By default in the
	shape QA stores: a `country` entry first and bare codes as ids. `prefixed` gives the documented
	`<level>-<code>` ids; `as_text` the JSON text a column may hold."""
	hierarchy = [
		{
			"level": level,
			"level_id": f"l{depth}",
			"level_value_id": f"{level}-{code}" if prefixed else code,
		}
		for depth, (level, code) in enumerate(places)
	]
	chain = {
		"lowest_level_value_id": hierarchy[-1]["level_value_id"] if hierarchy else "",
		"hierarchy": hierarchy,
	}
	return json.dumps(chain) if as_text else chain


def a_qa_record(da_id, position, *places, **columns):
	"""A record as QA's DA register holds it: the bare lowest code as geo_lowest_level_value_id and
	the chain from the country down; the `<level>_code` columns as given."""
	chain = (("country", "ET"), *places) if places else ()
	return a_record(
		da_id,
		position=position,
		geo_lowest_level_value_id=places[-1][1] if places else "",
		geo_code_hierarchy_json=a_chain(*chain) if chain else None,
		**columns,
	)


class RegistryCase:
	"""Helpers shared by the profile tests and its callers': settings, the signed-in principal, the
	fake registry."""

	def _settings(self, **values):
		frappe.set_user("Administrator")
		doc = frappe.get_doc("Grievance Settings")
		old = {k: doc.get(k) for k in values}
		doc.update(values)
		doc.save(ignore_permissions=True)

		def restore():
			frappe.set_user("Administrator")
			again = frappe.get_doc("Grievance Settings")
			again.update(old)
			again.save(ignore_permissions=True)

		self.addCleanup(restore)

	def _registry(self, *records, fail=None):
		registry = FakeRegistry(*records, fail=fail)
		patcher = patch.object(da_profile, "_forwarded_session", return_value=registry)
		patcher.start()
		self.addCleanup(patcher.stop)
		return registry

	def _sign_in(self, user, kind="iam", roles=(), **claims):
		"""`user` signed in with a token of `kind` carrying `claims`. `roles` are oan-client roles:
		they must not change anything the profile says."""
		frappe.set_user(user)
		da_profile.forget(user)
		frappe.local.oan_auth_issuer_kind = kind
		frappe.local.oan_auth_claims = {
			"sub": f"sub-{user}",
			"client_roles": {"oan-client": list(roles)},
			**claims,
		}

	def _sign_out(self):
		frappe.local.oan_auth_issuer_kind = None
		frappe.local.oan_auth_claims = None


SELAM = a_record(
	"DA-5187236562",
	woreda="ET010101",
	kebele="ET010101101001",
	region="ET01",
	zone="ET0101",
	record_name="Selam Tesfaye Gebru",
	first_name="Selam",
	middle_name="Tesfaye",
	last_name="Gebru",
	email="selam.9921@example.org",
	mobile_number="0913919921",
	position="DEVELOPMENT_AGENT",
	reports_to="DA-4071727521",
	geo_lowest_level_value_id="kebele-ET010101101001",
)


class TestDaProfile(RegistryCase, FrappeTestCase):
	"""get_profile: the record, the cache and the failure rules every caller inherits."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.user = a_user_with_role(C.ROLE_OFFICER, "daprofile")

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		frappe.delete_doc("User", cls.user, force=True, ignore_permissions=True)
		super().tearDownClass()

	def setUp(self):
		frappe.set_user("Administrator")
		self._settings(da_registry_url=REGISTRY_URL)
		self.addCleanup(self._sign_out)
		self.addCleanup(da_profile.forget, self.user)

	# The profile
	# -----------

	def test_a_profile_carries_the_person_of_the_record(self):
		self._registry(SELAM)
		self._sign_in(self.user, da_record_id="rec-DA-5187236562")
		profile = da_profile.get_profile()
		self.assertEqual(
			(profile.record_id, profile.da_id, profile.full_name, profile.first_name, profile.last_name),
			("rec-DA-5187236562", "DA-5187236562", "Selam Tesfaye Gebru", "Selam", "Gebru"),
		)
		self.assertEqual(
			(profile.email, profile.phone, profile.position, profile.reports_to),
			("selam.9921@example.org", "0913919921", "DEVELOPMENT_AGENT", "DA-4071727521"),
		)
		self.assertTrue(profile.active)
		self.assertEqual(
			profile.location,
			da_profile.Location(region="ET01", zone="ET0101", woreda="ET010101", kebele="ET010101101001"),
		)
		self.assertEqual(profile.scope(), (da_profile.KEBELE, "ET010101101001"))

	def test_a_da_id_is_searched_then_its_record_opened(self):
		registry = self._registry(SELAM, a_record("DA-51872365620"))
		self._sign_in(self.user, da_id="DA-5187236562")
		self.assertEqual(da_profile.get_profile().email, "selam.9921@example.org")
		self.assertEqual(registry.names(), ["search_in_a_register", "get_subject_record"])
		self.assertEqual(registry.calls[1][1]["subject_record_id"], "rec-DA-5187236562")

	def test_the_da_id_of_the_user_is_used_without_a_claim(self):
		self._registry(SELAM)
		frappe.db.set_value("User", self.user, da_profile.DA_ID_FIELD, "DA-5187236562")
		self.addCleanup(frappe.db.set_value, "User", self.user, da_profile.DA_ID_FIELD, None)
		self._sign_in(self.user)
		self.assertTrue(da_profile.has_identity(self.user))
		self.assertEqual(da_profile.get_profile().da_id, "DA-5187236562")

	def test_the_full_name_falls_back_to_the_name_parts(self):
		record = {**SELAM, "record_name": ""}
		self.assertEqual(da_profile.profile_from_record(record).full_name, "Selam Tesfaye Gebru")

	def test_reports_to_in_the_widget_shape_is_read(self):
		record = {**SELAM, "reports_to": {"value": "DA-1", "reason": "on leave"}}
		self.assertEqual(da_profile.profile_from_record(record).reports_to, "DA-1")

	def test_an_inactive_record_is_a_profile_without_a_scope(self):
		self._registry({**SELAM, "record_status": "INACTIVE"})
		self._sign_in(self.user, da_record_id="rec-DA-5187236562")
		profile = da_profile.get_profile()
		self.assertEqual((profile.status, profile.active), ("INACTIVE", False))
		self.assertIsNone(profile.scope())

	def test_a_record_without_a_location_has_no_scope(self):
		profile = da_profile.profile_from_record(a_record("DA-1", region="ET01", position="ADMIN"))
		self.assertTrue(profile.active)
		self.assertIsNone(profile.scope())

	def test_no_identity_no_record_and_no_exact_match_are_none(self):
		registry = self._registry(a_record("DA-12"))
		self._sign_in(self.user)
		self.assertFalse(da_profile.has_identity(self.user))
		self.assertIsNone(da_profile.get_profile())
		self.assertEqual(registry.calls, [])
		self._sign_in(self.user, da_id="DA-1")  # DA-12 holds "DA-1", but is someone else
		self.assertIsNone(da_profile.get_profile())
		self._sign_in(self.user, da_record_id="rec-nobody")
		self.assertIsNone(da_profile.get_profile())

	def test_claims_of_a_local_token_do_not_count(self):
		self._sign_in(self.user, kind="local", da_id="DA-1", da_record_id="rec-DA-1")
		self.assertFalse(da_profile.has_identity(self.user))

	# Cache and failures
	# ------------------

	def test_a_profile_is_cached_per_user_until_forgotten(self):
		registry = self._registry(SELAM)
		self._sign_in(self.user, da_record_id="rec-DA-5187236562")
		first = da_profile.get_profile()
		self.assertEqual(da_profile.get_profile(), first)
		self.assertEqual(len(registry.calls), 1)
		da_profile.forget(self.user)
		da_profile.get_profile()
		self.assertEqual(len(registry.calls), 2)

	def test_a_cache_entry_of_another_shape_is_read_again(self):
		registry = self._registry(SELAM)
		self._sign_in(self.user, da_record_id="rec-DA-5187236562")
		frappe.cache.set_value(f"{da_profile.CACHE_PREFIX}{self.user}", {"region": "ET01"})
		self.assertEqual(da_profile.get_profile().da_id, "DA-5187236562")
		self.assertEqual(len(registry.calls), 1)

	def test_a_missing_record_is_not_cached(self):
		registry = self._registry()
		self._sign_in(self.user, da_record_id="rec-DA-5187236562")
		self.assertIsNone(da_profile.get_profile())
		registry.records.append(SELAM)
		frappe.set_user(self.user)
		self.assertEqual(da_profile.get_profile().da_id, "DA-5187236562")

	def test_a_failure_raises_and_is_not_cached(self):
		def down(url):
			raise requests.ConnectionError("down")

		registry = self._registry(SELAM, fail=down)
		self._sign_in(self.user, da_record_id="rec-DA-5187236562")
		with self.assertRaises(da_profile.RegistryUnavailable):
			da_profile.get_profile()
		registry.fail = None
		self.assertEqual(da_profile.get_profile().da_id, "DA-5187236562")

	def test_registry_errors_raise(self):
		for fail in (
			lambda url: _response(status="ERROR"),
			lambda url: _response(http=500),
			lambda url: _response(http=403),
			lambda url: _response(body=["not", "an", "object"]),
		):
			with self.subTest(fail=fail):
				self._registry(SELAM, fail=fail)
				self._sign_in(self.user, da_record_id="rec-DA-5187236562")
				with self.assertRaises(da_profile.RegistryUnavailable):
					da_profile.get_profile()

	def test_an_unconfigured_registry_raises_without_a_call(self):
		self._settings(da_registry_url="")
		registry = self._registry(SELAM)
		self._sign_in(self.user, da_record_id="rec-DA-5187236562")
		with self.assertRaises(da_profile.RegistryUnavailable):
			da_profile.get_profile()
		self.assertEqual(registry.calls, [])

	def test_a_blank_register_id_reads_as_the_default(self):
		self._settings(da_register_id="")
		self.assertEqual(da_profile.settings().register_id, da_profile.DEFAULT_REGISTER_ID)


class TestDaProfileClient(RegistryCase, FrappeTestCase):
	"""The Staff API client: the session, the envelope and the location fields."""

	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(self._sign_out)

	def test_the_lowest_geo_id_fills_a_missing_code(self):
		loc = da_profile._location_of({"geo_lowest_level_value_id": "kebele-ET010101101001"})
		self.assertEqual(loc, da_profile.Location(kebele="ET010101101001"))
		loc = da_profile._location_of({"geo_lowest_level_value_id": "woreda-ET010101"})
		self.assertEqual(loc, da_profile.Location(woreda="ET010101"))
		loc = da_profile._location_of({"geo_lowest_level_value_id": "zone-ET0101"})
		self.assertEqual(loc, da_profile.Location(zone="ET0101"))

	def test_a_woreda_is_never_derived_from_a_kebele_code(self):
		loc = da_profile._location_of({"kebele_code": "ET010101101001"})
		self.assertEqual(loc.woreda, "")

	def test_the_geo_id_wins_over_the_codes(self):
		loc = da_profile._location_of(
			{"woreda_code": "ET01", "kebele_code": "K1", "geo_lowest_level_value_id": "kebele-K2"}
		)
		self.assertEqual((loc.woreda, loc.kebele), ("ET01", "K2"))
		loc = da_profile._location_of(
			{"woreda_code": "W1", "kebele_code": "K1", "geo_lowest_level_value_id": "woreda-W1"}
		)
		self.assertEqual(loc.lowest(), (da_profile.WOREDA, "W1"))

	# The QA shape: bare ids and the location chain
	# ---------------------------------------------

	def test_the_chain_gives_the_level_of_each_position_on_qa(self):
		for record, expected in (
			(
				a_qa_record(
					"DA-1",
					"DEVELOPMENT_AGENT",
					("region", "ET01"),
					("zone", "ET0101"),
					("woreda", "ET010101"),
					("kebele", "10101888011"),
					woreda="ET010101",
					kebele="10101888011",
				),
				(da_profile.KEBELE, "10101888011"),
			),
			(
				a_qa_record(
					"DA-2",
					"SUPERVISOR",
					("region", "ET04"),
					("zone", "ET0410"),
					("woreda", "ET041006"),
					woreda="ET041006",
				),
				(da_profile.WOREDA, "ET041006"),
			),
			(
				# No zone_code column: only the id and the chain carry the Zone.
				a_qa_record("DA-3", "EXECUTIVE_OFFICER", ("region", "ET01"), ("zone", "ET0101")),
				(da_profile.ZONE, "ET0101"),
			),
			(a_qa_record("DA-4", "ADMIN"), None),
			(a_qa_record("DA-5", "COMMUNICATION_OFFICER"), None),
		):
			with self.subTest(position=record["position"]):
				self.assertEqual(da_profile.profile_from_record(record).scope(), expected)

	def test_the_chain_is_read_whole(self):
		loc = da_profile._location_of(
			a_qa_record("DA-1", "SUPERVISOR", ("region", "ET04"), ("zone", "ET0410"), ("woreda", "ET041006"))
		)
		self.assertEqual(loc, da_profile.Location(region="ET04", zone="ET0410", woreda="ET041006"))

	def test_the_chain_as_json_text_and_with_prefixed_ids_is_read(self):
		places = (("country", "ET"), ("region", "ET01"), ("zone", "ET0101"), ("woreda", "ET010101"))
		for chain in (a_chain(*places, as_text=True), a_chain(*places, prefixed=True)):
			with self.subTest(chain=chain):
				loc = da_profile._location_of({"geo_code_hierarchy_json": chain})
				self.assertEqual(loc.lowest(), (da_profile.WOREDA, "ET010101"))

	def test_the_chain_wins_over_the_id_and_the_columns(self):
		record = {
			"geo_code_hierarchy_json": a_chain(("country", "ET"), ("region", "ET04"), ("woreda", "ET041006")),
			"geo_lowest_level_value_id": "kebele-K9",
			"kebele_code": "K9",
		}
		self.assertEqual(da_profile._location_of(record).lowest(), (da_profile.WOREDA, "ET041006"))

	def test_a_chain_of_nothing_it_knows_falls_back(self):
		for chain in (a_chain(("country", "ET")), "not json", {"hierarchy": "x"}, {"hierarchy": [1, None]}):
			with self.subTest(chain=chain):
				record = {"geo_code_hierarchy_json": chain, "woreda_code": "W1"}
				self.assertEqual(da_profile._location_of(record).lowest(), (da_profile.WOREDA, "W1"))

	def test_without_a_chain_a_bare_id_takes_the_level_of_its_column(self):
		record = {"geo_lowest_level_value_id": "ET041006", "woreda_code": "ET041006", "kebele_code": "K1"}
		self.assertEqual(da_profile._location_of(record).lowest(), (da_profile.WOREDA, "ET041006"))
		# A bare id no column holds cannot be placed: it is left out, never guessed.
		record = {"geo_lowest_level_value_id": "ET0101"}
		self.assertIsNone(da_profile._location_of(record).lowest())

	def test_without_a_geo_id_the_deepest_code_is_the_lowest_level(self):
		loc = da_profile._location_of({"zone_code": "Z", "woreda_code": "W", "kebele_code": ""})
		self.assertEqual(loc.lowest(), (da_profile.WOREDA, "W"))
		self.assertIsNone(da_profile._location_of({"region_code": "R"}).lowest())

	def test_the_session_forwards_the_bearer_token_with_a_csrf_pair(self):
		request = MagicMock(headers={"Authorization": "Bearer tok-1"}, cookies={})
		with patch.object(frappe.local, "request", request, create=True):
			session = da_profile._forwarded_session()
		self.assertEqual(session.headers["Authorization"], "Bearer tok-1")
		self.assertEqual(session.headers["X-CSRF-Token"], session.cookies.get("X-CSRF-Token"))

	def test_the_session_takes_the_access_cookie_of_any_login_option(self):
		request = MagicMock(headers={}, cookies={"staff_X-Access-Token": "tok-2"})
		with patch.object(frappe.local, "request", request, create=True):
			self.assertEqual(da_profile._forwarded_session().headers["Authorization"], "Bearer tok-2")

	def test_no_token_is_unavailable(self):
		with patch.object(frappe.local, "request", MagicMock(headers={}, cookies={}), create=True):
			with self.assertRaises(da_profile.RegistryUnavailable):
				da_profile._forwarded_session()

	def test_the_envelope_carries_the_payload_and_pagination(self):
		session = MagicMock()
		session.post.return_value = _response(["x"])
		self.assertEqual(da_profile._post(session, "https://r/x", {"a": 1}, {"search_text": "DA-1"}), ["x"])
		body = session.post.call_args.kwargs["json"]["request_body"]
		self.assertEqual(body["request_payload"], {"a": 1})
		self.assertEqual(body["pagination_request"]["search_text"], "DA-1")
		self.assertEqual(body["pagination_request"]["page_size"], 20)

	def test_a_non_json_answer_is_unavailable(self):
		session = MagicMock()
		response = _response()
		response.json.side_effect = ValueError("not json")
		session.post.return_value = response
		with self.assertRaises(da_profile.RegistryUnavailable):
			da_profile._post(session, "https://r/x", {})

	def test_the_site_settings_job_writes_the_da_registry_fields(self):
		self._settings(da_registry_url="", da_register_id=da_profile.DEFAULT_REGISTER_ID)
		values = {"da_registry_url": REGISTRY_URL, "da_register_id": "other-register"}
		with patch.dict(os.environ, {site_settings.DA_REGISTRY_ENV: json.dumps(values)}):
			site_settings.sync_da_registry()
		doc = frappe.get_doc("Grievance Settings")
		self.assertEqual((doc.da_registry_url, doc.da_register_id), (REGISTRY_URL, "other-register"))

	def test_the_site_settings_job_refuses_an_unknown_field(self):
		for field in ("nope", "iam_client_name"):
			with self.subTest(field=field):
				with patch.dict(os.environ, {site_settings.DA_REGISTRY_ENV: json.dumps({field: 1})}):
					with self.assertRaises(frappe.ValidationError):
						site_settings.sync_da_registry()
