"""Submitter profile registration, options and management endpoints."""

import frappe
from frappe import N_, _
from oan_auth_service.api.router import prefixed
from oan_auth_service.api.utils import (
	SafeEmail,
	handle_api_errors,
	require_capability,
	require_permission,
	success_response,
	validate_request,
)
from pydantic import BaseModel, Field

from oan_grievance_service.api.v1._options import (
	get_grievance_types,
	get_identity_schemes,
	get_phone_extensions,
	get_preferred_languages,
	get_service_categories,
	get_submission_types,
	get_submitter_types,
)
from oan_grievance_service.api.v1._schemas import PersonName
from oan_grievance_service.grievance_management.doctype.grievance.grievance import (
	MIN_DESCRIPTION_LENGTH,
)
from oan_grievance_service.grievance_management.doctype.grievance_attachment.grievance_attachment import (
	upload_limits,
)
from oan_grievance_service.grievance_management.doctype.grievance_submitter_profile.grievance_submitter_profile import (
	build_dedupe_key,
	split_dedupe_key,
)
from oan_grievance_service.services import constants as C
from oan_grievance_service.services.farmer_registry import farmer_contact_details, find_farmer
from oan_grievance_service.services.identity import (
	SCHEME_FAYDA,
	SCHEME_ORG,
	SCHEME_USER,
	SUBMITTER_TYPE_RULES,
	_validate_fayda_id,
	derive_dedupe_key,
	validate_mobile,
)

route = prefixed("/api/v1/submitters")


class RegisterSubmitterRequest(BaseModel):
	model_config = {"extra": "forbid"}

	submitter_type: str = Field(
		default="Individual Farmer",
		description="Submitter type (e.g. Individual Farmer, Cooperative, Development Agent, etc.)",
	)
	submitter_name: PersonName | None = Field(default=None, description="Submitter name or organization name")
	contact_mobile: str | None = Field(default=None, description="Contact mobile number")
	country_code: str | None = Field(default=None, description="Country phone code prefix (e.g. +251)")
	phone_number: str | None = Field(default=None, description="National phone number")
	contact_email: SafeEmail | None = Field(default=None, description="Contact email address")
	administrative_area: str | None = Field(default=None, description="Administrative area Link")
	administrative_unit: str | None = Field(default=None, description="Administrative unit / woreda / branch")
	preferred_language: str | None = Field(default=None, description="Preferred notification language")
	fayda_id: str | None = Field(
		default=None,
		title=N_("Fayda ID"),
		description="Fayda National ID (12 or 16 digits by default, set in Grievance Settings)",
	)
	registration_number: str | None = Field(
		default=None, description="Official organization registration/certificate number"
	)
	dedupe_key: str | None = Field(default=None, description="Explicit dedupe key")
	submission_channel: str | None = Field(
		default=None,
		description="Intake channel the profile registered through (an active Grievance "
		"Submission Type). Left empty when not sent.",
	)


class BlockSubmitterRequest(BaseModel):
	model_config = {"extra": "forbid"}

	reason: str = Field(..., min_length=1, description="Reason for blocking submitter")


def _is_farmer_submitter_type(submitter_type: str | None) -> bool:
	"""Return True if submitter type represents an Individual Farmer."""
	if not submitter_type:
		return False
	return submitter_type.strip() == "Individual Farmer"


def _create_or_update_submitter_profile(
	user: str | None,
	submitter_type: str = "Individual Farmer",
	submitter_name: str | None = None,
	contact_mobile: str | None = None,
	contact_email: str | None = None,
	administrative_area: str | None = None,
	administrative_unit: str | None = None,
	preferred_language: str | None = None,
	fayda_id: str | None = None,
	registration_number: str | None = None,
	dedupe_key: str | None = None,
	submission_channel: str | None = None,
	*,
	mobile_optional: bool = False,
	**kwargs,
):
	"""Internal helper to validate inputs and persist a Submitter Profile.

	`mobile_optional` is for a user-bound profile from a server-side caller: with no
	mobile number and no other identifier, the profile is keyed on the user.
	"""
	submitter_type = (submitter_type or "Individual Farmer").strip()

	if not frappe.db.exists("Grievance Submitter Type", submitter_type):
		frappe.throw(
			_("Submitter Type '{0}' does not exist.").format(submitter_type),
			frappe.ValidationError,
			title=_("Invalid Submitter Type"),
		)

	# None means "not sent": the profile is saved without a channel, or keeps the one it has.
	# The profile controller checks that a channel that is sent is active.
	submission_channel = str(submission_channel or "").strip() or None

	user_doc = (
		frappe.get_doc("User", user) if user and user != "Guest" and frappe.db.exists("User", user) else None
	)

	if not submitter_name and user_doc:
		submitter_name = (
			f"{user_doc.first_name or ''} {user_doc.last_name or ''}".strip()
			or user_doc.full_name
			or user_doc.name
		)
	submitter_name = (submitter_name or "").strip()
	if not submitter_name:
		frappe.throw(_("Submitter Name is required."), frappe.ValidationError, title=_("Missing Name"))

	incoming_phone = contact_mobile or kwargs.get("phone_number")
	country_code = kwargs.get("country_code")
	if incoming_phone:
		from oan_auth_service.api.utils import assemble_phone_number

		contact_mobile = assemble_phone_number(incoming_phone, country_code=country_code)

	if not contact_mobile and user_doc:
		contact_mobile = user_doc.mobile_no or ""
	contact_mobile = (contact_mobile or "").strip() or None
	if contact_mobile:
		contact_mobile = validate_mobile(contact_mobile)
	elif not mobile_optional:
		frappe.throw(
			_("Contact mobile number is required."), frappe.ValidationError, title=_("Missing Mobile")
		)

	if (
		not contact_email
		and user_doc
		and user_doc.email
		and not user_doc.email.endswith("@id.openagrinet.internal")
	):
		contact_email = user_doc.email
	contact_email = (contact_email or "").strip() or None

	if preferred_language and user_doc and frappe.db.exists("Language", preferred_language):
		user_doc.db_set("language", preferred_language, update_modified=False)

	# Derive dedupe key based on type and identifiers
	derived_key = derive_dedupe_key(
		submitter_type=submitter_type,
		mobile=contact_mobile,
		fayda_id=fayda_id,
		registration_number=registration_number,
		dedupe_key=dedupe_key,
	)
	rule = SUBMITTER_TYPE_RULES.get(submitter_type)
	if not derived_key and mobile_optional and user_doc and rule and rule.user_fallback:
		derived_key = build_dedupe_key(SCHEME_USER, user_doc.name)
	if not derived_key:
		frappe.throw(
			_("Submitter registration requires a valid contact phone number or identifier."),
			frappe.ValidationError,
			title=_("Identifier Required"),
		)

	is_farmer = _is_farmer_submitter_type(submitter_type)
	is_blocked = 0 if is_farmer else 1
	blocked_reason = None if is_farmer else _("Pending admin verification for non-farmer submitter type.")

	from oan_grievance_service.services.resolvers import resolve_administrative_area

	admin_area = (
		resolve_administrative_area(administrative_area, from_mds=True) if administrative_area else None
	)

	admin_unit = administrative_unit
	if admin_unit:
		admin_unit = str(admin_unit).strip()

	existing_name = frappe.db.get_value("Grievance Submitter Profile", {"dedupe_key": derived_key}, "name")
	if user_doc:
		own = frappe.db.get_value(
			"Grievance Submitter Profile", {"user": user_doc.name}, ["name", "dedupe_key"], as_dict=True
		)
		# A user-keyed profile holds this account's history, so it cannot move to another's key.
		if (
			own
			and existing_name
			and own.name != existing_name
			and split_dedupe_key(own.dedupe_key)[0] == SCHEME_USER
		):
			frappe.throw(
				_(
					"A Submitter Profile with dedupe key '{0}' is already registered under another account."
				).format(derived_key),
				frappe.DuplicateEntryError,
				title=_("Already Registered"),
			)
		existing_name = existing_name or (own and own.name)

	if existing_name:
		profile = frappe.get_doc("Grievance Submitter Profile", existing_name)
		# A user key with no user is someone's old account, not one for whoever takes that name.
		orphaned = not profile.user and split_dedupe_key(profile.dedupe_key)[0] == SCHEME_USER
		if user_doc and (orphaned or (profile.user and profile.user != user_doc.name)):
			frappe.throw(
				_(
					"A Submitter Profile with dedupe key '{0}' is already registered under another account."
				).format(derived_key),
				frappe.DuplicateEntryError,
				title=_("Already Registered"),
			)
		if user_doc:
			profile.user = user_doc.name
		profile.submitter_type = submitter_type
		profile.submitter_name = submitter_name
		# A user-fallback update has no phone to give, so it never removes the one on file.
		if contact_mobile:
			profile.contact_mobile = contact_mobile
		if contact_email:
			profile.contact_email = contact_email
		if submission_channel:
			profile.submission_channel = submission_channel

		# Preserve verified national / org key if no new explicit identifier was provided in the update
		old_scheme, _old_val = split_dedupe_key(profile.dedupe_key)
		has_explicit_id = bool(fayda_id or registration_number or dedupe_key)
		# Nor does a user key ever replace a phone or verified key, so a farmer promoted to
		# Development Agent through a phone-less login keeps their phone key.
		keep_key = old_scheme in (SCHEME_FAYDA, SCHEME_ORG) and not has_explicit_id
		if not keep_key and split_dedupe_key(derived_key)[0] != SCHEME_USER:
			profile.dedupe_key = derived_key

		if admin_area:
			profile.administrative_area = admin_area
		if admin_unit:
			profile.administrative_unit = admin_unit
		profile.active = 1
		if not is_farmer and not profile.is_blocked:
			profile.is_blocked = 1
			profile.blocked_reason = blocked_reason
		profile.save(ignore_permissions=True)
	else:
		profile = frappe.get_doc(
			{
				"doctype": "Grievance Submitter Profile",
				"user": user_doc.name if user_doc else None,
				"submitter_type": submitter_type,
				"submission_channel": submission_channel,
				"submitter_name": submitter_name,
				"contact_mobile": contact_mobile,
				"contact_email": contact_email,
				"dedupe_key": derived_key,
				"administrative_area": admin_area,
				"administrative_unit": admin_unit,
				"active": 1,
				"is_blocked": is_blocked,
				"blocked_reason": blocked_reason,
			}
		)
		profile.insert(ignore_permissions=True)

	return profile


@route(  # nosemgrep: frappe-semgrep-rules.rules.security.guest-whitelisted-method, tmp.frappe-semgrep-rules.rules.security.guest-whitelisted-method
	"/options",
	methods=("GET",),
	allow_guest=True,
	summary="Dropdown options and reference data for submitters",
	tier="public-reference",
	cache_seconds=C.REFERENCE_CACHE_SECONDS,
)
# nosemgrep: frappe-semgrep-rules.rules.security.guest-whitelisted-method
@handle_api_errors
def options(
	search_country: str | None = None,
	country: str | None = None,
	include_phone_extensions: bool | str = True,
	service_category: str | None = None,
):
	"""Dropdown options and reference data needed for submitters, intake and public registration.

	Args:
	    search_country (str, optional): Search term to filter country phone extensions (matches name, ISO code, or ISD).
	    country (str, optional): Exact country name or 2-letter ISO code (e.g. 'ET', 'Ethiopia').
	    include_phone_extensions (bool, optional): Whether to include country phone extensions (default True).
	    service_category (str, optional): Filter grievance types by a specific service category (e.g. 'Inputs').

	Returns:
	    submitter_types: Active submitter types (e.g. Individual Farmer, DA, Cooperative, NGO, etc.)
	    identity_schemes: Supported identity schemes (Fayda, Registration Number, Phone)
	    submission_types: Active intake channels (e.g. Mobile App, Web Portal, etc.)
	    preferred_languages: Supported notification languages
	    phone_extensions: Country phone extensions / dialing prefixes (ISD codes)
	    service_categories: Active service categories (e.g. Inputs, Schemes, Payments, etc.)
	    upload_limits: Files and bytes one response or status may carry, the size of one file,
	        and the accepted extensions
	    grievance_types: Active grievance types (optionally filtered by service_category),
	        each with is_sensitive (true when the case is handled confidentially and reached by link and PIN)
	"""
	# The message is translated, so a cached answer holds for one language only.
	frappe.local.response_headers.set("Vary", "Accept-Language")
	data = {
		"submitter_types": get_submitter_types(),
		"identity_schemes": get_identity_schemes(),
		"submission_types": get_submission_types(),
		"preferred_languages": get_preferred_languages(),
		"service_categories": get_service_categories(),
		"grievance_types": get_grievance_types(service_category=service_category),
		# The wizard validates the description client-side before it submits; the
		# server rule lives in services.identity and this is the same number.
		"min_description_length": MIN_DESCRIPTION_LENGTH,
		# The file pickers check against the limits the server enforces.
		"upload_limits": upload_limits(),
	}

	should_include_phones = str(include_phone_extensions).lower() not in ("0", "false", "no")
	if should_include_phones:
		data["phone_extensions"] = get_phone_extensions(search=search_country, country=country)

	return success_response(data=data, message=_("Options fetched successfully"))


@route(
	"/register",
	methods=("POST",),
	summary="Register or update submitter profile for authenticated user",
	tier="citizen-intake",
)
@route(
	"",
	methods=("POST",),
	summary="Register or update submitter profile for authenticated user",
	tier="citizen-intake",
)
@validate_request(RegisterSubmitterRequest)
@handle_api_errors
def register_submitter(
	submitter_type: str = "Individual Farmer",
	submitter_name: str | None = None,
	contact_mobile: str | None = None,
	country_code: str | None = None,
	phone_number: str | None = None,
	contact_email: str | None = None,
	administrative_area: str | None = None,
	administrative_unit: str | None = None,
	preferred_language: str | None = None,
	fayda_id: str | None = None,
	registration_number: str | None = None,
	dedupe_key: str | None = None,
	submission_channel: str | None = None,
	**kwargs,
):
	"""Register a Submitter Profile for the authenticated user.

	Only creates/updates the Submitter Profile record and links it to the logged-in User.
	Non-farmer submitter types (Cooperative, Development Agent, NGO, FPO, etc.) are registered in
	a blocked state (is_blocked=1) and require admin verification before filing grievances.
	"""
	if frappe.session.user == "Guest":
		frappe.throw(
			_("Authentication is required to register a submitter profile."),
			frappe.PermissionError,
			title=_("Authentication Required"),
		)

	profile = _create_or_update_submitter_profile(
		user=frappe.session.user,
		submitter_type=submitter_type,
		submitter_name=submitter_name,
		contact_mobile=contact_mobile,
		country_code=country_code,
		phone_number=phone_number,
		contact_email=contact_email,
		administrative_area=administrative_area,
		administrative_unit=administrative_unit,
		preferred_language=preferred_language,
		fayda_id=fayda_id,
		registration_number=registration_number,
		dedupe_key=dedupe_key,
		submission_channel=submission_channel,
		**kwargs,
	)

	scheme, ident_val = split_dedupe_key(profile.dedupe_key)
	# A user key is an internal login id, so it is never shown.
	is_user_key = scheme == SCHEME_USER
	identities = [{"scheme": scheme, "value": ident_val}] if scheme and ident_val and not is_user_key else []

	from oan_grievance_service.services.identity import mask_contact

	contact = mask_contact(profile, show_identity=True)

	from oan_grievance_service.services.administrative_area import external_area_id

	data = {
		"profile_id": profile.name,
		"submitter_type": profile.submitter_type,
		"submission_channel": profile.submission_channel,
		"submitter_name": profile.submitter_name,
		"contact_mobile": contact["contact_mobile"],
		"country_code": contact["country_code"],
		"phone_number": contact["phone_number"],
		"contact_email": contact["contact_email"],
		"dedupe_key": None if is_user_key else profile.dedupe_key,
		"identities": identities,
		"administrative_area": external_area_id(profile.administrative_area),
		"administrative_unit": profile.administrative_unit,
		"active": bool(profile.active),
		"is_blocked": bool(profile.is_blocked),
		"blocked_reason": profile.blocked_reason,
	}

	msg = (
		_("Submitter profile registered successfully.")
		if not profile.is_blocked
		else _(
			"Submitter profile registered. Non-farmer accounts require admin verification before submitting grievances."
		)
	)
	return success_response(data=data, message=msg)


@route(
	"/<profile_id>/unblock",
	methods=("POST",),
	summary="Unblock a submitter profile (Staff/Admin only)",
	tier="officer-core",
)
@handle_api_errors
@require_permission("Grievance Change Request", "create")
@require_capability(C.CAPABILITY_OFFICER_DESK)
def unblock_submitter(profile_id: str, **kwargs):
	"""Unblock a submitter profile, allowing them to file grievances."""
	if not frappe.db.exists("Grievance Submitter Profile", profile_id):
		frappe.throw(
			_("Submitter Profile '{0}' does not exist.").format(profile_id), frappe.DoesNotExistError
		)

	profile = frappe.get_doc("Grievance Submitter Profile", profile_id)
	profile.db_set({"is_blocked": 0, "blocked_reason": None}, update_modified=False)

	return success_response(
		data={
			"profile_id": profile.name,
			"is_blocked": False,
			"blocked_reason": None,
			"active": bool(profile.active),
		},
		message=_("Submitter profile unblocked successfully."),
	)


@route(
	"/<profile_id>/block",
	methods=("POST",),
	summary="Block a submitter profile (Staff/Admin only)",
	tier="officer-core",
)
@validate_request(BlockSubmitterRequest)
@handle_api_errors
@require_permission("Grievance Change Request", "create")
@require_capability(C.CAPABILITY_OFFICER_DESK)
def block_submitter(profile_id: str, reason: str, **kwargs):
	"""Block a submitter profile, preventing new grievance submissions."""
	if not frappe.db.exists("Grievance Submitter Profile", profile_id):
		frappe.throw(
			_("Submitter Profile '{0}' does not exist.").format(profile_id), frappe.DoesNotExistError
		)

	profile = frappe.get_doc("Grievance Submitter Profile", profile_id)
	profile.db_set({"is_blocked": 1, "blocked_reason": reason.strip()}, update_modified=False)

	return success_response(
		data={
			"profile_id": profile.name,
			"is_blocked": True,
			"blocked_reason": reason.strip(),
			"active": bool(profile.active),
		},
		message=_("Submitter profile blocked successfully."),
	)


@route(
	"/search",
	methods=("GET",),
	summary="Look a farmer up in the registry by Fayda ID",
	tier="officer-core",
)
@handle_api_errors
@require_permission("Grievance Submitter Profile", "report")
def search_farmer(fayda_id: str = "", **kwargs):
	"""Registry ID and name of the farmer with this Fayda ID."""
	fayda_id = fayda_id.strip()
	_validate_fayda_id(fayda_id)

	return success_response(
		data={"farmer": find_farmer(fayda_id)},
		message=_("Farmer found successfully."),
	)


@route(
	"/search/details",
	methods=("GET",),
	summary="Phone, email and location of a farmer found by search, to pre-fill a submitter",
	tier="officer-core",
)
@handle_api_errors
@require_permission("Grievance Submitter Profile", "report")
def farmer_details(registry_id: str = "", **kwargs):
	"""Contact details of the farmer with this registry ID (the `registry_id` that search returns)."""
	registry_id = registry_id.strip()
	if not registry_id:
		frappe.throw(_("Registry ID is required."), frappe.ValidationError)

	return success_response(
		data={"farmer": farmer_contact_details(registry_id)},
		message=_("Farmer details retrieved successfully."),
	)
