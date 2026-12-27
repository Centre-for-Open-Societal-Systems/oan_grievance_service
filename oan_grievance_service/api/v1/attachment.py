# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""Supporting document upload and retrieval for a grievance.

The prototype's evidence panel -- "Attach photos, voice recordings, or documents,
Max 5 MB, JPG PNG PDF MP3" -- is the whole contract, and the backend holds every
part of it rather than trusting the client for any of it.

An upload is not stored and then checked. It is checked and then stored:

1. The type is read from the leading bytes, never from the filename. Frappe's own
   File doctype derives content_type from `mimetypes.guess_type(file_name)`, which
   a payload renamed from .exe to .jpg defeats outright.
2. Location metadata is stripped from images. A submitter who asked for anonymity
   and attached a photograph of their own plot has published their
   coordinates, whatever the database says about their name.
3. The object is withheld until a scanner has looked at it. Uploads land Pending
   and `is_servable()` passes only on Clean, so an unscanned file never reaches an
   officer's browser.
"""

from datetime import date
from typing import Literal

import frappe
from frappe import N_, _
from oan_auth_service.api.router import prefixed
from oan_auth_service.api.utils import (
	PageParams,
	handle_api_errors,
	page_meta,
	require_permission,
	success_response,
	validate_request,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from werkzeug.wrappers import Response

from oan_grievance_service import permissions
from oan_grievance_service.api.v1 import _case_view as case_view
from oan_grievance_service.api.v1._schemas import FarmerId, Text, blank_to_none, refuse


class UploadedFile:
	def __init__(self, file_name: str, content: bytes):
		self.file_name = file_name
		self.content = content

	@property
	def size_bytes(self) -> int:
		return len(self.content)


def get_uploaded_files(
	key: str | None = None,
	allow_empty: bool = False,
	max_count: int | None = None,
	max_size_bytes: int | None = None,
) -> list[UploadedFile]:
	"""Extract multipart files from frappe.request.files.

	Supports single or multiple files under a specific key or any keys.
	Validates presence and non-empty content.
	"""
	req = getattr(frappe, "request", None)
	files = getattr(req, "files", None) if req else None
	if not files:
		frappe.throw(
			_("No file was uploaded. Send it as multipart form data under the key 'file' or 'files'."),
			title=_("No File"),
		)

	file_objects = []
	if key:
		if hasattr(files, "getlist"):
			file_objects = [item for item in files.getlist(key) if item]
		elif isinstance(files, dict) and key in files:
			val = files[key]
			file_objects = list(val) if isinstance(val, list | tuple) else ([val] if val else [])
	else:
		if hasattr(files, "getlist"):
			for k in files.keys():
				for item in files.getlist(k):
					if item:
						file_objects.append(item)
		elif isinstance(files, dict):
			for val in files.values():
				if isinstance(val, list | tuple):
					file_objects.extend(item for item in val if item)
				elif val:
					file_objects.append(val)
		elif isinstance(files, list | tuple):
			file_objects.extend(item for item in files if item)

	if not file_objects:
		frappe.throw(
			_("No file was uploaded. Send it as multipart form data under the key 'file' or 'files'."),
			title=_("No File"),
		)

	if max_count and len(file_objects) > max_count:
		frappe.throw(
			_("Too many files. Maximum {0} files allowed.").format(max_count),
			title=_("Too Many Files"),
		)

	results = []
	for item in file_objects:
		file_name = (
			getattr(item, "filename", None)
			or getattr(item, "file_name", None)
			or getattr(item, "name", "unnamed")
		)
		stream = getattr(item, "stream", None)
		if stream:
			try:
				stream.seek(0)
			except Exception:
				pass
			content = stream.read()
			try:
				stream.seek(0)
			except Exception:
				pass
		elif hasattr(item, "read"):
			content = item.read()
		elif hasattr(item, "content"):
			content = item.content
		elif isinstance(item, bytes):
			content = item
		else:
			content = b""

		if not content and not allow_empty:
			if len(file_objects) == 1:
				frappe.throw(_("The uploaded file is empty."), title=_("Empty File"))
			else:
				frappe.throw(
					_("The uploaded file {0} is empty.").format(frappe.bold(file_name)),
					title=_("Empty File"),
				)

		if max_size_bytes and len(content) > max_size_bytes:
			frappe.throw(
				_("File '{0}' exceeds maximum size of {1} bytes.").format(file_name, max_size_bytes),
				title=_("File Too Large"),
			)

		results.append(UploadedFile(file_name=file_name, content=content))

	return results


from oan_grievance_service.grievance_management.doctype.grievance_attachment.grievance_attachment import (
	MAX_FILES_PER_UPLOAD,
	SCAN_CLEAN,
	SCAN_PENDING,
	upload_limits,
)
from oan_grievance_service.services import audit, farmer_documents, scanning, sla, storage
from oan_grievance_service.services import constants as C

route = prefixed("/api/v1/attachments")
farmer_route = prefixed("/api/v1/farmers")

grievance_route = prefixed("/api/v1/grievances")


def has_uploads() -> bool:
	"""Whether the request carries any multipart file."""
	req = getattr(frappe, "request", None)
	return bool(getattr(req, "files", None)) if req else False


def check_upload_limits(count: int, size_bytes: int):
	"""Refuse more files, or more bytes in all, than one response or status may carry."""
	limits = upload_limits()
	if count > limits["max_files"]:
		frappe.throw(
			_("Attach at most {0} files at a time.").format(limits["max_files"]),
			frappe.ValidationError,
			title=_("Too Many Files"),
		)
	if size_bytes > limits["max_total_bytes"]:
		frappe.throw(
			_("Attach at most {0} MB of files at a time.").format(limits["max_total_bytes"] // (1024 * 1024)),
			frappe.ValidationError,
			title=_("Files Too Large"),
		)


def check_status_allowance(case_name: str | None, count: int, size_bytes: int):
	"""Refuse an upload that takes what was added at the case's current status past the limits.

	The allowance starts again when the status changes. Files sent with a status change belong
	to that change, not to the status it leads to, so they are not counted. `case_name` is None
	for a case not filed yet, which carries nothing.
	"""
	if not case_name:
		return
	filters = {"grievance": case_name}
	since = frappe.get_all(
		"Grievance Status History",
		filters={"grievance": case_name},
		pluck="timestamp",
		order_by="timestamp desc",
		limit=1,
	)
	if since:
		filters["creation"] = (">=", since[0])
	files = frappe.get_all("Grievance Attachment", filters=filters, fields=["timeline_entry", "size_bytes"])
	sent_with_a_change = set(
		frappe.get_all(
			"Grievance Timeline",
			filters={
				"name": ("in", [file.timeline_entry for file in files if file.timeline_entry]),
				"ref_doctype": "Grievance Status History",
			},
			pluck="name",
		)
	)
	added = [file for file in files if file.timeline_entry not in sent_with_a_change]
	limits = upload_limits()
	if (
		len(added) + count > limits["max_files"]
		or sum(file.size_bytes or 0 for file in added) + size_bytes > limits["max_total_bytes"]
	):
		frappe.throw(
			_("At most {0} files, {1} MB in all, can be attached while the case stays at one status.").format(
				limits["max_files"], limits["max_total_bytes"] // (1024 * 1024)
			),
			frappe.ValidationError,
			title=_("Too Many Files"),
		)


def validate_timeline_entry(case_name: str, timeline_entry: str | None):
	"""A file may hang only off an entry of the same case, and a submitter's only off a public one."""
	if not timeline_entry:
		return
	entry = frappe.db.get_value(
		"Grievance Timeline", timeline_entry, ["grievance", "is_internal"], as_dict=True
	)
	if not entry or entry.grievance != case_name:
		frappe.throw(
			_("Timeline entry '{0}' does not belong to this grievance.").format(timeline_entry),
			frappe.ValidationError,
		)
	if entry.is_internal and not permissions.is_staff():
		frappe.throw(_("You cannot attach files to an internal entry."), frappe.PermissionError)


def prepare_uploads(case_name: str | None, known_checksums=(), changes_status=False) -> list[dict]:
	"""Check and clean the request's files without storing anything; [] when none came.

	Callers that also move the case run this before the move, so a bad file refuses
	the whole request rather than leaving a move recorded without its evidence.

	A file whose content (SHA-256, after the location strip) is in `known_checksums` (files a
	form has validated but not filed yet) or comes twice in this request is refused as a
	duplicate, whatever it is called. Content already on the case is accepted.

	`changes_status` marks files sent with a status change: they have an allowance of their own.
	"""
	if not has_uploads():
		return []
	uploads = get_uploaded_files()
	known = {checksum for checksum in known_checksums if checksum}
	count = len(uploads) + len(known)
	size_bytes = sum(upload.size_bytes for upload in uploads)
	check_upload_limits(count, size_bytes)
	if not changes_status:
		check_status_allowance(case_name, count, size_bytes)
	prepared = []
	in_request = {}
	for upload in uploads:
		validated = scanning.validate_upload(upload.file_name, upload.content)
		cleaned = scanning.strip_location_metadata(upload.content, validated.mime_type)
		checksum = scanning.sha256_of(cleaned)
		if checksum in in_request:
			frappe.throw(
				_("{0} is identical to {1}. Remove one and try again.").format(
					frappe.bold(upload.file_name), frappe.bold(in_request[checksum])
				),
				title=_("Same File Added Twice"),
			)
		if checksum in known:
			frappe.throw(
				_("{0} has already been attached to this grievance.").format(frappe.bold(upload.file_name)),
				title=_("Duplicate File"),
			)
		in_request[checksum] = upload.file_name
		prepared.append(
			{
				"file_name": validated.file_name,
				"content": cleaned,
				"mime_type": validated.mime_type,
				"size_bytes": len(cleaned),
				"checksum_sha256": checksum,
			}
		)
	return prepared


def store_uploads(case, prepared, timeline_entry=None, document_type=None) -> list[dict]:
	"""Persist files from `prepare_uploads` against `case`, optionally on one timeline
	entry, and queue their scans for after the commit.

	Content already on the case is not stored again: the new row points at the earlier row's
	object, and its `duplicate_of` names the first attachment with that content."""
	# Credited to whoever sent it: an officer's evidence on a response is not the submitter's.
	submitter = None if permissions.is_staff() else case.submitter
	results = []
	attachment_names = []
	# Locked so that a delete of an earlier row waits, then sees the new one and keeps the object.
	# Only a Pending or Clean row is sure to still hold it. Newest first, so the oldest row wins.
	rows = frappe.db.get_values(
		"Grievance Attachment",
		{
			"grievance": case.name,
			"checksum_sha256": ("in", [item["checksum_sha256"] for item in prepared]),
			"scan_status": ("in", [SCAN_PENDING, SCAN_CLEAN]),
		},
		["checksum_sha256", "file", "file_url"],
		as_dict=True,
		order_by="creation desc",
		for_update=True,
	)
	on_case = {row.checksum_sha256: row for row in rows}
	for idx, item in enumerate(prepared):
		earlier = on_case.get(item["checksum_sha256"])
		stored = (
			storage.StoredObject(file=earlier.file, file_url=earlier.file_url, file_name=item["file_name"])
			if earlier
			else storage.store_attachment_bytes(
				case.name, item["file_name"], item["content"], item["mime_type"]
			)
		)

		doc_type = (
			document_type[idx]
			if isinstance(document_type, list | tuple) and idx < len(document_type)
			else (str(document_type) if document_type else None)
		)

		attachment = frappe.get_doc(
			{
				"doctype": "Grievance Attachment",
				"grievance": case.name,
				"timeline_entry": timeline_entry,
				"document_type": doc_type,
				"file": stored.file,
				"file_name": stored.file_name,
				"file_url": stored.file_url,
				"mime_type": item["mime_type"],
				"size_bytes": item["size_bytes"],
				"checksum_sha256": item["checksum_sha256"],
				"uploaded_by_submitter": submitter,
				"uploaded_by_user": None if submitter else permissions.session_user(),
				"scan_status": SCAN_PENDING,
			}
		).insert(ignore_permissions=True)

		if not earlier:
			storage.link_stored_file(stored.file, attachment.name)

		attachment_names.append(attachment.name)
		results.append(
			{
				"attachment": attachment.name,
				"file_name": stored.file_name,
				"mime_type": item["mime_type"],
				"size_bytes": item["size_bytes"],
				"checksum_sha256": attachment.checksum_sha256,
				"scan_status": attachment.scan_status,
				"timeline_entry": attachment.timeline_entry,
			}
		)

	if results:
		shown = case_view.case_attachments(case, include_internal=permissions.is_staff())
		duplicate_of = {row.name: row.duplicate_of for row in shown}
		for result in results:
			result["duplicate_of"] = duplicate_of.get(result["attachment"])

	scanning.enqueue_scan_attachments(attachment_names)
	return results


def _resolve_case_name(grievance: str | None) -> str | None:
	"""Resolve a grievance identifier (name, formatted or flat ticket number, UUID) to case name."""
	if not grievance:
		return None
	name = str(grievance).strip()
	if frappe.db.exists("Grievance", name):
		return name
	from oan_grievance_service.services import ticket_number as tn

	normalized = tn.normalize(name)
	if frappe.db.exists("Grievance", normalized):
		return normalized
	return (
		frappe.db.get_value("Grievance", {"ticket_number": normalized}, "name")
		or frappe.db.get_value("Grievance", {"ticket_number": name}, "name")
		or frappe.db.get_value("Grievance", {"client_submission_uuid": name}, "name")
	)


class ValidateUploadsRequest(BaseModel):
	model_config = {"extra": "allow"}

	grievance: str | None = Field(
		None, description="Ticket number of the case the files will be attached to; omit for a new filing"
	)
	attached_checksums: str | list[str] | None = Field(
		None,
		description="checksum_sha256 of the files the form has already validated and holds, as a list "
		"or comma-separated, so a second copy of one is refused",
	)


@route(
	"/validate",
	methods=("POST",),
	summary="Check files before they are attached",
	tier="citizen-intake",
	request_types=("multipart/form-data",),
)
@validate_request(ValidateUploadsRequest)
@handle_api_errors
@require_permission("Grievance", "write")
def validate_uploads(
	grievance: str | None = None,
	attached_checksums: str | list[str] | None = None,
	**kwargs,
):
	"""Run every upload check on the files now, and store nothing.

	For a form to call as each file is attached, so a file that would be refused is refused
	at once, not when the grievance or response is finally sent: wrong or disguised type, too
	large, unreadable, password-protected or signed PDF, or a duplicate (by SHA-256) of a file
	among `attached_checksums`. The same checks run again when the
	files are sent for real. Returns each file's type, size and `checksum_sha256`.
	"""
	from oan_auth_service.api.utils import parse_multi_value

	if grievance:
		case_name = _case_for_write(grievance).name
	elif frappe.has_permission("Grievance", "create"):
		case_name = None
	else:
		frappe.throw(_("You cannot attach files to a grievance."), frappe.PermissionError)

	prepared = prepare_uploads(case_name, known_checksums=parse_multi_value(attached_checksums) or ())
	if not prepared:
		frappe.throw(
			_("No file was uploaded. Send it as multipart form data under the key 'file' or 'files'."),
			title=_("No File"),
		)
	return success_response(
		data=[
			{
				"file_name": item["file_name"],
				"mime_type": item["mime_type"],
				"size_bytes": item["size_bytes"],
				"checksum_sha256": item["checksum_sha256"],
			}
			for item in prepared
		],
		message=_("{0} file(s) can be attached").format(len(prepared)),
	)


class SubmitDocumentsRequest(BaseModel):
	model_config = {"extra": "allow"}

	# The REST route passes the case as the `ticket_number` path parameter; the RPC
	# path and older clients send `grievance` in the body. One of them is required.
	ticket_number: str | None = Field(None, description="Grievance ticket number (REST path parameter)")
	grievance: str | None = Field(None, description="Grievance name or ticket number (RPC body field)")
	document_type: str | list[str] | None = None
	timeline_entry: str | None = None

	@model_validator(mode="after")
	def validate_upload_limits(self):
		case_id = (self.ticket_number or self.grievance or "").strip()
		if not case_id:
			raise ValueError(_("A grievance is required."))
		try:
			uploads = get_uploaded_files()
		except Exception as exc:
			msg = str(exc.args[0]) if getattr(exc, "args", None) else str(exc)
			raise ValueError(msg) from exc
		if not uploads:
			raise ValueError(_("At least one document file must be attached."))
		max_files = upload_limits()["max_files"]
		if len(uploads) > max_files:
			raise ValueError(_("Attach at most {0} files at a time.").format(max_files))
		return self


@grievance_route(
	"/<ticket_number>/attachments",
	methods=("POST",),
	summary="Upload supporting documents",
	tier="citizen-intake",
	request_types=("multipart/form-data",),
)
@route(
	"",
	methods=("POST",),
	summary="Upload supporting documents",
	tier="citizen-intake",
	request_types=("multipart/form-data",),
)
@validate_request(SubmitDocumentsRequest)
@handle_api_errors
@require_permission("Grievance", "write")
def submit_documents(
	ticket_number: str | None = None,
	grievance: str | None = None,
	document_type: str | list[str] | None = None,
	timeline_entry: str | None = None,
	**kwargs,
):
	"""Upload one or more supporting documents against a grievance.

	Requires authentication (Grievance Submitter, Officer, or Admin role).
	Accepts single or multiple files in multipart form data.
	Always returns a list of created attachment records.
	"""
	case = _case_for_write(ticket_number or grievance)
	validate_timeline_entry(case.name, timeline_entry)
	prepared = prepare_uploads(case.name)
	results = store_uploads(case, prepared, timeline_entry=timeline_entry, document_type=document_type)
	return success_response(
		data=results,
		message=_("{0} document(s) uploaded and queued for scanning").format(len(results)),
	)


@grievance_route(
	"/<ticket_number>/attachments",
	methods=("GET",),
	summary="List a grievance's attachments",
	tier="citizen-intake",
)
@route("", methods=("GET",), summary="List attachments for a grievance", tier="officer-core")
@handle_api_errors
@require_permission("Grievance", "read")
def get_attachments(ticket_number: str | None = None, grievance: str | None = None):
	"""List the evidence on a case, with each file's scan verdict.

	Files on an internal entry are listed for staff only, as in the timeline and detail views.

	Infected and pending files are listed rather than hidden. An officer needs to
	know something was submitted and what happened to it; silently omitting a row
	would make the case look like it had less evidence than it did.
	"""
	case = _case_for_read(ticket_number or grievance)

	rows = frappe.get_all(
		"Grievance Attachment",
		filters={"grievance": case.name},
		fields=[
			"name",
			"file_name",
			"mime_type",
			"size_bytes",
			"document_type",
			"timeline_entry",
			"scan_status",
			"scanned_at",
			"uploaded_by_user",
			"uploaded_by_submitter",
			"creation",
			"checksum_sha256",
		],
		order_by="creation asc",
		# has_permission now denies read on anything not yet Clean, which is what
		# closes the /private/files bypass. Listing has to step around it: an officer
		# needs to see that an infected file was submitted and what became of it.
		# The case-level check above is what authorises this read.
		ignore_permissions=True,
	)

	if not permissions.is_staff():
		rows = case_view.without_internal(case, rows)

	return success_response(data=case_view.mark_duplicates(rows), message=_("Attachments fetched"))


class FarmerDocumentsRequest(PageParams):
	# An unknown or misspelt filter is refused, not ignored: ignoring it would answer with the
	# unfiltered list.
	model_config = ConfigDict(extra="forbid")

	farmer_id: FarmerId = Field(..., title=N_("Farmer ID"), description="Farmer whose documents to list")
	document_type: Text | None = Field(None, max_length=140, description="Only documents of this type")
	scan_status: Literal["Pending", "Clean", "Infected", "Failed"] | None = Field(
		None, description="Only documents with this scan verdict"
	)
	from_date: date | None = Field(
		None, description="Uploaded on or after this date (YYYY-MM-DD, the site's time zone)"
	)
	to_date: date | None = Field(
		None, description="Uploaded on or before this date (YYYY-MM-DD, the site's time zone)"
	)

	_blank = field_validator("document_type", "scan_status", "from_date", "to_date", mode="before")(
		blank_to_none
	)

	@model_validator(mode="after")
	def _dates_in_order(self):
		if self.from_date and self.to_date and self.from_date > self.to_date:
			refuse("to_date", "date_range_reversed", "To date must not be before from date.", self.to_date)
		return self


@farmer_route(
	"/<farmer_id>/documents",
	methods=("GET",),
	summary="List a farmer's documents across all their grievances",
	tier="citizen-intake",
)
@validate_request(FarmerDocumentsRequest)
@handle_api_errors
@require_permission("Grievance", "read")
def list_farmer_documents(
	farmer_id: str,
	page: int | str = 1,
	page_size: int | str = 20,
	document_type: str | None = None,
	scan_status: str | None = None,
	from_date: date | str | None = None,
	to_date: date | str | None = None,
	**kwargs,
):
	"""Every attachment on the grievances filed with this `farmer_id`, newest first.

	Only grievances the caller may read count, by the same rules as the grievance list: a
	submitter sees their own cases, a development agent the cases they filed for someone, an
	officer the cases on their desks, an administrator all of them. An anonymous grievance
	counts only for an administrator and for the submitter whose own profile is on it, since
	listing its files under a farmer would name the submitter. As on a single case, files not
	yet scanned clean are listed with their verdict but carry no `view_url`, and `/view`
	refuses them. The answer is personal data scoped to the caller: never cached.
	"""
	page, page_size = int(page), int(page_size)
	items, total = farmer_documents.list_documents(
		farmer_id,
		page=page,
		page_size=page_size,
		document_type=document_type,
		scan_status=scan_status,
		from_date=from_date,
		to_date=to_date,
	)

	frappe.local.response_headers["Cache-Control"] = "private, no-store"
	audit.record_access(audit.ACTION_VIEW_FARMER_DOCUMENTS, scope=f"farmer_id={farmer_id}")

	meta = page_meta(total, page, page_size)
	return success_response(
		data={"items": items, "pagination": meta},
		pagination=meta,
		message=_("Farmer documents retrieved successfully"),
	)


@route(
	"/<attachment_id>/view",
	methods=("GET",),
	summary="Stream a clean attachment inline",
	tier="citizen-intake",
	response_types=("*/*",),
)
@handle_api_errors
@require_permission("Grievance", "read")
def view(
	attachment_id: str | None = None,
	attachment: str | None = None,
	download: str | int | None = None,
):
	"""Serve the bytes of one attachment for display in the browser.

	The private-file route that `file_url` points at sits outside the JWT
	namespaces, so a bearer token does nothing there and a Next.js client cannot
	open the URL it was handed. This route is under `/api/v1`, so the same token
	that listed the case also fetches the file, and the scan gate is applied on
	the way out. Inline by default so an image or PDF opens in the tab; pass
	`download=1` for a Save As.
	"""
	doc = _servable(attachment_id or attachment)
	content = storage.read_attachment_bytes(doc.file or doc.file_url)
	if content is None:
		frappe.throw(
			_("{0} has no stored object.").format(frappe.bold(doc.file_name)),
			frappe.DoesNotExistError,
			title=_("Attachment Missing"),
		)

	audit.record_access(audit.ACTION_VIEW_ATTACHMENT, grievance=doc.grievance)

	response = Response(content, status=200, mimetype=doc.mime_type or "application/octet-stream")
	disposition = "attachment" if str(download or "").lower() in ("1", "true", "yes") else "inline"
	response.headers.add("Content-Disposition", disposition, filename=doc.file_name)
	response.headers["Content-Length"] = str(len(content))
	response.headers["Cache-Control"] = "private, no-store"
	response.headers["X-Content-Type-Options"] = "nosniff"
	if doc.checksum_sha256:
		response.headers["ETag"] = f'"{doc.checksum_sha256}"'

	# Tells handle_api_errors to hand the Response back untouched instead of
	# wrapping it in the JSON envelope; the REST router and Frappe's RPC handler
	# both pass a Response object through as-is.
	frappe.response["type"] = "download"
	return response


@route(
	"/<attachment_id>/download",
	methods=("GET",),
	summary="Get attachment download URL",
	tier="citizen-intake",
)
@handle_api_errors
@require_permission("Grievance", "read")
def download(attachment_id: str | None = None, attachment: str | None = None):
	"""Metadata for one attachment, but only once it has been scanned clean.

	Kept for the desk and for clients with a Frappe session cookie, which can
	fetch `file_url` directly. API clients should use `/view`, which streams the
	bytes under the same gate.
	"""
	doc = _servable(attachment_id or attachment)
	audit.record_access(audit.ACTION_VIEW_ATTACHMENT, grievance=doc.grievance)
	return success_response(
		data={
			"file_name": doc.file_name,
			"file_url": doc.file_url,
			"view_url": f"/api/v1/attachments/{doc.name}/view",
			"mime_type": doc.mime_type,
			"size_bytes": doc.size_bytes,
			"checksum_sha256": doc.checksum_sha256,
		},
		message=_("Attachment ready"),
	)


def _servable(attachment: str):
	"""The attachment row, after the case permission, the internal-note rule and the scan gate.

	A file on an internal entry answers anyone but staff as a missing one does.

	The gate lives here rather than on the File row because this is the last
	point at which the module can refuse before bytes or a URL leave it.
	"""
	doc = frappe.get_doc("Grievance Attachment", attachment)
	case = _case_for_read(doc.grievance)

	if not permissions.is_staff() and not case_view.without_internal(case, [doc]):
		audit.log_denied(audit.ACTION_VIEW_ATTACHMENT, grievance=doc.grievance)
		# Word for word what `get_doc` says of an id that does not exist.
		frappe.throw(
			_("{0} {1} not found").format(_(doc.doctype), doc.name),
			frappe.DoesNotExistError(doctype=doc.doctype),
		)

	if not doc.is_servable():
		audit.log_denied(audit.ACTION_VIEW_ATTACHMENT, grievance=doc.grievance)
		frappe.throw(
			_("{0} is not available: its scan status is {1}.").format(
				frappe.bold(doc.file_name), doc.scan_status
			),
			title=_("Attachment Withheld"),
		)
	return doc


@route("/<attachment_id>", methods=("DELETE", "POST"), summary="Delete an attachment", tier="citizen-intake")
@handle_api_errors
@require_permission("Grievance", "write")
def delete(attachment_id: str | None = None, attachment: str | None = None):
	"""Remove an attachment the submitter added by mistake.

	Only while the case is still open: once it is resolved or closed, the evidence
	is part of what the decision rested on and removing it would rewrite the record
	after the fact.
	"""
	doc = frappe.get_doc("Grievance Attachment", attachment_id or attachment)
	case = _case_for_write(doc.grievance)

	if sla.sla_category_of(case.workflow_state) == sla.STOPPED:
		frappe.throw(
			_("Evidence cannot be removed once the grievance is {0}.").format(case.status),
			title=_("Case Is Closed"),
		)

	# The row's on_trash removes its File: one owner for the object, and the
	# disk delete happens last, after everything that could still roll back.
	frappe.delete_doc("Grievance Attachment", doc.name, force=True, ignore_permissions=True)
	audit.record_access(audit.ACTION_DELETE_ATTACHMENT, grievance=case.name)

	return success_response(data={"deleted": True}, message=_("Attachment removed"))


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _case_for_read(grievance):
	"""The grievance, if this user may read it. Raises otherwise."""
	from oan_grievance_service.permissions import has_grievance_permission

	name = _resolve_case_name(grievance)
	if not name or not frappe.db.exists("Grievance", name):
		frappe.throw(_("No such grievance."), frappe.DoesNotExistError, title=_("Not Found"))

	doc = frappe.get_doc("Grievance", name)
	if not has_grievance_permission(doc, "read"):
		audit.log_denied(audit.ACTION_VIEW_ATTACHMENT, grievance=doc.name)
		frappe.throw(_("You do not have access to this grievance."), frappe.PermissionError)
	return doc


def _case_for_write(grievance):
	from oan_grievance_service.permissions import has_grievance_permission
	from oan_grievance_service.services import duplicates

	doc = _case_for_read(grievance)
	if not has_grievance_permission(doc, "write"):
		audit.log_denied(audit.ACTION_VIEW_ATTACHMENT, grievance=doc.name)
		frappe.throw(_("You cannot add evidence to this grievance."), frappe.PermissionError)
	# An officer keeps write access on a finished case, but a confirmed duplicate is
	# read-only: its evidence belongs on the main ticket.
	duplicates.assert_not_duplicate(doc)
	return doc
