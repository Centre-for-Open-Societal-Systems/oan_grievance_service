# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""Where a DA Services user works, from the DA registry (Staff API), to scope their dashboard.

The registry decides a non-admin caller's dashboard scope (STG-540):

- Who: a caller with a DA identity, the `da_record_id` claim (the record's internal id, which the
  registry puts on the Keycloak account), the `da_id` claim, or `User.da_registry_id` (their
  DA-ID). Anyone else keeps their RBAC desks.
- Where: the lowest level the Work location of their own active record reaches. The registry
  stores it only as deep as the person's position (`oan-location-depth`): a Kebele for a
  development agent or senior DA, a Woreda for a supervisor, a Zone for an executive officer,
  none for an administrator or communication officer. So the position decides the level, and no
  IAM role name is read here.

The caller's own IAM token is forwarded, as for the farmer registry: the registry sees the
person, not this service. A location is cached per user for LOCATION_TTL seconds; a failed
lookup is never cached, so the next request asks again.

The area codes are the Master Data P-codes the grievance area tree is keyed by too (Zone `ET0101`,
Woreda `ET010101`, Kebele `ET010101101001`), so a Woreda or Kebele code from the registry is a
dashboard rollup key as is, and a Zone code finds the Zone in the area tree.
"""

import logging
import uuid
from dataclasses import dataclass

import frappe
import requests
from frappe.utils import now_datetime
from oan_auth_service.api import iam_tokens
from oan_auth_service.api import operational_log as oplog

SEARCH_PATH = "/register-data/search_in_a_register"
RECORD_PATH = "/register-data/get_subject_record"
TIMEOUT_SECONDS = 10
LOCATION_TTL = 5 * 60
# The Staff API rejects any request whose pagination block lacks these, even for a single-record read.
EMPTY_PAGINATION = {"current_page": 1, "page_size": 20, "sort_by": "", "filter_by": "", "search_text": ""}

# Claims and fields that name the caller's record.
RECORD_ID_CLAIM = "da_record_id"
DA_ID_CLAIM = "da_id"
DA_ID_FIELD = "da_registry_id"
DA_ID_PREFIX = "DA-"
ACTIVE = "ACTIVE"

# The default of the Grievance Settings field: a Single's new field holds nothing until the
# settings are saved, so a blank reads as the default.
DEFAULT_REGISTER_ID = "6f1c2d8e-4a7b-4c3e-9d2f-8b5a1e7c3f90"

ZONE, WOREDA, KEBELE = "zone", "woreda", "kebele"


class RegistryUnavailable(Exception):
	"""The registry could not answer: not configured, unreachable, or an error. Never "not found"."""


@dataclass(frozen=True)
class Location:
	"""Codes of a Work location in the DA register; an empty string is a level the record lacks."""

	region: str = ""
	woreda: str = ""
	kebele: str = ""
	zone: str = ""

	def lowest(self) -> tuple[str, str] | None:
		"""(level, code) of the deepest level the record reaches, or None for no location."""
		for level in (KEBELE, WOREDA, ZONE):
			if getattr(self, level):
				return level, getattr(self, level)
		return None


def settings() -> frappe._dict:
	"""The DA Registry fields of Grievance Settings, defaults filled in for blanks."""
	doc = frappe.get_cached_doc("Grievance Settings")
	return frappe._dict(
		url=(doc.get("da_registry_url") or "").strip().rstrip("/"),
		register_id=(doc.get("da_register_id") or "").strip() or DEFAULT_REGISTER_ID,
	)


def _claims() -> dict:
	"""The IAM principal of this request, or {} for a local token, an API key or no request."""
	if getattr(frappe.local, "oan_auth_issuer_kind", None) != "iam":
		return {}
	claims = getattr(frappe.local, "oan_auth_claims", None)
	return claims if isinstance(claims, dict) else {}


def _identity(user: str) -> tuple[str, str]:
	"""(record id, DA-ID) naming the caller's own DA record; either may be empty."""
	claims = _claims()
	record_id = _text(claims.get(RECORD_ID_CLAIM))
	da_id = _text(claims.get(DA_ID_CLAIM)) or _text(frappe.db.get_value("User", user, DA_ID_FIELD))
	return record_id, da_id


def has_identity(user: str | None = None) -> bool:
	"""Whether the caller is in the DA register: a record id or DA-ID names their record. Such a
	caller is scoped by the registry, whatever their desks."""
	return any(_identity(user or frappe.session.user))


def caller_location(user: str | None = None) -> Location | None:
	"""The Work location of the caller's own active DA record, or None when they have none.

	Raises RegistryUnavailable when the registry cannot say. Callers must read both outcomes as
	"no data", never as "no limit".
	"""
	user = user or frappe.session.user
	key = f"grievance:da_location:{user}"
	cached = frappe.cache.get_value(key)
	if cached:
		return Location(**cached)

	location = _lookup(user)
	if location:
		frappe.cache.set_value(key, location.__dict__, expires_in_sec=LOCATION_TTL)
	return location


def _lookup(user: str) -> Location | None:
	conf = settings()
	if not conf.url:
		raise RegistryUnavailable("not_configured")

	record_id, da_id = _identity(user)
	if not (record_id or da_id):
		return None

	session = _forwarded_session()
	if record_id:
		record = _post(
			session,
			f"{conf.url}{RECORD_PATH}",
			{"subject_register_id": conf.register_id, "subject_record_id": record_id},
		)
	else:
		record = _find_by_da_id(session, conf, da_id)
	if not isinstance(record, dict) or not record:
		return None
	if _text(record.get("record_status")).upper() not in ("", ACTIVE):
		return None

	location = _location_of(record)
	if not location.lowest() and record.get("internal_record_id") and not record_id:
		# A search item may leave the codes out; the record itself carries all four.
		full = _post(
			session,
			f"{conf.url}{RECORD_PATH}",
			{"subject_register_id": conf.register_id, "subject_record_id": record["internal_record_id"]},
		)
		location = _location_of(full if isinstance(full, dict) else {})
	return location


def _find_by_da_id(session: requests.Session, conf, da_id: str) -> dict | None:
	"""The register item whose DA-ID is exactly `da_id`: the search is a text match."""
	hits = _post(
		session,
		f"{conf.url}{SEARCH_PATH}",
		{"register_id": conf.register_id},
		pagination={"search_text": da_id},
	)
	wanted = da_id.upper()
	return next(
		(
			h
			for h in hits or []
			if isinstance(h, dict) and _text(h.get("functional_record_id")).upper() == wanted
		),
		None,
	)


def _location_of(record: dict) -> Location:
	"""The record's area codes, down to its lowest level.

	`geo_lowest_level_value_id` (`<level>-<code>`, the Master Data id the registry saves) says how
	deep the record goes, so it decides the lowest level: a code of a deeper level is dropped. A
	record without it falls back to the `<level>_code` fields. A Woreda is never derived from a
	Kebele code, nor a Zone from a Woreda code.
	"""
	codes = {level: _text(record.get(f"{level}_code")) for level in ("region", ZONE, WOREDA, KEBELE)}
	level, _sep, code = _text(record.get("geo_lowest_level_value_id")).partition("-")
	order = ("region", ZONE, WOREDA, KEBELE)
	if code and level in order:
		codes[level] = code
		for deeper in order[order.index(level) + 1 :]:
			codes[deeper] = ""
	return Location(region=codes["region"], woreda=codes[WOREDA], kebele=codes[KEBELE], zone=codes[ZONE])


def _text(value) -> str:
	return str(value or "").strip()


def _forwarded_session() -> requests.Session:
	"""A session carrying the caller's IAM access token and a fresh CSRF pair."""
	request = getattr(frappe.local, "request", None)
	token = ""
	if request is not None:
		token = _bearer(request.headers.get("Authorization")) or _cookie(request, iam_tokens.ACCESS_COOKIE)
	if not token:
		raise RegistryUnavailable("no_token")

	# The Staff API wants the double-submit pair (the same value as header and cookie) on every POST.
	csrf = frappe.generate_hash(length=32)
	session = requests.Session()
	session.headers.update(
		{"Authorization": f"Bearer {token}", iam_tokens.CSRF_HEADER: csrf, "Accept": "application/json"}
	)
	session.cookies.set(iam_tokens.CSRF_COOKIE, csrf)
	return session


def _bearer(header: str | None) -> str:
	scheme, _sep, token = (header or "").partition(" ")
	return token.strip() if scheme.lower() == "bearer" else ""


def _cookie(request, base_name: str) -> str:
	"""A cookie by its base name, whatever login-option prefix it carries."""
	for name, value in request.cookies.items():
		if name.endswith(base_name) and value:
			return value
	return ""


def _failed(url: str, **fields) -> None:
	"""One `da_registry.error` line: which call failed and how, never the record it carried."""
	oplog.emit("da_registry.error", logging.ERROR, url=url, **fields)


def _post(session: requests.Session, url: str, payload: dict, pagination: dict | None = None):
	envelope = {
		"request_header": {
			"request_id": str(uuid.uuid4()),
			"request_timestamp": now_datetime().isoformat(),
			"sender_app_mnemonic": "oan_grievance_service",
			"sender_app_url": frappe.utils.get_url(),
			"instance_id": "",
		},
		"request_body": {
			"request_payload": payload,
			"pagination_request": {**EMPTY_PAGINATION, **(pagination or {})},
		},
	}
	try:
		response = session.post(url, json=envelope, timeout=TIMEOUT_SECONDS)
	except requests.RequestException as e:
		_failed(url, reason="unreachable", exception=type(e).__name__)
		raise RegistryUnavailable("unreachable") from None

	if not response.ok:
		_failed(url, status=response.status_code, payload_keys=sorted(payload))
		raise RegistryUnavailable(f"http_{response.status_code}")
	try:
		body = response.json()
	except ValueError:
		_failed(url, status=response.status_code, reason="not_json", response_bytes=len(response.content))
		raise RegistryUnavailable("bad_response") from None
	if not isinstance(body, dict):
		_failed(url, status=response.status_code, reason="not_an_object")
		raise RegistryUnavailable("bad_response")

	header = body.get("response_header") or {}
	if str(header.get("response_status", "")).upper() == "ERROR":
		_failed(
			url,
			status=response.status_code,
			registry_status="ERROR",
			registry_code=header.get("response_error_code"),
			# Registry-authored text, scrubbed by `emit` for emails, phone numbers, IDs and credentials.
			reason=header.get("response_error_message") or "",
			payload_keys=sorted(payload),
		)
		raise RegistryUnavailable("registry_error")
	return (body.get("response_body") or {}).get("response_payload")
