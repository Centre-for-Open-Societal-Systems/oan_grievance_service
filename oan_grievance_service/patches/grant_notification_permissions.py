# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""Grant the default Notification rights to grievance roles once.

They used to be re-applied on every migrate, which undid an administrator's removal.
New installs get them from after_install; this covers sites installed before.
"""

from oan_grievance_service.setup.install import seed_notification_permissions


def execute():
	seed_notification_permissions()
