# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""Keep desk rows in step with the registry and identitygovernance, with a service account.

The job starts from the people holding the Grievance Officer role, directly or through a group:
being in a register alone does not make someone an officer. It seats those with no desk row,
moves those whose record was approved since the last run, and switches off the From Registry
rows of those whose account is disabled or who lost the role.

A scheduled job has no user token, so it uses its own client (`registry_sync_client_id` and
`registry_sync_client_secret` in site_config). The client needs `view-users` and `view-clients`
of `realm-management`, and read access to the Staff and DA registers.

The same rules as at sign-in apply (see registry_onboarding). Each person is committed on their
own, so a run that stops is carried on by the next one.
"""

import time
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import frappe
import requests
from oan_auth_service.api import iam_users
from oan_auth_service.api import operational_log as oplog
from oan_auth_service.config.settings import iam_service_for_issuer, iam_services

from oan_grievance_service.services import constants as C
from oan_grievance_service.services import da_profile, registry_onboarding

# Sign-ins of the staff realm resolve to this login option, and a user's name is derived from it.
LOGIN_OPTION = "agent"
PAGE_SIZE = 100
TIMEOUT_SECONDS = 10
JOB_TIMEOUT_SECONDS = 3600
# When the last clean run started; records approved after it are read again.
SINCE_KEY = "grievance_registry_sync_since"
# A role holder who could not be seated is tried again after a day, or when their record changes.
SKIP_KEY = "grievance_registry_sync_skip:"
SKIP_SECONDS = 24 * 60 * 60


class Keycloak:
	"""The service account's token, and the few admin reads the job needs."""

	def __init__(self, service, client_id: str, secret: str):
		self.issuer = service.issuer.rstrip("/")
		self.application = service.application
		self.client_id, self.secret = client_id, secret
		self.expires = 0.0
		self.value = self.client_uuid = ""

	def token(self) -> str:
		if time.time() >= self.expires:
			response = requests.post(
				f"{self.issuer}/protocol/openid-connect/token",
				data={
					"grant_type": "client_credentials",
					"client_id": self.client_id,
					"client_secret": self.secret,
				},
				timeout=TIMEOUT_SECONDS,
			)
			response.raise_for_status()
			body = response.json()
			self.value = body["access_token"]
			self.expires = time.time() + body.get("expires_in", 60) - 30
		return self.value

	def _get(self, path: str, **params):
		response = requests.get(
			self.issuer.replace("/realms/", "/admin/realms/") + path,
			params=params,
			headers={"Authorization": f"Bearer {self.token()}"},
			timeout=TIMEOUT_SECONDS,
		)
		response.raise_for_status()
		return response.json()

	def _pages(self, path: str):
		first = 0
		while True:
			page = self._get(path, first=first, max=PAGE_SIZE)
			yield from page
			if len(page) < PAGE_SIZE:
				return
			first += PAGE_SIZE

	def client_path(self) -> str:
		if not self.client_uuid:
			self.client_uuid = self._get("/clients", clientId=self.application)[0]["id"]
		return f"/clients/{self.client_uuid}"

	def holders(self, role: str) -> list[dict]:
		"""Every account with the client role `role`, given to them or to a group of theirs."""
		path = f"{self.client_path()}/roles/{quote(role)}"
		found = {account["id"]: account for account in self._pages(f"{path}/users")}
		for group in self._pages(f"{path}/groups"):
			for account in self._pages(f"/groups/{group['id']}/members"):
				found[account["id"]] = account
		return list(found.values())

	def principal(self, account: dict, username: str) -> dict:
		"""What this person's sign-in would carry, as far as the admin API knows it."""
		path = f"/users/{account['id']}/role-mappings{self.client_path()}/composite"
		roles = self._get(path)
		return {
			"sub": account["id"],
			"preferred_username": username,
			"given_name": account.get("firstName"),
			"family_name": account.get("lastName"),
			"email": account.get("email"),
			"client_roles": {self.application: [role["name"] for role in roles]},
		}


def enqueue() -> None:
	"""Scheduler entry point."""
	if not frappe.db.get_single_value("Grievance Settings", "auto_onboard_from_registry"):
		return
	if not (frappe.conf.get("registry_sync_client_id") and frappe.conf.get("registry_sync_client_secret")):
		return
	frappe.enqueue(
		"oan_grievance_service.services.registry_sync.sync",
		queue="long",
		timeout=JOB_TIMEOUT_SECONDS,
		job_id="grievance_registry_sync",
		deduplicate=True,
	)


def sync() -> None:
	agent = next((s for s in iam_services() if s.key == LOGIN_OPTION), None)
	# Ask the way sign-in does, so the user names match.
	service = agent and iam_service_for_issuer(agent.issuer, azp=agent.client_id)
	if not service:
		oplog.log_error(title="oan_grievance_service: registry sync", message="no staff login option")
		return
	keycloak = Keycloak(service, frappe.conf.registry_sync_client_id, frappe.conf.registry_sync_client_secret)
	conf = da_profile.settings()
	# An hour's overlap covers clock differences with the registry.
	started = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")

	holders = {}
	for account in keycloak.holders(C.ROLE_OFFICER):
		username = str(account.get("username") or "").upper()
		# Registry accounts are named by their Staff ID or DA-ID.
		if username.startswith((da_profile.STAFF_ID_PREFIX, "DA-")):
			holders[iam_users.user_name_for_sub(account["id"], service.key)] = (username, account)
	if not holders:
		# More likely a wrong client or missing permission than everyone leaving: change nothing.
		oplog.log_error(title="oan_grievance_service: registry sync", message="no role holders found")
		return

	changed = _changed(keycloak, conf, frappe.db.get_global(SINCE_KEY))
	rows = {}
	for row in frappe.get_all(registry_onboarding.ROW, fields=["user", "active", "from_registry"]):
		rows.setdefault(row.user, []).append(row)

	clean = True
	for user, (username, account) in holders.items():
		mine = rows.get(user, [])
		if any(not row.from_registry for row in mine):
			continue
		updated = changed is None or username in changed
		if not account.get("enabled"):
			if any(row.active for row in mine):
				clean &= _one(username, registry_onboarding.unseat, user)
		elif not mine:
			if updated or not frappe.cache.get_value(SKIP_KEY + user):
				clean &= _one(username, _seat, keycloak, service, conf, account, username, user)
		elif updated or not any(row.active for row in mine):
			clean &= _one(username, _seat, keycloak, service, conf, account, username, user)

	# Seated from the registry but no longer listed: the role may have been taken away.
	gone = [
		u for u, mine in rows.items() if u not in holders and any(r.from_registry and r.active for r in mine)
	]
	for user in gone:
		username = frappe.db.get_value("User", user, "username") or ""
		clean &= _one(username, _check_gone, keycloak, service, username, user)

	if clean:
		frappe.db.set_global(SINCE_KEY, started)


def _changed(keycloak: Keycloak, conf, since: str | None) -> set[str] | None:
	"""IDs of the records approved since `since`, or None on the first run."""
	if not since:
		return None
	found = set()
	for register_id in (conf.staff_register_id, conf.register_id):
		page = 1
		while True:
			session = da_profile.session_for(keycloak.token())
			hits = da_profile.approved_since(session, conf, register_id, since, page, PAGE_SIZE)
			found.update(str(hit.get("functional_record_id") or "").upper() for hit in hits)
			if len(hits) < PAGE_SIZE:
				break
			page += 1
	return found


def _one(username: str, step, *args) -> bool:
	"""Run one person's step in its own transaction. Returns False when it failed."""
	try:
		step(*args)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
		return True
	except Exception:
		frappe.db.rollback()
		frappe.clear_messages()
		_log("failed", username, frappe.get_traceback())
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
		return False


def _seat(keycloak: Keycloak, service, conf, account: dict, username: str, user: str) -> None:
	staff = username.startswith(da_profile.STAFF_ID_PREFIX)
	register_id = conf.staff_register_id if staff else conf.register_id
	session = da_profile.session_for(keycloak.token())
	hit = da_profile.find_by_id(session, conf, username, register_id)
	profile = hit and da_profile.read_profile(session, conf, register_id, hit["internal_record_id"])
	if not profile:
		_skip(user, username, "no register record")
		return
	new = not frappe.db.exists(registry_onboarding.ROW, {"user": user})
	principal = keycloak.principal(account, username)
	iam_users.resolve_user(principal, service)
	iam_users.sync_roles(user, principal, service)
	iam_users.sync_profile(user, {**principal, "phone_number": profile.phone})
	if not registry_onboarding.seat(user, profile, principal) and new:
		# Nothing to seat them on: leave no user behind.
		frappe.db.rollback()
		_skip(user, username, "no desk for their designation", profile.position)


def _check_gone(keycloak: Keycloak, service, username: str, user: str) -> None:
	"""Unseat only on proof: the account is found, and is disabled or lacks the role."""
	account = username and keycloak.account(username)
	if not account or iam_users.user_name_for_sub(account["id"], service.key) != user:
		return
	principal = keycloak.principal(account, username)
	if not account.get("enabled") or C.ROLE_OFFICER not in iam_users.granted_roles(principal, service):
		registry_onboarding.unseat(user)


def _skip(user: str, username: str, why: str, detail: str = "") -> None:
	frappe.cache.set_value(SKIP_KEY + user, 1, expires_in_sec=SKIP_SECONDS)
	_log(f"skipped, {why}", username, detail)


def _log(what: str, username: str, detail: str = "") -> None:
	oplog.log_error(
		title=f"oan_grievance_service: registry sync {what}",
		message=f"{oplog.mask_user(username)!r}\n{detail}",
		defer_insert=True,
	)
