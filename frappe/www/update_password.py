# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: MIT. See LICENSE
from frappe import _
from frappe.core.doctype.navbar_settings.navbar_settings import get_app_logo
from frappe.core.doctype.user.user import _ensure_password_reset_allowed

no_cache = 1


def get_context(context):
	_ensure_password_reset_allowed()
	context.no_breadcrumbs = True
	context.parents = [{"name": "me", "title": _("My Account")}]
	context.logo = get_app_logo()
