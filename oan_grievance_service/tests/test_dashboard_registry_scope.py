# Copyright (c) 2026, COSS - Centre for Open Societal Systems and Contributors
# See license.txt

"""STG-540: GET /v1/charts scoped by the caller's own record in the DA registry.

A caller with a DA-ID reads the lowest level of their record's Work location, which the registry
stores as deep as their position allows; no IAM role name is read.

The registry is faked at the HTTP session (`da_registry._forwarded_session`), so the request
envelope and the response parsing run for real. The caller's IAM principal is what the auth
middleware leaves on frappe.local for a delegated token.
"""

import json
import os
from datetime import timedelta
from unittest.mock import MagicMock, patch

import frappe
import requests
from frappe.tests.utils import FrappeTestCase
from frappe.utils import getdate

from oan_grievance_service.api.v1 import charts as charts_api
from oan_grievance_service.services import constants as C
from oan_grievance_service.services import da_registry, dashboard, dashboard_rollup
from oan_grievance_service.setup import site_settings
from oan_grievance_service.tests.fixtures import a_user_with_role
from oan_grievance_service.tests.test_dashboard_admin_level import AdminLevelFixture

LEVEL_CHART = "grvByAdminLevel"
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
		if url.endswith(da_registry.SEARCH_PATH):
			text = body["pagination_request"]["search_text"]
			return _response([r for r in self.records if text in r.get("functional_record_id", "")])
		wanted = body["request_payload"]["subject_record_id"]
		return _response(next((r for r in self.records if r.get("internal_record_id") == wanted), None))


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


class RegistryCase:
	"""Helpers shared by the classes below: settings, the signed-in principal, the fake registry."""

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
		patcher = patch.object(da_registry, "_forwarded_session", return_value=registry)
		patcher.start()
		self.addCleanup(patcher.stop)
		return registry

	def _sign_in(self, user, kind="iam", roles=(), **claims):
		"""`user` signed in with a token of `kind` carrying `claims`. `roles` are oan-client roles:
		they must not change the scope."""
		frappe.set_user(user)
		frappe.cache.delete_value(f"grievance:da_location:{user}")
		frappe.local.oan_auth_issuer_kind = kind
		frappe.local.oan_auth_claims = {
			"sub": f"sub-{user}",
			"client_roles": {"oan-client": list(roles)},
			**claims,
		}

	def _sign_out(self):
		frappe.local.oan_auth_issuer_kind = None
		frappe.local.oan_auth_claims = None


class TestChartsRegistryScope(RegistryCase, AdminLevelFixture):
	"""Country > Region R > Zone Z > Woreda W1 (Kebele K1: 3 cases) and Woreda W2 (Kebele K2: 1)."""

	def setUp(self):
		super().setUp()
		self._settings(da_registry_url=REGISTRY_URL)
		self.addCleanup(self._sign_out)
		self.addCleanup(frappe.db.set_value, "User", self.officers[2], da_registry.DA_ID_FIELD, None)

	def _charts(self, charts=f"{LEVEL_CHART},grvKpis", **params):
		frappe.local.response = frappe._dict()
		res = charts_api.get_charts(charts=charts, **params)
		self.assertEqual(res["status"], "success", res)
		return res

	@staticmethod
	def _levels(res):
		return [(r["level"], r["code"], r["count"]) for r in res["data"][LEVEL_CHART]]

	@staticmethod
	def _total(res):
		return next(r["value"] for r in res["data"]["grvKpis"] if r["metric"] == "total")

	# Admin bypass
	# ------------

	def test_a_grievance_admin_is_not_scoped_and_the_registry_is_not_asked(self):
		registry = self._registry(a_record("DA-1", woreda=self.w1_code))
		admin = a_user_with_role(C.ROLE_ADMIN, "gadmin")
		self.addCleanup(frappe.delete_doc, "User", admin, force=True, ignore_permissions=True)
		self._sign_in(admin, da_id="DA-1")
		res = self._charts(assigned_dept=",".join(self.mine))
		levels = {level for level, _code, _n in self._levels(res)}
		self.assertEqual(levels, set(dashboard.DEFAULT_LEVELS))
		self.assertEqual(self._total(res), 4)
		self.assertEqual(res["meta"]["unavailable"], {})
		self.assertEqual(registry.calls, [])

	# The record's depth decides the level
	# ------------------------------------

	def test_a_record_down_to_a_woreda_reads_only_that_woreda(self):
		"""A supervisor: the registry stores their Work location down to the Woreda."""
		registry = self._registry(
			a_record(
				"DA-1",
				woreda=self.w1_code,
				region=self.region_code,
				geo_lowest_level_value_id=f"woreda-{self.w1_code}",
			)
		)
		self._sign_in(self.officers[0], da_id="DA-1")
		res = self._charts()
		self.assertEqual(self._levels(res), [("woreda", self.w1_code, 3)])
		self.assertEqual(self._total(res), 3)
		self.assertEqual(res["meta"]["unavailable"], {})
		self.assertEqual([call for call, _payload in registry.calls], ["search_in_a_register"])

	def test_a_woreda_scope_reads_its_kebeles_on_request(self):
		self._registry(a_record("DA-1", woreda=self.w2_code))
		self._sign_in(self.officers[0], da_id="DA-1")
		res = self._charts(charts=LEVEL_CHART, level="region,woreda,kebele")
		self.assertEqual(self._levels(res), [("woreda", self.w2_code, 1), ("kebele", self.k2_code, 1)])

	def test_a_record_down_to_a_kebele_reads_only_that_kebele(self):
		"""A development agent or senior DA: down to the Kebele."""
		self._registry(
			a_record(
				"DA-2",
				woreda=self.w1_code,
				kebele=self.k1_code,
				geo_lowest_level_value_id=f"kebele-{self.k1_code}",
			)
		)
		self._sign_in(self.officers[1], da_id="DA-2")
		res = self._charts()
		self.assertEqual(self._levels(res), [("kebele", self.k1_code, 3)])
		self.assertEqual(self._total(res), 3)
		self.assertEqual(self._levels(self._charts(charts=LEVEL_CHART, level="woreda")), [])

	def test_a_record_down_to_a_zone_reads_the_woredas_of_that_zone(self):
		"""An executive officer: down to the Zone, which no rollup keeps, so its Woredas."""
		self._registry(
			a_record("DA-3", zone=self.zone_code, geo_lowest_level_value_id=f"zone-{self.zone_code}")
		)
		self._sign_in(self.officers[0], da_id="DA-3")
		res = self._charts()
		self.assertEqual(self._levels(res), [("woreda", self.w1_code, 3), ("woreda", self.w2_code, 1)])
		self.assertEqual(self._total(res), 4)
		self.assertEqual(res["meta"]["unavailable"], {})

	def test_the_geo_id_decides_the_depth_over_a_deeper_code(self):
		"""A supervisor's record never has a Kebele; a stray kebele_code is not read."""
		self._registry(
			a_record(
				"DA-1",
				woreda=self.w1_code,
				kebele=self.k1_code,
				geo_lowest_level_value_id=f"woreda-{self.w1_code}",
			)
		)
		self._sign_in(self.officers[0], da_id="DA-1")
		self.assertEqual(self._levels(self._charts()), [("woreda", self.w1_code, 3)])

	def test_iam_client_roles_do_not_change_the_scope(self):
		self._registry(a_record("DA-1", woreda=self.w1_code, kebele=self.k1_code))
		for roles in ((), ("Supervisor",), ("OAN Administrator",), ("Supervisor", "OAN Administrator")):
			with self.subTest(roles=roles):
				self._sign_in(self.officers[0], roles=roles, da_id="DA-1")
				self.assertEqual(self._levels(self._charts()), [("kebele", self.k1_code, 3)])

	def test_every_public_chart_builds_under_a_registry_scope(self):
		for record in (
			a_record("DA-1", woreda=self.w1_code, kebele=self.k1_code),
			a_record("DA-1", woreda=self.w1_code),
			a_record("DA-1", zone=self.zone_code),
		):
			with self.subTest(record=record):
				self._registry(record)
				self._sign_in(self.officers[0], da_id="DA-1")
				res = self._charts(charts=",".join(dashboard.PUBLIC_CHARTS))
				self.assertEqual(res["meta"]["errors"], {})

	def test_the_registry_scope_replaces_the_desks(self):
		"""A desk on W2 does not widen a caller of W1, nor does it narrow them."""
		self._desk(self.officers[0], area=self.w2, department=self.d1)
		self._registry(a_record("DA-1", woreda=self.w1_code))
		self._sign_in(self.officers[0], da_id="DA-1")
		self.assertEqual(self._levels(self._charts()), [("woreda", self.w1_code, 3)])

	def test_the_record_id_claim_opens_the_record_directly(self):
		registry = self._registry(a_record("DA-4", woreda=self.w2_code))
		self._sign_in(self.officers[0], da_record_id="rec-DA-4")
		self.assertEqual(self._levels(self._charts()), [("woreda", self.w2_code, 1)])
		((call, payload),) = registry.calls
		self.assertEqual(call, "get_subject_record")
		self.assertEqual(payload["subject_record_id"], "rec-DA-4")
		self.assertEqual(payload["subject_register_id"], da_registry.DEFAULT_REGISTER_ID)

	def test_the_da_id_of_the_user_record_is_used_without_a_claim(self):
		self._registry(a_record("DA-5", woreda=self.w1_code))
		frappe.db.set_value("User", self.officers[2], da_registry.DA_ID_FIELD, "DA-5")
		self._sign_in(self.officers[2])
		self.assertEqual(self._levels(self._charts()), [("woreda", self.w1_code, 3)])

	def test_a_search_item_without_codes_is_opened_for_them(self):
		item = a_record("DA-6")
		full = a_record("DA-6", woreda=self.w2_code)
		registry = FakeRegistry(full)
		registry.post = MagicMock(side_effect=[_response([item]), _response(full)])
		patcher = patch.object(da_registry, "_forwarded_session", return_value=registry)
		patcher.start()
		self.addCleanup(patcher.stop)
		self._sign_in(self.officers[0], da_id="DA-6")
		self.assertEqual(self._levels(self._charts()), [("woreda", self.w2_code, 1)])

	# Who is scoped by the registry
	# -----------------------------

	def test_a_caller_without_a_da_id_keeps_their_desks(self):
		self._desk(self.officers[0], area=self.w2, department=self.d1)
		registry = self._registry(a_record("DA-1", woreda=self.w1_code))
		self._sign_in(self.officers[0], roles=("Supervisor",))
		res = self._charts()
		self.assertEqual(self._levels(res), [("woreda", self.w2_code, 1)])
		self.assertEqual(res["meta"]["unavailable"], {})
		self.assertEqual(registry.calls, [])

	def test_claims_of_a_local_token_do_not_count(self):
		self._sign_in(self.officers[0], kind="local", da_id="DA-1", da_record_id="rec-DA-1")
		self.assertFalse(da_registry.has_identity(self.officers[0]))

	def test_a_blank_register_id_reads_as_the_default(self):
		self._settings(da_register_id="")
		self.assertEqual(da_registry.settings().register_id, da_registry.DEFAULT_REGISTER_ID)

	# Missing or unreachable registry: never wider
	# --------------------------------------------

	def _assert_denied(self, res, reason):
		self.assertEqual(self._levels(res), [])
		self.assertEqual(self._total(res), 0)
		self.assertEqual(res["meta"]["unavailable"], {LEVEL_CHART: reason, "grvKpis": reason})

	def test_a_caller_with_no_record_reads_nothing(self):
		self._registry()
		self._sign_in(self.officers[0], da_id="DA-404")
		self._assert_denied(self._charts(), dashboard.NO_LOCATION)

	def test_a_partial_da_id_match_is_someone_else(self):
		self._registry(a_record("DA-12", woreda=self.w1_code))
		self._sign_in(self.officers[0], da_id="DA-1")
		self._assert_denied(self._charts(), dashboard.NO_LOCATION)

	def test_an_inactive_record_reads_nothing(self):
		self._registry(a_record("DA-1", woreda=self.w1_code, record_status="INACTIVE"))
		self._sign_in(self.officers[0], da_id="DA-1")
		self._assert_denied(self._charts(), dashboard.NO_LOCATION)

	def test_a_record_without_a_work_location_reads_nothing(self):
		"""ADMIN and COMMUNICATION_OFFICER: no Work location, whatever their IAM roles."""
		self._registry(a_record("DA-1", region=self.region_code))
		self._sign_in(self.officers[0], roles=("OAN Administrator", "Supervisor"), da_id="DA-1")
		self._assert_denied(self._charts(), dashboard.NO_LOCATION)

	def test_a_zone_the_area_tree_lacks_reads_nothing(self):
		self._registry(a_record("DA-1", zone="ET9999"))
		self._sign_in(self.officers[0], da_id="DA-1")
		self._assert_denied(self._charts(), dashboard.NO_LOCATION)

	def test_an_unreachable_registry_reads_nothing_and_is_asked_again(self):
		def down(url):
			raise requests.ConnectionError("down")

		registry = self._registry(a_record("DA-1", woreda=self.w1_code), fail=down)
		self._sign_in(self.officers[0], da_id="DA-1")
		self._assert_denied(self._charts(), dashboard.REGISTRY_UNAVAILABLE)
		registry.fail = None
		self.assertEqual(self._levels(self._charts()), [("woreda", self.w1_code, 3)])

	def test_a_registry_error_reads_nothing(self):
		for fail in (
			lambda url: _response(status="ERROR"),
			lambda url: _response(http=500),
			lambda url: _response(http=403),
			lambda url: _response(body=["not", "an", "object"]),
		):
			with self.subTest(fail=fail):
				self._registry(a_record("DA-1", woreda=self.w1_code), fail=fail)
				self._sign_in(self.officers[0], da_id="DA-1")
				self._assert_denied(self._charts(), dashboard.REGISTRY_UNAVAILABLE)

	def test_an_unconfigured_registry_reads_nothing(self):
		self._settings(da_registry_url="")
		registry = self._registry(a_record("DA-1", woreda=self.w1_code))
		self._sign_in(self.officers[0], da_id="DA-1")
		self._assert_denied(self._charts(), dashboard.REGISTRY_UNAVAILABLE)
		self.assertEqual(registry.calls, [])

	def test_a_caller_without_a_token_reads_nothing(self):
		"""The real session builder: no bearer header and no access cookie."""
		self._sign_in(self.officers[0], da_id="DA-1")
		with patch.object(frappe.local, "request", MagicMock(headers={}, cookies={}), create=True):
			self._assert_denied(self._charts(), dashboard.REGISTRY_UNAVAILABLE)

	# Caching
	# -------

	def test_callers_of_two_woredas_never_share_a_cached_chart(self):
		self._registry(a_record("DA-1", woreda=self.w1_code), a_record("DA-2", woreda=self.w2_code))
		self._sign_in(self.officers[0], da_id="DA-1")
		self.assertEqual(self._levels(self._charts()), [("woreda", self.w1_code, 3)])
		self._sign_in(self.officers[1], da_id="DA-2")
		self.assertEqual(self._levels(self._charts()), [("woreda", self.w2_code, 1)])
		self._sign_in(self.officers[0], da_id="DA-1")
		self.assertEqual(self._levels(self._charts()), [("woreda", self.w1_code, 3)])

	def test_a_kebele_its_woreda_and_its_zone_never_share_a_cached_chart(self):
		self._registry(a_record("DA-1", kebele=self.k1_code), a_record("DA-2", woreda=self.w1_code))
		for user, da_id in ((self.officers[0], "DA-1"), (self.officers[1], "DA-2")):
			self._sign_in(user, da_id=da_id)
			self.assertEqual(
				self._levels(self._charts(charts=LEVEL_CHART, level="kebele")),
				[("kebele", self.k1_code, 3)],  # same counts, ...
			)
		scopes = [
			dashboard.registry_scope(da_registry.Location(kebele=self.k1_code)),
			dashboard.registry_scope(da_registry.Location(woreda=self.w1_code)),
			dashboard.registry_scope(da_registry.Location(zone=self.zone_code)),
		]
		self.assertEqual(len({repr(s) for s in scopes}), 3)  # ... but three scopes, three entries

	def test_a_location_is_cached_per_user(self):
		registry = self._registry(a_record("DA-1", woreda=self.w1_code))
		self._sign_in(self.officers[0], da_id="DA-1")
		self._charts()
		frappe.set_user(self.officers[0])
		self._charts()
		self.assertEqual(len(registry.calls), 1)
		self._sign_in(self.officers[1], da_id="DA-1")
		self._charts()
		self.assertEqual(len(registry.calls), 2)

	# The scope of a location
	# -----------------------

	def test_registry_scope_takes_the_lowest_level(self):
		(clause,) = dashboard.registry_scope(da_registry.Location(region="R", woreda="W", kebele="K"))
		self.assertEqual((clause.kebeles, clause.level), (("K",), dashboard.LEVEL_KEBELE))
		(clause,) = dashboard.registry_scope(da_registry.Location(region="R", woreda="W"))
		self.assertEqual(
			(clause.woredas, clause.kebeles, clause.level), (("W",), None, dashboard.LEVEL_WOREDA)
		)
		(clause,) = dashboard.registry_scope(da_registry.Location(zone=self.zone_code))
		self.assertEqual(
			(clause.woredas, clause.level),
			(tuple(sorted((self.w1_code, self.w2_code))), dashboard.LEVEL_WOREDA),
		)
		self.assertEqual(dashboard.registry_scope(da_registry.Location(region="R")), ())
		self.assertEqual(dashboard.registry_scope(None), ())


class TestRegistryClient(RegistryCase, FrappeTestCase):
	"""The Staff API client on its own: the session, the envelope and the location fields."""

	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(self._sign_out)

	def test_the_lowest_geo_id_fills_a_missing_code(self):
		loc = da_registry._location_of({"geo_lowest_level_value_id": "kebele-ET010101101001"})
		self.assertEqual(loc, da_registry.Location(kebele="ET010101101001"))
		loc = da_registry._location_of({"geo_lowest_level_value_id": "woreda-ET010101"})
		self.assertEqual(loc, da_registry.Location(woreda="ET010101"))
		loc = da_registry._location_of({"geo_lowest_level_value_id": "zone-ET0101"})
		self.assertEqual(loc, da_registry.Location(zone="ET0101"))

	def test_a_woreda_is_never_derived_from_a_kebele_code(self):
		loc = da_registry._location_of({"kebele_code": "ET010101101001"})
		self.assertEqual(loc.woreda, "")

	def test_the_geo_id_wins_over_the_codes(self):
		loc = da_registry._location_of(
			{"woreda_code": "ET01", "kebele_code": "K1", "geo_lowest_level_value_id": "kebele-K2"}
		)
		self.assertEqual((loc.woreda, loc.kebele), ("ET01", "K2"))
		loc = da_registry._location_of(
			{"woreda_code": "W1", "kebele_code": "K1", "geo_lowest_level_value_id": "woreda-W1"}
		)
		self.assertEqual(loc.lowest(), (da_registry.WOREDA, "W1"))

	def test_without_a_geo_id_the_deepest_code_is_the_lowest_level(self):
		loc = da_registry._location_of({"zone_code": "Z", "woreda_code": "W", "kebele_code": ""})
		self.assertEqual(loc.lowest(), (da_registry.WOREDA, "W"))
		self.assertIsNone(da_registry._location_of({"region_code": "R"}).lowest())

	def test_the_session_forwards_the_bearer_token_with_a_csrf_pair(self):
		request = MagicMock(headers={"Authorization": "Bearer tok-1"}, cookies={})
		with patch.object(frappe.local, "request", request, create=True):
			session = da_registry._forwarded_session()
		self.assertEqual(session.headers["Authorization"], "Bearer tok-1")
		self.assertEqual(session.headers["X-CSRF-Token"], session.cookies.get("X-CSRF-Token"))

	def test_the_session_takes_the_access_cookie_of_any_login_option(self):
		request = MagicMock(headers={}, cookies={"staff_X-Access-Token": "tok-2"})
		with patch.object(frappe.local, "request", request, create=True):
			self.assertEqual(da_registry._forwarded_session().headers["Authorization"], "Bearer tok-2")

	def test_the_envelope_carries_the_payload_and_pagination(self):
		session = MagicMock()
		session.post.return_value = _response(["x"])
		self.assertEqual(da_registry._post(session, "https://r/x", {"a": 1}, {"search_text": "DA-1"}), ["x"])
		body = session.post.call_args.kwargs["json"]["request_body"]
		self.assertEqual(body["request_payload"], {"a": 1})
		self.assertEqual(body["pagination_request"]["search_text"], "DA-1")
		self.assertEqual(body["pagination_request"]["page_size"], 20)

	def test_a_non_json_answer_is_unavailable(self):
		session = MagicMock()
		response = _response()
		response.json.side_effect = ValueError("not json")
		session.post.return_value = response
		with self.assertRaises(da_registry.RegistryUnavailable):
			da_registry._post(session, "https://r/x", {})

	def test_the_site_settings_job_writes_the_da_registry_fields(self):
		self._settings(da_registry_url="", da_register_id=da_registry.DEFAULT_REGISTER_ID)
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


class TestLocationHistory(FrappeTestCase):
	"""A past day's snapshot has no Kebele, and none before the Woreda column existed."""

	def setUp(self):
		frappe.set_user("Administrator")
		self.today = getdate()
		key = dashboard_rollup.WOREDA_HISTORY_DEFAULT
		old = frappe.db.get_default(key)

		def restore():
			if old:
				frappe.db.set_default(key, old)
			else:
				frappe.defaults.clear_default(key, parent="__default")

		self.addCleanup(restore)
		frappe.db.set_default(key, str(self.today - timedelta(days=10)))

	def _day(self, scope, days_ago):
		ctx = dashboard.Context(dashboard.Params(), admin=False, scope=scope)
		return dashboard._readable_snapshot_day(ctx, self.today - timedelta(days=days_ago))

	def test_a_woreda_scope_reads_days_since_the_woreda_was_kept(self):
		scope = (dashboard.Clause(woredas=("W1",), level=dashboard.LEVEL_WOREDA),)
		self.assertIsNotNone(self._day(scope, 0))
		self.assertIsNotNone(self._day(scope, 5))
		self.assertIsNone(self._day(scope, 20))

	def test_a_kebele_scope_reads_today_only(self):
		scope = (dashboard.Clause(kebeles=("K1",), level=dashboard.LEVEL_KEBELE),)
		self.assertIsNotNone(self._day(scope, 0))
		self.assertIsNone(self._day(scope, 1))

	def test_a_region_scope_reads_every_day(self):
		scope = (dashboard.Clause(regions=("R1",), level=dashboard.LEVEL_REGION),)
		self.assertIsNotNone(self._day(scope, 20))

	def test_a_past_day_keeps_the_woreda_and_drops_the_kebele(self):
		day = getdate("2021-03-15")
		self.addCleanup(frappe.db.delete, dashboard_rollup.SNAPSHOT, {"snapshot_date": day})
		dashboard_rollup._insert(
			dashboard_rollup.SNAPSHOT,
			("snapshot_date", *dashboard_rollup.SNAPSHOT_FIELDS),
			[
				(day, "Resolved", "XX01", None, "", "", 0, 1, "", 2, 0, None, "W1", "K1"),
				(day, "Resolved", "XX01", None, "", "", 0, 1, "", 3, 0, None, "W1", "K2"),
			],
		)
		dashboard_rollup.refresh()
		S = frappe.qb.DocType(dashboard_rollup.SNAPSHOT)
		rows = (
			frappe.qb.from_(S)
			.select(S.woreda, S.kebele, S.grievance_count)
			.where(S.snapshot_date == day)
			.run(as_dict=True)
		)
		self.assertEqual([(r.woreda, r.kebele, r.grievance_count) for r in rows], [("W1", "", 5)])
