# Copyright (c) 2026, COSS - Centre for Open Societal Systems and Contributors
# See license.txt

"""STG-540: GET /v1/charts scoped by the caller's oan-client role and their DA registry location.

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


def a_record(da_id, woreda="", kebele="", region="", **extra):
	return {
		"internal_record_id": f"rec-{da_id}",
		"functional_record_id": da_id,
		"record_status": "ACTIVE",
		"region_code": region,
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

	def _sign_in(self, user, *roles, client="oan-client", kind="iam", **claims):
		frappe.set_user(user)
		frappe.cache.delete_value(f"grievance:da_location:{user}")
		frappe.local.oan_auth_issuer_kind = kind
		frappe.local.oan_auth_claims = {"sub": f"sub-{user}", "client_roles": {client: list(roles)}, **claims}

	def _sign_out(self):
		frappe.local.oan_auth_issuer_kind = None
		frappe.local.oan_auth_claims = None


class TestChartsRegistryScope(RegistryCase, AdminLevelFixture):
	"""Country > Region R > Woreda W1 (Kebele K1: 3 cases) and Woreda W2 (Kebele K2: 1 case)."""

	def setUp(self):
		super().setUp()
		self._settings(
			da_registry_url=REGISTRY_URL,
			iam_client_name="oan-client",
			woreda_scope_role="Supervisor",
			kebele_scope_role="OAN Administrator",
		)
		self.addCleanup(self._sign_out)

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
		self._sign_in(admin, "Supervisor", da_id="DA-1")
		res = self._charts(assigned_dept=",".join(self.mine))
		levels = {level for level, _code, _n in self._levels(res)}
		self.assertEqual(levels, set(dashboard.DEFAULT_LEVELS))
		self.assertEqual(self._total(res), 4)
		self.assertEqual(res["meta"]["unavailable"], {})
		self.assertEqual(registry.calls, [])

	# Woreda (Supervisor) and Kebele (OAN Administrator)
	# --------------------------------------------------

	def test_a_supervisor_reads_only_their_woreda(self):
		registry = self._registry(a_record("DA-1", woreda=self.w1_code, region=self.region_code))
		self._sign_in(self.officers[0], "Supervisor", da_id="DA-1")
		res = self._charts()
		self.assertEqual(self._levels(res), [("woreda", self.w1_code, 3)])
		self.assertEqual(self._total(res), 3)
		self.assertEqual(res["meta"]["unavailable"], {})
		self.assertEqual([call for call, _payload in registry.calls], ["search_in_a_register"])

	def test_a_supervisor_reads_the_kebeles_of_their_woreda_on_request(self):
		self._registry(a_record("DA-1", woreda=self.w2_code))
		self._sign_in(self.officers[0], "Supervisor", da_id="DA-1")
		res = self._charts(charts=LEVEL_CHART, level="region,woreda,kebele")
		self.assertEqual(self._levels(res), [("woreda", self.w2_code, 1), ("kebele", self.k2_code, 1)])

	def test_an_oan_administrator_reads_only_their_kebele(self):
		self._registry(a_record("DA-2", woreda=self.w1_code, kebele=self.k1_code))
		self._sign_in(self.officers[1], "OAN Administrator", da_id="DA-2")
		res = self._charts()
		self.assertEqual(self._levels(res), [("kebele", self.k1_code, 3)])
		self.assertEqual(self._total(res), 3)
		self.assertEqual(self._levels(self._charts(charts=LEVEL_CHART, level="woreda")), [])

	def test_both_roles_read_the_narrower_kebele(self):
		self._registry(a_record("DA-3", woreda=self.w1_code, kebele=self.k1_code))
		self._sign_in(self.officers[0], "Supervisor", "OAN Administrator", da_id="DA-3")
		self.assertEqual(self._levels(self._charts()), [("kebele", self.k1_code, 3)])

	def test_every_public_chart_builds_under_a_registry_scope(self):
		self._registry(a_record("DA-1", woreda=self.w1_code, kebele=self.k1_code))
		self._sign_in(self.officers[0], "Supervisor", da_id="DA-1")
		res = self._charts(charts=",".join(dashboard.PUBLIC_CHARTS))
		self.assertEqual(res["meta"]["errors"], {})

	def test_the_registry_scope_replaces_the_desks(self):
		"""A desk on W2 does not widen a Supervisor of W1, nor does it narrow them."""
		self._desk(self.officers[0], area=self.w2, department=self.d1)
		self._registry(a_record("DA-1", woreda=self.w1_code))
		self._sign_in(self.officers[0], "Supervisor", da_id="DA-1")
		self.assertEqual(self._levels(self._charts()), [("woreda", self.w1_code, 3)])

	def test_the_record_id_claim_opens_the_record_directly(self):
		registry = self._registry(a_record("DA-4", woreda=self.w2_code))
		self._sign_in(self.officers[0], "Supervisor", da_record_id="rec-DA-4")
		self.assertEqual(self._levels(self._charts()), [("woreda", self.w2_code, 1)])
		((call, payload),) = registry.calls
		self.assertEqual(call, "get_subject_record")
		self.assertEqual(payload["subject_record_id"], "rec-DA-4")
		self.assertEqual(payload["subject_register_id"], da_registry.DEFAULT_REGISTER_ID)

	def test_the_da_id_of_the_user_record_is_used_without_a_claim(self):
		self._registry(a_record("DA-5", woreda=self.w1_code))
		frappe.db.set_value("User", self.officers[2], da_registry.DA_ID_FIELD, "DA-5")
		self._sign_in(self.officers[2], "Supervisor")
		self.assertEqual(self._levels(self._charts()), [("woreda", self.w1_code, 3)])

	def test_a_search_item_without_codes_is_opened_for_them(self):
		item = a_record("DA-6")
		full = a_record("DA-6", woreda=self.w2_code)
		registry = FakeRegistry(full)
		registry.post = MagicMock(side_effect=[_response([item]), _response(full)])
		patcher = patch.object(da_registry, "_forwarded_session", return_value=registry)
		patcher.start()
		self.addCleanup(patcher.stop)
		self._sign_in(self.officers[0], "Supervisor", da_id="DA-6")
		self.assertEqual(self._levels(self._charts()), [("woreda", self.w2_code, 1)])

	# Configurable client and roles
	# -----------------------------

	def test_the_client_name_is_read_from_the_settings(self):
		self._settings(iam_client_name="grievance-client")
		registry = self._registry(a_record("DA-1", woreda=self.w1_code))
		# The role under oan-client no longer counts: the officer keeps their (empty) desk scope.
		self._sign_in(self.officers[0], "Supervisor", da_id="DA-1")
		res = self._charts()
		self.assertEqual(self._levels(res), [])
		self.assertEqual(res["meta"]["unavailable"], {})
		self.assertEqual(registry.calls, [])
		self._sign_in(self.officers[0], "Supervisor", client="grievance-client", da_id="DA-1")
		self.assertEqual(self._levels(self._charts()), [("woreda", self.w1_code, 3)])

	def test_the_role_names_are_read_from_the_settings(self):
		self._settings(woreda_scope_role="Woreda Lead", kebele_scope_role="Kebele Lead")
		self._registry(a_record("DA-1", woreda=self.w1_code, kebele=self.k1_code))
		self._sign_in(self.officers[0], "Kebele Lead", da_id="DA-1")
		self.assertEqual(self._levels(self._charts()), [("kebele", self.k1_code, 3)])
		self._sign_in(self.officers[0], "Woreda Lead", da_id="DA-1")
		self.assertEqual(self._levels(self._charts()), [("woreda", self.w1_code, 3)])

	def test_blank_settings_read_as_the_defaults(self):
		self._settings(iam_client_name="", woreda_scope_role="", kebele_scope_role="", da_register_id="")
		conf = da_registry.settings()
		self.assertEqual(
			(conf.client, conf.woreda_role, conf.kebele_role, conf.register_id),
			("oan-client", "Supervisor", "OAN Administrator", da_registry.DEFAULT_REGISTER_ID),
		)

	def test_a_caller_without_a_scope_role_keeps_their_desks(self):
		self._desk(self.officers[0], area=self.w2, department=self.d1)
		registry = self._registry(a_record("DA-1", woreda=self.w1_code))
		self._sign_in(self.officers[0], "Development Agent", da_id="DA-1")
		self.assertEqual(self._levels(self._charts()), [("woreda", self.w2_code, 1)])
		self.assertEqual(registry.calls, [])

	def test_client_roles_of_a_local_token_do_not_count(self):
		self._registry(a_record("DA-1", woreda=self.w1_code))
		self._sign_in(self.officers[0], "Supervisor", kind="local", da_id="DA-1")
		self.assertIsNone(da_registry.scope_level())

	# Missing or unreachable registry: never wider
	# --------------------------------------------

	def _assert_denied(self, res, reason):
		self.assertEqual(self._levels(res), [])
		self.assertEqual(self._total(res), 0)
		self.assertEqual(res["meta"]["unavailable"], {LEVEL_CHART: reason, "grvKpis": reason})

	def test_a_caller_with_no_record_reads_nothing(self):
		self._registry()
		self._sign_in(self.officers[0], "Supervisor", da_id="DA-404")
		self._assert_denied(self._charts(), dashboard.NO_LOCATION)

	def test_a_caller_with_no_da_id_reads_nothing_and_the_registry_is_not_asked(self):
		registry = self._registry(a_record("DA-1", woreda=self.w1_code))
		self._sign_in(self.officers[0], "Supervisor")
		self._assert_denied(self._charts(), dashboard.NO_LOCATION)
		self.assertEqual(registry.calls, [])

	def test_a_partial_da_id_match_is_someone_else(self):
		self._registry(a_record("DA-12", woreda=self.w1_code))
		self._sign_in(self.officers[0], "Supervisor", da_id="DA-1")
		self._assert_denied(self._charts(), dashboard.NO_LOCATION)

	def test_an_inactive_record_reads_nothing(self):
		self._registry(a_record("DA-1", woreda=self.w1_code, record_status="INACTIVE"))
		self._sign_in(self.officers[0], "Supervisor", da_id="DA-1")
		self._assert_denied(self._charts(), dashboard.NO_LOCATION)

	def test_an_oan_administrator_without_a_kebele_reads_nothing(self):
		"""The ADMIN position has no Work location: no Kebele, never their whole Woreda instead."""
		self._registry(a_record("DA-1", woreda=self.w1_code))
		self._sign_in(self.officers[0], "OAN Administrator", da_id="DA-1")
		self._assert_denied(self._charts(), dashboard.NO_LOCATION)

	def test_an_unreachable_registry_reads_nothing_and_is_asked_again(self):
		def down(url):
			raise requests.ConnectionError("down")

		registry = self._registry(a_record("DA-1", woreda=self.w1_code), fail=down)
		self._sign_in(self.officers[0], "Supervisor", da_id="DA-1")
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
				self._sign_in(self.officers[0], "Supervisor", da_id="DA-1")
				self._assert_denied(self._charts(), dashboard.REGISTRY_UNAVAILABLE)

	def test_an_unconfigured_registry_reads_nothing(self):
		self._settings(da_registry_url="")
		registry = self._registry(a_record("DA-1", woreda=self.w1_code))
		self._sign_in(self.officers[0], "Supervisor", da_id="DA-1")
		self._assert_denied(self._charts(), dashboard.REGISTRY_UNAVAILABLE)
		self.assertEqual(registry.calls, [])

	def test_a_caller_without_a_token_reads_nothing(self):
		"""The real session builder: no bearer header and no access cookie."""
		self._sign_in(self.officers[0], "Supervisor", da_id="DA-1")
		with patch.object(frappe.local, "request", MagicMock(headers={}, cookies={}), create=True):
			self._assert_denied(self._charts(), dashboard.REGISTRY_UNAVAILABLE)

	# Caching
	# -------

	def test_supervisors_of_two_woredas_never_share_a_cached_chart(self):
		self._registry(a_record("DA-1", woreda=self.w1_code), a_record("DA-2", woreda=self.w2_code))
		self._sign_in(self.officers[0], "Supervisor", da_id="DA-1")
		self.assertEqual(self._levels(self._charts()), [("woreda", self.w1_code, 3)])
		self._sign_in(self.officers[1], "Supervisor", da_id="DA-2")
		self.assertEqual(self._levels(self._charts()), [("woreda", self.w2_code, 1)])
		self._sign_in(self.officers[0], "Supervisor", da_id="DA-1")
		self.assertEqual(self._levels(self._charts()), [("woreda", self.w1_code, 3)])

	def test_a_kebele_and_its_woreda_never_share_a_cached_chart(self):
		self._registry(a_record("DA-1", woreda=self.w1_code, kebele=self.k1_code))
		self._sign_in(self.officers[0], "OAN Administrator", da_id="DA-1")
		kebele = self._charts(charts=LEVEL_CHART, level="kebele")
		self._sign_in(self.officers[1], "Supervisor", da_id="DA-1")
		woreda = self._charts(charts=LEVEL_CHART, level="kebele")
		self.assertEqual(self._levels(kebele), self._levels(woreda))  # same counts, ...
		keys = [
			dashboard.registry_scope(level, da_registry.Location(woreda=self.w1_code, kebele=self.k1_code))
			for level in (da_registry.KEBELE, da_registry.WOREDA)
		]
		self.assertNotEqual(*keys)  # ... but two scopes, so two cache entries

	def test_a_location_is_cached_per_user(self):
		registry = self._registry(a_record("DA-1", woreda=self.w1_code))
		self._sign_in(self.officers[0], "Supervisor", da_id="DA-1")
		self._charts()
		frappe.set_user(self.officers[0])
		self._charts()
		self.assertEqual(len(registry.calls), 1)
		self._sign_in(self.officers[1], "Supervisor", da_id="DA-1")
		self._charts()
		self.assertEqual(len(registry.calls), 2)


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

	def test_a_woreda_is_never_derived_from_a_kebele_code(self):
		loc = da_registry._location_of({"kebele_code": "ET010101101001"})
		self.assertEqual(loc.woreda, "")

	def test_the_codes_win_over_the_geo_id(self):
		loc = da_registry._location_of(
			{"woreda_code": "ET01", "kebele_code": "K1", "geo_lowest_level_value_id": "kebele-K2"}
		)
		self.assertEqual((loc.woreda, loc.kebele), ("ET01", "K1"))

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

	def test_registry_scope_needs_the_level_it_scopes_at(self):
		loc = da_registry.Location(region="R", woreda="W")
		self.assertEqual(dashboard.registry_scope(da_registry.KEBELE, loc), ())
		(clause,) = dashboard.registry_scope(da_registry.WOREDA, loc)
		self.assertEqual(
			(clause.woredas, clause.kebeles, clause.level), (("W",), None, dashboard.LEVEL_WOREDA)
		)
		self.assertEqual(dashboard.registry_scope(da_registry.WOREDA, None), ())

	def test_the_site_settings_job_writes_the_da_registry_fields(self):
		self._settings(da_registry_url="", iam_client_name="oan-client")
		values = {"da_registry_url": REGISTRY_URL, "iam_client_name": "other-client"}
		with patch.dict(os.environ, {site_settings.DA_REGISTRY_ENV: json.dumps(values)}):
			site_settings.sync_da_registry()
		doc = frappe.get_doc("Grievance Settings")
		self.assertEqual((doc.da_registry_url, doc.iam_client_name), (REGISTRY_URL, "other-client"))

	def test_the_site_settings_job_refuses_an_unknown_field(self):
		with patch.dict(os.environ, {site_settings.DA_REGISTRY_ENV: json.dumps({"nope": 1})}):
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
