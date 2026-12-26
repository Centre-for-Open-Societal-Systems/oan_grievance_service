# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""Category assignment CRUD for the Administration Category Assignments tab.

A category assignment is a category-only Grievance RBAC Assignment: one desk per
(department, service category), with no area, type, or provider scope. Several
departments can serve the same category. The auto-escalate and notify-on-breach flags
are the desk's own. SLA days are the category's base Grievance SLA Rule's, shared by every
department serving that category. Deactivating a desk never touches the rule. Area-aware
desks are left alone and still win when they are the nearer match. Desk officers are
assigned standard role levels.

Handlers stay thin. Field and link checks live in the desk's `validate()`, and the
workflow (officer projection, base SLA days) lives in `services/category_assignment.py`.
"""

from collections import defaultdict

import frappe
from frappe import N_, _
from oan_auth_service.api.router import prefixed
from oan_auth_service.api.utils import (
	PageParams,
	api_doc,
	handle_api_errors,
	page_meta,
	require_capability,
	require_permission,
	success_response,
	validate_request,
)
from pydantic import BaseModel, Field, field_validator

from oan_grievance_service.api.v1._schemas import Body, NonBlank, blank_to_none
from oan_grievance_service.services import category_assignment as service
from oan_grievance_service.services import classification
from oan_grievance_service.services import constants as C
from oan_grievance_service.services.resolvers import resolve_department, resolve_service_category

route = prefixed("/api/v1/category-assignments")

DESK_FIELDS = [
	"name",
	"category_scope",
	"department_scope",
	"routing_strategy",
	"auto_escalate",
	"notify_on_breach",
	"active",
]


class CategoryAssignmentRecord(BaseModel):
	name: str
	service_category: str
	department: str | None = None
	l1_officer: str | None = None
	l1_officer_name: str | None = None
	l2_officer: str | None = None
	l2_officer_name: str | None = None
	sla_days: int | None = None
	auto_escalate: bool
	notify_on_breach: bool
	active: bool
	l1_role_level: str | None = None
	l2_role_level: str | None = None
	routing_strategy: str | None = None


class CategoryAssignmentData(BaseModel):
	assignment: CategoryAssignmentRecord


class CategoryAssignmentListData(BaseModel):
	assignments: list[CategoryAssignmentRecord]
	pagination: dict


class AssignmentRef(Body):
	assignment: NonBlank


class CreateCategoryAssignment(Body):
	service_category: NonBlank
	department: NonBlank | None = None
	l1_officer: NonBlank | None = None
	l2_officer: NonBlank | None = None
	sla_days: int | None = Field(default=None, ge=1, title=N_("SLA days"))
	auto_escalate: bool = True
	notify_on_breach: bool = True
	active: bool = True

	_blank = field_validator("department", "l1_officer", "l2_officer", mode="before")(blank_to_none)


class UpdateCategoryAssignment(Body):
	"""Partial update. Omitted fields stay as they are; department, l1_officer and l2_officer accept null."""

	assignment: NonBlank
	department: NonBlank | None = None
	l1_officer: NonBlank | None = None
	l2_officer: NonBlank | None = None
	sla_days: int = Field(default=None, ge=1, title=N_("SLA days"))
	auto_escalate: bool = None
	notify_on_breach: bool = None
	active: bool = None

	_blank = field_validator("department", "l1_officer", "l2_officer", mode="before")(blank_to_none)


class ListCategoryAssignments(PageParams, Body):
	"""Unknown query parameters are rejected, so a mistyped filter cannot return an unfiltered list."""

	service_category: str | None = None
	department: str | None = None
	active: bool | None = None

	_active_blank = field_validator("active", mode="before")(blank_to_none)


def _records(desks: list) -> list[dict]:
	"""Project desk rows to API records with one query each for officers, base SLA days, and names."""
	if not desks:
		return []
	officers = defaultdict(list)
	for row in frappe.get_all(
		"Grievance RBAC Assignment Officer",
		filters={"parent": ["in", [desk.name for desk in desks]], "parenttype": service.DOCTYPE},
		fields=["parent", "user", "role_level", "is_primary", "active", "reports_to"],
		order_by="parent, idx",
	):
		officers[row.parent].append(row)
	days = classification.base_days({desk.category_scope for desk in desks})
	splits = [service.split_officers(officers[desk.name]) for desk in desks]
	full_names = {
		row.name: row.full_name
		for row in frappe.get_all(
			"User",
			filters={"name": ["in", list({row.user for pair in splits for row in pair if row})]},
			fields=["name", "full_name"],
		)
	}
	records = []
	for desk, (primary, secondary) in zip(desks, splits, strict=True):
		records.append(
			CategoryAssignmentRecord(
				name=desk.name,
				service_category=desk.category_scope,
				department=desk.department_scope,
				l1_officer=primary.user if primary else None,
				l1_officer_name=full_names.get(primary.user) if primary else None,
				l2_officer=secondary.user if secondary else None,
				l2_officer_name=full_names.get(secondary.user) if secondary else None,
				sla_days=days.get(desk.category_scope),
				auto_escalate=bool(desk.auto_escalate),
				notify_on_breach=bool(desk.notify_on_breach),
				active=bool(desk.active),
				l1_role_level=primary.role_level if primary else None,
				l2_role_level=secondary.role_level if secondary else None,
				routing_strategy=desk.routing_strategy or None,
			).model_dump()
		)
	return records


def _record(name: str) -> dict:
	return _records(frappe.get_all(service.DOCTYPE, filters={"name": name}, fields=DESK_FIELDS))[0]


SLA_NOTE = (
	"auto_escalate and notify_on_breach are this rule's own. sla_days is the service category's "
	"base SLA rule, shared by every department that serves the category, so changing it here "
	"changes it for every department's rule on that category."
)


@route("", methods=("GET",), summary="List category assignments", tier="officer-core")
@handle_api_errors
@require_permission("Grievance RBAC Assignment", "report")
@require_capability(C.CAPABILITY_OFFICER_DESK)
@validate_request(ListCategoryAssignments)
@api_doc(
	summary="List category assignments",
	description="Admin list of category-to-department routing rules, filterable by category, department, and active flag. "
	+ "sla_days is the category's shared base SLA days; auto_escalate and notify_on_breach are each rule's own.",
	tags=["Administration"],
	response_model=CategoryAssignmentListData,
)
def list_assignments(
	service_category: str | None = None,
	department: str | None = None,
	active: bool | str | None = None,
	page: int | str = 1,
	page_size: int | str = 20,
	**kwargs,
):
	"""List category-only RBAC desks for the admin tab.

	Numeric and boolean parameters also accept str: frappe checks annotations before
	validate_request runs, and a bare int would turn a bad value into its own type error.
	"""
	params = PageParams(page=page, page_size=page_size)
	filters = service.desk_filters()
	if service_category:
		filters["category_scope"] = resolve_service_category(service_category)
	if department:
		filters["department_scope"] = resolve_department(department)
	if active is not None:
		filters["active"] = 1 if active else 0
	desks = frappe.get_all(
		service.DOCTYPE,
		filters=filters,
		fields=DESK_FIELDS,
		order_by="modified desc, name desc",
		offset=params.start,
		limit_page_length=params.page_size,
	)
	return success_response(
		data={
			"assignments": _records(desks),
			"pagination": page_meta(frappe.db.count(service.DOCTYPE, filters), params.page, params.page_size),
		},
		message=_("Category assignments retrieved"),
	)


@route("/<assignment>", methods=("GET",), summary="Get a category assignment", tier="officer-core")
@handle_api_errors
@require_permission("Grievance RBAC Assignment", "report")
@require_capability(C.CAPABILITY_OFFICER_DESK)
@validate_request(AssignmentRef)
@api_doc(
	summary="Get a category assignment",
	description="One category routing rule. The id is the category-only Grievance RBAC Assignment.",
	tags=["Administration"],
	response_model=CategoryAssignmentData,
)
def get_assignment(assignment: str, **kwargs):
	"""Return one category-only RBAC assignment."""
	return success_response(
		data={"assignment": _record(service.get_desk(assignment).name)},
		message=_("Category assignment retrieved"),
	)


@route("", methods=("POST",), summary="Create a category assignment", tier="officer-core")
@handle_api_errors
@require_permission("Grievance Settings", "write")
@require_capability(C.CAPABILITY_OFFICER_DESK)
@validate_request(CreateCategoryAssignment)
@api_doc(
	summary="Create a category assignment",
	description="Create the category-only Grievance RBAC Assignment for a service category, in one department "
	+ "or, with no department, in every department. One rule per department and category, including "
	+ "inactive rules. Officers are optional and can be added later. "
	+ SLA_NOTE,
	tags=["Administration"],
	response_model=CategoryAssignmentData,
)
def create_assignment(
	service_category: str,
	department: str | None = None,
	l1_officer: str | None = None,
	sla_days: int | str | None = None,
	l2_officer: str | None = None,
	auto_escalate: bool | str = True,
	notify_on_breach: bool | str = True,
	active: bool | str = True,
	**kwargs,
):
	"""Create a category-only RBAC desk and set the category's base SLA days."""
	desk = service.create(
		service_category=service_category,
		department=department,
		l1_officer=l1_officer,
		l2_officer=l2_officer,
		sla_days=sla_days,
		auto_escalate=auto_escalate,
		notify_on_breach=notify_on_breach,
		active=active,
	)
	return success_response(
		data={"assignment": _record(desk.name)},
		message=_("Category assignment created"),
	)


@route("/<assignment>", methods=("PATCH",), summary="Update a category assignment", tier="officer-core")
@handle_api_errors
@require_permission("Grievance Settings", "write")
@require_capability(C.CAPABILITY_OFFICER_DESK)
@validate_request(UpdateCategoryAssignment, exclude_unset=True)
@api_doc(
	summary="Update a category assignment",
	description="Change department, officers, SLA window, or the auto-escalate, notify-on-breach and active flags. "
	+ "The service category is fixed once created. "
	+ "Changing l1_officer or l2_officer replaces only that seat. Other officers on the desk, "
	+ "such as those added on the Nodal Officers tab, are kept. "
	+ SLA_NOTE,
	tags=["Administration"],
	response_model=CategoryAssignmentData,
)
def update_assignment(assignment: str, **kwargs):
	"""Update a category-only RBAC desk. `kwargs` holds only the fields the client sent."""
	desk = service.get_desk(assignment)
	if not kwargs:
		frappe.throw(_("No fields to update."), frappe.ValidationError)
	service.update(desk, kwargs)
	return success_response(
		data={"assignment": _record(desk.name)},
		message=_("Category assignment updated"),
	)


@route("/<assignment>", methods=("DELETE",), summary="Deactivate a category assignment", tier="officer-core")
@handle_api_errors
@require_permission("Grievance Settings", "write")
@require_capability(C.CAPABILITY_OFFICER_DESK)
@validate_request(AssignmentRef)
@api_doc(
	summary="Deactivate a category assignment",
	description="Retire a category routing rule. The RBAC desk stays for audit and is marked inactive. The category's SLA rules are not changed. Same as PATCH with active false.",
	tags=["Administration"],
	response_model=CategoryAssignmentData,
)
def deactivate_assignment(assignment: str, **kwargs):
	"""Deactivate a category-only RBAC desk. Repeating the call is a no-op."""
	desk = service.get_desk(assignment)
	service.update(desk, {"active": False})
	return success_response(
		data={"assignment": _record(desk.name)},
		message=_("Category assignment deactivated"),
	)
