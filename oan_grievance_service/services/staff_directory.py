# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""Finding a person in Keycloak and in the Staff register, to add them as an officer.

Both are read with the service account of a login option (`OAN IAM Service.admin_client_id` and
`admin_client_secret`), not with the caller's token: an officer admin need not hold Keycloak or
registry roles. That account needs:

- `realm-management`: `view-users`, `query-users`, `view-clients`, and `manage-users` to give the
  chosen person the officer role on this app's client (without it their next sign-in would strip the
  role placed here);
- on the Staff register's staff API, a client role that may read records (e.g. `Data Supervisor`).

Nothing here returns a token or a secret.
"""

import logging
import re

import frappe
import requests
from frappe import _
from frappe.utils.password import get_decrypted_password
from oan_auth_service.api import iam_tokens, iam_users
from oan_auth_service.api import operational_log as oplog
from oan_auth_service.config import settings as auth_settings

from oan_grievance_service.services import account, da_profile
from oan_grievance_service.services import constants as C
from oan_grievance_service.services import officer as officer_service

# The Staff register of the registry that also holds the DA register (da-registry, meta_data/zz-staff).
STAFF_REGISTER_ID = "7a2d3e9f-5b8c-4d4f-8e3a-9c6b2f8d4a10"
TIMEOUT_SECONDS = 10
SEARCH_LIMIT = 20

# Keycloak user attributes the registry sets on the accounts it creates.
RECORD_ID_ATTRIBUTE = "da_record_id"
PHONE_ATTRIBUTES = ("phone_number", "phoneNumber", "mobile_number")


class DirectoryError(frappe.ValidationError):
	"""Keycloak could not be asked, or refused. The message is written for the caller."""

	http_status_code = 502
	error_code = "KEYCLOAK_UNAVAILABLE"


class _Keycloak:
	"""The admin API of one login option's realm, signed in with its service account."""

	def __init__(self):
		for service in auth_settings.iam_services():
			if not (service.application and service.admin_client_id and "/realms/" in (service.issuer or "")):
				continue
			secret = get_decrypted_password(
				"OAN IAM Service", service.key, "admin_client_secret", raise_exception=False
			)
			if secret:
				break
		else:
			raise DirectoryError(
				_("Keycloak search is not set up: no login option has an admin client and secret.")
			)
		self.issuer = service.issuer.rstrip("/")
		base, realm = self.issuer.split("/realms/", 1)
		if not iam_tokens.is_secure_url(base):
			raise DirectoryError(_("The Keycloak URL must be https."))
		self.admin_url = f"{base}/admin/realms/{realm}"
		self.application = service.application
		# The option a sign-in of this realm resolves to, which names the local User.
		self.login_option = auth_settings.iam_service_for_issuer(service.issuer, azp=service.client_id)
		self.token = self._send(
			"POST",
			f"{self.issuer}/protocol/openid-connect/token",
			data={
				"grant_type": "client_credentials",
				"client_id": service.admin_client_id,
				"client_secret": secret,
			},
		).json()["access_token"]

	def _send(self, method: str, url: str, **kwargs):
		try:
			response = requests.request(method, url, timeout=TIMEOUT_SECONDS, allow_redirects=False, **kwargs)
		except requests.RequestException as e:
			oplog.emit("keycloak_directory.error", logging.ERROR, url=url, exception=type(e).__name__)
			raise DirectoryError(_("Keycloak cannot be reached.")) from None
		if response.status_code == 404:
			frappe.throw(_("This person was not found in Keycloak."), frappe.DoesNotExistError)
		if not response.ok:
			oplog.emit("keycloak_directory.error", logging.ERROR, url=url, status=response.status_code)
			raise DirectoryError(_("Keycloak refused the request ({0}).").format(response.status_code))
		return response

	def call(self, method: str, path: str, **kwargs):
		response = self._send(
			method,
			f"{self.admin_url}{path}",
			headers={"Authorization": f"Bearer {self.token}"},
			**kwargs,
		)
		return response.json() if response.content else None

	def user(self, keycloak_id: str) -> dict:
		# The id goes into the URL path: anything but Keycloak's UUID shape is refused.
		if not re.fullmatch(r"[0-9a-fA-F-]{36}", keycloak_id or ""):
			frappe.throw(_("This person was not found in Keycloak."), frappe.DoesNotExistError)
		return self.call("GET", f"/users/{keycloak_id}")

	def grant_client_roles(self, keycloak_id: str, roles: set[str]) -> None:
		clients = self.call("GET", "/clients", params={"clientId": self.application})
		if not clients:
			raise DirectoryError(_("Keycloak client {0} was not found.").format(self.application))
		client = clients[0]["id"]
		existing = self.call("GET", f"/clients/{client}/roles", params={"max": 1000}) or []
		found = [role for role in existing if role["name"] in roles]
		missing = roles - {role["name"] for role in found}
		if missing:
			raise DirectoryError(
				_("Keycloak client {0} has no role {1}.").format(self.application, ", ".join(sorted(missing)))
			)
		self.call("POST", f"/users/{keycloak_id}/role-mappings/clients/{client}", json=found)


def _attribute(user: dict, *names: str) -> str:
	attributes = user.get("attributes") or {}
	for name in names:
		values = attributes.get(name)
		if values and str(values[0]).strip():
			return str(values[0]).strip()
	return ""


def _summary(user: dict, login_option: str) -> dict:
	"""The fields of a Keycloak user the form shows, with the officer role they already hold here."""
	first, last = (user.get("firstName") or "").strip(), (user.get("lastName") or "").strip()
	email = (user.get("email") or "").strip().lower()
	username = (user.get("username") or "").strip()
	local = _local_users(user["id"], email, login_option)
	role = next((r for name in local if (r := officer_service.role_of(name))), None)
	return {
		"keycloak_id": user["id"],
		"username": username,
		"full_name": f"{first} {last}".strip() or username,
		"email": email,
		"phone": _attribute(user, *PHONE_ATTRIBUTES),
		"officer_role": role,
	}


def _local_users(keycloak_id: str, email: str, login_option: str) -> list[str]:
	"""Local Users that are this person: the one their sign-in makes, and one with their login email."""
	issuer = next((s.issuer for s in auth_settings.iam_services() if s.key == login_option), None)
	names = [
		iam_users.user_name_for_sub(keycloak_id, s.key)
		for s in auth_settings.iam_services()
		if s.issuer == issuer
	]
	found = [name for name in names if frappe.db.exists("User", name)]
	by_email = officer_service.login_user(email) if email else None
	return [*found, by_email] if by_email and by_email not in found else found


def search(q: str) -> list[dict]:
	"""Enabled Keycloak users matching `q` on username, name or email."""
	keycloak = _Keycloak()
	# Keycloak matches each term as a prefix unless it is wrapped in wildcards.
	terms = " ".join(f"*{term}*" for term in q.replace("*", " ").split())
	users = keycloak.call(
		"GET",
		"/users",
		params={"search": terms, "enabled": "true", "max": SEARCH_LIMIT, "briefRepresentation": "false"},
	)
	return [_summary(user, keycloak.login_option.key) for user in users or []]


def add_keycloak_users(candidates: list[dict], q: str) -> tuple[list[dict], str | None]:
	"""`candidates` plus the Keycloak users matching `q`, and why Keycloak could not be asked, if so.

	Keycloak users come first. A candidate with the same email is that person: one entry, keeping the
	account's own values.
	"""
	try:
		users = search(q)
	except DirectoryError as e:
		return [{**c, "source": "grievance"} for c in candidates], str(e)
	by_email = {c["email"].lower(): c for c in candidates}
	entries = []
	for user in users:
		known = by_email.pop(user["email"], None) if user["email"] else None
		entries.append(_entry(user, known))
	return entries + [{**c, "source": "grievance"} for c in by_email.values()], None


def _entry(user: dict, known: dict | None = None) -> dict:
	"""A Keycloak user in the shape of an officer candidate. Without a local account, `name` is the Keycloak id."""
	entry = known or {
		"name": user["keycloak_id"],
		"full_name": user["full_name"],
		"email": user["email"],
		"phone": None,
		"delegated": True,
	}
	return {
		**entry,
		"phone": entry["phone"] or user["phone"],
		"source": "keycloak",
		"keycloak_id": user["keycloak_id"],
		"officer_role": user["officer_role"],
	}


def candidate(keycloak_id: str) -> dict:
	"""One Keycloak user as a candidate, with what the Staff register holds about them.

	`registry_status` is `found`, `not_found` or `unavailable`; only `found` carries a `prefill`. A value
	the register has but this service cannot match is returned by name under `unmatched`.
	"""
	keycloak = _Keycloak()
	user = keycloak.user(keycloak_id)
	result = {
		**_entry(_summary(user, keycloak.login_option.key)),
		"registry_status": "unavailable",
		"prefill": None,
	}
	try:
		session, conf = _registry(keycloak.token)
		record = _staff_record(session, conf, user)
		if record:
			result["prefill"] = _to_grievance(session, conf, keycloak, record)
			result["registry_status"] = "found"
		else:
			result["registry_status"] = "not_found"
	except da_profile.RegistryUnavailable:
		pass  # Logged where it failed. The admin fills the form in by hand.
	return result


def ensure_login(keycloak_id: str) -> tuple[str, str]:
	"""(User id, email) of a Keycloak person, creating the account their first sign-in would use."""
	keycloak = _Keycloak()
	user = keycloak.user(keycloak_id)
	summary = _summary(user, keycloak.login_option.key)
	if not user.get("enabled"):
		frappe.throw(_("This Keycloak account is disabled."), frappe.ValidationError)
	if not summary["email"]:
		frappe.throw(_("This Keycloak account has no email address."), frappe.ValidationError)
	if summary["officer_role"]:
		frappe.throw(
			_("{0} is already an officer or reviewer.").format(summary["email"]), frappe.ValidationError
		)
	principal = {
		"sub": keycloak_id,
		"preferred_username": summary["username"],
		"email": summary["email"],
		"given_name": user.get("firstName"),
		"family_name": user.get("lastName"),
		"phone_number": summary["phone"],
		"da_id": _attribute(user, "da_id"),
	}
	user_id = iam_users.resolve_user(principal, keycloak.login_option)
	iam_users.sync_profile(user_id, principal)
	return user_id, summary["email"]


def grant_roles(keycloak_id: str, user_id: str) -> None:
	"""Give the person, as client roles, the officer roles just placed on their User.

	Sign-in sets a User's roles to what Keycloak grants, so a role only placed here would be lost.
	"""
	placed = {C.ROLE_OFFICER, C.ROLE_REVIEW_OFFICER, C.ROLE_DESK_HEAD} & account.user_roles(user_id)
	_Keycloak().grant_client_roles(keycloak_id, placed)


def _registry(token: str):
	url = da_profile.settings().url
	if not url:
		raise da_profile.RegistryUnavailable("not_configured")
	csrf = frappe.generate_hash(length=32)
	session = requests.Session()
	session.headers.update(
		{"Authorization": f"Bearer {token}", iam_tokens.CSRF_HEADER: csrf, "Accept": "application/json"}
	)
	session.cookies.set(iam_tokens.CSRF_COOKIE, csrf)
	return session, frappe._dict(url=url, register_id=STAFF_REGISTER_ID)


def _staff_record(session, conf, user: dict) -> dict | None:
	"""The Staff register record of a Keycloak user.

	The registry names the accounts it creates by the Staff ID; an account that existed before carries
	the record id as an attribute instead.
	"""
	hit = da_profile._find_by_da_id(session, conf, (user.get("username") or "").strip())
	record_id = str((hit or {}).get("internal_record_id") or "") or _attribute(user, RECORD_ID_ATTRIBUTE)
	if not record_id:
		return None
	record = da_profile._post(
		session,
		f"{conf.url}{da_profile.RECORD_PATH}",
		{"subject_register_id": conf.register_id, "subject_record_id": record_id},
	)
	return record if isinstance(record, dict) and record else None


def _key(value) -> str:
	"""`OROMIA_BUREAU_OF_AGRICULTURE` and `Oromia Bureau of Agriculture` compare equal."""
	return re.sub(r"[\W_]+", "", str(value or "")).casefold()


def _label(code: str) -> str:
	return code.replace("_", " ").title()


def _to_grievance(session, conf, keycloak: _Keycloak, record: dict) -> dict:
	profile = da_profile.profile_from_record(record)
	unmatched = {}

	department = None
	code = str(record.get("department") or "").strip()
	if code:
		department = next(
			(
				row.name
				for row in frappe.get_all("Grievance Department", fields=["name", "dept_name", "short_name"])
				if _key(code) in (_key(row.dept_name), _key(row.short_name))
			),
			None,
		)
		if not department:
			unmatched["department"] = _label(code)

	designation = None
	if profile.position:
		designation = next(
			(
				name
				for name in frappe.get_all("Grievance Officer Position", pluck="designation")
				if name and _key(name) == _key(profile.position)
			),
			None,
		)
		if not designation:
			unmatched["designation"] = _label(profile.position)

	# One area per level the record reaches: the form takes the one its rung is placed at.
	areas = {}
	for level in da_profile.GEO_LEVELS:
		area_code = getattr(profile.location, level)
		if not area_code:
			continue
		area = frappe.db.get_value(
			"Grievance Administrative Area",
			{"code": area_code, "level_name": level.title()},
			["name", "area_name", "path_code"],
			as_dict=True,
		)
		if area:
			areas[level.title()] = {"id": area.name, "name": area.area_name, "path_code": area.path_code}
		else:
			unmatched[level] = area_code

	reports_to = None
	if profile.reports_to:
		reports_to = _supervisor(session, conf, keycloak, profile.reports_to)
		if not reports_to:
			unmatched["reports_to"] = profile.reports_to

	return {
		"phone": profile.phone,
		"designation": designation,
		"department": department,
		"areas": areas,
		"reports_to": reports_to,
		"unmatched": unmatched,
	}


def _supervisor(session, conf, keycloak: _Keycloak, staff_id: str) -> str | None:
	"""The local User of the person with this Staff ID, or None when they have no login here."""
	for field in ("username", "da_registry_id"):
		if not frappe.db.has_column("User", field):
			continue
		found = frappe.db.get_value("User", {field: staff_id.upper(), "enabled": 1}, "name")
		if found:
			return found
	users = keycloak.call("GET", "/users", params={"username": staff_id, "exact": "true", "max": 2})
	if len(users or []) != 1:
		return None
	local = _local_users(
		users[0]["id"], (users[0].get("email") or "").strip().lower(), keycloak.login_option.key
	)
	return local[0] if local else None
