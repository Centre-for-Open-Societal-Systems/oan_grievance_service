# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""DA and staff profiles from the DA registry (Staff API).

Everyone in the DA register (development agents, supervisors, officers, the administrator) has a
Keycloak account linked to their record, by the `da_record_id` attribute and by their DA-ID, and is
a `User` here (`User.da_registry_id`). This module reads that person's profile. It knows nothing of
what a caller does with it: the dashboard reads `Profile.scope()` (STG-540); user management,
routing and assignment can read the same profile without a second integration.

Rules every caller inherits:

- A profile is cached per user for PROFILE_TTL seconds. A failed lookup is never cached, so the
  next request asks again.
- `get_profile` returns None when the person has no record, and raises RegistryUnavailable when the
  registry cannot say. Callers must read both as "nothing", never as "no limit".
- An inactive record is still returned, so a caller can see the status; its `scope()` is None.
- The caller's own IAM token is forwarded, as for the farmer registry: it reads that person's own
  profile. Reading other people (a sync) needs a service account with its own permissions, which
  is not wired here yet.

App roles stay in this service: the profile carries the registry's `position` and location, never
its roles (`da-registry-staff-portal`, `DP_*`), which are for the registry's own API.

The area codes are the Master Data P-codes the grievance area tree is keyed by too (Zone `ET0101`,
Woreda `ET010101`, Kebele `ET010101101001`).
"""

import dataclasses
import json
import logging
import uuid
from dataclasses import dataclass, field

import frappe
import requests
from frappe.utils import now_datetime
from oan_auth_service.api import iam_tokens
from oan_auth_service.api import operational_log as oplog

SEARCH_PATH = "/register-data/search_in_a_register"
RECORD_PATH = "/register-data/get_subject_record"
TIMEOUT_SECONDS = 10
PROFILE_TTL = 5 * 60
CACHE_PREFIX = "grievance:da_profile:"
# The Staff API rejects any request whose pagination block lacks these, even for a single-record read.
EMPTY_PAGINATION = {"current_page": 1, "page_size": 20, "sort_by": "", "filter_by": "", "search_text": ""}

# Claims and fields that name the caller's record.
RECORD_ID_CLAIM = "da_record_id"
DA_ID_CLAIM = "da_id"
DA_ID_FIELD = "da_registry_id"
ACTIVE = "ACTIVE"

# The default of the Grievance Settings field: a Single's new field holds nothing until the
# settings are saved, so a blank reads as the default.
DEFAULT_REGISTER_ID = "6f1c2d8e-4a7b-4c3e-9d2f-8b5a1e7c3f90"
DEFAULT_STAFF_REGISTER_ID = "7a2d3e9f-5b8c-4d4f-8e3a-9c6b2f8d4a10"
# A staff member's Keycloak username is their Staff ID.
STAFF_ID_PREFIX = "STAFF-"

REGION, ZONE, WOREDA, KEBELE = "region", "zone", "woreda", "kebele"
GEO_LEVELS = (REGION, ZONE, WOREDA, KEBELE)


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


@dataclass(frozen=True)
class Profile:
	"""One person of the DA register, as their record has them."""

	record_id: str
	da_id: str
	full_name: str = ""
	first_name: str = ""
	middle_name: str = ""
	last_name: str = ""
	email: str = ""
	phone: str = ""
	position: str = ""
	status: str = ""
	department: str = ""
	specialisation: str = ""
	reports_to: str = ""
	location: Location = field(default_factory=Location)

	@property
	def active(self) -> bool:
		return self.status.upper() in ("", ACTIVE)

	def scope(self) -> tuple[str, str] | None:
		"""(level, code) of the place this person works for: the lowest level of their Work
		location, which the registry stores only as deep as their position allows
		(`oan-location-depth`): a Kebele for a development agent or senior DA, a Woreda for a
		supervisor, a Zone for an executive officer, none for an administrator or communication
		officer. None for an inactive record or one without a location."""
		return self.location.lowest() if self.active else None


def settings() -> frappe._dict:
	"""The DA Registry fields of Grievance Settings, defaults filled in for blanks."""
	doc = frappe.get_cached_doc("Grievance Settings")
	return frappe._dict(
		url=(doc.get("da_registry_url") or "").strip().rstrip("/"),
		register_id=(doc.get("da_register_id") or "").strip() or DEFAULT_REGISTER_ID,
		staff_register_id=(doc.get("staff_register_id") or "").strip() or DEFAULT_STAFF_REGISTER_ID,
	)


def has_identity(user: str | None = None) -> bool:
	"""Whether the caller is in the DA register: a record id or DA-ID names their record."""
	return any(_identity(user or frappe.session.user))


def get_profile(user: str | None = None) -> Profile | None:
	"""The DA register profile of `user` (the session user by default), or None when they have no
	record. Raises RegistryUnavailable when the registry cannot say."""
	user = user or frappe.session.user
	key = f"{CACHE_PREFIX}{user}"
	cached = _from_cache(frappe.cache.get_value(key))
	if cached:
		return cached

	profile = _fetch(user)
	if profile:
		frappe.cache.set_value(key, dataclasses.asdict(profile), expires_in_sec=PROFILE_TTL)
	return profile


def forget(user: str) -> None:
	"""Drop the cached profile of `user`, for example after their record was changed."""
	frappe.cache.delete_value(f"{CACHE_PREFIX}{user}")


def profile_from_record(record: dict) -> Profile:
	"""A Profile from a full register record (`get_subject_record`)."""
	names = [_text(record.get(k)) for k in ("first_name", "middle_name", "last_name")]
	reports_to = record.get("reports_to")
	if isinstance(reports_to, dict):  # the widget's {"value": ..., "reason": ...} shape
		reports_to = reports_to.get("value")
	return Profile(
		record_id=_text(record.get("internal_record_id")),
		da_id=_text(record.get("functional_record_id")),
		full_name=_text(record.get("record_name")) or " ".join(n for n in names if n),
		first_name=names[0],
		middle_name=names[1],
		last_name=names[2],
		email=_text(record.get("email")),
		phone=_text(record.get("mobile_number")),
		position=_text(record.get("position")),
		status=_text(record.get("record_status")),
		department=_text(record.get("department")),
		specialisation=_text(record.get("specialisation")),
		reports_to=_text(reports_to),
		location=_location_of(record),
	)


def _from_cache(value) -> Profile | None:
	if not isinstance(value, dict):
		return None
	try:
		return Profile(**{**value, "location": Location(**value.get("location") or {})})
	except TypeError:  # cached by an older shape of Profile
		return None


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


def _fetch(user: str) -> Profile | None:
	conf = settings()
	if not conf.url:
		raise RegistryUnavailable("not_configured")

	record_id, da_id = _identity(user)
	if not (record_id or da_id):
		return None

	session = _forwarded_session()
	if not record_id:
		# A search item carries the DA-ID and name only: open the record it names.
		hit = find_by_id(session, conf, da_id)
		record_id = _text(hit.get("internal_record_id")) if hit else ""
		if not record_id:
			return None
	return read_profile(session, conf, _register_of(_claims(), conf), record_id)


def profile_of_principal(principal: dict) -> Profile | None:
	"""The profile named by an IAM principal's `da_record_id`, from the Staff or DA register.

	For login hooks, which run before the request's claims are set. Not cached.
	"""
	record_id = _text(principal.get(RECORD_ID_CLAIM))
	if not record_id:
		return None
	conf = settings()
	if not conf.url:
		raise RegistryUnavailable("not_configured")
	return read_profile(_forwarded_session(), conf, _register_of(principal, conf), record_id)


def _register_of(claims: dict, conf) -> str:
	username = _text(claims.get("preferred_username")).upper()
	return conf.staff_register_id if username.startswith(STAFF_ID_PREFIX) else conf.register_id


def read_profile(session: requests.Session, conf, register_id: str, record_id: str) -> Profile | None:
	record = _post(
		session,
		f"{conf.url}{RECORD_PATH}",
		{"subject_register_id": register_id, "subject_record_id": record_id},
	)
	if not isinstance(record, dict) or not record:
		return None
	return profile_from_record(record)


def approved_since(
	session: requests.Session, conf, register_id: str, since: str, page: int, page_size: int
) -> list[dict]:
	"""One page of the register's records approved at or after `since`."""
	hits = _post(
		session,
		f"{conf.url}{SEARCH_PATH}",
		{"register_id": register_id},
		pagination={
			"current_page": page,
			"page_size": page_size,
			"filter_by": json.dumps({"last_approved_at": {"gte": since}}),
		},
	)
	return [hit for hit in hits or [] if isinstance(hit, dict)]


def find_by_id(session: requests.Session, conf, da_id: str, register_id: str = "") -> dict | None:
	"""The register item whose DA-ID is exactly `da_id`: the search is a text match."""
	hits = _post(
		session,
		f"{conf.url}{SEARCH_PATH}",
		{"register_id": register_id or conf.register_id},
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

	1. The location chain, `geo_code_hierarchy_json.hierarchy`, read as the registry reads it
	   (`geo_codes.py`): each entry names its level (`level_mnemonic` or `level`) and its Master
	   Data id (`level_value_id`); levels other than region, zone, woreda and kebele (`country`)
	   are skipped. It carries the level of every code, in the same shape for every position.
	2. Without a chain, `geo_lowest_level_value_id`: `<level>-<code>` names its level; a bare code
	   (as QA stores it) is placed at the `<level>_code` column that holds it, and dropped when
	   none does, as its level cannot be told.
	3. Then the `<level>_code` columns, down to the deepest one filled.

	The level found in 1 or 2 is the lowest: a code of a deeper level is dropped. A Woreda is never
	derived from a Kebele code, nor a Zone from a Woreda code.
	"""
	columns = {level: _text(record.get(f"{level}_code")) for level in GEO_LEVELS}
	codes = _chain_codes(record.get("geo_code_hierarchy_json"))
	if not any(codes.values()):
		codes = dict(columns)
		lowest = _level_of_id(_text(record.get("geo_lowest_level_value_id")), columns)
		if lowest:
			level, code = lowest
			codes[level] = code
			for deeper in GEO_LEVELS[GEO_LEVELS.index(level) + 1 :]:
				codes[deeper] = ""
	return Location(region=codes[REGION], woreda=codes[WOREDA], kebele=codes[KEBELE], zone=codes[ZONE])


def _code_of(level_value_id) -> str:
	"""`woreda-ET040301` -> `ET040301`; a bare code is returned as it is."""
	return _text(level_value_id).split("-", 1)[-1].strip()


def _chain_codes(chain) -> dict:
	"""{level: code} from a geo_code_hierarchy_json value (a dict or its JSON text); "" where the
	chain lacks the level."""
	if isinstance(chain, str):
		try:
			chain = json.loads(chain)
		except ValueError:
			chain = None
	codes = dict.fromkeys(GEO_LEVELS, "")
	entries = chain.get("hierarchy") if isinstance(chain, dict) else None
	for entry in entries if isinstance(entries, list) else ():
		if not isinstance(entry, dict):
			continue
		level = _text(entry.get("level_mnemonic") or entry.get("level")).lower()
		if level in codes:
			codes[level] = _code_of(entry.get("level_value_id"))
	return codes


def _level_of_id(value_id: str, columns: dict) -> tuple[str, str] | None:
	"""(level, code) of a `geo_lowest_level_value_id`, or None when its level cannot be told."""
	level, sep, code = value_id.partition("-")
	if sep and level.lower() in GEO_LEVELS and code.strip():
		return level.lower(), code.strip()
	if value_id and not sep:
		# A bare code: its level is the deepest column holding the same code.
		for level in reversed(GEO_LEVELS):
			if columns[level] == value_id:
				return level, value_id
	return None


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
	return session_for(token)


def session_for(token: str) -> requests.Session:
	"""A Staff API session for `token`."""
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
