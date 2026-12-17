"""Filing a grievance: what follows the insert, and the intake that needs only a phone number.

`record_submission` and `dispatch_filed` are the two halves every channel shares around
`doc.insert` (the first timeline entry; then notification, duplicate flagging and routing).
`file_from_ivr` is the IVR webhook's whole filing: the caller's profile, the case and what follows.
"""

from datetime import UTC, datetime

import frappe
from frappe import _
from frappe.utils import convert_utc_to_system_timezone, now_datetime

from oan_grievance_service.grievance_management.doctype.grievance_submitter_profile.grievance_submitter_profile import (
	build_dedupe_key,
)
from oan_grievance_service.grievance_management.doctype.grievance_timeline.grievance_timeline import (
	GrievanceTimeline,
)
from oan_grievance_service.services import constants as C
from oan_grievance_service.services import duplicates, guest_access, identity, notifications, routing

PROFILE = "Grievance Submitter Profile"


def record_submission(doc, created_on=None):
	"""The timeline entry that opens a filed case, written by whoever filed it."""
	submitter_user = frappe.db.get_value(PROFILE, doc.submitter, "user") if doc.submitter else None
	return GrievanceTimeline.record(
		grievance=doc.name,
		entry_type="submission",
		is_internal=False,
		body=(doc.description or "").strip() or f"Grievance submitted ({doc.ticket_number})",
		author_user=doc.assisted_by_officer
		or submitter_user
		or (frappe.session.user if frappe.session.user != "Guest" else None),
		author_type="submitter",
		ref_doctype="Grievance",
		ref_docname=doc.name,
		created_on=created_on,
	)


def dispatch_filed(doc, flag_duplicates=True):
	"""Tell the submitter, flag look-alikes and queue routing, once the case is in.

	A sensitive or anonymous case sends its submitter the link and PIN they open it with (STG-518)
	in place of the acknowledgement, on each channel that takes it, so they get one message. A
	failure there is logged, the acknowledgement goes as usual and the filing stands.
	"""
	link_channels = guest_access.issue(doc, guest_access.SOURCE_FILING)
	notifications.queue(doc, C.EVENT_SUBMISSION_RECEIVED, skip_submitter_channels=link_channels)
	if finish_at_intake(doc):
		return
	# Flags only; an officer rules on it. The submitter is told nothing until then.
	if flag_duplicates:
		duplicates.enqueue_flagging(doc.name)
	routing.enqueue_routing(doc.name)


def finish_at_intake(doc) -> bool:
	"""Finish a filing in an intake-only category at once, as the Routing Matrix says.

	"Not a grievance" (suggestion, query, positive feedback) is logged and closed. "Out of scope"
	(promotion, salary, training) is a staff matter: it is closed as not accepted and the submitter
	is pointed to the office its type names (the Staff HR procedure). Neither is flagged, routed or
	given an SLA. The reason is on the case's timeline, which the submitter reads, and the move sends
	the usual Closed or Rejected message. Returns whether the filing was finished here.
	"""
	from oan_grievance_service.services import lifecycle

	action = C.INTAKE_ONLY_CATEGORIES.get(doc.service_category)
	if not action:
		return False
	type_name = (
		frappe.db.get_value("Grievance Type", doc.grievance_type, "type_name") if doc.grievance_type else None
	) or doc.service_category
	if action == C.ACTION_LOG_AT_INTAKE:
		reason = _("Logged at intake: this {0} is not a grievance. Thank you, it has been recorded.").format(
			type_name.lower()
		)
	else:
		office = (
			frappe.db.get_value("Grievance Type", doc.grievance_type, "external_referral")
			if doc.grievance_type
			else None
		) or C.OUT_OF_SCOPE_REFERRAL
		reason = _(
			"Out of scope: {0} is a staff matter, not a grievance. Please raise it through the {1}."
		).format(type_name, office)
	history = lifecycle.transition(doc, action, reason=reason, automated=True)
	GrievanceTimeline.record(
		grievance=doc.name,
		entry_type="status_change",
		is_internal=False,
		body=reason,
		author_type="system",
		ref_doctype="Grievance Status History",
		ref_docname=history.name if history else None,
	)
	return True


def file_from_ivr(
	phone_number: str,
	country_code: str | None = None,
	external_ref_id: str | None = None,
	timestamp: datetime | None = None,
	description: str | None = None,
	uploads: list[dict] | None = None,
	consent_given: bool = True,
):
	"""File a grievance for an IVR caller from nothing but their number.

	The caller gets an Individual Farmer profile on first contact, keyed on the phone
	number; a later call from the same number files under the same profile. Fayda ID,
	area and every other detail stay empty until the farmer or an officer supplies them.
	The category and type are the default ones; the message is a fixed note unless the
	IVR platform sends one. Consent is recorded as given unless the platform says otherwise.

	`external_ref_id` makes a retried webhook file once: a second delivery returns the case the
	first one made. `uploads` are the call's files, already checked by `prepare_uploads`, and
	are stored on the opening timeline entry, which is dated `timestamp` (the call time the
	platform reports, never later than now) when it sends one. Returns `(grievance, submission, attachments)`:
	the timeline entry this call wrote and the files stored, or None and [] for a replayed delivery.
	"""
	from oan_auth_service.api.utils import assemble_phone_number

	from oan_grievance_service.api.v1.attachment import store_uploads
	from oan_grievance_service.api.v1.submitter import _create_or_update_submitter_profile
	from oan_grievance_service.grievance_masters.doctype.grievance_service_category.grievance_service_category import (
		get_default_category,
	)
	from oan_grievance_service.grievance_masters.doctype.grievance_type.grievance_type import (
		get_fallback_type,
	)

	mobile = identity.validate_mobile(
		assemble_phone_number(phone_number, country_code=country_code), enforce_jurisdiction=False
	)

	# Namespaced so a call id can never collide with another channel's submission uuid.
	submission_uuid = f"ivr:{external_ref_id}" if external_ref_id else frappe.generate_hash(length=32)

	if external_ref_id:
		existing = frappe.db.get_value("Grievance", {"client_submission_uuid": submission_uuid}, "name")
		if existing:
			return frappe.get_doc("Grievance", existing), None, []

	category = get_default_category()
	if not category:
		frappe.throw(
			_("No default service category is set, so an IVR grievance cannot be classified."),
			title=_("Default Category Missing"),
		)

	profile = _find_caller_profile(mobile)
	if profile and (profile.is_blocked or not profile.active):
		frappe.throw(_("This submitter profile cannot file new grievances."), title=_("Submitter Blocked"))

	doc = frappe.new_doc("Grievance")
	doc.update(
		{
			"client_submission_uuid": submission_uuid,
			"submission_channel": C.CHANNEL_IVR,
			"consent_given": 1 if consent_given else 0,
			"consent_recorded_at": now_datetime() if consent_given else None,
			"service_category": category,
			"grievance_type": get_fallback_type(category),
			"description": (description or "").strip() or C.IVR_DEFAULT_DESCRIPTION,
		}
	)
	if profile:
		doc.update(
			{
				"submitter": profile.name,
				"submitter_type": profile.submitter_type,
				"submitter_name": profile.submitter_name,
				"contact_mobile": profile.contact_mobile,
				"contact_email": profile.contact_email,
			}
		)
	else:
		# A first call: the profile is made after the grievance, so take the fields from the number.
		doc.update(
			{
				"submitter_type": "Individual Farmer",
				"submitter_name": C.IVR_CALLER_NAME,
				"contact_mobile": mobile,
			}
		)
	try:
		doc.insert(ignore_permissions=True)
	except frappe.UniqueValidationError:
		# A delivery of this call id landed between the lookup and the insert; the unique
		# client_submission_uuid refused the second row.
		frappe.db.rollback()
		frappe.clear_messages()
		existing = frappe.db.get_value("Grievance", {"client_submission_uuid": submission_uuid}, "name")
		if not existing:
			raise
		return frappe.get_doc("Grievance", existing), None, []
	if not profile:
		# Made after the grievance, so the rollback below undoes only the profile insert.
		save_point = "ivr_caller_profile"
		frappe.db.savepoint(save_point)
		try:
			profile = _create_or_update_submitter_profile(
				user=None,
				submitter_type="Individual Farmer",
				submitter_name=C.IVR_CALLER_NAME,
				contact_mobile=mobile,
				submission_channel=C.CHANNEL_IVR,
			)
		except (frappe.DuplicateEntryError, frappe.UniqueValidationError):
			# A parallel first call from this number made the profile; use it.
			frappe.db.rollback(save_point=save_point)
			frappe.clear_messages()
			profile = _find_caller_profile(mobile)
			if not profile:
				raise
		doc.db_set("submitter", profile.name, update_modified=False)
	call_time = None
	if timestamp:
		if timestamp.tzinfo:
			timestamp = convert_utc_to_system_timezone(timestamp.astimezone(UTC)).replace(tzinfo=None)
		call_time = min(timestamp, now_datetime())
	submission = record_submission(doc, created_on=call_time)
	attachments = store_uploads(doc, uploads, timeline_entry=submission.name) if uploads else []
	# Every call without a description carries the same note, so look-alike scoring would
	# flag each repeat call from one number.
	dispatch_filed(doc, flag_duplicates=bool((description or "").strip()))
	return doc, submission, attachments


def _find_caller_profile(mobile: str):
	"""The Individual Farmer profile of this number, or None on a first call.

	An existing profile is found by its phone key, or by the number on a profile keyed on a
	Fayda ID, so a farmer who registered with eSignet is not given a second profile.
	"""
	filters = {"dedupe_key": build_dedupe_key(identity.SCHEME_PHONE, mobile)}
	name = frappe.db.get_value(PROFILE, filters, "name") or frappe.db.get_value(
		PROFILE,
		{"contact_mobile": mobile, "submitter_type": "Individual Farmer"},
		"name",
		# A usable profile wins over a blocked one, but a number whose only profile is blocked
		# stays blocked instead of being handed a fresh profile.
		order_by="active desc, is_blocked asc, creation asc, name asc",
	)
	return frappe.get_doc(PROFILE, name) if name else None
