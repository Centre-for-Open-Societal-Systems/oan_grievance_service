# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""Officer management for the Administration tabs: Nodal Officers (L1), Senior Officers (L2),
Department Heads (L3) and Reviewers, through one resource configured by `role` and `level`.

An officer is a User placed on category desks through Grievance RBAC Assignment Officer
rows, so what an admin edits here is what routing, permissions and escalation read. The
officer id is the User id; `email` is the address the officer signs in with (`User.oan_login_email`,
falling back to `User.email`), because the User id may be an opaque synthetic one.

A department head is an L3 officer: a department's final escalation rung, who approves its
reassignments. A Reviewer is placed on a department's desks too, with read-only access limited
to those desks and no cases assigned to them. `role` defaults to Officer, which is exactly the
behaviour this resource had before reviewers and L3 existed.

Officers are not deleted: set `status` to Inactive. Performance metrics (assigned, resolved,
average time, resolution rate) are served by the statistics API, not by this resource.

An officer who is given a temporary password at creation, or one reissued here, cannot sign in
until they replace it through `POST /api/v1/auth/password/initial`. The mechanism lives in
oan_auth_service; this resource only decides who may issue one, and to whom.
"""

import logging
from typing import Literal

import frappe
from frappe import _
from oan_auth_service.api import operational_log as oplog
from oan_auth_service.api.router import prefixed
from oan_auth_service.api.utils import (
	PageParams,
	api_doc,
	check_rate_limit,
	handle_api_errors,
	page_meta,
	require_permission,
	success_response,
	validate_email_string,
	validate_request,
)
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from pydantic_core import InitErrorDetails, PydanticCustomError

from oan_grievance_service.api.v1._schemas import Body, NonBlank, PersonName, blank_to_none
from oan_grievance_service.permissions import is_unrestricted
from oan_grievance_service.services import officer as service
from oan_grievance_service.services import staff_directory

route = prefixed("/api/v1/officers")

Level = str
Status = Literal["Active", "On Leave", "Inactive"]
Role = Literal["Officer", "Reviewer"]


def normalize_email(value: str) -> str:
	"""The one place an officer's email is validated and canonicalised. The User id is this value."""
	return validate_email_string(value.strip()).lower()


def field_errors(model: type[BaseModel], errors: dict[str, str]) -> None:
	"""Raise one validation error per field, so `details` names each field at fault."""
	raise ValidationError.from_exception_data(
		model.__name__,
		[
			InitErrorDetails(type=PydanticCustomError("role_field", message), loc=(field,), input=None)
			for field, message in errors.items()
		],
	)


def role_or_default(value):
	"""Before-validator: a missing or blank role means Officer."""
	return "Officer" if value is None or (isinstance(value, str) and not value.strip()) else value


def validate_temporary_password(value: str | None) -> str | None:
	"""The temporary-password rule, which oan_auth_service owns.

	Imported on use so this module still loads against an auth service that predates it.
	"""
	if value is None:
		return None
	from oan_auth_service.api.utils import validate_temporary_password as rule

	return rule(value)


class OfficerAssignment(BaseModel):
	assignment: str
	service_category: str | None = None
	department: str | None = None
	level: Level | None = None
	region: str | None = None
	position_id: str | None = None
	active: bool
	on_leave: bool


class OfficerRecord(BaseModel):
	name: str
	full_name: str
	role: Role
	designation: str | None = None
	level: Level | None = None
	department: str | None = None
	email: str
	phone: str | None = None
	must_change_password: bool = False
	region: str | None = None
	region_name: str | None = None
	status: Status
	service_categories: list[str]
	reports_to: str | None = None
	reports_to_name: str | None = None
	assignments: list[OfficerAssignment]


class OfficerData(BaseModel):
	officer: OfficerRecord


class OfficerListData(BaseModel):
	officers: list[OfficerRecord]


class StatusCounts(BaseModel):
	active: int
	on_leave: int
	inactive: int
	total: int


class OfficerRef(Body):
	officer: NonBlank


class CreateOfficer(Body):
	"""An officer needs a level; a Reviewer is placed on the same desks without one.

	`level` and `service_categories` are required for an Officer; an L3 may omit the categories.
	`department` is optional: without it the officer sits on the category desks that have no
	department. A Reviewer needs the categories whose desks they read, and has no level or
	supervisor, so those are refused for them. The checks are in one model validator because
	they depend on `role`.
	"""

	full_name: PersonName = Field(min_length=1)
	email: NonBlank
	role: Role = "Officer"
	designation: NonBlank | None = None
	level: Level | None = None
	department: NonBlank | None = None
	service_categories: list[NonBlank] | None = None
	phone: str | None = None
	region: str | None = None
	status: Status = "Active"
	reports_to: str | None = None
	create_department: bool = Field(
		False,
		description="Department head (L3) only: create the department; refused when it already exists",
	)
	keycloak_id: NonBlank | None = Field(
		None,
		description="The Keycloak user picked from GET /officers/directory. Their login is created if "
		+ "missing, its email is used instead of `email`, and they are given the officer role in Keycloak",
	)

	_email = field_validator("email")(normalize_email)
	_blank = field_validator(
		"phone",
		"region",
		"reports_to",
		"designation",
		"level",
		"department",
		mode="before",
	)(blank_to_none)

	@model_validator(mode="after")
	def _fields_follow_role(self):
		errors = {}
		# An Officer's department and categories are checked once the caller is known: a Desk
		# Head's officers go on the head's own records.
		if self.role != "Officer":
			if not self.service_categories:
				errors["service_categories"] = f"Required when role is {self.role}: give at least one"
		if self.role == "Officer":
			if not self.level:
				errors["level"] = "Required when role is Officer"
		else:
			for field in ("level", "reports_to"):
				if getattr(self, field):
					errors[field] = f"Not accepted when role is {self.role}: it applies to officers only"
			if self.status == "On Leave":
				errors["status"] = "A Reviewer is Active or Inactive, not On Leave"
		if errors:
			field_errors(type(self), errors)
		return self


class ResetTemporaryPassword(Body):
	officer: NonBlank
	temporary_password: str = Field(max_length=128)

	_temporary_password = field_validator("temporary_password")(validate_temporary_password)


class UpdateOfficer(Body):
	"""Partial update. Omitted fields stay as they are. `email` is fixed once created."""

	officer: NonBlank
	# An explicit null is refused for level, full_name, designation, status and
	# service_categories: they are changed or left, not cleared. department, phone, region
	# and reports_to accept null and clear the value.
	level: Level = None
	full_name: PersonName = Field(None, min_length=1)
	designation: NonBlank = None
	department: NonBlank | None = None
	phone: str | None = None
	region: str | None = None
	status: Status = None
	service_categories: list[NonBlank] = Field(default=None, min_length=1)
	reports_to: str | None = None

	_blank = field_validator("phone", "region", "reports_to", mode="before")(blank_to_none)


class OfficerFilters(Body):
	"""Filters shared by the list and the status counts.

	Unknown query parameters are rejected, so a mistyped filter cannot return an unfiltered
	list. A Reviewer has no level, so asking for one with that role is refused rather than
	answered with an empty page.
	"""

	role: Role = "Officer"
	level: Level | None = None
	department: str | None = None
	service_category: str | None = None
	region: str | None = None
	q: str | None = None
	position: str | None = None

	_role = field_validator("role", mode="before")(role_or_default)
	_blank = field_validator(
		"level", "department", "service_category", "region", "q", "position", mode="before"
	)(blank_to_none)

	@model_validator(mode="after")
	def _filters_follow_role(self):
		if self.role == "Reviewer" and self.level:
			field_errors(
				type(self), {"level": "Not accepted when role is Reviewer: it applies to officers only"}
			)
		return self


class OfficerCandidate(BaseModel):
	name: str
	full_name: str
	email: str
	phone: str | None = None
	delegated: bool


class OfficerCandidateData(BaseModel):
	candidates: list[OfficerCandidate]


class CandidatesQuery(Body):
	role: Role = "Officer"
	q: str | None = None
	limit: int = Field(default=50, ge=1, le=200)

	_role = field_validator("role", mode="before")(role_or_default)
	_q = field_validator("q", mode="before")(blank_to_none)


class StatusCountsQuery(OfficerFilters):
	"""The list's filters without `status`, which the counts break down by."""


class ListOfficers(PageParams, OfficerFilters):
	status: Status | None = None

	_status_blank = field_validator("status", mode="before")(blank_to_none)

	@model_validator(mode="after")
	def _status_follows_role(self):
		if self.role == "Reviewer" and self.status == "On Leave":
			field_errors(type(self), {"status": "A Reviewer is Active or Inactive, not On Leave"})
		return self


@route("", methods=("GET",), summary="List officers", tier="officer-core")
@handle_api_errors
@require_permission("Grievance RBAC Assignment", "report")
@validate_request(ListOfficers)
@api_doc(
	summary="List officers",
	description="Admin list of officers (role Officer, the default) or Reviewers. level L3 lists the "
	+ "department heads, which the Admin tab shows. Filterable by level, department, status, "
	+ "service category and region. region matches the area and every area under it. position is a Position ID. q matches name "
	+ "or email. A Reviewer has no level, so level is refused for role Reviewer, and so is "
	+ "status On Leave. Listing Reviewers needs an admin role: a Review Officer reads Officer "
	+ "lists only.",
	tags=["Administration"],
	response_model=OfficerListData,
)
def list_officers(
	role: str = "Officer",
	level: str | None = None,
	department: str | None = None,
	status: str | None = None,
	service_category: str | None = None,
	region: str | None = None,
	q: str | None = None,
	position: str | None = None,
	page: int | str = 1,
	page_size: int | str = 20,
	**kwargs,
):
	"""List accounts of one role by name.

	Numeric parameters also accept str: frappe checks annotations before validate_request
	runs, and a bare int would turn a bad value into its own type error.
	"""
	service.assert_may_read(role)
	params = PageParams(page=page, page_size=page_size)
	ids, total = service.list_officers(
		role=role,
		level=level,
		department=department,
		status=status,
		service_category=service_category,
		region=region,
		q=q,
		position=position,
		start=params.start,
		page_size=params.page_size,
	)
	return success_response(
		data={"officers": service.records(ids)},
		message=_("Officers retrieved"),
		pagination=page_meta(total, params.page, params.page_size),
	)


# Registered before `/<officer>` so the dynamic route never captures "candidates".
@route(
	"/candidates", methods=("GET",), summary="List accounts that can be made officers", tier="officer-core"
)
@handle_api_errors
@require_permission("Grievance RBAC Assignment", "write")
@validate_request(CandidatesQuery)
@api_doc(
	summary="List accounts that can be made officers",
	description="Enabled logins that hold the Officer (or, for role Reviewer, the Review Officer) "
	+ "role but are on no desk, so hold no position yet. Place one with POST /api/v1/officers. An "
	+ "identity-provider login shows up here once the provider has granted the role. q matches "
	+ "name or email. System Manager and Administrator accounts are never listed.",
	tags=["Administration"],
	response_model=OfficerCandidateData,
)
def officer_candidates(role: str = "Officer", q: str | None = None, limit: int | str = 50, **kwargs):
	"""Return the holders of the officer role who are on no desk."""
	return success_response(
		data={"candidates": service.list_candidates(role=role, q=q, limit=int(limit))},
		message=_("Officer candidates retrieved"),
	)


class DirectoryQuery(Body):
	q: NonBlank = Field(min_length=2, max_length=100)


class DirectoryUserRef(Body):
	keycloak_id: NonBlank


class DirectoryUser(BaseModel):
	keycloak_id: str
	username: str
	full_name: str
	email: str
	phone: str
	officer_role: Role | None = None


class DirectoryData(BaseModel):
	users: list[DirectoryUser]


class PrefillArea(BaseModel):
	id: str
	name: str
	path_code: str


class OfficerPrefill(BaseModel):
	full_name: str
	phone: str
	designation: str | None = None
	department: str | None = None
	areas: dict[str, PrefillArea]
	reports_to: str | None = None
	unmatched: dict[str, str]


class DirectoryPrefillData(BaseModel):
	user: DirectoryUser
	registry_status: Literal["found", "not_found", "unavailable"]
	prefill: OfficerPrefill | None = None


# Registered before `/<officer>` so the dynamic route never captures "directory".
@route("/directory", methods=("GET",), summary="Search Keycloak users", tier="officer-core")
@handle_api_errors
@require_permission("Grievance RBAC Assignment", "write")
@validate_request(DirectoryQuery)
@api_doc(
	summary="Search Keycloak users",
	description="Enabled Keycloak users whose username, name or email matches q (at least 2 "
	+ "characters), up to 20, read with the service account. officer_role is set for someone who is "
	+ "already an officer or reviewer. Answers 502 when Keycloak is not set up or cannot be reached.",
	tags=["Administration"],
	response_model=DirectoryData,
)
def search_directory(q: str, **kwargs):
	"""Return the Keycloak users matching q."""
	check_rate_limit(f"rl:officer_directory:{frappe.session.user}", limit=60, seconds=60)
	return success_response(data={"users": staff_directory.search(q)}, message=_("Users retrieved"))


@route(
	"/directory/<keycloak_id>",
	methods=("GET",),
	summary="Get the officer prefill of a Keycloak user",
	tier="officer-core",
)
@handle_api_errors
@require_permission("Grievance RBAC Assignment", "write")
@validate_request(DirectoryUserRef)
@api_doc(
	summary="Get the officer prefill of a Keycloak user",
	description="What the Staff register holds about the person, mapped to grievance values: "
	+ "designation, department, area per level, reports_to and phone. registry_status is not_found "
	+ "when they are not in the register and unavailable when it cannot be read; prefill is then null. "
	+ "Values the register has but this service cannot match are listed by name in prefill.unmatched.",
	tags=["Administration"],
	response_model=DirectoryPrefillData,
)
def directory_prefill(keycloak_id: str, **kwargs):
	"""Return one Keycloak user with their Staff register prefill."""
	check_rate_limit(f"rl:officer_directory_prefill:{frappe.session.user}", limit=60, seconds=60)
	return success_response(data=staff_directory.prefill(keycloak_id), message=_("Prefill retrieved"))


# Registered before `/<officer>` so the dynamic route never captures "status-counts".
@route("/status-counts", methods=("GET",), summary="Count officers by status", tier="officer-core")
@handle_api_errors
@require_permission("Grievance RBAC Assignment", "report")
@validate_request(StatusCountsQuery)
@api_doc(
	summary="Count officers by status",
	description="Active, On Leave and Inactive totals for the officers tabs, so the UI shows the "
	+ "counts from here instead of hardcoding them. Takes the list's filters (role, level, "
	+ "department, service_category, region, position, q) without status, so a tab's counts follow the "
	+ "same filters as its list. Each person is counted once, in the status the record shows: "
	+ "the most available of their desk rows wins. The list's status filter matches an account "
	+ "with a row in that status, so one whose rows differ can be on two pages and is still one "
	+ "count here. A Reviewer has no On Leave. Counting Reviewers needs an admin role, as "
	+ "listing them does.",
	tags=["Administration"],
	response_model=StatusCounts,
)
def officer_status_counts(
	role: str = "Officer",
	level: str | None = None,
	department: str | None = None,
	service_category: str | None = None,
	region: str | None = None,
	q: str | None = None,
	position: str | None = None,
	**kwargs,
):
	"""Count the accounts the list would return, by status."""
	service.assert_may_read(role)
	counts = service.status_counts(
		role=role,
		level=level,
		department=department,
		service_category=service_category,
		region=region,
		q=q,
		position=position,
	)
	return success_response(data=counts, message=_("Officer status counts retrieved"))


@route("/<officer>", methods=("GET",), summary="Get an officer", tier="officer-core")
@handle_api_errors
@require_permission("Grievance RBAC Assignment", "report")
@validate_request(OfficerRef)
@api_doc(
	summary="Get an officer",
	description="One officer, department head or Reviewer with the desks (RBAC assignments) "
	+ "they sit on. The id is the User id and email is the login email. Reading a Reviewer needs an admin role.",
	tags=["Administration"],
	response_model=OfficerData,
)
def get_officer(officer: str, **kwargs):
	"""Return one account."""
	found = service.record(officer)
	service.assert_may_read(found["role"])
	return success_response(data={"officer": found}, message=_("Officer retrieved"))


@route("", methods=("POST",), summary="Create an officer", tier="officer-core")
@handle_api_errors
@require_permission("Grievance RBAC Assignment", "write")
@validate_request(CreateOfficer)
@api_doc(
	summary="Create an officer",
	description="Make a login an officer or a Reviewer on the category desks of a department. "
	+ "role defaults to Officer. An Officer needs level (L1, L2 or L3) and service_categories; "
	+ "department and designation are optional. Without a department the officer sits on the "
	+ "category assignments that have no department. Level L3 makes a category admin, who may also "
	+ "leave out the service_categories (a last-resort desk for every case); a more specific head "
	+ "always wins over them. Only one category admin handles a category in a department, or a "
	+ "category with no department; a second is refused. A Reviewer needs service_categories and takes no level or "
	+ "reports_to: they read those desks' cases only, are never assigned one and cannot change "
	+ "one. For an L1, L2 or Reviewer every service category must already have a category "
	+ "assignment for the department (or with no department). For an L3 a missing "
	+ "category assignment is created with the head on it, and with create_department (default "
	+ "false) the department is created too, refused when it already exists. reports_to is an L2 officer and is only for "
	+ "an L1. The email must already have a login; an unknown email is a 404. The login keeps its own "
	+ "password and roles and is given the officer or review role; a System Manager or Administrator "
	+ "is never managed here. With keycloak_id the login is created if missing and the role is also "
	+ "given in Keycloak; if Keycloak refuses, nothing is created.",
	tags=["Administration"],
	response_model=OfficerData,
)
def create_officer(
	full_name: str,
	email: str,
	role: str = "Officer",
	designation: str | None = None,
	level: str | None = None,
	department: str | None = None,
	service_categories: list | None = None,
	phone: str | None = None,
	region: str | None = None,
	status: str = "Active",
	reports_to: str | None = None,
	create_department: bool = False,
	keycloak_id: str | None = None,
	**kwargs,
):
	"""Create an officer, department head or reviewer."""
	caller = frappe.session.user
	fields = service.scope_create(
		caller,
		{
			"create_department": create_department,
			"role": role,
			"full_name": full_name,
			"designation": designation,
			"level": level,
			"department": department,
			"email": email,
			"service_categories": service_categories,
			"phone": phone,
			"region": region,
			"status": status,
			"reports_to": reports_to,
		},
	)
	if is_unrestricted(caller) and role == "Officer" and not service.is_head(level):
		if not service_categories:
			field_errors(CreateOfficer, {"service_categories": "Required for a non-head officer"})
	if keycloak_id:
		# After the scope checks, so a refused caller creates no account.
		fields["user_id"], fields["email"] = staff_directory.ensure_login(keycloak_id)
	user_id = service.create(**fields)
	if keycloak_id:
		# Last, so a refused officer leaves no role behind; a refusal here rolls the officer back.
		staff_directory.grant_role(keycloak_id, service.FRAPPE_ROLES[role])
	return success_response(data={"officer": service.record(user_id)}, message=_("{0} created").format(role))


@route("/<officer>", methods=("PATCH",), summary="Update an officer", tier="officer-core")
@handle_api_errors
@require_permission("Grievance RBAC Assignment", "write")
@validate_request(UpdateOfficer, exclude_unset=True)
@api_doc(
	summary="Update an officer",
	description="Change name, designation, phone, level, department, region, status, service "
	+ "categories or supervisor. Set status to Inactive to deactivate: the account's desk rows "
	+ "are retired too, and a Reviewer's login is disabled and its sessions and refresh tokens "
	+ "ended, so it cannot sign in. service_categories replaces the whole list. Changing level "
	+ "clears the officer's supervisor, and an L2 with L1 officers reporting to them cannot "
	+ "change level. A Reviewer has no level or supervisor, so those are refused, and so is "
	+ "On Leave. An account cannot deactivate itself. email and role are fixed once created. A "
	+ "System Manager or Administrator is never updated here.",
	tags=["Administration"],
	response_model=OfficerData,
)
def update_officer(officer: str, **kwargs):
	"""Update an account. `kwargs` holds only the fields the client sent."""
	if not kwargs:
		frappe.throw(_("No fields to update."), frappe.ValidationError)
	service.update(officer, service.scope_update(frappe.session.user, officer, kwargs))
	return success_response(data={"officer": service.record(officer)}, message=_("Officer updated"))


@route(
	"/<officer>/password-resets",
	methods=("POST",),
	summary="Issue a new temporary password",
	tier="officer-core",
)
@handle_api_errors
@require_permission("Grievance Settings", "write")
@validate_request(ResetTemporaryPassword)
@api_doc(
	summary="Issue a new temporary password",
	description="Set a new temporary password on an officer or Reviewer who cannot sign in, for "
	+ "example after a forgotten password. The account's current sessions end at once and its "
	+ "holder must replace the password through /api/v1/auth/password/initial before signing "
	+ "in. Not available for an account that itself holds an admin role, nor for your own "
	+ "account. Limited to 10 requests per admin every 5 minutes, and logged.",
	tags=["Administration"],
	response_model=OfficerData,
)
def reset_temporary_password(officer: str, temporary_password: str, **kwargs):
	"""Reissue a temporary password to an officer or reviewer. The account must already exist."""
	check_rate_limit(f"rl:officer_temporary_password:{frappe.session.user}", limit=10, window=300)

	service.reset_temporary_password(officer, temporary_password)
	found = service.record(officer)
	# A privileged action, so WARNING: a site that hides INFO chatter still keeps it. The officer
	# is an email address, so the event carries it masked. The password itself is never passed.
	oplog.emit(
		"security.temporary_password_reissued",
		logging.WARNING,
		user=frappe.session.user,
		target_user=officer,
		target_role=found["role"],
	)
	return success_response(
		data={"officer": found},
		message=_("Temporary password issued. The officer must set their own password before signing in."),
	)
