# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

# The prototype's evidence panel states the limits, and the backend has to hold
# them rather than trust them: "Max 5 MB - JPG, PNG, PDF, MP3". These are the defaults;
# a site changes them in System Settings and Grievance Settings (`upload_limits`).
MAX_SIZE_BYTES = 5 * 1024 * 1024
MAX_FILES_PER_UPLOAD = 5
MAX_UPLOAD_TOTAL_BYTES = 25 * 1024 * 1024

# Most form fields the signed-PDF check walks, so a crafted form tree cannot keep the upload
# request busy. Far above what a real form carries.
MAX_PDF_FIELDS = 10000

# MP3 is deliberate. A voice note is how a submitter with limited literacy
# describes what happened, and on the IVR channel it may be the only evidence
# that exists.
ALLOWED_MIME_TYPES = {
	"image/jpeg",
	"image/png",
	"application/pdf",
	"audio/mpeg",
	"audio/wav",
	"audio/x-wav",
}

EXTENSION_FOR_MIME = {
	"image/jpeg": (".jpg", ".jpeg"),
	"image/png": (".png",),
	"application/pdf": (".pdf",),
	"audio/mpeg": (".mp3",),
	"audio/wav": (".wav",),
	"audio/x-wav": (".wav",),
}


def max_file_bytes() -> int:
	"""The largest one file may be: System Settings' Max File Size."""
	return cint(frappe.get_system_settings("max_file_size")) * 1024 * 1024 or MAX_SIZE_BYTES


def allowed_extensions() -> list[str]:
	"""The extensions evidence may have, without the dot.

	System Settings' Allowed File Extensions narrows the evidence types when it is filled in.
	It cannot widen them, because a file's type is read from its content.
	"""
	accepted = [ext.lstrip(".") for extensions in EXTENSION_FOR_MIME.values() for ext in extensions]
	configured = {
		line.strip().lstrip(".").lower()
		for line in (frappe.get_system_settings("allowed_file_extensions") or "").splitlines()
		if line.strip()
	}
	return sorted({ext for ext in accepted if not configured or ext in configured})


def upload_limits() -> dict:
	"""What one response, and one status of a case, may carry. The UI reads the same values."""
	settings = frappe.get_cached_doc("Grievance Settings")
	total_mb = cint(settings.get("max_upload_mb_per_step"))
	return {
		"max_files": cint(settings.get("max_files_per_step")) or MAX_FILES_PER_UPLOAD,
		"max_file_bytes": max_file_bytes(),
		"max_total_bytes": total_mb * 1024 * 1024 or MAX_UPLOAD_TOTAL_BYTES,
		"extensions": allowed_extensions(),
	}


SCAN_PENDING = "Pending"
SCAN_CLEAN = "Clean"
SCAN_INFECTED = "Infected"


class GrievanceAttachment(Document):
	def validate(self):
		self.validate_owner()
		self.validate_uploader()
		self.validate_size()
		self.validate_type()

	def validate_owner(self):
		"""Evidence belongs to a grievance case."""
		if not self.grievance:
			frappe.throw(
				_("An attachment must belong to a grievance."),
				title=_("Missing Grievance"),
			)
		if self.timeline_entry:
			tl_grievance = frappe.db.get_value("Grievance Timeline", self.timeline_entry, "grievance")
			if tl_grievance and tl_grievance != self.grievance:
				frappe.throw(
					_("A timeline-scoped attachment cannot point at another case's timeline entry."),
					frappe.ValidationError,
				)

	def validate_uploader(self):
		"""Every file is attributable to whoever put it there.

		The audit trail must name a person for each piece of evidence, and an
		attachment with no uploader is evidence nobody is answerable for.
		"""
		if self.uploaded_by_user or self.uploaded_by_submitter:
			return

		frappe.throw(
			_("An attachment must record who uploaded it."),
			title=_("Uploader Required"),
		)

	def validate_size(self):
		# New files only: evidence stored under an earlier, larger limit stays editable.
		limit = max_file_bytes()
		if self.is_new() and self.size_bytes and self.size_bytes > limit:
			frappe.throw(
				_("{0} is {1} MB. The limit is {2} MB.").format(
					frappe.bold(self.file_name),
					round(self.size_bytes / (1024 * 1024), 1),
					limit // (1024 * 1024),
				),
				title=_("File Too Large"),
			)

	def validate_type(self):
		"""Accept only what the evidence panel offers, judged on the sniffed type.

		The extension is checked too, but only for agreement: a file renamed from
		.exe to .jpg still reports its real type, and a .jpg whose contents are a
		PDF is a sign something went wrong upstream. Either mismatch is refused.
		"""
		if not self.mime_type:
			return

		if self.mime_type not in ALLOWED_MIME_TYPES:
			frappe.throw(
				_("{0} files are not accepted. Allowed: JPG, PNG, PDF, MP3 and WAV.").format(self.mime_type),
				title=_("Unsupported File Type"),
			)

		name = (self.file_name or "").lower()
		expected = EXTENSION_FOR_MIME[self.mime_type]
		if name and not name.endswith(expected):
			frappe.throw(
				_("{0} does not match its contents, which are {1}.").format(
					frappe.bold(self.file_name), self.mime_type
				),
				title=_("Extension Does Not Match Content"),
			)

	def on_trash(self):
		"""Deleting an attachment deletes its stored object, unless another attachment points to it."""
		if self.flags.keep_file:
			return  # the caller removes the File once its own delete can no longer be refused
		from oan_grievance_service.services import storage

		# A repeat of the same content shares the object. Two Files may share a URL while each
		# owns its row, so a File is matched by name; only S3 has the URL alone.
		shared = {"file": self.file} if self.file else {"file_url": self.file_url}
		other = frappe.db.get_value(
			"Grievance Attachment", {**shared, "name": ("!=", self.name)}, "name", for_update=True
		)
		if other:
			# Core removes the Files attached to a deleted row, so hand this one on first.
			storage.link_stored_file(self.file, other)
			return
		storage.delete_stored_object(self.file, self.file_url)

	def is_servable(self):
		"""Whether this file may be handed to a reader.

		Gated on the scan rather than on permissions: a public intake system takes
		arbitrary files from the internet and then asks government staff to open
		them, so an unscanned pipeline is a malware channel with an official
		letterhead. Pending and Infected both withhold the object; the row and its
		audit trail stay either way.
		"""
		return self.scan_status == SCAN_CLEAN


def has_permission(doc, ptype="read", user=None, debug=False):
	"""Deny read on an attachment whose file has not been cleared.

	Registered in hooks.py, and the reason is core's File: a private file resolves
	its permission against whatever it is attached to (File.has_permission). While
	these rows were attached to the Grievance, anyone who could read the case could
	fetch /private/files/<name> directly and never touch download(), so the scan
	gate guarded a door beside an open window.

	Attaching the File to this row instead puts that native check here, where the
	scan verdict lives. Listing is unaffected: get_attachments() reads with
	ignore_permissions and applies its own case-level check, because an officer
	does need to see that an infected file was submitted.
	"""
	if ptype not in ("read", "write", "delete"):
		return True

	if isinstance(doc, str):
		doc = frappe.get_doc("Grievance Attachment", doc)

	return bool(doc.is_servable())


def on_doctype_update():
	# A case's files in upload order: the per-case list and a farmer's documents (STG-530).
	frappe.db.add_index("Grievance Attachment", ["grievance", "creation"])
