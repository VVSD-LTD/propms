# -*- coding: utf-8 -*-
"""Scheduled cleanup for Selcom Payment Transaction Log.

Deletes:
  - all Cancelled rows (terminal, no settle value)
  - Pending rows older than 1 day (covers late-night checkouts; keeps DB lean)
"""

from __future__ import unicode_literals

import frappe
from frappe.utils import add_to_date, now_datetime


DOCTYPE = "Selcom Payment Transaction Log"
BATCH_SIZE = 200


def cleanup_selcom_payment_transaction_logs():
	"""Daily job: purge Cancelled + stale Pending transaction logs."""
	if not frappe.db.exists("DocType", DOCTYPE):
		return {"status": "skipped", "reason": "doctype_missing"}

	cutoff = add_to_date(now_datetime(), days=-1)
	cancelled = _delete_by_filters({"status": "Cancelled"})
	pending = _delete_by_filters(
		{
			"status": "Pending",
			"creation": ("<", cutoff),
		}
	)
	return {
		"status": "success",
		"cancelled_deleted": cancelled,
		"pending_deleted": pending,
		"pending_older_than": str(cutoff),
	}


def _delete_by_filters(filters):
	"""Delete matching docs in batches (also clears Versions via delete_doc)."""
	deleted = 0
	while True:
		names = frappe.get_all(
			DOCTYPE,
			filters=filters,
			pluck="name",
			limit=BATCH_SIZE,
			order_by="creation asc",
		)
		if not names:
			break
		for name in names:
			try:
				frappe.delete_doc(
					DOCTYPE,
					name,
					force=1,
					ignore_permissions=True,
					delete_permanently=True,
				)
				deleted += 1
			except Exception:
				frappe.log_error(
					frappe.get_traceback(),
					"cleanup_selcom_payment_transaction_logs",
				)
		frappe.db.commit()
	return deleted


def expire_abandoned_selcom_checkouts(minutes=30):
	"""Cancel Selcom checkouts left Pending after the payer left the page."""
	if not frappe.db.exists("DocType", DOCTYPE):
		return {"status": "skipped"}
	cutoff = add_to_date(now_datetime(), minutes=-int(minutes))
	names = frappe.get_all(
		DOCTYPE,
		filters={"status": "Pending", "creation": ("<", cutoff)},
		pluck="name",
		limit=BATCH_SIZE,
		order_by="creation asc",
	)
	from propms.api.v1.payments.selcom_client import SelcomClient

	client = SelcomClient()
	cancelled = 0
	for name in names:
		try:
			txn = frappe.get_doc(DOCTYPE, name)
			if txn.status != "Pending":
				continue
			if (txn.payment_workflow or "") == "amenity_pos":
				from propms.api.v1.amenities.hold import processing_protects_slot

				req_name = txn.reference_name
				if req_name and frappe.db.exists("Amenity Booking Request", req_name):
					req = frappe.get_doc("Amenity Booking Request", req_name)
					if (req.status or "") == "Open" and processing_protects_slot(req):
						continue
			if client.enabled:
				client.delete("/v1/checkout/cancel-order", {"order_id": txn.order_id})
			txn.status = "Cancelled"
			txn.error_message = "Cancelled because the checkout was left unfinished."
			txn.save(ignore_permissions=True)
			cancelled += 1
		except Exception:
			frappe.log_error(frappe.get_traceback(), "expire_abandoned_selcom_checkouts")
	if cancelled:
		frappe.db.commit()
	return {"status": "success", "cancelled": cancelled}
