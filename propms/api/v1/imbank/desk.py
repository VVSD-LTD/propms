# -*- coding: utf-8 -*-
"""Desk check for I&M credentials. Not used by Selcom."""

from __future__ import unicode_literals

import frappe
from frappe import _

from propms.api.v1.imbank import client as im_client


@frappe.whitelist(methods=["POST"])
def test_token():
	"""Confirm sandbox credentials. Does not return the token."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	payload = im_client.get_access_token()
	return {
		"status": "success",
		"message": _("I&M token received. Expires in {0} seconds.").format(
			payload.get("expires_in") or "?"
		),
	}
