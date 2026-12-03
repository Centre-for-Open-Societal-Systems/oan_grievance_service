"""The farmer identifier a grievance may carry (STG-530): its shape, checked wherever it is written.

The ID is opaque to this service, so only its shape is checked: ASCII letters, digits and
`. _ : -`, starting with a letter or digit, at most 140 characters. No slash, because it is
also a path segment of /api/v1/farmers/<farmer_id>/documents. The API schemas reuse these
rules for a field-level 400, and the Grievance controller applies them again, so a writer
that does not go through the API (a job, a patch, another intake channel) cannot store a
malformed value either.
"""

import re

import frappe
from frappe import _

MAX_LENGTH = 140
PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]*$"
_SHAPE = re.compile(PATTERN)


def clean(value) -> str | None:
	"""The value as stored: surrounding whitespace dropped, blank meaning none."""
	if value is None:
		return None
	value = str(value).strip()
	return value or None


def is_valid(value: str) -> bool:
	return len(value) <= MAX_LENGTH and bool(_SHAPE.fullmatch(value))


def validated(value) -> str | None:
	"""`clean(value)`, refused with a ValidationError when its shape is wrong."""
	value = clean(value)
	if value is not None and not is_valid(value):
		frappe.throw(
			_(
				"Farmer ID must be at most {0} characters of letters, digits and . _ : - "
				"and start with a letter or digit."
			).format(MAX_LENGTH),
			frappe.ValidationError,
			title=_("Invalid Farmer ID"),
		)
	return value
