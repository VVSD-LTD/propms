# -*- coding: utf-8 -*-
"""Backfill hold deadlines and provider processing defaults on paid amenities."""

from __future__ import unicode_literals

import frappe
from frappe.utils import add_to_date, cint


def execute():
	if frappe.db.exists("DocType", "Amenity"):
		meta = frappe.get_meta("Amenity")
		updates = {}
		if meta.has_field("selcom_processing_minutes"):
			updates["selcom_processing_minutes"] = 15
		if meta.has_field("imbank_processing_minutes"):
			updates["imbank_processing_minutes"] = 60
		if meta.has_field("payment_reconciliation_minutes"):
			updates["payment_reconciliation_minutes"] = 15
		if updates:
			for name in frappe.get_all("Amenity", pluck="name"):
				values = {}
				for field, default in updates.items():
					current = cint(frappe.db.get_value("Amenity", name, field))
					if current <= 0:
						values[field] = default
				if values:
					frappe.db.set_value("Amenity", name, values, update_modified=False)

	if not frappe.db.exists("DocType", "Amenity Booking Request"):
		return
	req_meta = frappe.get_meta("Amenity Booking Request")
	if not req_meta.has_field("hold_expires_at"):
		return
	rows = frappe.get_all(
		"Amenity Booking Request",
		filters={"status": "Open", "require_payment": 1},
		fields=["name", "amenity", "creation", "hold_expires_at", "payment_status"],
	)
	for row in rows:
		if row.hold_expires_at:
			continue
		mins = cint(frappe.db.get_value("Amenity", row.amenity, "payment_hold_minutes")) or 15
		if not row.creation:
			continue
		frappe.db.set_value(
			"Amenity Booking Request",
			row.name,
			"hold_expires_at",
			add_to_date(row.creation, minutes=mins),
			update_modified=False,
		)
